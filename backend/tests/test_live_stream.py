"""The price producer (data_pipeline/live_stream.py): Binance WebSocket ->
the `price_ticks` Redis Stream.

Binance is a fake WebSocket here (`FakeBinanceStream`): the producer's own
loop runs for real, against the test database (whose holdings decide what is
subscribed) and the test Redis (where the ticks and the heartbeat land), on
the session TestClient's event loop, because the shared async Redis client
belongs to one loop. Nothing reaches the network.

tests/test_price_pipeline.py covers `build_watchlist` and the alias setting on
their own, and tests/test_price_stream_writer.py the consumer of the stream.
"""
import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosedError

from core.redis_streams import HEARTBEAT_KEY_PREFIX, PRICE_INGEST_HEARTBEAT, PRICE_TICKS_STREAM, redis_streams
from data_pipeline import live_stream
from services.binance import client as binance_client

from tests.support import asset, holding
from tests.test_price_stream_writer import eventually

STREAM = PRICE_TICKS_STREAM
HEARTBEAT_KEY = f"{HEARTBEAT_KEY_PREFIX}{PRICE_INGEST_HEARTBEAT}"
LOGGER = "data_pipeline.live_stream"
T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
T0_MS = 1780315200000


def test_the_fixed_moment_is_what_the_tests_say_it_is():
    assert int(T0.timestamp() * 1000) == T0_MS


# ── The fake Binance ────────────────────────────────────────────────────────

class FakeSocket:
    """One accepted connection. `sent` is every request the producer made on it."""

    def __init__(self):
        self.inbox = asyncio.Queue()
        self.sent = []
        self.closed = False

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        item = await self.inbox.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self):
        self.closed = True


class FakeBinanceStream:
    """Stands in for `websockets.connect`. Every call is recorded in `calls`;
    it opens a new FakeSocket unless `refusals` holds an error for that attempt."""

    def __init__(self, client):
        self._client = client
        self.calls = []
        self.sockets = []
        self.refusals = []     # one per attempt, taken from the front; None = accept
        self.hang = False      # a connect that never completes
        self.on_connect = None  # called (in the loop) with the attempt number

    async def connect(self, url, **options):
        self.calls.append((url, options))
        if self.on_connect is not None:
            self.on_connect(len(self.calls))
        if self.hang:
            await asyncio.Event().wait()
        refusal = self.refusals.pop(0) if self.refusals else None
        if refusal is not None:
            raise refusal
        socket = FakeSocket()
        self.sockets.append(socket)
        return socket

    # Called from the test thread.
    def push(self, message, socket=-1) -> None:
        """Deliver `message` (a dict is sent as JSON, a str as is, an exception
        is raised by recv()) on a connection."""
        if isinstance(message, dict):
            message = json.dumps(message)
        self._client.portal.call(self.sockets[socket].inbox.put_nowait, message)

    def tick(self, symbol, price="1", at_ms=T0_MS, socket=-1, **extra) -> None:
        self.push(ticker(symbol, price, at_ms, **extra), socket)


def ticker(symbol, price, at_ms=T0_MS, **extra) -> dict:
    """A 24hrTicker message of the combined stream, cut down to what matters
    plus a few of the fields Binance sends around it."""
    data = {"e": "24hrTicker", "E": at_ms, "s": symbol, "c": price, "o": "1", "h": "2", "l": "0.5", "v": "10"}
    data.update(extra)
    return {"stream": f"{symbol.lower()}@ticker", "data": data}


class ExchangeInfo:
    """The keyless REST client, as far as the producer uses it: the symbol table."""

    def __init__(self, statuses):
        self.statuses = dict(statuses)
        self.calls = 0
        self.failure = None

    def get_exchange_info(self):
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return {"symbols": [
            {"symbol": symbol, "baseAsset": symbol[:-4], "quoteAsset": "USDT", "status": status, "filters": []}
            for symbol, status in self.statuses.items()
        ]}


def list_symbols(**statuses) -> ExchangeInfo:
    """Make Binance's exchange info answer with these pairs (BTCUSDT="TRADING", ...)."""
    info = ExchangeInfo(statuses)
    binance_client._public_clients[False] = info  # conftest's `candles` fixture removes it again
    return info


