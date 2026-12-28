"""What a ledger write, a balance sync and a repricing do to the database and
to the cache, beyond the figures they store (those are tested elsewhere):

  * a row whose figures did not change is not written;
  * a balance sync writes each holding at most once, and replays the history
    before it locks the holdings, not under the lock;
  * a repricing that changes nothing keeps the user's cached results;
  * a write leaves what its replay found for the next read;
  * a second ledger write does not replay the history to learn that the
    holdings come from the ledger, and is never wrong about it.
"""
import re
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, text

import api.portfolio_sync as portfolio_sync
import api.trade_import as trade_import
from api.portfolio_sync import AdvancedPortfolioSync
from core.cache import bump_user_version, cache_get, user_version
from database.connection import SessionLocal, engine
from database.models import Asset, Holding, Trade, Transfer, User
from services.analytics import valuation
from services.binance import daily_closes
from services.ledger import holdings as ledger
from tests.fake_binance import FakeBinance
from tests.support import (
    asset, days_ago, exchange_trade, exchange_transfer, holding, manual_trade, post_trade, post_transfer, set_price,
)

D = Decimal
HOLDING_WRITE = re.compile(r"\s*(INSERT INTO|UPDATE) holdings\b", re.I)


class Recorder:
    """Writes to `holdings`, the lock on them and the replays, in order."""

    def __init__(self):
        self.events = []

    def clear(self):
        self.events.clear()

    @property
    def replays(self):
        return self.events.count("replay")

    @property
    def holding_writes(self):
        return sum(rows for kind, rows in (e for e in self.events if isinstance(e, tuple)))


@pytest.fixture
def work(monkeypatch):
    recorder = Recorder()

    def after(_conn, cursor, statement, _parameters, _context, _executemany):
        if HOLDING_WRITE.match(statement):
            recorder.events.append(("write", max(cursor.rowcount, 0)))
        elif "FOR UPDATE" in statement and "FROM holdings" in statement:
            recorder.events.append("lock")

    real = trade_import.replay_realized_pnl

    def counted(*args, **kwargs):
        recorder.events.append("replay")
        return real(*args, **kwargs)

    monkeypatch.setattr(trade_import, "replay_realized_pnl", counted)
    event.listen(engine, "after_cursor_execute", after)
    yield recorder
    event.remove(engine, "after_cursor_execute", after)


