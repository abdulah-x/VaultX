"""
Async Redis Streams client for the price-ingestion pipeline (Phase 6).

Separate from `core/redis_client.py`, which is a synchronous client purpose-built
for token blacklisting/OTP storage and reads REDIS_URL directly via os.getenv.
This client is async (redis.asyncio, already shipped by redis>=4.2 — no new
dependency) and is shared by the WebSocket ingestion producer
(`data_pipeline/live_stream.py`) and the TimescaleDB stream writer
(`data_pipeline/stream_writer.py`). It exists to decouple ingestion rate from
DB write rate (backpressure) via a Redis Stream consumer group. The WebSocket
fan-out (`api/realtime_prices.py`) reads the same stream without a group: a
group delivers each entry to exactly one member, and every API worker must see
every tick.
"""
import json
import logging
import os
import re
import time
from typing import Optional

import redis.asyncio as aioredis

from core.config import settings

logger = logging.getLogger(__name__)

# Overridable so a test instance can run the whole pipeline on a stream of its
# own; every producer and consumer must be given the same value.
PRICE_TICKS_STREAM = os.getenv("PRICE_TICKS_STREAM", "").strip() or "price_ticks"
PRICE_WRITER_GROUP = os.getenv("PRICE_WRITER_GROUP", "").strip() or "price_writer_group"

# Approximate cap on the stream length (XADD MAXLEN ~). One 24hrTicker message
# arrives per watched symbol per second, so 200k entries is roughly five hours
# at ten symbols - enough for the writer to catch up after an outage without
# letting Redis memory grow without bound.
PRICE_TICKS_MAXLEN = int(os.getenv("PRICE_TICKS_MAXLEN", "200000"))

# Liveness keys checked by the compose healthchecks of the two pipeline
# processes. The TTL is what makes a stalled process turn unhealthy.
HEARTBEAT_KEY_PREFIX = "vaultx:heartbeat:"
HEARTBEAT_TTL_SECONDS = 120
HEARTBEAT_MIN_INTERVAL_SECONDS = 10

QUOTE_ASSET = "USDT"
# USD-pegged assets are valued at par rather than streamed as <SYMBOL>USDT.
USD_STABLECOINS = frozenset(
    {"USDT", "USDC", "BUSD", "DAI", "TUSD", "FDUSD", "USDP", "USDD", "PYUSD", "GUSD"}
)
_ASSET_SYMBOL_RE = re.compile(r"[A-Z0-9]{1,20}")


def to_pair_symbol(asset_symbol: Optional[str]) -> Optional[str]:
    """Asset symbol -> Binance USDT pair ("btc" -> "BTCUSDT").

    Returns None for symbols that have no such pair: USD stablecoins and
    anything that is not plain alphanumeric. Every component that turns
    holdings into stream symbols must use this, so the producer subscribes to
    exactly the pairs the WebSocket API later looks up.
    """
    symbol = (asset_symbol or "").strip().upper()
    if symbol in USD_STABLECOINS or not _ASSET_SYMBOL_RE.fullmatch(symbol):
        return None
    return f"{symbol}{QUOTE_ASSET}"