# ── Running the producer ────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def producer_defaults(monkeypatch, candles):
    """The producer as shipped, with a fresh memory, the shipped watch list and
    aliases whatever the container's environment says, and no pause between
    subscription requests."""
    monkeypatch.setattr(live_stream, "_state", live_stream._IngestState())
    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"])
    monkeypatch.setattr(live_stream, "SYMBOL_ALIASES", dict(live_stream.KNOWN_RENAMES))
    monkeypatch.setattr(live_stream, "SUBSCRIBE_PAUSE_SECONDS", 0)
    monkeypatch.setattr(redis_streams, "_last_heartbeat", {})  # the heartbeat is throttled per process


@pytest.fixture
def binance(client, monkeypatch):
    fake = FakeBinanceStream(client)
    # Only this module's view of the library: uvicorn uses websockets too.
    monkeypatch.setattr(live_stream, "websockets", SimpleNamespace(connect=fake.connect))
    return fake


@pytest.fixture
def backoff(monkeypatch):
    """Replace the wait between reconnects: `backoff` lists the delays asked
    for, and nothing actually waits."""
    delays = []

    async def no_wait(stop, seconds):
        delays.append(seconds)
        await asyncio.sleep(0)
        return stop.is_set()

    monkeypatch.setattr(live_stream, "sleep_or_stop", no_wait)
    return delays


class Producer:
    """`with Producer(client):` runs `stream_binance_ticks` until the block
    ends, then stops it the way SIGTERM does (`entry` chooses another
    coroutine function taking the stop event)."""

    def __init__(self, client, entry=None):
        self.client = client
        self.entry = entry or live_stream.stream_binance_ticks
        self.stopped_cleanly = None

    def __enter__(self):
        async def start():
            self.stop = asyncio.Event()
            self.task = asyncio.create_task(self.entry(self.stop))

        self.client.portal.call(start)
        return self

    def request_stop(self) -> None:
        self.client.portal.call(self.stop.set)

    def finished(self) -> bool:
        return self.client.portal.call(self.task.done)

    def __exit__(self, *exc):
        async def finish():
            self.stop.set()
            try:
                await asyncio.wait_for(self.task, 5)
            except asyncio.TimeoutError:
                return False
            return True

        self.stopped_cleanly = self.client.portal.call(finish)
        assert self.stopped_cleanly, "the producer did not stop within 5 s of being asked to"


def published(redis) -> list:
    """Every entry on the stream, oldest first, as the writer will read it."""
    entries = redis.xrange(STREAM)
    assert all(set(fields) == {"data"} for _id, fields in entries)
    return [json.loads(fields["data"]) for _id, fields in entries]


def subscribed(socket) -> list:
    """The requests sent on a connection, as (method, streams, id)."""
    return [(request["method"], request["params"], request["id"]) for request in socket.sent]


def connected(binance, count=1) -> None:
    eventually(lambda: len(binance.sockets) >= count and binance.sockets[count - 1].sent,
               f"connection {count} being opened and subscribed")


def messages(caplog, level=None) -> list:
    return [
        record.getMessage() for record in caplog.records
        if record.name == LOGGER and (level is None or record.levelno == level)
    ]


# ── What is subscribed ──────────────────────────────────────────────────────

def test_the_watchlist_setting_replaces_the_default(monkeypatch):
    default = ["BTCUSDT", "ETHUSDT"]

    monkeypatch.delenv("PRICE_WATCHLIST", raising=False)
    assert live_stream._env_symbols("PRICE_WATCHLIST", default) == default
    monkeypatch.setenv("PRICE_WATCHLIST", "   ")
    assert live_stream._env_symbols("PRICE_WATCHLIST", default) == default
    monkeypatch.setenv("PRICE_WATCHLIST", " adausdt, DOGEUSDT ,,xrpusdt ")
    assert live_stream._env_symbols("PRICE_WATCHLIST", default) == ["ADAUSDT", "DOGEUSDT", "XRPUSDT"]
    assert default == ["BTCUSDT", "ETHUSDT"]  # the default list itself is never handed out


def test_held_assets_and_the_watchlist_are_what_is_watched(db, user, other_user, monkeypatch):
    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["BTCUSDT", "ETHUSDT"])
    holding(db, user, "ADA", "100", "0.5")
    holding(db, other_user, "ADA", "5", "0.4")       # held twice: watched once
    holding(db, other_user, "BTC", "0.1", "50000")   # held and on the watch list
    holding(db, user, "DOGE", "0", "0.1")            # sold out: not watched
    holding(db, user, "USDT", "250", "1")            # a dollar stablecoin has no USDT pair
    holding(db, user, "USDC", "10", "1")
    asset(db, "XRP")                                 # known, held by nobody

    assert live_stream._get_watch_symbols() == ["ADAUSDT", "BTCUSDT", "ETHUSDT"]