def sync(client, account):
    response = client.post("/api/portfolio/sync", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["sync_results"]


def stored(db, account):
    """{asset: (quantity, cost)} of every holding row."""
    db.expire_all()
    rows = db.query(Holding).filter(Holding.user_id == account.id).all()
    return {h.asset.symbol: (h.total_quantity, h.total_cost_usd) for h in rows}


def read_portfolio(client, account):
    response = client.get("/api/portfolio", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def replay_now(account):
    """The costed quantities a fresh replay of the stored history gives."""
    db = SessionLocal()
    try:
        positions = ledger.replay_positions(db, account.id)
    finally:
        db.close()
    return {s: p[trade_import.POSITION_QTY] for s, p in positions.items() if p[trade_import.POSITION_QTY] > 0}


def costed_in_cache(account):
    key = valuation.named_key(valuation.trade_key_template(account.id, None), valuation._COSTED_QUANTITIES)
    return valuation._restore_costed_quantities(cache_get(key))


# ── Rounding ────────────────────────────────────────────────────────────────

def test_figures_are_rounded_exactly_as_postgresql_rounds_them(db):
    figures = [
        "0", "1", "-1", "0.000000005", "-0.000000005", "0.000000015", "-0.000000015", "0.000000025", "-0.000000025",
        "0.0000000049999999999", "-0.0000000049999999999", "0.0000000050000000001", "1234.123456785",
        "-1234.123456785", "1234.123456775", "999999999999.999999994", "0.333333333333333333333333333",
        "-66.66666666666666666666666667", "1E-20", "-1E-20", "4.2E+3",
    ]
    percentages = ["0.00005", "-0.00005", "0.00015", "-0.00015", "0.00025", "12.34564999", "-12.34565", "999999.99994"]
    for values, scale, quantum in (
        (figures, "20, 8", ledger._MONEY_QUANTUM), (percentages, "10, 4", ledger._PERCENT_QUANTUM),
    ):
        for value in values:
            in_database = db.execute(text(f"SELECT CAST(CAST(:v AS numeric) AS numeric({scale}))"), {"v": D(value)}).scalar()
            assert ledger.as_stored(D(value), quantum) == in_database, value
    assert ledger.as_stored(None) is None


# ── The balance sync ────────────────────────────────────────────────────────

BALANCES = {"BTC": "1.5", "ETH": "3", "WEIRD": "7.7", "USDT": "12.5", "NOPRICE": "2"}
# WEIRD has no dollar pair: 0.00001234 x 61234.56 has ten decimals.
PRICES = {"BTCUSDT": "61234.56", "ETHUSDT": "3000.01", "WEIRDBTC": "0.00001234"}


def connected(db, user, exchange):
    """An account whose history gives BTC a repeating average: 3 BTC for 100 + 100 + 0.01."""
    fake = exchange.connect(user, FakeBinance(balances=dict(BALANCES), prices=dict(PRICES)), auto_sync=False)
    for back, price in ((9, "100"), (8, "100"), (7, "0.01")):
        exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", price, days_ago(back))
    return fake


def test_a_sync_writes_each_holding_once_and_a_repeat_writes_none(client, db, user, exchange, work):
    connected(db, user, exchange)

    first = sync(client, user)
    assert first["created_assets"] == 5
    assert work.holding_writes == 5          # inserted with their final cost basis
    before = stored(db, user)
    assert before["BTC"] == (D("1.5"), D("100.00500000"))   # 1.5 x 200.01 / 3

    work.clear()
    again = sync(client, user)
    assert work.holding_writes == 0
    assert stored(db, user) == before
    assert again["updated_assets"] == 5      # still reported as synced
    assert again["cost_basis"] == first["cost_basis"]
    assert again["cost_basis"]["from_history"] == ["BTC", "USDT"]


def test_a_sync_writes_only_the_holdings_whose_balance_or_price_moved(client, db, user, exchange, work):
    fake = connected(db, user, exchange)
    sync(client, user)
    work.clear()

    fake.balances = {**BALANCES, "BTC": "2"}
    fake.balances.pop("NOPRICE")             # left the account: zeroed
    fake.prices = {**PRICES, "ETHUSDT": "3000.02"}
    result = sync(client, user)

    assert result["zeroed_assets"] == 1
    assert work.holding_writes == 3          # BTC once (not once per step), ETH, NOPRICE
    assert stored(db, user)["BTC"] == (D("2"), D("133.34000000"))   # 2 x 200.01 / 3


def test_the_sync_replays_the_history_before_it_locks_the_holdings(client, db, user, exchange, work):
    connected(db, user, exchange)
    sync(client, user)
    work.clear()

    sync(client, user)

    assert work.events[:2] == ["replay", "lock"]
    assert work.replays == 1


def test_a_fill_recorded_between_the_replay_and_the_lock_is_in_the_cost_basis(
        client, db, user, exchange, work, monkeypatch):
    # History: 3 BTC for 200.01. While the sync has replayed but not locked yet,
    # an order fill adds 1 BTC for 99.99: 300 / 4 = 75 a BTC.
    connected(db, user, exchange)
    real = AdvancedPortfolioSync._replay_history
    fills = []

    def replay_then_fill(self, user_id, session, replay):
        count = real(self, user_id, session, replay)
        if not fills:
            fills.append(1)
            exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "99.99", days_ago(1),
                           import_source="order_endpoint")
            bump_user_version(user.id)
        return count

    monkeypatch.setattr(AdvancedPortfolioSync, "_replay_history", replay_then_fill)

    sync(client, user)

    assert work.events[:3] == ["replay", "lock", "replay"]
    assert stored(db, user)["BTC"] == (D("1.5"), D("112.5"))    # 1.5 x 75
    assert costed_in_cache(user) == replay_now(user)
    assert costed_in_cache(user)["BTC"] == D("4")


@pytest.mark.parametrize("broken", ["replay", "figures"])
def test_a_history_that_cannot_be_used_never_costs_the_balances(client, db, user, exchange, monkeypatch, broken):
    connected(db, user, exchange)
    if broken == "replay":
        def fail(*_args, **_kwargs):
            raise RuntimeError("boom")
        monkeypatch.setattr(trade_import, "replay_realized_pnl", fail)
    else:
        # A cost the column cannot hold: the database refuses the row.
        monkeypatch.setattr(portfolio_sync, "history_basis", lambda *_args: ledger.HistoryBasis(
            True, False, {"total_cost_usd": D("1E+15"), "average_cost_usd": D("1")}))

    result = sync(client, user)

    assert result["cost_basis"] == {"applied": False, "from_history": [], "estimated": []}
    assert result["created_assets"] == 5
    rows = stored(db, user)
    assert {symbol: str(quantity.normalize()) for symbol, (quantity, _cost) in rows.items()} == BALANCES
    assert rows["BTC"][1] == D("91851.84")   # 1.5 x 61234.56: the market price, as without any history


# ── Ledger writes ───────────────────────────────────────────────────────────

def test_a_ledger_write_writes_only_the_holdings_it_moves(client, db, user, work):
    post_trade(client, user, "BTCUSDT", "BUY", "3", "33.33333333", days_ago(9), fee="0.00000001", fee_asset="BTC")
    post_trade(client, user, "ETHUSDT", "BUY", "7", "0.12345678", days_ago(8))
    post_trade(client, user, "SOLUSDT", "BUY", "0.7", "11.1", days_ago(7))
    work.clear()

    post_trade(client, user, "SOLUSDT", "BUY", "0.1", "12.3", days_ago(6))

    assert work.holding_writes == 1
    assert stored(db, user)["SOL"] == (D("0.8"), D("9"))    # 0.7 x 11.1 + 0.1 x 12.3


# ── Repricing ───────────────────────────────────────────────────────────────

def test_a_repricing_that_changes_nothing_writes_nothing_and_keeps_the_cache(client, db, user, work):
    post_trade(client, user, "BTCUSDT", "BUY", "3", "33.33333333", days_ago(9))
    post_trade(client, user, "BTCUSDT", "SELL", "1", "50", days_ago(8))
    version = user_version(user.id)
    work.clear()

    assert daily_closes.reprice_user(user.id, new_closes=False) is True
    assert work.replays == 1
    assert work.holding_writes == 0
    assert user_version(user.id) == version

    response = client.post("/api/trades/historic-prices/refresh", headers=user.headers)
    assert response.status_code == 200, response.text
    assert response.json()["historic_prices"]["stored_days"] == 0
    assert response.json()["recomputed"] is True
    assert user_version(user.id) == version


@pytest.mark.parametrize("changed", ["trade", "holding"])
def test_a_repricing_that_changes_a_row_drops_the_cache(client, db, user, changed):
    post_trade(client, user, "BTCUSDT", "BUY", "3", "30", days_ago(9))
    sale = post_trade(client, user, "BTCUSDT", "SELL", "1", "50", days_ago(8))["trade"]["id"]
    if changed == "trade":
        db.query(Trade).filter(Trade.id == sale).update({"realized_pnl_usd": D("1")})
        db.commit()
    else:
        set_price(db, "BTC", "77")           # the holding's snapshot price follows
    version = user_version(user.id)

    daily_closes.reprice_user(user.id, new_closes=False)

    assert user_version(user.id) == version + 1
    db.expire_all()
    assert db.query(Trade.realized_pnl_usd).filter(Trade.id == sale).scalar() == D("20")


def test_new_closes_drop_the_cache_even_when_no_row_changes(client, user):
    # Invested capital, fees and the growth rate are valued with the closes when they are read.
    post_trade(client, user, "BTCUSDT", "BUY", "3", "30", days_ago(9))
    version = user_version(user.id)

    daily_closes.reprice_user(user.id)

    assert user_version(user.id) == version + 1


def test_recomputing_realized_pnl_says_whether_it_wrote(db, user):
    assert trade_import.recompute_realized_pnl(db, user.id) is False
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(9))
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "SELL", "1", "150", days_ago(8))
    assert trade_import.recompute_realized_pnl(db, user.id) is True
    db.commit()
    assert trade_import.recompute_realized_pnl(db, user.id) is False


