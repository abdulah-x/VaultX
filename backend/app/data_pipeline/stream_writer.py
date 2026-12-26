"""
Redis Streams -> TimescaleDB writer (Phase 6 consumer).

Reads batches of price ticks from the `price_ticks` Redis Stream (produced by
`live_stream.py`), bulk-inserts them into the `price_history` hypertable, and
upserts `CurrentPrice` so existing read paths (pnl.py, the advisor context
builder, /prices/current) get live data with no changes on their side. Runs
as its own `stream-writer` docker-compose service, independent of the API
worker process/count.
"""
import asyncio
import logging
import os
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy.dialects.postgresql import insert as pg_insert

from core.redis_streams import PRICE_TICKS_STREAM, PRICE_WRITER_GROUP, redis_streams
from database.connection import SessionLocal
from database.models import Asset, CurrentPrice, PriceHistory

logger = logging.getLogger(__name__)

CONSUMER_NAME = "stream-writer-1"
# Entries per XREADGROUP / XAUTOCLAIM call.
BATCH_COUNT = 500
BLOCK_MS = 1000
HEARTBEAT_NAME = "stream-writer"

# XREADGROUP BLOCK returns as soon as a single entry exists, so writing what
# each read returns means one transaction per tick. Ticks are collected for up
# to this long (or until this many are in hand) and written together instead.
FLUSH_INTERVAL_SECONDS = float(os.getenv("STREAM_WRITER_FLUSH_SECONDS", "1.0"))
MAX_BATCH_ENTRIES = int(os.getenv("STREAM_WRITER_MAX_BATCH", "2000"))
# How often the pending list is checked for entries a crashed writer left
# unacknowledged. They only qualify after 30 s idle, so checking on every
# iteration bought nothing.
CLAIM_INTERVAL_SECONDS = 30.0
_MAX_CLAIM_ROUNDS = 100


def _base_symbol(pair_symbol: str) -> str:
    """"BTCUSDT" -> "BTC". Watch symbols are always <BASE>USDT pairs."""
    return pair_symbol[:-4] if pair_symbol.endswith("USDT") else pair_symbol


def _load_asset_map(db) -> dict:
    return {symbol: asset_id for asset_id, symbol in db.query(Asset.id, Asset.symbol).all()}


# symbol -> asset id, kept between batches. Assets are only ever added in
# normal operation, so it is reloaded when a tick names a symbol it lacks (at
# most once per batch) and dropped whenever a write fails, which covers an id
# that has gone stale.
_asset_map: Optional[dict] = None


def _write_batch_sync(entries: list) -> list:
    global _asset_map

    db = SessionLocal()
    try:
        if _asset_map is None:
            _asset_map = _load_asset_map(db)
        asset_map = _asset_map
        reloaded = False
        history_rows = []
        latest_price_by_asset = {}

        for message_id, payload in entries:
            try:
                symbol = payload["symbol"]
                base_symbol = _base_symbol(symbol)
                asset_id = asset_map.get(base_symbol)
                if asset_id is None and not reloaded:
                    # Possibly seeded since the map was loaded.
                    asset_map = _asset_map = _load_asset_map(db)
                    reloaded = True
                    asset_id = asset_map.get(base_symbol)
                if asset_id is None:
                    # Unlike the malformed-tick branch below, this used to drop
                    # silently -- any symbol the WS producer streams for a
                    # newly-held asset that hasn't been seeded into `assets`
                    # yet was permanently lost from price_history/CurrentPrice
                    # with zero operational signal.
                    logger.warning("Skipping tick for unseeded asset %s (symbol %s)", base_symbol, symbol)
                    continue
                price = Decimal(str(payload["price"]))
                ts = datetime.fromisoformat(payload["timestamp"])
            except (KeyError, InvalidOperation, ValueError, TypeError) as e:
                # One malformed tick must not abort/roll back the rest of the
                # batch (a bad timestamp used to raise past this loop and take
                # every already-valid row in the batch down with it via db.rollback()).
                logger.warning("Skipping malformed tick %s: %s", message_id, e)
                continue

            history_rows.append({"asset_id": asset_id, "price_usd": price, "timestamp": ts})

            current = latest_price_by_asset.get(asset_id)
            if current is None or ts > current[1]:
                latest_price_by_asset[asset_id] = (price, ts)

        if history_rows:
            # ON CONFLICT DO NOTHING against uq_price_history_asset_timestamp:
            # a stale-pending reclaim (claim_stale_pending above) can hand back
            # a tick this writer already committed in an earlier batch before
            # crashing pre-ack -- without this, that tick lands twice.
            stmt = pg_insert(PriceHistory).values(history_rows)
            stmt = stmt.on_conflict_do_nothing(index_elements=["asset_id", "timestamp"])
            db.execute(stmt)

        if latest_price_by_asset:
            # One statement for every asset in the batch (one row each, so the
            # upsert never touches a row twice), in a fixed order.
            stmt = pg_insert(CurrentPrice).values([
                {"asset_id": asset_id, "price_usd": price, "data_source": "binance", "last_updated": ts}
                for asset_id, (price, ts) in sorted(latest_price_by_asset.items())
            ])
            # Only move forward in time: a reclaimed stale batch is written
            # after newer ticks and must not put an older price back.
            stmt = stmt.on_conflict_do_update(
                index_elements=[CurrentPrice.asset_id],
                set_={
                    "price_usd": stmt.excluded.price_usd,
                    "data_source": stmt.excluded.data_source,
                    "last_updated": stmt.excluded.last_updated,
                },
                where=(
                    CurrentPrice.last_updated.is_(None)
                    | (CurrentPrice.last_updated < stmt.excluded.last_updated)
                ),
            )
            db.execute(stmt)

        db.commit()
    except Exception:
        db.rollback()
        _asset_map = None
        raise
    finally:
        db.close()

    return [message_id for message_id, _ in entries]