def test_only_trading_pairs_are_subscribed_and_matic_follows_pol(client, db, user, binance, redis, caplog):
    holding(db, user, "MATIC", "100", "0.5")   # renamed to POL: its own pair no longer trades
    holding(db, user, "GONE", "1", "1")        # not on Binance at all
    holding(db, user, "LUNA", "1", "1")        # listed, trading halted
    holding(db, user, "ADA", "100", "0.5")
    info = list_symbols(BTCUSDT="TRADING", ETHUSDT="TRADING", SOLUSDT="TRADING", BNBUSDT="TRADING",
                        ADAUSDT="TRADING", POLUSDT="TRADING", MATICUSDT="BREAK", LUNAUSDT="HALT")

    with caplog.at_level(logging.INFO, logger=LOGGER), Producer(client):
        connected(binance)
        (socket,) = binance.sockets
        assert subscribed(socket) == [("SUBSCRIBE", [
            "adausdt@ticker", "bnbusdt@ticker", "btcusdt@ticker", "ethusdt@ticker", "polusdt@ticker",
            "solusdt@ticker",
        ], 1)]
        binance.tick("POLUSDT", "0.4321")
        eventually(lambda: len(published(redis)) == 1, "the POL tick being published")

    assert info.calls == 1
    # The POL market's tick is published under the name the holding carries.
    assert published(redis) == [{
        "symbol": "MATICUSDT", "price": "0.4321", "timestamp": "2026-06-01T12:00:00+00:00",
        "source_symbol": "POLUSDT",
    }]
    warnings = messages(caplog, logging.WARNING)
    assert warnings == [
        "Not subscribing to 2 requested symbol(s): GONEUSDT (not listed on Binance); "
        "LUNAUSDT (not trading on Binance (status HALT))",
        "Pricing by alias (PRICE_SYMBOL_ALIASES): MATICUSDT takes the price of Binance market POLUSDT",
    ]
    ((url, options),) = binance.calls
    assert url == live_stream.BINANCE_WS_URL == "wss://stream.binance.com:9443/stream"  # mainnet, never the testnet
    assert options["ping_interval"] == 20 and options["open_timeout"] == 15


def test_with_aliasing_off_the_renamed_pair_is_dropped(client, db, user, binance, monkeypatch, caplog):
    monkeypatch.setenv("PRICE_SYMBOL_ALIASES", "none")
    monkeypatch.setattr(live_stream, "SYMBOL_ALIASES", live_stream._env_aliases("PRICE_SYMBOL_ALIASES", live_stream.KNOWN_RENAMES))
    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["BTCUSDT"])
    holding(db, user, "MATIC", "100", "0.5")
    list_symbols(BTCUSDT="TRADING", POLUSDT="TRADING", MATICUSDT="BREAK")

    with caplog.at_level(logging.WARNING, logger=LOGGER), Producer(client):
        connected(binance)
        assert subscribed(binance.sockets[0]) == [("SUBSCRIBE", ["btcusdt@ticker"], 1)]

    assert messages(caplog) == [
        "Not subscribing to 1 requested symbol(s): MATICUSDT (not trading on Binance (status BREAK); "
        "Binance renamed it to POLUSDT - set PRICE_SYMBOL_ALIASES=MATICUSDT=POLUSDT to price it from that market)",
    ]


def test_a_configured_alias_publishes_a_market_under_both_names(client, db, user, binance, redis, monkeypatch):
    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["NEWUSDT"])
    monkeypatch.setattr(live_stream, "SYMBOL_ALIASES", {"OLDUSDT": "NEWUSDT"})
    holding(db, user, "OLD", "3", "1")
    list_symbols(NEWUSDT="TRADING")

    with Producer(client):
        connected(binance)
        assert subscribed(binance.sockets[0]) == [("SUBSCRIBE", ["newusdt@ticker"], 1)]
        binance.tick("NEWUSDT", "2.5")
        eventually(lambda: len(published(redis)) == 2, "both ticks")

    assert published(redis) == [
        {"symbol": "NEWUSDT", "price": "2.5", "timestamp": "2026-06-01T12:00:00+00:00"},
        {"symbol": "OLDUSDT", "price": "2.5", "timestamp": "2026-06-01T12:00:00+00:00", "source_symbol": "NEWUSDT"},
    ]
    assert live_stream._state.published == 2