# ── What a write leaves for the next read ───────────────────────────────────

def test_the_first_read_after_a_ledger_write_does_not_replay(client, db, user, work):
    created = post_trade(client, user, "BTCUSDT", "BUY", "3", "30", days_ago(9))["trade"]["id"]
    headers = user.headers
    csv = "symbol,side,quantity,price,executed_at\nETHUSDT,BUY,2,10," + days_ago(5).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n"
    body = manual_trade("BTCUSDT", "BUY", "4", "30", days_ago(9))
    writes = [
        lambda: post_trade(client, user, "BTCUSDT", "SELL", "1", "50", days_ago(8)),
        lambda: client.put(f"/api/trades/manual/{created}", json=body, headers=headers),
        lambda: client.post("/api/trades/import/csv", json={"csv": csv}, headers=headers),
        lambda: post_transfer(client, user, "SOL", "deposit", "5", days_ago(4), usd_value="100"),
        lambda: client.delete(f"/api/trades/manual/{created}", headers=headers),
        lambda: daily_closes.reprice_user(user.id),
    ]
    for number, write in enumerate(writes):
        response = write()
        assert getattr(response, "status_code", 200) in (200, 201), response.text
        expected = replay_now(user)
        assert costed_in_cache(user) == expected, number
        work.clear()
        read_portfolio(client, user)
        assert work.replays == 0, number


