"""The stream writer's batch write: price ticks into price_history and the
current price. (The Redis Stream loop around it and the WebSocket producer are
not exercised here.)"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import event, text

from data_pipeline import stream_writer, tick_store
from data_pipeline.tick_store import insert_ticks
from database.models import Asset, CurrentPrice, PriceHistory

from tests.support import asset

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def tick(message_id, symbol, price, seconds=0, **extra):
    """One stream entry as the producer publishes it."""
    return message_id, {"symbol": symbol, "price": price, "timestamp": (T0 + timedelta(seconds=seconds)).isoformat(), **extra}


@pytest.fixture(autouse=True)
def fresh_asset_map(monkeypatch):
    # The writer remembers symbol -> asset id between batches; ids restart with every test.
    monkeypatch.setattr(stream_writer, "_asset_map", None)


def history(db, symbol) -> list:
    db.expire_all()
    rows = db.query(PriceHistory).filter(PriceHistory.asset_id == asset(db, symbol).id).order_by(PriceHistory.timestamp)
    return [(row.price_usd, row.timestamp) for row in rows]


def current(db, symbol):
    db.expire_all()
    return db.query(CurrentPrice).filter(CurrentPrice.asset_id == asset(db, symbol).id).one_or_none()


def test_a_batch_is_stored_and_the_latest_tick_becomes_the_current_price(db):
    asset(db, "BTC")
    asset(db, "ETH")

    acked = stream_writer._write_batch_sync([
        tick("1-0", "BTCUSDT", "50000.12345678", 0),
        tick("2-0", "ETHUSDT", "3000", 1),
        tick("3-0", "BTCUSDT", "50100", 2),
        tick("4-0", "BTCUSDT", "50050", 1),  # arrives late: older than the tick before it
    ])

    assert acked == ["1-0", "2-0", "3-0", "4-0"]
    assert history(db, "BTC") == [
        (Decimal("50000.12345678"), T0), (Decimal("50050"), T0 + timedelta(seconds=1)),
        (Decimal("50100"), T0 + timedelta(seconds=2)),
    ]
    assert history(db, "ETH") == [(Decimal("3000"), T0 + timedelta(seconds=1))]
    btc = current(db, "BTC")
    assert btc.price_usd == Decimal("50100") and btc.data_source == "binance"  # the newest, not the last received
    assert btc.last_updated == (T0 + timedelta(seconds=2)).replace(tzinfo=None)
    assert current(db, "ETH").price_usd == Decimal("3000")


def test_a_redelivered_tick_is_not_stored_twice(db):
    asset(db, "BTC")
    batch = [tick("1-0", "BTCUSDT", "50000", 0), tick("2-0", "BTCUSDT", "50100", 1)]

    stream_writer._write_batch_sync(batch)
    acked = stream_writer._write_batch_sync(batch)  # reclaimed after a crash before the ack

    assert acked == ["1-0", "2-0"]  # still acknowledged, so it is not delivered a third time
    assert len(history(db, "BTC")) == 2


def test_an_older_batch_never_puts_an_old_price_back(db):
    asset(db, "BTC")
    stream_writer._write_batch_sync([tick("5-0", "BTCUSDT", "51000", 60)])

    stream_writer._write_batch_sync([tick("1-0", "BTCUSDT", "49000", 0)])  # a stale batch, written afterwards

    assert current(db, "BTC").price_usd == Decimal("51000")
    assert [price for price, _ in history(db, "BTC")] == [Decimal("49000"), Decimal("51000")]  # but it is history


def test_bad_ticks_are_skipped_without_losing_the_rest_of_the_batch(db):
    asset(db, "BTC")

    acked = stream_writer._write_batch_sync([
        tick("1-0", "BTCUSDT", "50000", 0),
        ("2-0", {"symbol": "BTCUSDT", "price": "not-a-number", "timestamp": T0.isoformat()}),
        ("3-0", {"symbol": "BTCUSDT", "price": "50001", "timestamp": "yesterday"}),
        ("4-0", {"price": "50002", "timestamp": T0.isoformat()}),
        ("5-0", {"symbol": "BTCUSDT", "timestamp": T0.isoformat()}),
        tick("6-0", "BTCUSDT", "50100", 5),
    ])

    assert acked == ["1-0", "2-0", "3-0", "4-0", "5-0", "6-0"]  # a tick that can never be stored is not retried
    assert [price for price, _ in history(db, "BTC")] == [Decimal("50000"), Decimal("50100")]
    assert current(db, "BTC").price_usd == Decimal("50100")


def test_ticks_for_an_asset_that_is_not_seeded_are_skipped_until_it_is(db):
    asset(db, "BTC")

    stream_writer._write_batch_sync([tick("1-0", "BTCUSDT", "50000", 0), tick("2-0", "NEWUSDT", "1.5", 0)])

    assert db.query(PriceHistory).count() == 1 and db.query(CurrentPrice).count() == 1  # only BTC's
    assert db.query(Asset).filter(Asset.symbol == "NEW").count() == 0  # the writer does not invent assets

    asset(db, "NEW")  # somebody now holds it
    stream_writer._write_batch_sync([tick("3-0", "NEWUSDT", "1.6", 10)])

    assert history(db, "NEW") == [(Decimal("1.6"), T0 + timedelta(seconds=10))]
    assert current(db, "NEW").price_usd == Decimal("1.6")


def test_a_price_taken_from_another_market_says_so(db):
    asset(db, "MATIC")

    stream_writer._write_batch_sync([tick("1-0", "MATICUSDT", "0.5", 0, source_symbol="POLUSDT")])

    assert current(db, "MATIC").data_source == "binance:POLUSDT"


def test_an_empty_batch_writes_nothing(db):
    import asyncio

    assert asyncio.run(stream_writer._write_batch([])) == []
    assert db.query(PriceHistory).count() == 0 and db.query(CurrentPrice).count() == 0


# ── The id that wraps around; writes into compressed chunks ─────────────────

def compress_stored_ticks(db) -> None:
    """Compress every chunk, as the compression policy does to chunks older than a week."""
    db.execute(text("SELECT compress_chunk(c) FROM show_chunks('price_history') c"))
    db.commit()
    compressed = db.execute(text(
        "SELECT count(*) FROM timescaledb_information.chunks "
        "WHERE hypertable_name = 'price_history' AND is_compressed"
    )).scalar()
    assert compressed >= 1


def test_the_price_feed_keeps_writing_when_the_32_bit_id_runs_out(db):
    """price_history.id is a 32-bit serial that nothing reads. Its sequence
    cycles (revision b5c6d7e8f9a0), so the tick after 2147483647 gets id 1
    instead of failing, and every tick after it with it."""
    asset(db, "BTC")
    db.execute(text("ALTER SEQUENCE price_history_id_seq RESTART WITH 2147483646"))
    db.commit()

    acked = stream_writer._write_batch_sync([
        tick("1-0", "BTCUSDT", "50000", 0), tick("2-0", "BTCUSDT", "50001", 1),
        tick("3-0", "BTCUSDT", "50002", 2), tick("4-0", "BTCUSDT", "50003", 3),
    ])
    stream_writer._write_batch_sync([tick("5-0", "BTCUSDT", "50004", 4)])

    assert acked == ["1-0", "2-0", "3-0", "4-0"]
    rows = db.query(PriceHistory.id, PriceHistory.price_usd).order_by(PriceHistory.timestamp).all()
    assert [row.id for row in rows] == [2147483646, 2147483647, 1, 2, 3]
    assert [row.price_usd for row in rows] == [Decimal(50000 + n) for n in range(5)]
    assert current(db, "BTC").price_usd == Decimal("50004")


def test_a_batch_that_repeats_a_compressed_tick_still_stores_the_ticks_after_it(db):
    """On a table with a single unique index TimescaleDB 2.17.2 ends a
    multi-row INSERT ... ON CONFLICT DO NOTHING at the first row that already
    exists in a compressed chunk and drops the rest of the statement without an
    error. price_history has two (which is why `id` was kept), and
    data_pipeline/tick_store.py checks the count as well."""
    asset(db, "BTC")
    asset(db, "ETH")
    stream_writer._write_batch_sync([tick("1-0", "BTCUSDT", "50000", 0), tick("2-0", "ETHUSDT", "3000", 0)])
    compress_stored_ticks(db)

    acked = stream_writer._write_batch_sync([
        tick("3-0", "BTCUSDT", "49990", -1),
        tick("1-0", "BTCUSDT", "50000", 0),   # redelivered: already stored, and by now compressed
        tick("4-0", "BTCUSDT", "50010", 1),
        tick("5-0", "ETHUSDT", "3001", 1),
        tick("2-0", "ETHUSDT", "3000", 0),    # the same again
        tick("6-0", "ETHUSDT", "3002", 2),
    ])

    assert acked == ["3-0", "1-0", "4-0", "5-0", "2-0", "6-0"]
    assert history(db, "BTC") == [
        (Decimal("49990"), T0 - timedelta(seconds=1)), (Decimal("50000"), T0),
        (Decimal("50010"), T0 + timedelta(seconds=1)),
    ]
    assert history(db, "ETH") == [
        (Decimal("3000"), T0), (Decimal("3001"), T0 + timedelta(seconds=1)),
        (Decimal("3002"), T0 + timedelta(seconds=2)),
    ]
    assert current(db, "BTC").price_usd == Decimal("50010")


def test_insert_ticks_reports_how_many_rows_were_new(db):
    btc = asset(db, "BTC")

    def row(price, seconds):
        return {"asset_id": btc.id, "price_usd": Decimal(price), "timestamp": T0 + timedelta(seconds=seconds)}

    assert insert_ticks(db, []) == 0
    assert insert_ticks(db, [row("1", 0), row("2", 1), row("9", 0)]) == 2  # the same tick twice: the first one stays
    db.commit()
    compress_stored_ticks(db)
    # The first row of the statement is the compressed duplicate, the case in
    # which a table with one unique index loses everything after it.
    assert insert_ticks(db, [row("7", 0), row("3", 2), row("4", 3)]) == 2
    assert insert_ticks(db, [row("3", 2), row("4", 3)]) == 0
    db.commit()

    assert [price for price, _ in history(db, "BTC")] == [Decimal("1"), Decimal("2"), Decimal("3"), Decimal("4")]

# ── A batch some of which is stored already ─────────────────────────────────

class Statements:
    """Counts what one session sends while the block runs."""

    def __init__(self, db):
        self.connection = db.connection()

    def _count(self, *args):
        self.sent += 1

    def __enter__(self):
        self.sent = 0
        event.listen(self.connection, "before_cursor_execute", self._count)
        return self

    def __exit__(self, *exc):
        event.remove(self.connection, "before_cursor_execute", self._count)


def ticks(asset_ids, count, start=T0, price="100") -> list:
    """`count` ticks, a second apart, taking turns between the assets."""
    return [
        {"asset_id": asset_ids[n % len(asset_ids)], "price_usd": Decimal(price), "timestamp": start + timedelta(seconds=n)}
        for n in range(count)
    ]


def stored_ticks(db) -> list:
    return [tuple(row) for row in db.execute(text(
        'SELECT asset_id, "timestamp", price_usd FROM price_history ORDER BY "timestamp", asset_id'
    ))]


def as_stored(rows) -> list:
    return sorted(((r["asset_id"], r["timestamp"], r["price_usd"]) for r in rows), key=lambda r: (r[1], r[0]))


@pytest.mark.parametrize("compressed", [False, True], ids=["recent", "compressed"])
@pytest.mark.parametrize("position", ["start", "middle", "end"])
def test_one_stored_tick_does_not_cost_a_statement_per_tick(db, position, compressed):
    """Two statements, whatever the size of the batch: the insert, and the
    question which ticks are missing. It used to be one more per tick (4 s for
    a full batch of 2,000)."""
    batch = ticks([asset(db, "BTC").id, asset(db, "ETH").id], 301)
    repeated = {"start": 0, "middle": 150, "end": 300}[position]
    assert insert_ticks(db, [dict(batch[repeated], price_usd=Decimal("99"))]) == 1
    db.commit()
    if compressed:
        compress_stored_ticks(db)

    with Statements(db) as statements:
        new = insert_ticks(db, batch)
    db.commit()

    assert new == 300 and statements.sent == 2
    batch[repeated] = dict(batch[repeated], price_usd=Decimal("99"))  # the tick that was there first stays
    assert stored_ticks(db) == as_stored(batch)


@pytest.mark.parametrize("compressed", [False, True], ids=["recent", "compressed"])
def test_a_batch_that_is_stored_already_changes_nothing(db, compressed):
    batch = ticks([asset(db, "BTC").id], 120)
    with Statements(db) as statements:
        assert insert_ticks(db, batch) == 120
    assert statements.sent == 1  # nothing to look into when every tick was new
    db.commit()
    if compressed:
        compress_stored_ticks(db)

    with Statements(db) as statements:
        assert insert_ticks(db, [dict(tick, price_usd=Decimal("1")) for tick in batch]) == 0
    db.commit()

    assert statements.sent == 2
    assert stored_ticks(db) == as_stored(batch)


def test_a_batch_across_a_compressed_and_an_open_chunk(db):
    """Ticks a writer picks up after a long outage: old ones and new ones in
    one statement, with ticks stored before in both chunks."""
    btc, eth = asset(db, "BTC").id, asset(db, "ETH").id
    old, new = ticks([btc, eth], 40), ticks([btc, eth], 40, start=T0 + timedelta(days=30))
    insert_ticks(db, old[5:8])
    db.commit()
    compress_stored_ticks(db)
    insert_ticks(db, new[20:22])  # creates the second chunk, which stays as it is
    db.commit()
    chunks = db.execute(text(
        "SELECT is_compressed FROM timescaledb_information.chunks WHERE hypertable_name = 'price_history' ORDER BY range_start"
    )).scalars().all()
    assert chunks == [True, False]
    batch = [tick for pair in zip(old, new) for tick in pair]

    assert insert_ticks(db, batch) == 75
    db.commit()

    assert stored_ticks(db) == as_stored(batch)


def test_ticks_that_keep_coming_back_missing_are_stored_one_by_one(db, monkeypatch):
    """The last resort, for whatever the question about missing ticks gets
    wrong (another writer storing the same ones at that moment): one statement
    per tick cannot lose any, and counts only what it stored."""
    batch = ticks([asset(db, "BTC").id], 6)
    insert_ticks(db, batch[2:3])
    monkeypatch.setattr(tick_store, "_not_stored", lambda db, rows: rows)

    with Statements(db) as statements:
        assert insert_ticks(db, batch) == 5
    db.commit()

    assert statements.sent == tick_store._BATCH_ROUNDS + 6
    assert stored_ticks(db) == as_stored(batch)


# ── The producer's watch list: a renamed pair is priced from its new market ──

SYMBOL_TABLE = {
    "BTCUSDT": {"status": "TRADING"},
    "POLUSDT": {"status": "TRADING"},
    "MATICUSDT": {"status": "BREAK"},
}


def test_matic_is_priced_from_pol_by_default(monkeypatch):
    from data_pipeline import live_stream

    monkeypatch.delenv("PRICE_SYMBOL_ALIASES", raising=False)
    monkeypatch.setattr(live_stream, "SYMBOL_ALIASES", live_stream._env_aliases("PRICE_SYMBOL_ALIASES", live_stream.KNOWN_RENAMES))

    watch = live_stream.build_watchlist(["BTCUSDT", "MATICUSDT", "GONEUSDT"], SYMBOL_TABLE)

    # POLUSDT is subscribed and its ticks are published as MATICUSDT.
    assert watch.routes == {"BTCUSDT": ("BTCUSDT",), "POLUSDT": ("MATICUSDT",)}
    assert watch.aliased == {"MATICUSDT": "POLUSDT"}
    assert list(watch.dropped) == ["GONEUSDT"]  # no alias: dropped, as before


def test_an_alias_is_not_used_while_the_pair_itself_trades(monkeypatch):
    from data_pipeline import live_stream

    monkeypatch.setattr(live_stream, "SYMBOL_ALIASES", {"MATICUSDT": "POLUSDT"})
    table = {**SYMBOL_TABLE, "MATICUSDT": {"status": "TRADING"}}

    watch = live_stream.build_watchlist(["MATICUSDT"], table)

    assert watch.routes == {"MATICUSDT": ("MATICUSDT",)} and watch.aliased == {}


@pytest.mark.parametrize("value, expected", [
    (None, {"MATICUSDT": "POLUSDT"}),
    ("", {"MATICUSDT": "POLUSDT"}),
    ("  ", {"MATICUSDT": "POLUSDT"}),
    ("none", {}),
    ("OFF", {}),
    ("oldusdt=newusdt, MATICUSDT=POLUSDT", {"OLDUSDT": "NEWUSDT", "MATICUSDT": "POLUSDT"}),
    ("OLDUSDT=NEWUSDT", {"OLDUSDT": "NEWUSDT"}),  # a value replaces the default
])
def test_the_alias_setting(monkeypatch, value, expected):
    from data_pipeline import live_stream

    if value is None:
        monkeypatch.delenv("PRICE_SYMBOL_ALIASES", raising=False)
    else:
        monkeypatch.setenv("PRICE_SYMBOL_ALIASES", value)

    assert live_stream._env_aliases("PRICE_SYMBOL_ALIASES", live_stream.KNOWN_RENAMES) == expected


def test_aliasing_switched_off_drops_the_renamed_pair_and_says_why(monkeypatch):
    from data_pipeline import live_stream

    monkeypatch.setattr(live_stream, "SYMBOL_ALIASES", {})

    watch = live_stream.build_watchlist(["MATICUSDT"], SYMBOL_TABLE)

    assert watch.routes == {} and "POLUSDT" in watch.dropped["MATICUSDT"]