def test_without_exchange_info_everything_requested_is_subscribed(client, db, user, binance, monkeypatch, caplog):
    # The default test double for the keyless client has no exchange info at all.
    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["BTCUSDT"])
    holding(db, user, "GONE", "1", "1")

    with caplog.at_level(logging.INFO, logger=LOGGER), Producer(client):
        connected(binance)
        assert subscribed(binance.sockets[0]) == [("SUBSCRIBE", ["btcusdt@ticker", "goneusdt@ticker"], 1)]

    log = messages(caplog)
    assert any(line.startswith("Binance exchange info unavailable (AttributeError") for line in log)
    assert "Connecting to Binance WS for 2 symbol(s): ['BTCUSDT', 'GONEUSDT'] (not validated against exchange info)" in log


def test_a_long_watch_list_is_subscribed_in_chunks(client, binance, monkeypatch):
    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["AUSDT", "BUSDT", "CUSDT", "DUSDT", "EUSDT"])
    monkeypatch.setattr(live_stream, "SUBSCRIBE_CHUNK", 2)

    with Producer(client):
        eventually(lambda: binance.sockets and len(binance.sockets[0].sent) == 3, "three requests")

    assert subscribed(binance.sockets[0]) == [
        ("SUBSCRIBE", ["ausdt@ticker", "busdt@ticker"], 1),
        ("SUBSCRIBE", ["cusdt@ticker", "dusdt@ticker"], 2),
        ("SUBSCRIBE", ["eusdt@ticker"], 3),
    ]


# ── Ticks ───────────────────────────────────────────────────────────────────

def test_a_tick_becomes_one_stream_entry_with_the_exchange_time(client, binance, redis):
    with Producer(client):
        connected(binance)
        binance.tick("BTCUSDT", "50000.12345678")
        binance.tick("ETHUSDT", "3000.10", at_ms=T0_MS + 1234)
        binance.tick("BTCUSDT", "0.00000001", at_ms=T0_MS + 60_000)
        eventually(lambda: len(published(redis)) == 3, "three ticks")

    assert published(redis) == [
        # The price is forwarded as the string Binance sent: no float ever touches it.
        {"symbol": "BTCUSDT", "price": "50000.12345678", "timestamp": "2026-06-01T12:00:00+00:00"},
        {"symbol": "ETHUSDT", "price": "3000.10", "timestamp": "2026-06-01T12:00:01.234000+00:00"},
        {"symbol": "BTCUSDT", "price": "0.00000001", "timestamp": "2026-06-01T12:01:00+00:00"},
    ]
    assert live_stream._state.published == 3


def test_what_the_producer_publishes_is_what_the_writer_stores(client, db, binance, redis, monkeypatch):
    """The two halves of the pipeline agree on the entry format."""
    from decimal import Decimal

    from data_pipeline import stream_writer
    from database.models import CurrentPrice, PriceHistory

    monkeypatch.setattr(stream_writer, "_asset_map", None)
    btc = asset(db, "BTC")
    with Producer(client):
        connected(binance)
        binance.tick("BTCUSDT", "50000.12345678", at_ms=T0_MS + 500)
        eventually(lambda: redis.xlen(STREAM) == 1, "the tick")

    entries = [(entry_id, json.loads(fields["data"])) for entry_id, fields in redis.xrange(STREAM)]
    assert stream_writer._write_batch_sync(entries) == [entries[0][0]]

    row = db.query(PriceHistory).one()
    assert (row.asset_id, row.price_usd) == (btc.id, Decimal("50000.12345678"))
    assert row.timestamp == T0.replace(microsecond=500000)
    assert db.query(CurrentPrice).one().data_source == "binance"