def test_the_first_read_after_a_sync_or_an_import_does_not_replay(client, db, user, exchange, work):
    fake = connected(db, user, exchange)

    def import_trades():
        fake.add_trade("ETHUSDT", "BUY", "3", "2000", days_ago(3))
        response = client.post("/api/trades/import", params={"days_back": 30}, headers=user.headers)
        assert response.status_code == 200, response.text
        assert response.json()["import_results"]["imported_new"] == 1

    def import_transfers():
        fake.add_deposit("dep", "WEIRD", "7.7", days_ago(2))
        response = client.post("/api/transfers/import", params={"days_back": 30}, headers=user.headers)
        assert response.status_code == 200, response.text
        assert response.json()["imported"] == 1

    for write in (lambda: sync(client, user), import_trades, import_transfers):
        write()
        assert costed_in_cache(user) == replay_now(user)
        work.clear()
        summary = read_portfolio(client, user)["portfolio_summary"]
        assert work.replays == 0
    # BTC and ETH are explained by trades, WEIRD's deposit has no known value.
    assert summary["cost_basis_estimated_assets"] == ["NOPRICE", "WEIRD"]


def test_nothing_is_left_when_something_else_changed_meanwhile(user, client):
    post_trade(client, user, "BTCUSDT", "BUY", "3", "30", days_ago(9))
    replay = ledger.LedgerReplay()
    replay.begin(user.id)
    replay.positions = {"BTC": [D("3"), D("90"), D("0"), None, None]}
    bump_user_version(user.id)               # another write, which that replay may not have seen

    ledger.publish_change(user.id, replay)

    assert costed_in_cache(user) is None
    replay.begin(user.id)
    replay.positions = {"BTC": [D("3"), D("90"), D("0"), None, None]}
    ledger.publish_change(user.id, replay)
    assert costed_in_cache(user) == {"BTC": D("3")}
    bump_user_version(user.id)               # any later write makes it unreachable
    assert costed_in_cache(user) is None


# ── Knowing that the holdings come from the ledger ──────────────────────────

def ledger_account(client, user):
    post_trade(client, user, "BTCUSDT", "BUY", "3", "30", days_ago(9))
    post_trade(client, user, "ETHUSDT", "BUY", "5", "10", days_ago(8))


def verdict(user_id):
    """(ledger mode?, reason) as the next write would find it, in a session of its own."""
    db = SessionLocal()
    try:
        mode = ledger.holdings_mode(db, user_id)
        return mode.ledger, mode.reason
    finally:
        db.rollback()
        db.close()


def full_check(user_id):
    """The same answer with nothing remembered."""
    from core.redis_client import redis_client

    redis_client._run(lambda r: [r.delete(key) for key in list(r.scan_iter("*ledger_match*"))])
    return verdict(user_id)


def test_a_second_ledger_write_replays_the_history_once(client, db, user, work, redis):
    ledger_account(client, user)
    work.clear()
    post_trade(client, user, "BTCUSDT", "SELL", "1", "50", days_ago(7))
    assert work.replays == 1

    # Redis emptied (a restart): the full check runs again, with the same answer.
    redis.flushdb()
    work.clear()
    result = post_trade(client, user, "BTCUSDT", "SELL", "1", "50", days_ago(6))
    assert work.replays == 2
    assert result["holdings"]["mode"] == "ledger"
    assert stored(db, user)["BTC"] == (D("1"), D("30"))


def set_column(model, **values):
    def change(db, user):
        row = db.query(model).filter(model.user_id == user.id).order_by(model.id).first()
        db.query(model).filter(model.id == row.id).update(values)
    return change


def other_asset(column):
    def change(db, user):
        row = db.query(Trade).filter(Trade.user_id == user.id).order_by(Trade.id).first()
        setattr(row, column, asset(db, "SOL").id)
    return change


def drop_a_trade(db, user):
    db.delete(db.query(Trade).filter(Trade.user_id == user.id).order_by(Trade.id).first())