class RedisStreamsClient:
    """Lazy-init async Redis client wrapping the price-ticks stream."""

    def __init__(self):
        self._client: Optional[aioredis.Redis] = None
        self._last_heartbeat: dict[str, float] = {}

    async def get_client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(settings.redis_url, decode_responses=True)
        return self._client

    async def ensure_group(self, stream: str = PRICE_TICKS_STREAM, group: str = PRICE_WRITER_GROUP) -> None:
        """Create the consumer group if it doesn't exist yet (idempotent)."""
        client = await self.get_client()
        try:
            await client.xgroup_create(stream, group, id="0", mkstream=True)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def publish_tick(
        self, payload: dict, stream: str = PRICE_TICKS_STREAM, maxlen: int = PRICE_TICKS_MAXLEN
    ) -> None:
        """Producer side: push one price tick onto the stream, trimming it to ~maxlen."""
        client = await self.get_client()
        await client.xadd(stream, {"data": json.dumps(payload)}, maxlen=maxlen, approximate=True)

    async def heartbeat(self, name: str) -> None:
        """Refresh this process's liveness key. Call it from the main loop only
        after real progress; calls are throttled, so once per iteration is fine."""
        now = time.monotonic()
        if now - self._last_heartbeat.get(name, float("-inf")) < HEARTBEAT_MIN_INTERVAL_SECONDS:
            return
        client = await self.get_client()
        await client.set(f"{HEARTBEAT_KEY_PREFIX}{name}", int(time.time()), ex=HEARTBEAT_TTL_SECONDS)
        self._last_heartbeat[name] = now

    async def _decode_entries(self, messages, stream: str, group: Optional[str]) -> list[tuple[str, dict]]:
        """Decode stream entries one by one. An entry that cannot be decoded is
        logged and skipped - and acked when read through a group, since it would
        otherwise be redelivered forever and block every batch it lands in."""
        entries = []
        undecodable = []
        for message_id, fields in messages:
            if not fields:
                continue  # deleted/trimmed from the stream since it was claimed
            try:
                payload = json.loads(fields["data"])
                if not isinstance(payload, dict):
                    raise ValueError("payload is not a JSON object")
            except (KeyError, TypeError, ValueError) as e:
                logger.warning("Skipping undecodable entry %s on %s: %s", message_id, stream, e)
                undecodable.append(message_id)
                continue
            entries.append((message_id, payload))
        if undecodable and group is not None:
            await self.ack(undecodable, stream=stream, group=group)
        return entries

    async def read_batch(
        self,
        consumer_name: str,
        count: int = 100,
        block_ms: int = 1000,
        stream: str = PRICE_TICKS_STREAM,
        group: str = PRICE_WRITER_GROUP,
    ) -> list[tuple[str, dict]]:
        """Consumer side: read up to `count` new ticks, blocking up to block_ms.
        `block_ms=None` does not block at all (0 would block forever)."""
        client = await self.get_client()
        response = await client.xreadgroup(group, consumer_name, {stream: ">"}, count=count, block=block_ms)
        entries = []
        for _stream_name, messages in response or []:
            entries.extend(await self._decode_entries(messages, stream, group))
        return entries

    async def latest_id(self, stream: str = PRICE_TICKS_STREAM) -> str:
        """Id of the newest entry, to start `read_new` at "new messages only".

        Resolved once up front rather than passing "$" to every XREAD: "$" is
        re-evaluated per call, so entries added between two calls would be lost.
        """
        client = await self.get_client()
        newest = await client.xrevrange(stream, count=1)
        return newest[0][0] if newest else "0-0"

    async def read_new(
        self,
        last_id: str,
        count: int = 100,
        block_ms: int = 1000,
        stream: str = PRICE_TICKS_STREAM,
    ) -> tuple[list[tuple[str, dict]], str]:
        """Fan-out side: plain XREAD of everything after `last_id`, with no
        consumer group, so every caller sees every entry. Returns the entries
        and the id to pass to the next call. `block_ms=None` does not block."""
        client = await self.get_client()
        response = await client.xread({stream: last_id}, count=count, block=block_ms)
        entries = []
        for _stream_name, messages in response or []:
            if messages:
                last_id = messages[-1][0]
            entries.extend(await self._decode_entries(messages, stream, None))
        return entries, last_id

    async def ack(
        self, message_ids: list[str], stream: str = PRICE_TICKS_STREAM, group: str = PRICE_WRITER_GROUP
    ) -> None:
        if not message_ids:
            return
        client = await self.get_client()
        await client.xack(stream, group, *message_ids)

    async def claim_stale_pending(
        self,
        consumer_name: str,
        min_idle_ms: int = 30_000,
        count: int = 100,
        stream: str = PRICE_TICKS_STREAM,
        group: str = PRICE_WRITER_GROUP,
    ) -> list[tuple[str, dict]]:
        """Reclaim messages that were delivered but never acked (a prior writer
        crashed mid-batch) and have sat idle for at least `min_idle_ms`. Without
        this, those messages stay stuck in the PEL forever - `XREADGROUP ... >`
        only ever hands out new messages, never re-delivers pending ones.
        """
        client = await self.get_client()
        _next_cursor, messages, _deleted = await client.xautoclaim(
            stream, group, consumer_name, min_idle_time=min_idle_ms, start_id="0", count=count
        )
        return await self._decode_entries(messages, stream, group)


redis_streams = RedisStreamsClient()
