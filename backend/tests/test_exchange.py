"""A connected Binance account, against the in-memory exchange of
tests/fake_binance.py: connecting, the portfolio sync, the trade import, the
kill switch, and the per-account lock that keeps two runs from overlapping."""
from datetime import timedelta
from decimal import Decimal

import pytest

from database.models import AuditLog, Holding, ImportRun, Trade, Transfer, User
from services.binance import client as binance_client
from services.scheduler import locks

from tests.fake_binance import FakeBinance, binance_error
from tests.support import assert_error, assert_money, days_ago, post_trade

API_KEY = "a-real-looking-api-key-0001"
API_SECRET = "a-real-looking-api-secret-0001"


def connect(client, account, **overrides):
    body = {"api_key": API_KEY, "api_secret": API_SECRET, "testnet": False, **overrides}
    return client.post("/api/binance/connect", json=body, headers=account.headers)


def row(db, account) -> User:
    db.expire_all()
    return db.get(User, account.id)


def holdings(db, account) -> dict:
    """{asset: (quantity, cost)} of the account's non-empty holdings."""
    db.expire_all()
    rows = db.query(Holding).filter(Holding.user_id == account.id, Holding.total_quantity != 0).all()
    return {h.asset.symbol: (h.total_quantity, h.total_cost_usd) for h in rows}


def sync(client, account):
    return client.post("/api/portfolio/sync", headers=account.headers)


def import_trades(client, account, **params):
    return client.post("/api/trades/import", params=params, headers=account.headers)


# ── Connecting ──────────────────────────────────────────────────────────────

def test_connecting_stores_the_key_encrypted_and_shows_only_a_preview(client, db, user, exchange):
    exchange.accounts[API_KEY] = FakeBinance()

    response = connect(client, user)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["connected"] is True and body["testnet"] is False and body["can_withdraw"] is False
    assert body["withdrawal_check"] == "api_key_permissions"
    assert body["can_trade"] is False and body["warnings"] == []      # a read-only key
    stored = row(db, user)
    assert stored.encrypted_api_key and stored.encrypted_api_secret
    assert API_KEY not in stored.encrypted_api_key and API_SECRET not in stored.encrypted_api_secret
    assert API_KEY not in response.text and API_SECRET not in response.text

    shown = client.get("/api/binance/connection", headers=user.headers)

    assert shown.json()["connected"] is True and shown.json()["testnet"] is False
    assert API_KEY not in shown.text and shown.json()["api_key_preview"] != API_KEY
    audit = db.query(AuditLog).filter(AuditLog.action_type == "binance_connect").one()
    assert audit.success is True and API_KEY not in (audit.action_description or "")


def test_a_key_binance_does_not_know_is_refused_and_nothing_is_stored(client, db, user, exchange):
    response = connect(client, user)

    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert error["details"]["reason"] == "BINANCE_CREDENTIALS_REJECTED"
    assert row(db, user).encrypted_api_key is None
    assert client.get("/api/binance/connection", headers=user.headers).json()["connected"] is False
    assert db.query(AuditLog).filter(AuditLog.action_type == "binance_connect").one().success is False


@pytest.mark.parametrize("testnet", [False, True])
def test_a_key_that_can_withdraw_is_refused(client, db, user, exchange, testnet):
    exchange.accounts[API_KEY] = FakeBinance(can_withdraw=True)

    response = connect(client, user, testnet=testnet)

    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert error["details"]["reason"] == "BINANCE_KEY_CAN_WITHDRAW" and "withdraw" in error["message"]
    assert row(db, user).encrypted_api_key is None