async def _write_batch(entries: list) -> list:
    """Bulk-insert ticks into price_history and upsert CurrentPrice. Returns the ids to ack."""
    if not entries:
        return []
    return _write_batch_sync(entries)


async def _collect(consumer: str, stream: str, group: str) -> list:
    """Wait up to BLOCK_MS for the first tick, then keep reading until
    FLUSH_INTERVAL_SECONDS have passed or MAX_BATCH_ENTRIES are in hand."""
    entries = await redis_streams.read_batch(
        consumer, count=min(BATCH_COUNT, MAX_BATCH_ENTRIES), block_ms=BLOCK_MS, stream=stream, group=group
    )
    if not entries:
        return entries
    deadline = time.monotonic() + FLUSH_INTERVAL_SECONDS
    while len(entries) < MAX_BATCH_ENTRIES:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        more = await redis_streams.read_batch(
            consumer, count=min(BATCH_COUNT, MAX_BATCH_ENTRIES - len(entries)),
            block_ms=remaining_ms, stream=stream, group=group,
        )
        entries.extend(more)
    return entries


async def _reclaim_stale(consumer: str, stream: str, group: str) -> None:
    """Write and ack everything a crashed writer left pending.

    `XREADGROUP ... >` only ever hands out brand-new messages, so without this
    those ticks would sit stuck (and never be written) forever.
    """
    for _ in range(_MAX_CLAIM_ROUNDS):
        stale_entries = await redis_streams.claim_stale_pending(
            consumer, count=BATCH_COUNT, stream=stream, group=group
        )
        if not stale_entries:
            return
        logger.warning("Reclaimed %d stale pending ticks", len(stale_entries))
        acked_ids = await _write_batch(stale_entries)
        await redis_streams.ack(acked_ids, stream=stream, group=group)
        if len(stale_entries) < BATCH_COUNT:
            return


async def run_stream_writer(
    stream: str = PRICE_TICKS_STREAM,
    group: str = PRICE_WRITER_GROUP,
    consumer: str = CONSUMER_NAME,
    heartbeat_name: str = HEARTBEAT_NAME,
) -> None:
    logger.info("Stream writer started, consumer=%s", consumer)
    group_ready = False
    next_claim = 0.0
    while True:
        try:
            # The group disappears with the stream if Redis loses its data, so
            # it is (re)created here rather than once before the loop.
            if not group_ready:
                await redis_streams.ensure_group(stream=stream, group=group)
                group_ready = True

            # At start-up and then every CLAIM_INTERVAL_SECONDS. A batch that
            # failed below stays pending and comes back through here too.
            if time.monotonic() >= next_claim:
                await _reclaim_stale(consumer, stream, group)
                next_claim = time.monotonic() + CLAIM_INTERVAL_SECONDS

            entries = await _collect(consumer, stream, group)
            if entries:
                # Acked only after the commit: a crash in between redelivers
                # the batch, and the inserts are idempotent.
                acked_ids = await _write_batch(entries)
                await redis_streams.ack(acked_ids, stream=stream, group=group)
                logger.info("Wrote %d ticks", len(acked_ids))
            await redis_streams.heartbeat(heartbeat_name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if "NOGROUP" in str(e):
                group_ready = False
            logger.error("Stream writer batch failed: %s", e)
            await asyncio.sleep(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_stream_writer())