def add_a_transfer(db, user):
    db.add(Transfer(user_id=user.id, asset_id=asset(db, "BTC").id, direction="deposit", amount=D("1"), fee=D("0"),
                    status="completed", occurred_at=days_ago(5), source="manual", external_id="by-hand"))


def add_a_holding(db, user):
    holding(db, user, "SOL", "4", "1")


@pytest.mark.parametrize("change", [
    set_column(Holding, total_quantity=D("2.5")),
    set_column(Holding, total_quantity=D("0")),
    add_a_holding,
    set_column(Trade, quantity=D("2")),
    set_column(Trade, side="SELL"),
    set_column(Trade, commission=D("1"), commission_asset="BTC"),
    other_asset("base_asset_id"),
    drop_a_trade,
    add_a_transfer,
    set_column(Trade, import_source="binance_api"),
], ids=["quantity", "zeroed", "new-holding", "trade-quantity", "trade-side", "trade-fee", "trade-asset",
        "trade-deleted", "transfer-added", "exchange-trade"])
def test_rows_changed_by_anything_else_are_always_noticed(client, db, user, change):
    # Straight SQL, with no cache bump and nothing told: what a script, a
    # restored backup or a person at the database prompt would do.
    ledger_account(client, user)
    assert verdict(user.id)[0] is True

    change(db, user)
    db.commit()

    with_note = verdict(user.id)
    assert with_note == full_check(user.id)
    assert with_note[0] is False


def test_a_synced_filled_or_imported_account_is_never_taken_for_a_ledger_account(client, db, user, make_user, exchange):
    from api.orders import _record_fill

    # A balance sync, and an import, of an account that was ledger-derived. The
    # credentials are removed again, so only the rows can tell.
    def disconnect(account, **columns):
        db.query(User).filter(User.id == account.id).update(
            {"encrypted_api_key": None, "encrypted_api_secret": None, **columns})
        db.commit()

    ledger_account(client, user)
    exchange.connect(user, FakeBinance(balances={"BTC": "9"}, prices={"BTCUSDT": "100"}), auto_sync=False)
    sync(client, user)
    disconnect(user)
    assert verdict(user.id) == full_check(user.id) == (False, ledger._REASONS["synced_from_exchange"])
    disconnect(user, last_sync_at=None)      # even without that mark, the quantities differ
    assert verdict(user.id) == full_check(user.id) == (False, ledger._REASONS["holdings_not_from_trades"])
    kept = stored(db, user)
    assert post_trade(client, user, "ETHUSDT", "BUY", "1", "10", days_ago(3))["holdings"]["mode"] == "exchange"
    assert {s: q for s, (q, _c) in stored(db, user).items()} == {s: q for s, (q, _c) in kept.items()}

    imported = make_user()
    ledger_account(client, imported)
    fake = exchange.connect(imported, FakeBinance(balances={"BTC": "3"}, prices={"BTCUSDT": "100"}), auto_sync=False)
    fake.add_trade("BTCUSDT", "BUY", "1", "90", days_ago(2))
    response = client.post("/api/trades/import", params={"symbol": "BTCUSDT", "days_back": 30}, headers=imported.headers)
    assert response.status_code == 200 and response.json()["import_results"]["imported_new"] == 1, response.text
    disconnect(imported, last_sync_at=None)
    assert verdict(imported.id) == full_check(imported.id) == (False, ledger._REASONS["exchange_trades"])

    filled = make_user()
    ledger_account(client, filled)
    session = SessionLocal()
    try:
        _record_fill(session, filled.id, {
            "symbol": "BTCUSDT", "orderId": 1, "side": "BUY", "type": "MARKET", "status": "FILLED",
            "executedQty": "1", "cummulativeQuoteQty": "100",
            "fills": [{"price": "100", "qty": "1", "commission": "0", "commissionAsset": "BNB", "tradeId": 1}],
        }, None, ("BTC", "USDT"))
    finally:
        session.close()
    assert verdict(filled.id) == full_check(filled.id) == (False, ledger._REASONS["exchange_trades"])


def test_a_note_never_outlives_the_account_it_was_made_for(client, db, user, make_user):
    # The account is deleted, and its id comes back with other rows (a backup
    # restored into a server whose Redis was kept).
    ledger_account(client, user)
    old_id = user.id
    response = client.request("DELETE", "/api/account", json={"password": user.password}, headers=user.headers)
    assert response.status_code == 200, response.text
    newcomer = make_user(id=old_id)
    holding(db, newcomer, "BTC", "3", "30")
    holding(db, newcomer, "ETH", "5", "10")

    assert verdict(old_id) == full_check(old_id) == (False, ledger._REASONS["holdings_not_from_trades"])


