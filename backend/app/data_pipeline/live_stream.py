"""
Live Binance price ingestion (Phase 6 producer).

Holds one WebSocket to Binance's public market-data stream, subscribed to the
24hrTicker of every symbol users actually hold (plus a small watchlist), and
pushes each tick onto the `price_ticks` Redis Stream via
`core.redis_streams.redis_streams`. Does not touch Postgres for prices - that
is the writer's job (`stream_writer.py`) - and this decoupling is the actual
backpressure boundary between ingestion rate and DB write rate.

Runs as one of the three jobs of the `worker` compose service (worker.py),
on its own (`python -m data_pipeline.live_stream`), or as a
background task inside the API when RUN_PRICE_INGESTION_IN_API=true (see
`main.py`).

What it takes care of besides forwarding ticks:

* The watch list is checked against Binance's exchange info before anything is
  subscribed. Binance accepts a subscription to a symbol that does not exist or
  no longer trades and then simply never sends anything, so those are dropped
  here and named in the log, once.
* The watch list is re-resolved every WATCHLIST_REFRESH_SECONDS and the open
  connection is adjusted with SUBSCRIBE/UNSUBSCRIBE requests; it is not
  reconnected for that.
* A subscribed symbol that stays silent for PRICE_SILENT_SYMBOL_MINUTES is
  reported.
* SIGTERM/SIGINT end the process cleanly (see `shutdown.py`).
"""
import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import websockets

from core.redis_streams import PRICE_INGEST_HEARTBEAT, redis_streams, to_pair_symbol
from data_pipeline.shutdown import install_stop_signals, run_cleanup, sleep_or_stop
from database.connection import SessionLocal, engine
from database.models import Asset, Holding

logger = logging.getLogger(__name__)


