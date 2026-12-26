"""
Redis Streams -> TimescaleDB writer (Phase 6 consumer).

Reads batches of price ticks from the `price_ticks` Redis Stream (produced by
`live_stream.py`), bulk-inserts them into the `price_history` hypertable, and
upserts `CurrentPrice` so existing read paths (pnl.py, the advisor context
builder, /prices/current) get live data with no changes on their side. Runs
in the `worker` docker-compose service (worker.py), or on its own with
`python -m data_pipeline.stream_writer`, independent of the API worker
process/count.

Stops cleanly on SIGTERM/SIGINT (see `shutdown.py`): it stops reading, writes
and acknowledges the batch it already holds, closes Redis and the database
pool and exits 0, so nothing is left delivered-but-unacknowledged.
"""
import asyncio
import logging
import os
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy.dialects.postgresql import insert as pg_insert

from core.redis_streams import (
    PRICE_TICKS_STREAM, PRICE_WRITER_GROUP, STREAM_WRITER_HEARTBEAT, redis_streams,
)
from data_pipeline.shutdown import install_stop_signals, run_cleanup, sleep_or_stop
from data_pipeline.tick_store import insert_ticks
from database.connection import SessionLocal, engine
from database.models import Asset, CurrentPrice

logger = logging.getLogger(__name__)

CONSUMER_NAME = "stream-writer-1"
# Entries per XREADGROUP / XAUTOCLAIM call.
BATCH_COUNT = 500
BLOCK_MS = 1000
HEARTBEAT_NAME = STREAM_WRITER_HEARTBEAT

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
# Longest single blocking read while a batch is being collected, i.e. the
# longest a stop request waits for Redis before the batch in hand is written.
SHUTDOWN_BLOCK_MS = 250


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
                # Set by the producer when the price was taken from another
                # market (PRICE_SYMBOL_ALIASES, e.g. MATIC priced from POLUSDT).
                source = payload.get("source_symbol")
                data_source = (
                    f"binance:{source}"[:50] if isinstance(source, str) and source and source != symbol
                    else "binance"
                )
            except (KeyError, InvalidOperation, ValueError, TypeError) as e:
                # One malformed tick must not abort/roll back the rest of the
                # batch (a bad timestamp used to raise past this loop and take
                # every already-valid row in the batch down with it via db.rollback()).
                logger.warning("Skipping malformed tick %s: %s", message_id, e)
                continue

            history_rows.append({"asset_id": asset_id, "price_usd": price, "timestamp": ts})

            current = latest_price_by_asset.get(asset_id)
            if current is None or ts > current[1]:
                latest_price_by_asset[asset_id] = (price, ts, data_source)

        if history_rows:
            # Idempotent (ON CONFLICT DO NOTHING against
            # uq_price_history_asset_timestamp): a stale-pending reclaim
            # (claim_stale_pending above) can hand back a tick this writer
            # already committed in an earlier batch before crashing pre-ack --
            # without this, that tick lands twice. Through insert_ticks, which
            # also checks that every row of the batch was stored (tick_store.py).
            insert_ticks(db, history_rows)

        if latest_price_by_asset:
            # One statement for every asset in the batch (one row each, so the
            # upsert never touches a row twice), in a fixed order.
            stmt = pg_insert(CurrentPrice).values([
                {"asset_id": asset_id, "price_usd": price, "data_source": data_source, "last_updated": ts}
                for asset_id, (price, ts, data_source) in sorted(latest_price_by_asset.items())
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


async def _collect(
    consumer: str, stream: str, group: str, stop: Optional[asyncio.Event] = None
) -> list:
    """Wait up to BLOCK_MS for the first tick, then keep reading until
    FLUSH_INTERVAL_SECONDS have passed or MAX_BATCH_ENTRIES are in hand.

    Once `stop` is set no further read is issued: whatever is already in hand
    is returned to be written. A read that is in flight is never cancelled
    (Redis may already have marked its entries as delivered), it is waited
    for, and it blocks for at most SHUTDOWN_BLOCK_MS at a time so that wait is
    short.
    """
    entries = await redis_streams.read_batch(
        consumer, count=min(BATCH_COUNT, MAX_BATCH_ENTRIES), block_ms=BLOCK_MS, stream=stream, group=group
    )
    if not entries:
        return entries
    deadline = time.monotonic() + FLUSH_INTERVAL_SECONDS
    while len(entries) < MAX_BATCH_ENTRIES and not (stop is not None and stop.is_set()):
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        more = await redis_streams.read_batch(
            consumer, count=min(BATCH_COUNT, MAX_BATCH_ENTRIES - len(entries)),
            block_ms=min(remaining_ms, SHUTDOWN_BLOCK_MS), stream=stream, group=group,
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
    stop: Optional[asyncio.Event] = None,
) -> int:
    """Drain the stream until cancelled, or until `stop` is set.

    A stop request is honoured between batches: the iteration in progress
    (read, commit, acknowledge) always completes, so stopping never leaves
    entries delivered but unacknowledged. Returns the number of ticks written.
    """
    logger.info("Stream writer started, consumer=%s stream=%s group=%s", consumer, stream, group)
    if stop is None:
        stop = asyncio.Event()  # never set: run until cancelled
    group_ready = False
    next_claim = 0.0
    written = 0
    while not stop.is_set():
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

            entries = await _collect(consumer, stream, group, stop)
            if entries:
                # Acked only after the commit: a crash in between redelivers
                # the batch, and the inserts are idempotent.
                acked_ids = await _write_batch(entries)
                await redis_streams.ack(acked_ids, stream=stream, group=group)
                written += len(acked_ids)
                logger.info("Wrote %d ticks", len(acked_ids))
            await redis_streams.heartbeat(heartbeat_name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if "NOGROUP" in str(e):
                group_ready = False
            logger.error("Stream writer batch failed: %s", e)
            await sleep_or_stop(stop, 1)
    return written


async def _main() -> None:
    """Process entry point: run until SIGTERM/SIGINT, then leave cleanly."""
    stop = asyncio.Event()
    install_stop_signals(stop)
    stream, group = PRICE_TICKS_STREAM, PRICE_WRITER_GROUP
    written = 0
    try:
        written = await run_stream_writer(stream=stream, group=group, stop=stop)
    finally:
        async def report() -> None:
            pending = await redis_streams.pending_count(stream=stream, group=group)
            logger.info(
                "Stream writer stopped: %d ticks written this run, %d left pending in %s",
                written, pending, group,
            )

        async def dispose_engine() -> None:
            engine.dispose()

        await run_cleanup([
            ("report", report),
            ("heartbeat", lambda: redis_streams.clear_heartbeat(HEARTBEAT_NAME)),
            ("redis", redis_streams.close),
            ("database", dispose_engine),
        ])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main())
    # The batch is committed and acknowledged and every connection is closed;
    # the normal interpreter teardown would only add time to `docker stop`.
    logging.shutdown()
    os._exit(0)