def test_seeded_accounts_are_judged_by_their_rows(client, db):
    import create_perf_users as seed
    from dataclasses import replace

    spec = replace(seed.SPECS[0], trades=60, days=30)
    for _ in range(2):                       # seeding again replaces the account's rows
        seed.seed_account(db, spec, days_ago(0).date(), log=lambda _line: None)
        db.rollback()
        user_id = db.query(User.id).filter(User.username == spec.username).scalar()
        db.rollback()
        assert verdict(user_id) == full_check(user_id)


# ── Which accounts new closes concern ───────────────────────────────────────

def test_affected_users_matches_each_condition_up_to_the_edges_of_the_window(db, make_user):
    bnb = asset(db, "BNB").id
    first, last = days_ago(20).date(), days_ago(10).date()
    # The closing time of a day is 00:00 of the next; 48 h either side count.
    midnight = days_ago(20).replace(hour=0, minute=0, second=0, microsecond=0)
    opens, closes = midnight - timedelta(days=1), midnight + timedelta(days=13)
    tick = timedelta(microseconds=1)

    def quoted(account, when):
        exchange_trade(db, account, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", when)

    def fee(account, when, **extra):
        exchange_trade(db, account, "BTCUSDT", "BTC", "USDT", "BUY", "1", "1", when,
                       **{"commission": D("0.01"), "commission_asset": "BNB", **extra})

    def moved(account, when, **extra):
        exchange_transfer(db, account, "BNB", extra.pop("direction", "deposit"), "1", when, **extra)

    expected = []
    for add in (quoted, fee, moved):
        for when, inside in ((opens, True), (closes, True), (opens - tick, False), (closes + tick, False)):
            account = make_user()
            add(account, when)
            if inside:
                expected.append(account.id)
    everything = make_user()                 # matches three ways and many times: listed once
    for add in (quoted, quoted, fee, moved):
        add(everything, opens + timedelta(days=3))
    withdrawn = make_user()
    moved(withdrawn, closes, direction="withdrawal")
    expected += [everything.id, withdrawn.id]
    inside = opens + timedelta(days=5)
    fee(make_user(), inside, commission=D("0"))
    fee(make_user(), inside, commission_asset="SOL")
    moved(make_user(), inside, usd_value=D("5"))
    moved(make_user(), inside, status="pending")
    make_user()                              # no history at all

    assert daily_closes.affected_users(db, bnb, first, last) == sorted(expected)
    assert daily_closes.affected_users(db, bnb, first, last, except_user=everything.id) == sorted(
        set(expected) - {everything.id})
    assert daily_closes.affected_users(db, asset(db, "ADA").id, first, last) == []


# ── The replay's input ──────────────────────────────────────────────────────

def test_trades_and_transfers_reach_the_replay_in_event_order(db, user):
    # Same instants on purpose: deposits, then trades, then withdrawals, then id.
    moments = [days_ago(9), days_ago(8), days_ago(8), days_ago(7)]
    exchange_transfer(db, user, "BTC", "withdrawal", "0.1", days_ago(10), fee=D("0.01"))
    for when in moments:
        exchange_transfer(db, user, "BTC", "withdrawal", "0.1", when)
        exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", when)
        exchange_transfer(db, user, "BTC", "deposit", "0.2", when, usd_value=D("20"))
    exchange_transfer(db, user, "ETH", "deposit", "1", days_ago(6))

    trades, rows = trade_import.load_replay_rows(db, user.id)

    assert len(trades) == 4 and len(rows) == 14
    assert rows == sorted(rows, key=trade_import._replay_order)
    assert [row["side"] for row in rows] == (
        ["WITHDRAWAL", "DEPOSIT", "BUY", "WITHDRAWAL"] + ["DEPOSIT"] * 2 + ["BUY"] * 2 + ["WITHDRAWAL"] * 2
        + ["DEPOSIT", "BUY", "WITHDRAWAL", "DEPOSIT"]
    )
    assert rows[0]["quantity"] == D("0.11")
    again, same = trade_import.load_replay_rows(db, user.id, loaded=(
        trades, valuation.load_transfer_events(db, user.id), dict(db.query(Asset.id, Asset.symbol).all())))
    assert same == rows