MALFORMED = [
    "this is not JSON",
    "",
    "[1, 2, 3]",
    "null",
    '"a string"',
    {"stream": "btcusdt@ticker", "data": "not an object"},
    {"stream": "btcusdt@ticker", "data": ["a", "list"]},
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": T0_MS, "c": "1"}},                 # no symbol
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": T0_MS, "s": "BTCUSDT"}},           # no price
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "s": "BTCUSDT", "c": "1"}},             # no event time
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": None, "s": "BTCUSDT", "c": "1"}},
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": "soon", "s": "BTCUSDT", "c": "1"}},  # a time that is no number
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": [T0_MS], "s": "BTCUSDT", "c": "1"}},
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": 10 ** 30, "s": "BTCUSDT", "c": "1"}},  # beyond any calendar
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": T0_MS, "s": ["BTCUSDT"], "c": "1"}},  # a symbol that is no string
    {"stream": "btcusdt@ticker", "data": {"e": "24hrTicker", "E": T0_MS, "s": {"a": 1}, "c": "1"}},
    {"stream": "xrpusdt@ticker", "data": {"e": "24hrTicker", "E": T0_MS, "s": "XRPUSDT", "c": "1"}},   # never subscribed
    {"unexpected": "shape"},
    {"result": None, "id": 99},
    {"error": {"code": 2, "msg": "Invalid request"}, "id": 1},
]


def test_malformed_messages_are_ignored_and_the_connection_stays(client, binance, redis, backoff, caplog):
    """One message that cannot be read costs that message, not the connection
    (a tick whose event time was not a number used to raise out of the loop
    and force a reconnect)."""
    list_symbols(BTCUSDT="TRADING", ETHUSDT="TRADING", SOLUSDT="TRADING", BNBUSDT="TRADING")
    with caplog.at_level(logging.WARNING, logger=LOGGER), Producer(client) as producer:
        connected(binance)
        binance.tick("BTCUSDT", "50000")
        for message in MALFORMED:
            binance.push(message)
        binance.tick("BTCUSDT", "50001", at_ms=T0_MS + 1000)
        eventually(lambda: len(published(redis)) == 2 or producer.finished() or len(binance.sockets) > 1,
                   "the tick after the malformed messages")

        assert len(binance.sockets) == 1 and not binance.sockets[0].closed  # the same connection throughout
        assert backoff == []                                               # so nothing was "dropped"

    assert [entry["price"] for entry in published(redis)] == ["50000", "50001"]
    assert live_stream._state.published == 2
    log = messages(caplog)
    assert log == [
        "Unexpected message from Binance: {'stream': 'btcusdt@ticker', 'data': 'not an object'}",
        "Unexpected message from Binance: {'stream': 'btcusdt@ticker', 'data': ['a', 'list']}",
        "Received a stream message with no symbol field: {'e': '24hrTicker', 'E': 1780315200000, 'c': '1'}",
        "Unexpected message from Binance: {'unexpected': 'shape'}",
        "Binance rejected SUBSCRIBE for ['BNBUSDT', 'BTCUSDT', 'ETHUSDT', 'SOLUSDT']: {'code': 2, 'msg': 'Invalid request'}",
    ]


def test_the_answer_to_a_subscription_is_not_a_tick(client, binance, redis, caplog):
    list_symbols(BTCUSDT="TRADING", ETHUSDT="TRADING", SOLUSDT="TRADING", BNBUSDT="TRADING")
    with caplog.at_level(logging.WARNING, logger=LOGGER), Producer(client):
        connected(binance)
        binance.push({"result": None, "id": 1})
        binance.tick("BTCUSDT", "50000")
        eventually(lambda: len(published(redis)) == 1, "the tick")

    assert messages(caplog) == []


# ── Heartbeat ───────────────────────────────────────────────────────────────

def test_the_heartbeat_is_written_by_a_forwarded_tick_and_only_by_that(client, binance, redis):
    with Producer(client):
        connected(binance)
        binance.push({"result": None, "id": 1})
        binance.tick("XRPUSDT", "1")   # not subscribed: nothing is forwarded
        binance.push("not JSON")
        binance.tick("BTCUSDT", "50000", at_ms=T0_MS)
        eventually(lambda: len(published(redis)) == 1, "the tick")
        eventually(lambda: redis.exists(HEARTBEAT_KEY) == 1, "the heartbeat")

        assert published(redis)[0]["symbol"] == "BTCUSDT"  # connected, subscribed, answered: still not "alive"
        assert abs(time.time() - int(redis.get(HEARTBEAT_KEY))) < 15
        assert 0 < redis.ttl(HEARTBEAT_KEY) <= 120          # lapses by itself if the process dies

    # A stop alone leaves it to lapse; the process entry point removes it (below).
    assert redis.exists(HEARTBEAT_KEY) == 1


def test_connecting_without_any_tick_writes_no_heartbeat(client, binance, redis):
    with Producer(client):
        connected(binance)
        binance.push({"result": None, "id": 1})
        time.sleep(0.2)
        assert redis.exists(HEARTBEAT_KEY) == 0