@pytest.mark.parametrize("right,code", [
    ("enableSpotAndMarginTrading", "BINANCE_KEY_CAN_TRADE"), ("enableMargin", "BINANCE_KEY_CAN_TRADE"),
    ("enableFutures", "BINANCE_KEY_CAN_TRADE"), ("enableVanillaOptions", "BINANCE_KEY_CAN_TRADE"),
    ("enableFixApiTrade", "BINANCE_KEY_CAN_TRADE"), ("enablePortfolioMarginTrading", "BINANCE_KEY_CAN_TRADE"),
    ("enableInternalTransfer", "BINANCE_KEY_CAN_TRANSFER"), ("permitsUniversalTransfer", "BINANCE_KEY_CAN_TRANSFER"),
])
def test_a_key_that_can_do_more_than_read_is_accepted_with_a_warning(client, db, user, exchange, right, code):
    fake = exchange.accounts[API_KEY] = FakeBinance()
    fake.key_rights = {right: True}

    body = connect(client, user).json()

    assert body["connected"] is True and row(db, user).encrypted_api_key
    assert [warning["code"] for warning in body["warnings"]] == [code]
    assert body["can_trade"] is (code == "BINANCE_KEY_CAN_TRADE")
    audit = db.query(AuditLog).filter(AuditLog.action_type == "binance_connect").one()
    assert code in audit.action_description

    # Repeated wherever the connection is checked, until the key is changed at Binance.
    assert client.get("/api/binance/test", headers=user.headers).json()["status"]["warnings"] == body["warnings"]
    checked = client.post("/api/binance/test-connection", headers=user.headers).json()
    assert checked["connected"] is True and checked["warnings"] == body["warnings"]
    fake.key_rights = {}
    checked = client.post("/api/binance/test-connection", headers=user.headers).json()
    assert checked["warnings"] == [] and checked["permissions"]["can_trade"] is False


def test_every_reason_is_named_and_a_testnet_key_is_not_warned_about(client, user, exchange):
    fake = exchange.accounts[API_KEY] = FakeBinance()
    fake.key_rights = {"enableFutures": True, "enableInternalTransfer": True}

    both = connect(client, user).json()["warnings"]
    assert [warning["code"] for warning in both] == ["BINANCE_KEY_CAN_TRADE", "BINANCE_KEY_CAN_TRANSFER"]
    assert "read-only" in both[0]["message"]
    # The testnet cannot say what a key may do, and has no real money.
    assert connect(client, user, testnet=True).json()["warnings"] == []


def test_a_key_that_cannot_read_is_refused(client, db, user, exchange):
    exchange.accounts[API_KEY] = FakeBinance(can_read=False)

    error = assert_error(connect(client, user), 422, "VALIDATION_ERROR")

    assert error["details"]["reason"] == "BINANCE_KEY_CANNOT_READ"
    assert row(db, user).encrypted_api_key is None


def test_a_key_whose_permissions_cannot_be_checked_is_refused(client, db, user, exchange):
    fake = exchange.accounts[API_KEY] = FakeBinance()
    fake.fail("get_account_api_permissions", binance_error(-1000, "unknown error", status=500))

    error = assert_error(connect(client, user), 422, "VALIDATION_ERROR")

    assert error["details"]["reason"] == "BINANCE_KEY_PERMISSIONS_UNKNOWN"
    assert row(db, user).encrypted_api_key is None


@pytest.mark.parametrize("body", [
    {"api_key": "short", "api_secret": API_SECRET},
    {"api_key": API_KEY, "api_secret": "short"},
    {"api_key": API_KEY},
    {"api_key": "k" * 257, "api_secret": API_SECRET},
])
def test_malformed_credentials_never_reach_binance(client, db, user, exchange, body):
    fake = exchange.accounts[API_KEY] = FakeBinance()

    assert_error(client.post("/api/binance/connect", json=body, headers=user.headers), 422, "VALIDATION_ERROR")

    assert fake.calls == [] and row(db, user).encrypted_api_key is None


def test_disconnecting_removes_the_key_and_keeps_the_history(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(3))
    assert sync(client, user).status_code == 200
    assert import_trades(client, user).status_code == 200

    response = client.delete("/api/binance/connection", headers=user.headers)

    assert response.status_code == 200
    assert response.json() == {"success": True, "connected": False, "was_connected": True}
    stored = row(db, user)
    assert stored.encrypted_api_key is None and stored.encrypted_api_secret is None
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 1
    assert holdings(db, user) == {"BTC": (Decimal("1"), Decimal("100"))}
    assert_error(sync(client, user), 409, "BINANCE_NOT_CONNECTED")
    again = client.delete("/api/binance/connection", headers=user.headers)
    assert again.json()["was_connected"] is False


def test_an_account_without_a_key_cannot_sync_or_import(client, db, user, exchange):
    assert_error(sync(client, user), 409, "BINANCE_NOT_CONNECTED")
    assert_error(import_trades(client, user), 409, "BINANCE_NOT_CONNECTED")
    assert row(db, user).last_sync_status == "failed"


