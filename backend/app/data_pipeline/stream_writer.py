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
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.dialects.postgresql import insert as pg_insert

from core.redis_streams import redis_streams
from database.connection import SessionLocal
from database.models import Asset, CurrentPrice, PriceHistory

logger = logging.getLogger(__name__)

CONSUMER_NAME = "stream-writer-1"
BATCH_COUNT = 100
BLOCK_MS = 1000
HEARTBEAT_NAME = "stream-writer"


def _base_symbol(pair_symbol: str) -> str:
    """"BTCUSDT" -> "BTC". Watch symbols are always <BASE>USDT pairs."""
    return pair_symbol[:-4] if pair_symbol.endswith("USDT") else pair_symbol


def _load_asset_map(db) -> dict:
    return {symbol: asset_id for asset_id, symbol in db.query(Asset.id, Asset.symbol).all()}


async def _write_batch(entries: list) -> list:
    """Bulk-insert ticks into price_history and upsert CurrentPrice. Returns the ids to ack."""
    if not entries:
        return []

    db = SessionLocal()
    try:
        asset_map = _load_asset_map(db)
        history_rows = []
        latest_price_by_asset = {}

        for message_id, payload in entries:
            try:
                symbol = payload["symbol"]
                base_symbol = _base_symbol(symbol)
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

        for asset_id, (price, ts) in latest_price_by_asset.items():
            stmt = pg_insert(CurrentPrice).values(
                asset_id=asset_id, price_usd=price, data_source="binance", last_updated=ts
            )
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
        raise
    finally:
        db.close()

    return [message_id for message_id, _ in entries]


async def run_stream_writer() -> None:
    logger.info("Stream writer started, consumer=%s", CONSUMER_NAME)
    group_ready = False
    while True:
        try:
            # The group disappears with the stream if Redis loses its data, so
            # it is (re)created here rather than once before the loop.
            if not group_ready:
                await redis_streams.ensure_group()
                group_ready = True

            # Reclaim messages left in the PEL by a writer that crashed
            # mid-batch before acking - `XREADGROUP ... >` below only ever
            # hands out brand-new messages, so without this those ticks would
            # sit stuck (and never be written) forever.
            stale_entries = await redis_streams.claim_stale_pending(CONSUMER_NAME, count=BATCH_COUNT)
            if stale_entries:
                logger.warning("Reclaimed %d stale pending ticks", len(stale_entries))
                acked_ids = await _write_batch(stale_entries)
                await redis_streams.ack(acked_ids)

            entries = await redis_streams.read_batch(CONSUMER_NAME, count=BATCH_COUNT, block_ms=BLOCK_MS)
            if entries:
                acked_ids = await _write_batch(entries)
                await redis_streams.ack(acked_ids)
                logger.info("Wrote %d ticks", len(acked_ids))
            await redis_streams.heartbeat(HEARTBEAT_NAME)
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