def test_the_process_entry_point_stops_on_the_signal_and_clears_the_heartbeat(client, binance, redis, monkeypatch, caplog):
    """`python -m data_pipeline.live_stream`: SIGTERM sets the stop event."""
    stops, disposed = [], []
    monkeypatch.setattr(live_stream, "install_stop_signals", stops.append)
    # The engine is the whole suite's: note the request to dispose it instead.
    monkeypatch.setattr(live_stream, "engine", SimpleNamespace(dispose=lambda: disposed.append(True)))

    async def main(_unused_stop):
        await live_stream._main()

    with caplog.at_level(logging.INFO, logger=LOGGER), Producer(client, entry=main) as producer:
        connected(binance)
        binance.tick("BTCUSDT", "50000")
        binance.tick("ETHUSDT", "3000")
        eventually(lambda: len(published(redis)) == 2 and redis.exists(HEARTBEAT_KEY) == 1, "ticks and heartbeat")
        (stop,) = stops
        client.portal.call(stop.set)  # what the signal handler does
        eventually(producer.finished, "the process ending")

    assert redis.exists(HEARTBEAT_KEY) == 0  # /health reports it stopped at once
    assert binance.sockets[0].closed and len(binance.sockets) == 1
    assert disposed == [True]
    assert redis_streams._client is None  # the Redis pool was closed (it reopens on next use)
    assert "Price ingest stopped: 2 ticks published this run" in messages(caplog)


# ── Stopping ────────────────────────────────────────────────────────────────

def test_a_stop_request_ends_the_stream_and_closes_the_socket(client, binance, redis, backoff):
    with Producer(client) as producer:
        connected(binance)
        binance.tick("BTCUSDT", "50000")
        eventually(lambda: len(published(redis)) == 1, "the tick")
        started = time.monotonic()
        producer.request_stop()  # while it waits for the next message
        eventually(producer.finished, "the producer ending", timeout=3)

    assert time.monotonic() - started < 3
    assert client.portal.call(producer.task.exception) is None  # ended, not failed
    assert binance.sockets[0].closed and len(binance.calls) == 1
    assert backoff == []  # a stop is not a drop: no reconnect was scheduled


def test_a_stop_request_during_a_hanging_connect_ends_it(client, binance):
    binance.hang = True
    with Producer(client) as producer:
        eventually(lambda: len(binance.calls) == 1, "the connect attempt")
        producer.request_stop()
        eventually(producer.finished, "the producer ending", timeout=3)

    assert client.portal.call(producer.task.exception) is None
    assert binance.sockets == [] and len(binance.calls) == 1


def test_a_stop_request_during_the_wait_before_a_reconnect_ends_it(client, binance, monkeypatch):
    binance.refusals = [OSError("connection refused")]
    waits = []
    real_sleep_or_stop = live_stream.sleep_or_stop

    async def recorded(stop, seconds):
        waits.append(seconds)
        return await real_sleep_or_stop(stop, seconds)  # the real 5 s wait, cut short by the stop

    monkeypatch.setattr(live_stream, "sleep_or_stop", recorded)

    with Producer(client) as producer:
        eventually(lambda: waits == [5], "the back-off wait starting")
        started = time.monotonic()
        producer.request_stop()
        eventually(producer.finished, "the producer ending", timeout=3)

    assert time.monotonic() - started < 3  # not the five seconds it was going to wait
    assert len(binance.calls) == 1         # and no second attempt after it


def test_cancelling_the_task_closes_the_socket(client, binance, redis):
    """How the in-API mode (RUN_PRICE_INGESTION_IN_API=true) stops it."""
    async def run():
        task = asyncio.create_task(live_stream.stream_binance_ticks())  # no stop event: until cancelled
        for _ in range(500):
            if binance.sockets and binance.sockets[0].sent:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    client.portal.call(run)

    assert binance.sockets[0].closed


# ── Reconnecting ────────────────────────────────────────────────────────────

