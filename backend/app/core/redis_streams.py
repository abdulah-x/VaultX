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

Also here, because they need the same async client: the pipeline's liveness
heartbeats and `pipeline_status` (what /api/prices/stream/status reports), and
the WebSocket connection slots that make the per-user / per-IP caps hold
across API workers.
"""
import json
import logging
import os
import re
import time
from typing import Optional

import redis.asyncio as aioredis
from dotenv import load_dotenv

from core.config import settings

# The settings below are plain environment variables. The API process already
# has backend/.env loaded into its environment (core/redis_client.py does it);
# the two pipeline processes do not import that module, so it is loaded here
# too. Variables that are already set (compose `environment:`) win.
load_dotenv()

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
# The prefix is overridable for the same reason as the stream name: a test
# instance must not report itself alive under the real pipeline's keys. The
# compose healthchecks name the default keys literally.
HEARTBEAT_KEY_PREFIX = os.getenv("PIPELINE_HEARTBEAT_PREFIX", "").strip() or "vaultx:heartbeat:"
HEARTBEAT_TTL_SECONDS = 120
HEARTBEAT_MIN_INTERVAL_SECONDS = 10
PRICE_INGEST_HEARTBEAT = "price-ingest"
STREAM_WRITER_HEARTBEAT = "stream-writer"
# A process refreshes its heartbeat at most every HEARTBEAT_MIN_INTERVAL_SECONDS
# while it makes progress. The key itself lingers for the whole TTL after a
# crash, so "is it running" is judged by the age of the value instead: three
# missed refreshes and it is reported as stopped.
HEARTBEAT_STALE_SECONDS = float(os.getenv("PIPELINE_HEARTBEAT_STALE_SECONDS", "45"))
# Every watched symbol ticks about once a second; with no tick at all for this
# long, prices are not flowing whatever the processes say about themselves.
TICK_FRESH_SECONDS = float(os.getenv("PIPELINE_TICK_FRESH_SECONDS", "60"))

# WebSocket connection slots (api/realtime_prices.py): one sorted set per
# limited thing (a user, a client IP, everything), holding connection ids
# scored by the time their slot lapses. See RedisStreamsClient.acquire_slots.
WS_SLOT_KEY_PREFIX = os.getenv("WS_SLOT_KEY_PREFIX", "").strip() or "vaultx:ws:"

# KEYS: the sets to enter. ARGV: now, slot expiry, member, key ttl, then one
# limit per key (0 = unlimited). Lapsed members are dropped first, so a worker
# that died without releasing its connections stops counting once their slots
# run out. Returns 0 and enters every set, or the 1-based index of the first
# full set and enters none.
_ACQUIRE_SLOTS_LUA = """
local now = tonumber(ARGV[1])
for i, key in ipairs(KEYS) do
  redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
  local limit = tonumber(ARGV[4 + i])
  if limit > 0 and not redis.call('ZSCORE', key, ARGV[3]) and redis.call('ZCARD', key) >= limit then
    return i
  end
end
for i, key in ipairs(KEYS) do
  redis.call('ZADD', key, ARGV[2], ARGV[3])
  redis.call('EXPIRE', key, ARGV[4])