# ── Portfolio sync ──────────────────────────────────────────────────────────

def test_sync_sets_the_holdings_to_the_exchange_balances(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(
        balances={"BTC": "1.5", "USDT": ("100", "50"), "XYZ": "7", "DUST": "0"},
        prices={"BTCUSDT": "20000", "ETHUSDT": "1000"},
    ))

    response = sync(client, user)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True and body["total_assets"] == 3  # the empty DUST balance is not an asset
    assert body["unpriced_assets"] == ["XYZ"]
    assert body["sync_results"]["created_assets"] == 3
    assert_money(body["sync_results"]["total_value_usd"], "30150")  # 1.5 x 20000 + 150 USDT
    assert holdings(db, user) == {
        "BTC": (Decimal("1.5"), Decimal("30000")),   # first seen: taken as bought at the market price
        "USDT": (Decimal("150"), Decimal("150")),
        "XYZ": (Decimal("7"), Decimal("0")),         # no price: no cost is invented
    }
    locked = db.query(Holding).filter(Holding.user_id == user.id, Holding.locked_quantity != 0).one()
    assert locked.asset.symbol == "USDT" and locked.locked_quantity == Decimal("50")
    stored = row(db, user)
    assert stored.last_sync_status == "success" and stored.last_sync_at is not None
    assert stored.sync_error_message is None
    assert fake.count("get_account") >= 1 and fake.count("get_all_tickers") == 1


def test_a_later_sync_follows_the_balances_and_keeps_the_cost_basis_coherent(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(
        balances={"BTC": "2", "ETH": "10", "SOL": "5"}, prices={"BTCUSDT": "100", "ETHUSDT": "10", "SOLUSDT": "4"},
    ))
    assert sync(client, user).status_code == 200
    assert holdings(db, user) == {
        "BTC": (Decimal("2"), Decimal("200")), "ETH": (Decimal("10"), Decimal("100")),
        "SOL": (Decimal("5"), Decimal("20")),
    }

    # BTC halves, ETH grows while its price has doubled, SOL has left the account.
    fake.balances = {"BTC": "1", "ETH": "15"}
    fake.prices = {"BTCUSDT": "500", "ETHUSDT": "20"}
    body = sync(client, user).json()

    assert body["sync_results"]["updated_assets"] == 2 and body["sync_results"]["zeroed_assets"] == 1
    assert holdings(db, user) == {
        "BTC": (Decimal("1"), Decimal("100")),    # what left took its share of the cost
        "ETH": (Decimal("15"), Decimal("200")),   # the extra 5 came in at today's 20
    }
    sol = db.query(Holding).filter(Holding.user_id == user.id, Holding.total_quantity == 0).one()
    assert sol.total_cost_usd == Decimal("0")


def test_sync_prices_an_asset_without_a_usd_market_through_btc(client, db, user, exchange):
    exchange.connect(user, FakeBinance(
        balances={"ALT": "100"}, prices={"ALTBTC": "0.001", "BTCUSDT": "50000"},
    ))

    assert sync(client, user).status_code == 200

    assert holdings(db, user) == {"ALT": (Decimal("100"), Decimal("5000"))}  # 100 x 0.001 BTC x 50000