def test_a_dropped_connection_is_reopened_and_subscribed_again(client, binance, redis, backoff, caplog):
    with caplog.at_level(logging.ERROR, logger=LOGGER), Producer(client):
        connected(binance)
        binance.tick("BTCUSDT", "50000")
        eventually(lambda: len(published(redis)) == 1, "the first tick")
        binance.push(ConnectionClosedError(None, None))  # Binance drops every connection after 24 h

        connected(binance, 2)
        binance.tick("BTCUSDT", "50100", at_ms=T0_MS + 5000)
        eventually(lambda: len(published(redis)) == 2, "a tick on the new connection")

    first, second = binance.sockets
    assert first.closed
    everything = ["bnbusdt@ticker", "btcusdt@ticker", "ethusdt@ticker", "solusdt@ticker"]
    assert subscribed(first) == subscribed(second) == [("SUBSCRIBE", everything, 1)]
    assert backoff == [5]
    assert [entry["price"] for entry in published(redis)] == ["50000", "50100"]
    assert messages(caplog) == [
        "Binance stream dropped (ConnectionClosedError: no close frame received or sent); reconnecting in 5s",
    ]


def test_the_wait_between_attempts_doubles_up_to_a_minute(client, binance, backoff):
    binance.refusals = [OSError("connection refused")] * 7

    with Producer(client):
        connected(binance)  # the eighth attempt gets through

    assert backoff == [5, 10, 20, 40, 60, 60, 60]
    assert len(binance.calls) == 8


def test_a_connection_that_lasted_starts_the_backoff_over(client, binance, backoff, monkeypatch):
    """Attempts 1-3 fail at once; attempt 4 fails after 200 s, so it had been
    a working connection (STABLE_CONNECTION_SECONDS is 120) and the wait
    starts again from 5 s; attempt 5 fails at once and doubles that."""
    clock = {"now": 1000.0}
    lasted = {4: 200.0, 6: 119.0}

    def fail_after(attempt):
        clock["now"] += lasted.get(attempt, 0.0)

    binance.on_connect = fail_after
    binance.refusals = [OSError("connection refused")] * 6
    monkeypatch.setattr(live_stream, "time", SimpleNamespace(monotonic=lambda: clock["now"]))

    with Producer(client):
        connected(binance)

    assert live_stream.STABLE_CONNECTION_SECONDS == 120
    #                 1  2   3   4  5   6 (119 s is not long enough)
    assert backoff == [5, 10, 20, 5, 10, 20]


def test_a_connection_that_goes_silent_is_dropped_and_reopened(client, binance, backoff, monkeypatch, caplog):
    monkeypatch.setattr(live_stream, "STREAM_SILENCE_TIMEOUT_SECONDS", 0.05)

    with caplog.at_level(logging.ERROR, logger=LOGGER), Producer(client):
        connected(binance, 2)  # nothing is ever sent on the first

    assert binance.sockets[0].closed
    assert backoff[0] == 5
    assert messages(caplog)[0] == (
        "Binance stream dropped (StreamStalledError: no message from Binance for 0.05s); reconnecting in 5s"
    )


def test_an_exchange_info_failure_after_a_good_one_keeps_the_last_table(client, db, user, binance, backoff):
    """A REST blip at reconnect time must not put a dropped symbol back."""
    holding(db, user, "GONE", "1", "1")
    info = list_symbols(BTCUSDT="TRADING", ETHUSDT="TRADING", SOLUSDT="TRADING", BNBUSDT="TRADING")

    with Producer(client):
        connected(binance)
        info.failure = RuntimeError("exchange info is down")
        binance_client._exchange_info.clear()  # the hour-long cache has run out
        binance.push(ConnectionClosedError(None, None))
        connected(binance, 2)

    everything = ["bnbusdt@ticker", "btcusdt@ticker", "ethusdt@ticker", "solusdt@ticker"]
    assert subscribed(binance.sockets[0]) == subscribed(binance.sockets[1]) == [("SUBSCRIBE", everything, 1)]
    assert info.calls == 2


# ── The watch list changes while connected ──────────────────────────────────