end
return 0
"""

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
            self._client = aioredis.from_url(
                settings.redis_url, decode_responses=True, socket_connect_timeout=5
            )
        return self._client

    async def close(self) -> None:
        """Close the connection pool (clean shutdown of a pipeline process)."""
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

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

    async def clear_heartbeat(self, name: str) -> None:
        """Remove this process's liveness key on a clean shutdown, so the
        status endpoint reports it stopped at once instead of after the TTL."""
        self._last_heartbeat.pop(name, None)
        client = await self.get_client()
        await client.delete(f"{HEARTBEAT_KEY_PREFIX}{name}")

    async def pending_count(self, stream: str = PRICE_TICKS_STREAM, group: str = PRICE_WRITER_GROUP) -> int:
        """Entries delivered to the group and not yet acknowledged."""
        client = await self.get_client()
        summary = await client.xpending(stream, group)
        return int(summary.get("pending") or 0)

    async def pipeline_status(
        self, stream: str = PRICE_TICKS_STREAM, group: str = PRICE_WRITER_GROUP
    ) -> dict:
        """What the pipeline is doing right now, read from Redis in one round trip.

        The same answer from every API worker: the two heartbeats, the stream
        (length and the age of its newest tick) and the writer's consumer group
        (pending = delivered but unacknowledged, lag = not yet delivered).
        Ages use the Redis server clock, so they do not depend on which host
        asks. Raises if Redis cannot be reached.
        """
        client = await self.get_client()
        pipe = client.pipeline(transaction=False)
        pipe.time()
        pipe.get(f"{HEARTBEAT_KEY_PREFIX}{PRICE_INGEST_HEARTBEAT}")
        pipe.get(f"{HEARTBEAT_KEY_PREFIX}{STREAM_WRITER_HEARTBEAT}")
        pipe.xlen(stream)
        pipe.xrevrange(stream, count=1)
        pipe.xinfo_groups(stream)
        server_time, ingest_beat, writer_beat, length, newest, groups = await pipe.execute(
            raise_on_error=False
        )
        if isinstance(server_time, Exception):
            raise server_time
        now = float(server_time[0]) + float(server_time[1]) / 1_000_000

        def beat(value) -> dict:
            try:
                age = max(0.0, now - float(value))
            except (TypeError, ValueError):
                return {"active": False, "heartbeat_age_seconds": None}
            return {"active": age <= HEARTBEAT_STALE_SECONDS, "heartbeat_age_seconds": round(age, 1)}

        last_tick_id = None
        last_tick_age = None
        if isinstance(newest, list) and newest:
            last_tick_id = newest[0][0]
            try:
                last_tick_age = round(max(0.0, now - int(last_tick_id.split("-", 1)[0]) / 1000), 1)
            except (TypeError, ValueError):
                last_tick_age = None

        # No stream yet (nothing ever published) makes XINFO an error.
        pending = lag = None
        if isinstance(groups, list):
            for info in groups:
                if info.get("name") == group:
                    pending = info.get("pending")
                    lag = info.get("lag")  # None when Redis cannot compute it
                    break

        writer = beat(writer_beat)
        writer.update({"pending": pending, "lag": lag})
        return {
            "price_ingest": beat(ingest_beat),
            "stream_writer": writer,
            "stream": {
                "name": stream,
                "length": length if isinstance(length, int) else 0,
                "last_tick_id": last_tick_id,
                "last_tick_age_seconds": last_tick_age,
                "fresh": last_tick_age is not None and last_tick_age <= TICK_FRESH_SECONDS,
            },
        }

    # ---- WebSocket connection slots --------------------------------------
    #
    # Counted in Redis so the caps hold across uvicorn workers. Nothing is
    # decremented: a connection occupies a member whose score is the time its
    # slot lapses, the owning worker pushes that time forward while the socket
    # lives, and a worker that is killed simply stops doing so.

    async def acquire_slots(
        self, member: str, keys_and_limits: list[tuple[str, int]], ttl_seconds: int
    ) -> Optional[str]:
        """Enter `member` into every set unless one is full. Atomic.

        Returns None on success, otherwise the key that was full (and the
        member is in none of them).
        """
        if not keys_and_limits:
            return None
        client = await self.get_client()
        now = time.time()
        keys = [f"{WS_SLOT_KEY_PREFIX}{key}" for key, _ in keys_and_limits]
        limits = [max(0, int(limit)) for _, limit in keys_and_limits]
        full = await client.eval(
            _ACQUIRE_SLOTS_LUA, len(keys), *keys,
            now, now + ttl_seconds, member, int(ttl_seconds) * 2, *limits,
        )
        return keys_and_limits[int(full) - 1][0] if full else None

    async def release_slots(self, member: str, keys: list[str]) -> None:
        if not keys:
            return
        client = await self.get_client()
        pipe = client.pipeline(transaction=False)
        for key in keys:
            pipe.zrem(f"{WS_SLOT_KEY_PREFIX}{key}", member)
        await pipe.execute()

    async def refresh_slots(self, members: dict[str, list[str]], ttl_seconds: int) -> None:
        """Push the lapse time of live connections forward (member -> its keys)."""
        if not members:
            return
        client = await self.get_client()
        expiry = time.time() + ttl_seconds
        touched = set()
        pipe = client.pipeline(transaction=False)
        for member, keys in members.items():
            for key in keys:
                full_key = f"{WS_SLOT_KEY_PREFIX}{key}"
                pipe.zadd(full_key, {member: expiry})
                touched.add(full_key)
        for full_key in touched:
            pipe.expire(full_key, int(ttl_seconds) * 2)
        await pipe.execute()

    async def count_slots(self, key: str) -> int:
        """Live members of one slot set."""
        client = await self.get_client()
        return int(await client.zcount(f"{WS_SLOT_KEY_PREFIX}{key}", f"({time.time()}", "+inf"))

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
