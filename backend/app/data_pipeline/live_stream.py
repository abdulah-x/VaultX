"""
Live Binance price ingestion (Phase 6 producer).

Connects to Binance's WebSocket trade stream for the symbols users actually
hold (plus a small default watchlist), and pushes each tick onto the
`price_ticks` Redis Stream via `core.redis_streams.redis_streams`. Does not
touch Postgres directly — that's the writer's job (`stream_writer.py`) — this
decoupling is the actual backpressure boundary between ingestion rate and DB
write rate.

Runs as a background asyncio task started from the backend's FastAPI startup
event (see `main.py`), replacing the old `realtime_prices.py` REST-polling
simulation.
"""
import asyncio
import logging
from datetime import datetime, timezone

from binance.client import AsyncClient
from binance.streams import BinanceSocketManager
from tenacity import retry, wait_exponential, retry_if_not_exception_type, before_sleep_log

from core.redis_streams import redis_streams, to_pair_symbol
from database.connection import SessionLocal
from database.models import Asset, Holding

logger = logging.getLogger(__name__)

DEFAULT_WATCHLIST = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
RECONNECT_DELAY_SECONDS = 5
MAX_RECONNECT_DELAY_SECONDS = 60
HEARTBEAT_NAME = "price-ingest"
# Every subscribed symbol emits a 24hrTicker message about once a second, so
# this much silence means the connection is dead even if the socket looks open.
STREAM_SILENCE_TIMEOUT_SECONDS = 30
WATCHLIST_REFRESH_SECONDS = 180


class StreamStalledError(Exception):
    """The Binance stream ended or went silent; the caller should reconnect."""


def _get_watch_symbols() -> list[str]:
    """Symbols with an active holding, plus a small default watchlist."""
    db = SessionLocal()
    try:
        held = (
            db.query(Asset.symbol)
            .join(Holding, Holding.asset_id == Asset.id)
            .filter(Holding.total_quantity > 0)
            .distinct()
            .all()
        )
    finally:
        db.close()
    held_symbols = {pair for (symbol,) in held if (pair := to_pair_symbol(symbol))}
    return sorted(held_symbols | set(DEFAULT_WATCHLIST))


async def _handle_tick(symbol: str, msg: dict) -> None:
    """Parse one Binance 24hrTicker message and push it onto the Redis stream."""
    price = msg.get("c")  # 24hrTicker's last-traded price field
    event_time_ms = msg.get("E")
    if price is None or event_time_ms is None:
        return
    payload = {
        "symbol": symbol,
        "price": price,
        "timestamp": datetime.fromtimestamp(event_time_ms / 1000, tz=timezone.utc).isoformat(),
    }
    await redis_streams.publish_tick(payload)


@retry(
    # Never gives up (this task is meant to run for the app's lifetime) and
    # never retries a deliberate shutdown - only connection/stream failures.
    retry=retry_if_not_exception_type(asyncio.CancelledError),
    wait=wait_exponential(multiplier=1, min=RECONNECT_DELAY_SECONDS, max=MAX_RECONNECT_DELAY_SECONDS),
    before_sleep=before_sleep_log(logger, logging.ERROR),
    reraise=True,
)
async def _connect_and_stream() -> None:
    """One connect-subscribe-consume attempt.

    Raises on any drop so tenacity reconnects with backoff; returns normally
    when the watch list has changed and the caller should resubscribe.
    """
    client = None
    try:
        symbols = await asyncio.to_thread(_get_watch_symbols)
        logger.info("Connecting to Binance WS for symbols: %s", symbols)
        # Market-data ticks always come from mainnet, regardless of
        # BINANCE_TESTNET (which only controls where *orders* execute,
        # via services/binance/client.py). Testnet last-trade prices can
        # diverge materially from real market prices, and this producer
        # writes into the same price_history series that backfill_price_history.py
        # deliberately seeds from mainnet -- mixing the two sources in one
        # series corrupted both current valuation and the MPT optimizer's
        # covariance input. Ticker data is public, so no keys are needed.
        client = await AsyncClient.create()
        bsm = BinanceSocketManager(client)
        streams = [f"{s.lower()}@ticker" for s in symbols]
        loop = asyncio.get_running_loop()
        next_watchlist_check = loop.time() + WATCHLIST_REFRESH_SECONDS
        async with bsm.multiplex_socket(streams) as stream:
            while True:
                # python-binance's recv() never raises or returns on a dead
                # connection: it swallows its own timeouts and, once its
                # reconnect budget is spent, queues one {'e': 'error'} message
                # and then blocks forever. Both cases have to be turned into
                # an exception here for the retry above to reconnect.
                try:
                    msg = await asyncio.wait_for(stream.recv(), timeout=STREAM_SILENCE_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    raise StreamStalledError(
                        f"no message from Binance for {STREAM_SILENCE_TIMEOUT_SECONDS}s"
                    ) from None
                if msg.get("e") == "error":
                    raise StreamStalledError(f"Binance stream error: {msg.get('m', msg)}")

                data = msg.get("data", msg)
                symbol = data.get("s")
                if symbol:
                    await _handle_tick(symbol, data)
                    await redis_streams.heartbeat(HEARTBEAT_NAME)
                else:
                    logger.warning("Received a stream message with no symbol field: %s", data)

                if loop.time() >= next_watchlist_check:
                    next_watchlist_check = loop.time() + WATCHLIST_REFRESH_SECONDS
                    try:
                        current = await asyncio.to_thread(_get_watch_symbols)
                    except Exception as e:
                        # A database blip must not interrupt a healthy stream.
                        logger.warning("Watch list refresh failed, keeping current subscriptions: %s", e)
                        continue
                    if current != symbols:
                        logger.info("Watch list changed (%s -> %s), resubscribing", symbols, current)
                        return
    finally:
        if client is not None:
            await client.close_connection()


async def stream_binance_ticks() -> None:
    """Long-running task: connect to Binance, resubscribe on drop or watch-list change, forever."""
    while True:
        await _connect_and_stream()


if __name__ == "__main__":
    # Runnable as its own process so exactly one producer exists.
    #
    # This used to run only as a background task inside the API, which was fine
    # while the API was a single uvicorn process. Under multiple workers each
    # worker would have started its own producer, and every tick would have been
    # XADDed to `price_ticks` once per worker -- duplicating every row the writer
    # then persisted. See the `price-ingest` service in docker-compose.yml.
    logging.basicConfig(level=logging.INFO)
    asyncio.run(stream_binance_ticks())