def test_sync_also_stores_new_deposits_and_withdrawals(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    fake.add_deposit("d1", "BTC", "1", days_ago(40))
    fake.add_withdrawal("w1", "USDT", "25", days_ago(10), fee="1")

    body = sync(client, user).json()

    assert body["transfers"]["status"] == "success" and body["transfers"]["imported"] == 2
    stored = {t.external_id: t for t in db.query(Transfer).filter(Transfer.user_id == user.id)}
    assert set(stored) == {"d1", "w1"} and stored["w1"].fee == Decimal("1")
    assert all(t.source == "binance" for t in stored.values())
    # The next sync finds them already stored.
    assert sync(client, user).json()["transfers"]["imported"] == 0
    assert db.query(Transfer).filter(Transfer.user_id == user.id).count() == 2


def test_sync_counts_the_funding_wallet_where_p2p_purchases_arrive(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance({"USDT": ("100", "5"), "BTC": "1"}, {"BTCUSDT": "20000"}), testnet=False)
    fake.funding = {
        "USDT": {"free": "40", "locked": "3", "freeze": "2", "withdrawing": "1"},
        "ETH": {"free": "2"}, "SOL": {"free": "0"},
    }

    body = sync(client, user).json()

    held = holdings(db, user)
    assert {symbol: quantity for symbol, (quantity, _cost) in held.items()} == {"USDT": 151, "BTC": 1, "ETH": 2}
    assert body["wallets_unavailable"] == []


def test_sync_without_the_right_to_read_the_funding_wallet_says_so(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance({"USDT": "100"}), testnet=False)
    fake.fail("funding_wallet", binance_error(-2015, "Invalid API-key, IP, or permissions for action."))

    response = sync(client, user)

    assert response.status_code == 200 and response.json()["wallets_unavailable"] == ["funding"]
    assert holdings(db, user)["USDT"][0] == 100


def test_a_funding_wallet_that_does_not_answer_fails_the_sync_and_keeps_the_holdings(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance({"USDT": "100"}), testnet=False)
    fake.funding = {"USDT": {"free": "50"}}
    assert sync(client, user).status_code == 200
    fake.fail("funding_wallet", binance_error(-1001, "Internal error", status=500))

    assert sync(client, user).status_code >= 500

    assert holdings(db, user)["USDT"][0] == 150


def test_a_failed_sync_is_an_error_and_is_recorded(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    assert sync(client, user).status_code == 200
    fake.fail("get_all_tickers", binance_error(-1001, "Internal error; unable to process your request."))

    response = sync(client, user)

    error = assert_error(response, 502, "EXTERNAL_API_ERROR")
    assert error["details"]["binance_code"] == -1001
    stored = row(db, user)
    assert stored.last_sync_status == "failed" and "Binance API error" in stored.sync_error_message
    assert holdings(db, user) == {"BTC": (Decimal("1"), Decimal("100"))}  # untouched
    audit = db.query(AuditLog).filter(AuditLog.action_type == "portfolio_sync", AuditLog.success.is_(False)).one()
    assert audit.user_id == user.id

    fake.recover()
    assert sync(client, user).status_code == 200
    assert row(db, user).last_sync_status == "success"


def test_a_key_revoked_at_binance_is_reported_as_rejected(client, db, user, exchange):
    exchange.connect(user, FakeBinance(balances={"BTC": "1"}))
    exchange.accounts.clear()  # Binance no longer knows the key

    response = sync(client, user)

    assert_error(response, 409, "BINANCE_CREDENTIALS_REJECTED")
    assert row(db, user).last_sync_status == "failed"


def test_the_validated_connection_is_reused_between_requests(client, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))

    assert sync(client, user).status_code == 200
    assert sync(client, user).status_code == 200
    assert import_trades(client, user).status_code == 200

    assert fake.count("ping") == 1  # connected (and its key checked) once


# ── Trade import ────────────────────────────────────────────────────────────

def test_import_stores_the_fills_and_works_out_realized_pnl(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "0.6"}, prices={"BTCUSDT": "150"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))
    fake.add_trade("BTCUSDT", "SELL", "0.4", "150", days_ago(2), fee="0.06")
    fake.add_trade("BTCUSDT", "BUY", "3", "90", days_ago(200))  # before the window asked for

    response = import_trades(client, user, days_back=30)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success" and body["total_trades_found"] == 2
    assert body["import_results"] == {
        "imported_new": 2, "updated_existing": 0, "skipped_duplicates": 0, "total_processed": 2,
    }
    assert body["processed_symbols"] == ["BTCUSDT"] and body["failed_symbols"] == []
    buy, sell = db.query(Trade).filter(Trade.user_id == user.id).order_by(Trade.executed_at).all()
    assert (buy.side, buy.quantity, buy.price, buy.import_source) == ("BUY", Decimal("1"), Decimal("100"), "binance_api")
    assert buy.executed_at == days_ago(5) and buy.realized_pnl_usd is None
    assert (sell.side, sell.quantity, sell.commission, sell.commission_asset) == (
        "SELL", Decimal("0.4"), Decimal("0.06"), "USDT")
    assert sell.realized_pnl_usd == Decimal("20")  # 0.4 x (150 - 100)
    run = db.query(ImportRun).filter(ImportRun.user_id == user.id, ImportRun.kind == "trades").one()
    assert (run.status, run.source, run.imported_count) == ("success", "binance_api", 2)