def pump(binance, condition, what, symbol="ETHUSDT", timeout=10.0) -> None:
    """Keep ticks coming until `condition` holds: the producer looks at its
    watch list between messages."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"{what}: not within {timeout}s")
        binance.tick(symbol)
        time.sleep(0.02)


def test_a_change_in_holdings_resubscribes_on_the_open_connection(client, db, user, binance, redis, monkeypatch, caplog):
    from database.models import Holding

    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["ETHUSDT"])
    monkeypatch.setattr(live_stream, "WATCHLIST_REFRESH_SECONDS", 0.05)
    held = holding(db, user, "ADA", "100", "0.5")
    list_symbols(ETHUSDT="TRADING", ADAUSDT="TRADING", DOTUSDT="TRADING", XRPUSDT="TRADING")

    with caplog.at_level(logging.INFO, logger=LOGGER), Producer(client):
        connected(binance)
        (socket,) = binance.sockets
        assert subscribed(socket) == [("SUBSCRIBE", ["adausdt@ticker", "ethusdt@ticker"], 1)]

        # Several refreshes with nothing changed: nothing is sent.
        pump(binance, lambda: redis.xlen(STREAM) >= 8, "ticks flowing")
        assert len(socket.sent) == 1

        held.total_quantity = 0                    # ADA is sold ...
        db.commit()
        holding(db, user, "DOT", "10", "7")        # ... and DOT and XRP bought
        holding(db, user, "XRP", "10", "0.6")
        pump(binance, lambda: len(socket.sent) == 3, "the subscriptions being adjusted")

        assert subscribed(socket)[1:] == [
            ("UNSUBSCRIBE", ["adausdt@ticker"], 2),
            ("SUBSCRIBE", ["dotusdt@ticker", "xrpusdt@ticker"], 3),
        ]
        before = redis.xlen(STREAM)
        binance.tick("ADAUSDT", "0.55")            # a late tick for what was just unsubscribed
        binance.tick("DOTUSDT", "7.25", at_ms=T0_MS + 9000)
        eventually(lambda: any(entry["symbol"] == "DOTUSDT" for entry in published(redis)), "the DOT tick")

        assert len(binance.sockets) == 1 and not socket.closed  # adjusted, not reconnected

    entries = published(redis)[before:]
    assert {"symbol": "DOTUSDT", "price": "7.25", "timestamp": "2026-06-01T12:00:09+00:00"} in entries
    assert not any(entry["symbol"] == "ADAUSDT" for entry in entries)
    assert (
        "Watch list changed: subscribing ['DOTUSDT', 'XRPUSDT'], unsubscribing ['ADAUSDT'] (3 symbol(s) now)"
        in messages(caplog)
    )


def test_a_failed_watch_list_refresh_keeps_the_stream_running(client, binance, redis, monkeypatch, caplog):
    monkeypatch.setattr(live_stream, "WATCHLIST_REFRESH_SECONDS", 0.05)
    healthy = live_stream._get_watch_symbols
    calls = []

    def database_down_after_the_first():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("the database went away")
        return healthy()

    monkeypatch.setattr(live_stream, "_get_watch_symbols", database_down_after_the_first)

    with caplog.at_level(logging.WARNING, logger=LOGGER), Producer(client):
        connected(binance)
        pump(binance, lambda: len(calls) >= 3, "two failed refreshes", symbol="BTCUSDT")
        count = redis.xlen(STREAM)
        binance.tick("BTCUSDT", "50000")
        eventually(lambda: redis.xlen(STREAM) > count, "a tick after the failures")

        assert len(binance.sockets) == 1 and len(binance.sockets[0].sent) == 1

    assert "Watch list refresh failed, keeping current subscriptions: the database went away" in messages(caplog)


def test_a_subscribed_symbol_that_stays_silent_is_reported_and_subscribed_again(client, binance, redis, monkeypatch, caplog):
    monkeypatch.setattr(live_stream, "DEFAULT_WATCHLIST", ["BTCUSDT", "ETHUSDT"])
    monkeypatch.setattr(live_stream, "SILENT_SYMBOL_SECONDS", 0.2)
    monkeypatch.setattr(live_stream, "SILENT_CHECK_INTERVAL_SECONDS", 0.05)

    with caplog.at_level(logging.INFO, logger=LOGGER), Producer(client):
        connected(binance)
        (socket,) = binance.sockets
        pump(binance, lambda: len(socket.sent) == 2, "the silent symbol being subscribed again", symbol="ETHUSDT")
        assert subscribed(socket)[1] == ("SUBSCRIBE", ["btcusdt@ticker"], 2)

        pump(binance, lambda: redis.xlen(STREAM) >= 30, "more ticks", symbol="ETHUSDT")
        assert len(socket.sent) == 2  # reported once, not on every check

        binance.tick("BTCUSDT", "50000")
        eventually(lambda: "Ticks for BTCUSDT have resumed" in messages(caplog), "the symbol coming back")

    silent = [line for line in messages(caplog) if line.startswith("No ticks for")]
    assert len(silent) == 1 and silent[0].startswith("No ticks for ['BTCUSDT'] in the last ")
    assert silent[0].endswith("prices for ['BTCUSDT'] are going stale. Subscribing again.")