def _env_symbols(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    return [part.strip().upper() for part in raw.split(",") if part.strip()]


def _env_aliases(name: str, default: dict[str, str]) -> dict[str, str]:
    """"MATICUSDT=POLUSDT,OLD=NEW" -> {"MATICUSDT": "POLUSDT", "OLD": "NEW"}.

    Unset or blank gives `default`; the word "none" (or "off") gives no aliases.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return dict(default)
    if raw.lower() in ("none", "off"):
        return {}
    aliases = {}
    for part in raw.split(","):
        requested, sep, source = part.partition("=")
        requested, source = requested.strip().upper(), source.strip().upper()
        if sep and requested and source and requested != source:
            aliases[requested] = source
    return aliases


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


# Always streamed, whether or not anyone holds them. PRICE_WATCHLIST replaces
# the list (comma-separated pair symbols).
DEFAULT_WATCHLIST = _env_symbols("PRICE_WATCHLIST", ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"])

# Assets Binance renamed 1:1, whose old pair no longer trades. MATIC became POL
# at one for one in 2024, so a MATIC holding is worth what POL is.
KNOWN_RENAMES = {"MATICUSDT": "POLUSDT"}

# "requested pair = Binance pair to take its price from". Meant for an asset
# Binance renamed 1:1 while holdings still carry the old name: with
# MATICUSDT=POLUSDT the POLUSDT ticker is subscribed and each of its ticks is
# published as a MATICUSDT tick (tagged with `source_symbol`, which the writer
# records in current_prices.data_source), so MATIC is priced from the POL
# market. An alias is only used when the requested pair itself is not trading.
# The default is KNOWN_RENAMES; PRICE_SYMBOL_ALIASES replaces it, and
# PRICE_SYMBOL_ALIASES=none turns aliasing off (the old pair is then dropped
# and the log says so).
SYMBOL_ALIASES = _env_aliases("PRICE_SYMBOL_ALIASES", KNOWN_RENAMES)

# Market-data ticks always come from mainnet, regardless of BINANCE_TESTNET
# (which only selects the accounts users connect, via services/binance/client.py).
# Testnet last-trade prices can diverge materially from real market prices, and
# this producer writes into the same price_history series that
# backfill_price_history.py deliberately seeds from mainnet -- mixing the two
# sources in one series corrupted both current valuation and the MPT
# optimizer's covariance input. Ticker data is public, so no keys are needed.
BINANCE_WS_URL = (os.getenv("BINANCE_WS_URL") or "").strip() or "wss://stream.binance.com:9443/stream"

RECONNECT_DELAY_SECONDS = 5
MAX_RECONNECT_DELAY_SECONDS = 60
# A connection that lasted this long was a working one: the next drop starts
# again from the shortest delay instead of continuing the backoff.
STABLE_CONNECTION_SECONDS = 120
HEARTBEAT_NAME = PRICE_INGEST_HEARTBEAT
# Every subscribed symbol emits a 24hrTicker message about once a second, so
# this much silence on the whole connection means it is dead even if the
# socket looks open.
STREAM_SILENCE_TIMEOUT_SECONDS = 30
WATCHLIST_REFRESH_SECONDS = _env_float("WATCHLIST_REFRESH_SECONDS", 180, 5)
# One symbol with no tick for this long is reported (the connection as a whole
# is covered by the timeout above). A thinly traded pair can be quiet for a
# while, so this is minutes, and it is a warning, not a reconnect.
SILENT_SYMBOL_SECONDS = _env_float("PRICE_SILENT_SYMBOL_MINUTES", 5, 0.1) * 60
SILENT_CHECK_INTERVAL_SECONDS = min(30.0, SILENT_SYMBOL_SECONDS / 2)
# Binance allows a handful of control messages per second on a connection.
SUBSCRIBE_CHUNK = 100
SUBSCRIBE_PAUSE_SECONDS = 0.3
TICKER_SUFFIX = "@ticker"


class StreamStalledError(Exception):
    """The Binance stream ended or went silent; the caller should reconnect."""


def _get_watch_symbols() -> list[str]:
    """Symbols with an active holding, plus the watchlist. Blocking."""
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


async def _load_symbol_table() -> Optional[dict]:
    """Binance's mainnet symbol table (symbol -> {status, ...}), or None if it
    cannot be had right now. Cached for an hour by the shared loader."""
    try:
        # Imported here, not at module level: the loader lives with the REST
        # client, and the stream must keep running if that cannot be loaded.
        from services.binance.client import get_public_client, load_exchange_symbols, run_sync

        client = await get_public_client(testnet=False)
        table = await run_sync(load_exchange_symbols, client, False)
        return table or None
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(
            "Binance exchange info unavailable (%s: %s); watch list not validated this round",
            type(e).__name__, e,
        )
        return None


def _is_trading(table: dict, symbol: str) -> bool:
    info = table.get(symbol)
    return bool(info) and info.get("status") == "TRADING"


@dataclass
class Watchlist:
    """A resolved watch list.

    `routes` maps each Binance symbol to subscribe to onto the symbols its
    ticks are published as - itself, and/or a requested symbol aliased to it.
    """
    requested: list[str] = field(default_factory=list)
    routes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    dropped: dict[str, str] = field(default_factory=dict)
    aliased: dict[str, str] = field(default_factory=dict)
    validated: bool = False


def build_watchlist(requested: list[str], table: Optional[dict]) -> Watchlist:
    """Decide what to subscribe to. With no symbol table every requested
    symbol is subscribed as before (Binance ignores the ones it does not know)."""
    watch = Watchlist(requested=list(requested), validated=table is not None)
    routes: dict[str, list[str]] = {}
    for symbol in requested:
        if table is None or _is_trading(table, symbol):
            routes.setdefault(symbol, []).append(symbol)
            continue
        info = table.get(symbol)
        reason = (
            "not listed on Binance" if not info
            else f"not trading on Binance (status {info.get('status')})"
        )
        source = SYMBOL_ALIASES.get(symbol)
        if source and _is_trading(table, source):
            routes.setdefault(source, []).append(symbol)
            watch.aliased[symbol] = source
            continue
        if source:
            reason += f"; its PRICE_SYMBOL_ALIASES source {source} is not trading either"
        elif symbol in KNOWN_RENAMES:
            renamed = KNOWN_RENAMES[symbol]
            reason += (
                f"; Binance renamed it to {renamed} - set PRICE_SYMBOL_ALIASES={symbol}={renamed} "
                "to price it from that market"
            )
        watch.dropped[symbol] = reason
    watch.routes = {source: tuple(published) for source, published in routes.items()}
    return watch


@dataclass
class _IngestState:
    """Survives reconnects, so things are logged once per change, not per connection."""
    published: int = 0
    # The last symbol table that could be loaded. Used when a later load
    # fails, so a Binance REST blip does not put dropped symbols back.
    symbol_table: Optional[dict] = None
    reported_dropped: dict[str, str] = field(default_factory=dict)
    reported_aliased: dict[str, str] = field(default_factory=dict)


_state = _IngestState()


async def resolve_watchlist(state: _IngestState) -> Watchlist:
    requested = await asyncio.to_thread(_get_watch_symbols)
    table = await _load_symbol_table()
    if table is not None:
        state.symbol_table = table
    return build_watchlist(requested, state.symbol_table)


def _report_watchlist(watch: Watchlist, state: _IngestState) -> None:
    """Log dropped / aliased symbols when (and only when) that set changes."""
    if watch.dropped != state.reported_dropped:
        if watch.dropped:
            logger.warning(
                "Not subscribing to %d requested symbol(s): %s",
                len(watch.dropped),
                "; ".join(f"{symbol} ({reason})" for symbol, reason in sorted(watch.dropped.items())),
            )
        restored = sorted((set(state.reported_dropped) - set(watch.dropped)) & set(watch.requested))
        if restored and watch.validated:
            logger.info("Previously dropped symbol(s) are back on the watch list: %s", restored)
        state.reported_dropped = dict(watch.dropped)
    if watch.aliased != state.reported_aliased:
        if watch.aliased:
            logger.warning(
                "Pricing by alias (PRICE_SYMBOL_ALIASES): %s",
                ", ".join(
                    f"{symbol} takes the price of Binance market {source}"
                    for symbol, source in sorted(watch.aliased.items())
                ),
            )
        state.reported_aliased = dict(watch.aliased)


async def _handle_tick(published_symbol: str, msg: dict, source_symbol: Optional[str] = None) -> bool:
    """Parse one Binance 24hrTicker message and push it onto the Redis stream."""
    price = msg.get("c")  # 24hrTicker's last-traded price field
    event_time_ms = msg.get("E")
    if price is None or event_time_ms is None:
        return False
    try:
        timestamp = datetime.fromtimestamp(event_time_ms / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        # An event time that is not a usable number: skip this one message.
        # Raising here would drop the whole connection for it.
        return False
    payload = {
        "symbol": published_symbol,
        "price": price,
        "timestamp": timestamp,
    }
    if source_symbol and source_symbol != published_symbol:
        payload["source_symbol"] = source_symbol
    await redis_streams.publish_tick(payload)
    return True


class _Subscriptions:
    """The SUBSCRIBE/UNSUBSCRIBE side of one open connection."""

    def __init__(self, ws):
        self._ws = ws
        self._next_id = 1
        self._requests: dict[int, tuple[str, list[str]]] = {}

    async def _send(self, method: str, symbols: list[str]) -> None:
        for start in range(0, len(symbols), SUBSCRIBE_CHUNK):
            chunk = symbols[start:start + SUBSCRIBE_CHUNK]
            request_id = self._next_id
            self._next_id += 1
            self._requests[request_id] = (method, chunk)
            await self._ws.send(json.dumps({
                "method": method,
                "params": [f"{symbol.lower()}{TICKER_SUFFIX}" for symbol in chunk],
                "id": request_id,
            }))
            if start + SUBSCRIBE_CHUNK < len(symbols):
                await asyncio.sleep(SUBSCRIBE_PAUSE_SECONDS)

    async def subscribe(self, symbols: list[str]) -> None:
        await self._send("SUBSCRIBE", symbols)

    async def unsubscribe(self, symbols: list[str]) -> None:
        await self._send("UNSUBSCRIBE", symbols)

    def handle_response(self, msg: dict) -> None:
        """A message that is not a tick: the answer to one of our requests."""
        request = self._requests.pop(msg.get("id"), None)
        if "error" in msg:
            method, symbols = request or ("request", [])
            logger.error("Binance rejected %s for %s: %s", method, symbols, msg["error"])
        elif request is None and "result" not in msg:
            logger.warning("Unexpected message from Binance: %s", str(msg)[:300])


class _StopRequested(Exception):
    """`stop` was set while waiting for something that is no longer needed."""


def _mark_retrieved(task: asyncio.Future) -> None:
    """Done-callback for a background task whose result may never be asked
    for (the stream stopped first): keeps asyncio from reporting its failure
    as "exception was never retrieved"."""
    if not task.cancelled():
        task.exception()


async def _unless_stopped(awaitable, stop: asyncio.Event):
    """Await `awaitable`, giving up (and cancelling it) the moment `stop` is set."""
    task = asyncio.ensure_future(awaitable)
    stop_wait = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({task, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop_wait.cancel()
        if not task.done():
            task.cancel()
    if task.cancelled() or not task.done():
        raise _StopRequested()
    return task.result()


async def _connect_and_stream(stop: asyncio.Event, state: _IngestState) -> None:
    """One connection: connect, subscribe, forward ticks.

    Returns when `stop` is set. Raises on any drop or stall so the caller
    reconnects with backoff.
    """
    watch = await _unless_stopped(resolve_watchlist(state), stop)
    _report_watchlist(watch, state)
    loop = asyncio.get_running_loop()
    logger.info(
        "Connecting to Binance WS for %d symbol(s): %s%s",
        len(watch.routes), sorted(watch.routes),
        "" if watch.validated else " (not validated against exchange info)",
    )

    # close_timeout is short on purpose: Binance answers the close frame at
    # once but leaves the TCP connection for the client to drop, and the
    # library waits this long for each of the two.
    ws = await _unless_stopped(
        websockets.connect(
            BINANCE_WS_URL, open_timeout=15, close_timeout=0.5, ping_interval=20, ping_timeout=30,
            max_queue=1024,
        ),
        stop,
    )
    refresh: Optional[asyncio.Task] = None
    receive: Optional[asyncio.Future] = None
    stop_wait = asyncio.ensure_future(stop.wait())
    try:
        subscriptions = _Subscriptions(ws)
        routes = dict(watch.routes)
        await subscriptions.subscribe(sorted(routes))

        now = loop.time()
        last_seen = {symbol: now for symbol in routes}
        silent: set[str] = set()
        next_watchlist_check = now + WATCHLIST_REFRESH_SECONDS
        next_silence_check = now + SILENT_CHECK_INTERVAL_SECONDS
        while not stop.is_set():
            # With nothing subscribed there is nothing to be silent about;
            # just wake up for the next watch-list check.
            timeout = STREAM_SILENCE_TIMEOUT_SECONDS if routes else min(
                STREAM_SILENCE_TIMEOUT_SECONDS, WATCHLIST_REFRESH_SECONDS
            )
            receive = asyncio.ensure_future(ws.recv())
            done, _pending = await asyncio.wait(
                {receive, stop_wait}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if receive not in done:
                # Cancelling recv() is safe: no message is lost to it.
                receive.cancel()
                try:
                    await receive
                except (asyncio.CancelledError, Exception):
                    pass
                if stop.is_set():
                    break
                if routes:
                    raise StreamStalledError(f"no message from Binance for {timeout}s")
            else:
                # A message that arrived together with the stop request is
                # still forwarded: it is the tick in flight.
                try:
                    msg = json.loads(receive.result())
                except ValueError:
                    msg = None
                data = msg.get("data") if isinstance(msg, dict) else None
                if isinstance(data, dict):
                    source = data.get("s")
                    # A symbol that is not a string cannot be looked up (a
                    # list is unhashable) and is nobody's tick.
                    published_as = routes.get(source) if isinstance(source, str) else None
                    if published_as:
                        for symbol in published_as:
                            if await _handle_tick(symbol, data, source):
                                state.published += 1
                        last_seen[source] = loop.time()
                        if source in silent:
                            silent.discard(source)
                            logger.info("Ticks for %s have resumed", source)
                        await redis_streams.heartbeat(HEARTBEAT_NAME)
                    elif not source:
                        logger.warning("Received a stream message with no symbol field: %s", str(data)[:300])
                    # else: a late tick for a symbol just unsubscribed.
                elif isinstance(msg, dict):
                    subscriptions.handle_response(msg)

            now = loop.time()
            if now >= next_silence_check:
                next_silence_check = now + SILENT_CHECK_INTERVAL_SECONDS
                newly_silent = sorted(
                    symbol for symbol in routes
                    if symbol not in silent and now - last_seen.get(symbol, now) >= SILENT_SYMBOL_SECONDS
                )
                if newly_silent:
                    silent.update(newly_silent)
                    logger.warning(
                        "No ticks for %s in the last %g minute(s) although subscribed; "
                        "prices for %s are going stale. Subscribing again.",
                        newly_silent, SILENT_SYMBOL_SECONDS / 60,
                        sorted({p for symbol in newly_silent for p in routes[symbol]}),
                    )
                    # Harmless if the subscription is in fact still there.
                    await subscriptions.subscribe(newly_silent)

            # The watch list is resolved in the background (it reads the
            # database and, once an hour, downloads Binance's exchange info,
            # which can take seconds) so ticks keep flowing meanwhile.
            if refresh is None and now >= next_watchlist_check:
                refresh = asyncio.ensure_future(resolve_watchlist(state))
                refresh.add_done_callback(_mark_retrieved)
            if refresh is not None and refresh.done():
                next_watchlist_check = loop.time() + WATCHLIST_REFRESH_SECONDS
                finished, refresh = refresh, None
                try:
                    current = finished.result()
                except Exception as e:
                    # A database blip must not interrupt a healthy stream.
                    logger.warning("Watch list refresh failed, keeping current subscriptions: %s", e)
                    continue
                _report_watchlist(current, state)
                if current.routes != routes:
                    added = sorted(set(current.routes) - set(routes))
                    removed = sorted(set(routes) - set(current.routes))
                    logger.info(
                        "Watch list changed: subscribing %s, unsubscribing %s (%d symbol(s) now)",
                        added, removed, len(current.routes),
                    )
                    if removed:
                        await subscriptions.unsubscribe(removed)
                    if added:
                        await subscriptions.subscribe(added)
                    now = loop.time()
                    for symbol in added:
                        last_seen[symbol] = now
                    for symbol in removed:
                        last_seen.pop(symbol, None)
                        silent.discard(symbol)
                    routes = dict(current.routes)
    finally:
        # Also reached by cancellation (the in-API mode stops this way), with
        # a recv() still waiting: nothing may be left running on the socket.
        for unfinished in (stop_wait, refresh, receive):
            if unfinished is not None and not unfinished.done():
                unfinished.cancel()
        await ws.close()


async def stream_binance_ticks(stop: Optional[asyncio.Event] = None) -> None:
    """Long-running task: stay connected to Binance, reconnecting with backoff
    on any drop, until cancelled or until `stop` is set."""
    if stop is None:
        stop = asyncio.Event()  # never set: run until cancelled
    delay = RECONNECT_DELAY_SECONDS
    while not stop.is_set():
        started = time.monotonic()
        try:
            await _connect_and_stream(stop, _state)
        except asyncio.CancelledError:
            raise
        except _StopRequested:
            break
        except Exception as e:
            if time.monotonic() - started >= STABLE_CONNECTION_SECONDS:
                delay = RECONNECT_DELAY_SECONDS
            logger.error(
                "Binance stream dropped (%s: %s); reconnecting in %ss", type(e).__name__, e, delay
            )
            await sleep_or_stop(stop, delay)
            delay = min(delay * 2, MAX_RECONNECT_DELAY_SECONDS)


async def _main() -> None:
    """Process entry point: run until SIGTERM/SIGINT, then leave cleanly."""
    stop = asyncio.Event()
    install_stop_signals(stop)
    try:
        await stream_binance_ticks(stop)
    finally:
        async def dispose_engine() -> None:
            engine.dispose()

        logger.info("Price ingest stopped: %d ticks published this run", _state.published)
        await run_cleanup([
            ("heartbeat", lambda: redis_streams.clear_heartbeat(HEARTBEAT_NAME)),
            ("redis", redis_streams.close),
            ("database", dispose_engine),
        ])


if __name__ == "__main__":
    # Runnable as its own process so exactly one producer exists.
    #
    # This used to run only as a background task inside the API, which was fine
    # while the API was a single uvicorn process. Under multiple workers each
    # worker would have started its own producer, and every tick would have been
    # XADDed to `price_ticks` once per worker -- duplicating every row the writer
    # then persisted. See the `worker` service in docker-compose.yml.
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main())
    # Everything that matters has been flushed and closed above. Leaving
    # through the normal interpreter teardown would add a second or two
    # (freeing the exchange-info table, joining a REST helper thread that may
    # still be mid-download) to every `docker stop` for nothing.
    logging.shutdown()
    os._exit(0)