def test_importing_again_duplicates_nothing(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "150"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))
    assert import_trades(client, user).json()["import_results"]["imported_new"] == 1

    fake.add_trade("BTCUSDT", "SELL", "1", "130", days_ago(1))
    body = import_trades(client, user).json()

    assert body["import_results"] == {
        "imported_new": 1, "updated_existing": 0, "skipped_duplicates": 1, "total_processed": 2,
    }
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 2


def test_imported_trades_are_read_only_in_the_ledger(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "150"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))
    assert import_trades(client, user).status_code == 200
    trade = db.query(Trade).filter(Trade.user_id == user.id).one()

    assert_error(client.delete(f"/api/trades/manual/{trade.id}", headers=user.headers), 409, "IMPORTED_RECORD_READ_ONLY")
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 1


def test_import_of_one_symbol_and_of_an_unknown_one(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1", "ETH": "1"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))
    fake.add_trade("ETHUSDT", "BUY", "1", "10", days_ago(5))

    one = import_trades(client, user, symbol="ethusdt")
    unknown = import_trades(client, user, symbol="NOPEUSDT")

    assert one.json()["processed_symbols"] == ["ETHUSDT"] and one.json()["symbols_checked"] == 1
    assert_error(unknown, 422, "VALIDATION_ERROR")
    assert [t.symbol for t in db.query(Trade).filter(Trade.user_id == user.id)] == ["ETHUSDT"]


def test_one_symbol_failing_leaves_a_partial_import(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1", "ETH": "1"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))
    real = fake.get_my_trades

    def flaky(symbol, **params):
        if symbol == "ETHUSDT":
            raise binance_error(-1001, "Internal error")
        return real(symbol=symbol, **params)

    fake.get_my_trades = flaky

    body = import_trades(client, user).json()

    assert body["status"] == "partial" and body["import_results"]["imported_new"] == 1
    assert [f["symbol"] for f in body["failed_symbols"]] == ["ETHUSDT"]
    assert body["failed_symbols"][0]["binance_code"] == -1001


def test_binance_failing_for_every_symbol_is_an_upstream_error(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}))
    fake.fail("get_my_trades", binance_error(-1001, "Internal error"))

    response = import_trades(client, user)

    assert_error(response, 502, "EXTERNAL_API_ERROR")
    assert db.query(Trade).count() == 0
    run = db.query(ImportRun).filter(ImportRun.user_id == user.id, ImportRun.kind == "trades").one()
    assert run.status == "failed"


# ── The kill switch ─────────────────────────────────────────────────────────

def test_the_emergency_switch_stops_every_exchange_call(client, db, user, admin, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    assert client.post("/api/binance/emergency-disable", headers=admin.headers).status_code == 200

    for response in (sync(client, user), import_trades(client, user), connect(client, user)):
        assert_error(response, 503, "BINANCE_EMERGENCY_DISABLED")
    assert fake.calls == []
    assert holdings(db, user) == {}

    assert client.post("/api/binance/emergency-enable", headers=admin.headers).status_code == 200
    assert sync(client, user).status_code == 200


# ── One run per account at a time ───────────────────────────────────────────

def test_a_sync_or_import_is_refused_while_another_run_holds_the_account(client, db, redis, user, other_user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    exchange.connect(other_user, FakeBinance(balances={"ETH": "2"}, prices={"ETHUSDT": "10"}))
    token = locks.acquire_user_sync_lock(user.id, "scheduler")
    assert token

    for response in (sync(client, user), import_trades(client, user)):
        error = assert_error(response, 409, "SYNC_IN_PROGRESS")
        assert error["details"] == {"held_by": "scheduler"}
        assert "automatic sync is running" in error["message"]
    assert fake.calls == [] and holdings(db, user) == {}
    assert row(db, user).last_sync_status != "failed"  # nothing ran, so nothing failed
    status = client.get("/api/sync/auto", headers=user.headers).json()["auto_sync"]
    assert status["sync_in_progress"] is True and status["sync_in_progress_by"] == "scheduler"

    # The lock is per account.
    assert sync(client, other_user).status_code == 200

    locks.release_user_sync_lock(user.id, token)
    assert sync(client, user).status_code == 200
    assert holdings(db, user) == {"BTC": (Decimal("1"), Decimal("100"))}


def test_the_lock_is_given_back_after_a_run_whatever_its_outcome(client, redis, user, exchange):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    key = locks.lock_key(user.id)

    assert sync(client, user).status_code == 200
    assert redis.exists(key) == 0 and redis.exists(f"sync_lock:{user.id}") == 0

    fake.fail("get_account", binance_error(-1001, "Internal error"))
    assert sync(client, user).status_code == 502
    assert import_trades(client, user).status_code >= 400
    assert redis.exists(key) == 0 and redis.exists(f"sync_lock:{user.id}") == 0
    assert locks.user_sync_lock_owner(user.id) is None


def test_the_lock_belongs_to_whoever_took_it(redis, user):
    first = locks.acquire_user_sync_lock(user.id, "manual")
    assert first and first.startswith("manual:")
    assert locks.acquire_user_sync_lock(user.id, "scheduler") is None  # held
    assert locks.user_sync_lock_owner(user.id) == "manual"
    assert 0 < redis.ttl(locks.lock_key(user.id)) <= locks.LOCK_TTL_SECONDS

    locks.release_user_sync_lock(user.id, "scheduler:not-the-holder")
    assert locks.user_sync_lock_owner(user.id) == "manual"  # somebody else's token releases nothing
    assert locks.renew_user_sync_lock(user.id, "scheduler:not-the-holder") is False

    redis.expire(locks.lock_key(user.id), 5)
    assert locks.renew_user_sync_lock(user.id, first, 120) is True
    assert redis.ttl(locks.lock_key(user.id)) > 5

    locks.release_user_sync_lock(user.id, first)
    assert locks.user_sync_lock_owner(user.id) is None
    second = locks.acquire_user_sync_lock(user.id, "scheduler")
    assert second and second != first


def test_a_holder_that_died_does_not_block_the_account_for_ever(redis, user):
    assert locks.acquire_user_sync_lock(user.id, "scheduler", ttl_seconds=30)
    assert redis.ttl(locks.lock_key(user.id)) <= 30  # the lock expires by itself

    redis.delete(locks.lock_key(user.id))  # ... as it does when the time is up

    assert locks.acquire_user_sync_lock(user.id, "manual")


# ── Two accounts, two exchanges ─────────────────────────────────────────────

def test_each_account_syncs_and_imports_from_its_own_exchange_account(client, db, user, other_user, exchange):
    mine = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100", "ETHUSDT": "10"}))
    theirs = exchange.connect(other_user, FakeBinance(balances={"ETH": "5"}, prices={"BTCUSDT": "100", "ETHUSDT": "10"}))
    mine.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(3))
    theirs.add_trade("ETHUSDT", "BUY", "5", "10", days_ago(3))
    theirs.add_deposit("d1", "ETH", "5", days_ago(4))

    assert sync(client, user).status_code == 200
    assert import_trades(client, user).status_code == 200
    assert theirs.calls == []  # my requests never touched their exchange account

    assert sync(client, other_user).status_code == 200
    assert import_trades(client, other_user).status_code == 200

    assert holdings(db, user) == {"BTC": (Decimal("1"), Decimal("100"))}
    assert holdings(db, other_user) == {"ETH": (Decimal("5"), Decimal("50"))}
    assert [t.symbol for t in db.query(Trade).filter(Trade.user_id == user.id)] == ["BTCUSDT"]
    assert [t.symbol for t in db.query(Trade).filter(Trade.user_id == other_user.id)] == ["ETHUSDT"]
    assert db.query(Transfer).filter(Transfer.user_id == user.id).count() == 0
    assert db.query(Transfer).filter(Transfer.user_id == other_user.id).count() == 1


def test_a_manual_trade_no_longer_rebuilds_holdings_once_the_account_is_synced(client, db, user, exchange):
    exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    assert sync(client, user).status_code == 200

    body = post_trade(client, user, "ETHUSDT", "BUY", "3", "10", days_ago(1))

    assert body["holdings"]["mode"] == "exchange" and body["holdings"]["updated"] is False
    assert holdings(db, user) == {"BTC": (Decimal("1"), Decimal("100"))}  # the exchange stays the source
