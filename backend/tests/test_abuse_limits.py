"""One caller must not be able to slow down or cut off everybody else."""
import threading
import time

import pytest

from api import advisor, exports
from core.dependencies import _policy_in_flight
from core.errors import RateLimitError, safe_binance_text
from database.models import AuditLog, User
from services.binance import budget
from services.binance import client as binance_client
from services.ledger import holdings
from services.ledger.trades import clean_notes, parse_time
from services.scheduler import state

from tests.fake_binance import FakeBinance, binance_error
from tests.support import assert_error, days_ago, exchange_trade, manual_trade


class Market(FakeBinance):
    """Public market data that records what it was asked."""

    def __init__(self):
        super().__init__()
        self.asked = []

    def get_order_book(self, symbol, limit):
        self._called("get_order_book")
        self.asked.append(limit)
        return {"lastUpdateId": 1, "bids": [["10", "1"]] * limit, "asks": [["11", "1"]] * limit}

    def get_symbol_ticker(self, symbol):
        self._called("get_symbol_ticker")
        return {"symbol": symbol, "price": "10"}


@pytest.fixture
def market(monkeypatch):
    from api import market_data

    fake = Market()
    monkeypatch.setitem(binance_client._public_clients, binance_client.public_testnet(), fake)
    market_data._market_cache.clear()
    yield fake
    market_data._market_cache.clear()


@pytest.fixture
def early_in_the_minute():
    """Shares are per clock minute: do not start a count just before it ends."""
    left = 60 - time.time() % 60
    if left < 10:
        time.sleep(left + 0.1)


# ── Binance's allowance ─────────────────────────────────────────────────────

def test_order_books_of_any_depth_are_cut_from_the_same_answer(client, user, market):
    for limit in (5, 20, 99, 100):
        book = client.get(f"/api/market/orderbook/BTCUSDT?limit={limit}", headers=user.headers).json()
        assert len(book["bids"]) == len(book["asks"]) == limit
    assert market.asked == [100]


def test_one_caller_cannot_spend_the_allowance_of_the_others(
    client, user, other_user, guest_headers, market, monkeypatch, early_in_the_minute
):
    monkeypatch.setattr(budget, "USER_WEIGHT_PER_MINUTE", 6)
    monkeypatch.setattr(budget, "GUEST_WEIGHT_PER_MINUTE", 4)

    def price(headers):
        return client.get("/api/binance/prices/BTCUSDT", headers=headers)

    assert [price(user.headers).status_code for _ in range(3)] == [200] * 3
    refused = price(user.headers)
    assert_error(refused, 429, "RATE_LIMITED")
    assert 1 <= int(refused.headers["retry-after"]) <= 61
    assert [price(guest_headers).status_code for _ in range(3)] == [200, 200, 429]
    assert price(other_user.headers).status_code == 200
    assert market.count("get_symbol_ticker") == 6  # what was refused was never sent

    monkeypatch.setattr(budget, "API_WEIGHT_PER_MINUTE", 12)  # exactly what has been spent
    assert price(other_user.headers).status_code == 429


@pytest.mark.parametrize("status,code", [(418, -1003), (429, -1003)])
def test_when_binance_says_stop_nobody_calls_until_it_is_over(client, user, other_user, market, redis, status, code):
    market.fail("get_symbol_ticker", binance_error(code, "Way too much request weight used; IP banned", status=status))
    assert client.get("/api/binance/prices/BTCUSDT", headers=user.headers).status_code == 502
    market.recover()
    assert state.pause_remaining() > 60  # the scheduler stops too

    for path in ("/api/binance/prices/ETHUSDT", "/api/market/orderbook/BTCUSDT"):
        waiting = client.get(path, headers=other_user.headers)
        assert_error(waiting, 503, "BINANCE_BUSY")
        assert int(waiting.headers["retry-after"]) > 60
    assert market.calls == ["get_symbol_ticker"]

    redis.delete(state.PAUSE_KEY)
    assert client.get("/api/binance/prices/ETHUSDT", headers=other_user.headers).status_code == 200


def test_the_calls_on_a_users_own_account_are_counted_as_well(client, user, exchange, monkeypatch, early_in_the_minute):
    fake = exchange.connect(user, FakeBinance({"BTC": "1"}))
    monkeypatch.setattr(budget, "USER_WEIGHT_PER_MINUTE", budget.CONNECT_WEIGHT + 20)

    assert client.get("/api/binance/balances", headers=user.headers).status_code == 200
    sent = len(fake.calls)
    assert_error(client.get("/api/binance/balances", headers=user.headers), 429, "RATE_LIMITED")
    assert len(fake.calls) == sent


def test_a_long_run_waits_for_its_share_where_a_request_is_refused(monkeypatch, redis):
    now = [1_000_000 * 60.0 + 30]
    slept = []
    monkeypatch.setattr(budget, "USER_WEIGHT_PER_MINUTE", 100)
    monkeypatch.setattr(budget.time, "time", lambda: now[0])
    monkeypatch.setattr(budget.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(budget.time, "sleep", lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))

    budget.charge("7", 90)
    with pytest.raises(RateLimitError):
        budget.charge("7", 20)
    budget.charge("7", 20, patient=True)

    assert len(slept) == 1 and 30 <= slept[0] < 31
    with pytest.raises(RateLimitError):  # and what it took counts in the new minute
        budget.charge("7", 90)


def test_connecting_and_testing_keys_is_limited(client, user, exchange):
    exchange.connect(user, FakeBinance())
    tests = [client.post("/api/binance/test-connection", headers=user.headers).status_code for _ in range(7)]
    assert tests == [200] * 6 + [429]

    body = {"api_key": "k" * 40, "api_secret": "s" * 40, "testnet": True}
    attempts = [client.post("/api/binance/connect", headers=user.headers, json=body).status_code for _ in range(11)]
    assert attempts == [422] * 10 + [429]


# ── A stored key that has become dangerous ──────────────────────────────────

def test_a_stored_key_that_can_withdraw_now_is_deleted(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance({"BTC": "1"}))
    assert client.get("/api/binance/balances", headers=user.headers).status_code == 200
    fake.can_withdraw = True

    answer = client.post("/api/binance/test-connection", headers=user.headers).json()

    assert answer["error_code"] == "BINANCE_KEY_CAN_WITHDRAW" and "deleted" in answer["error"]
    db.rollback()
    row = db.query(User).filter(User.id == user.id).one()
    assert (row.encrypted_api_key, row.encrypted_api_secret, row.auto_sync_enabled) == (None, None, False)
    entry = db.query(AuditLog).filter(AuditLog.action_type == "binance_disconnect").one()
    assert entry.error_message == "BINANCE_KEY_CAN_WITHDRAW"
    assert_error(client.get("/api/binance/balances", headers=user.headers), 409, "BINANCE_NOT_CONNECTED")


@pytest.mark.parametrize("text,shown", [
    ("Invalid API-key, IP, or permissions for action, request ip: 203.0.113.9", "Invalid API-key, IP, or permissions for action"),
    ("Way too much request weight used; IP banned until 1", "Way too much request weight used; IP banned until 1"),
    ("IP(203.0.113.9) banned", "IP([address]) banned"),
    ("blocked: 2001:db8:1:2::9", "blocked: [address]"),
    ("Filter failure: LOT_SIZE at 12:30:45", "Filter failure: LOT_SIZE at 12:30:45"),
    (None, "no reason given"),
])
def test_binance_messages_are_shown_without_this_servers_address(text, shown):
    assert safe_binance_text(text) == shown


# ── Expensive input ─────────────────────────────────────────────────────────

def test_a_csv_with_thousands_of_columns_is_refused_at_once(client, user):
    text = ",".join(f"c{i}" for i in range(20_000)) + "\n" + ",".join("1" * 20_000)
    started = time.process_time()

    response = client.post("/api/trades/import/csv", headers={**user.headers, "Content-Type": "text/csv"}, content=text)

    assert_error(response, 422, "VALIDATION_ERROR")
    assert time.process_time() - started < 3


def test_repeated_csv_columns_are_still_named(client, user):
    response = client.post("/api/trades/import/csv", headers={**user.headers, "Content-Type": "text/csv"},
                           content="price,Price,side,side,quantity\n1,1,1,1,1")
    assert "repeats a column: price, side" in assert_error(response, 422)["message"]


def test_a_pdf_with_too_many_rows_points_to_the_csv(client, db, user, monkeypatch):
    monkeypatch.setattr(exports, "MAX_PDF_ROWS", 2)
    for _ in range(3):
        exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "10", days_ago(1))

    error = assert_error(client.get("/api/export/transactions?format=pdf", headers=user.headers), 422, "VALIDATION_ERROR")

    assert "CSV" in error["message"] and error["details"] == {"rows": 3, "max_rows": 2}
    assert client.get("/api/export/transactions?format=csv", headers=user.headers).status_code == 200


def test_long_references_in_a_pdf_cost_little_and_are_shortened():
    rows = [{"datetime": "2026-03-01", "reference": f"{i} " + "x y" * 80} for i in range(1000)]
    started = time.process_time()
    assert exports.render_pdf("Tax", ["datetime", "reference"], rows).startswith(b"%PDF")
    assert time.process_time() - started < 15
    assert exports._pdf_text("x" * 255) == "x" * 117 + "..." and exports._pdf_text(None) == ""


@pytest.mark.parametrize("text,lines", [
    ("short", ["short"]), ("two words", ["two", "words"]), ("abcdefghijkl", ["abcde", "fghij", "kl"]),
    ("a bcdefghi j", ["a", "bcdef", "ghi j"]),
])
def test_text_wraps_at_spaces_and_inside_words_that_are_too_long(text, lines):
    assert exports._wrap(text, 5, len) == lines


def test_writes_to_one_ledger_queue_without_holding_the_database(client, db, user, other_user, monkeypatch):
    lock = holdings.take_ledger_lock
    entered, go_on, inside, most = threading.Event(), threading.Event(), [], []

    def slow_lock(session, user_id):
        lock(session, user_id)
        inside.append(user_id)
        most.append(len(inside))
        entered.set()
        go_on.wait(10)
        inside.remove(user_id)

    from services.ledger import trades
    monkeypatch.setattr(trades, "take_ledger_lock", slow_lock)
    answers = []

    def write(n):
        answers.append(client.post("/api/trades/manual", headers=user.headers,
                                   json=manual_trade("BTCUSDT", "BUY", "1", str(100 + n), days_ago(3))).status_code)

    writers = [threading.Thread(target=write, args=(n,)) for n in range(4)]
    for writer in writers:
        writer.start()
    assert entered.wait(10)
    time.sleep(0.3)
    group = _policy_in_flight["ledger"]
    assert group.in_use(f"user:{user.id}") == 1 and group.waiting(f"user:{user.id}") == 3
    # Meanwhile reading works, for this user and for others.
    assert client.get("/api/trades/manual", headers=user.headers).status_code == 200
    assert client.get("/api/trades/manual", headers=other_user.headers).status_code == 200
    go_on.set()
    for writer in writers:
        writer.join(30)
    assert answers == [201] * 4 and max(most) == 1


# ── Input that used to be a server error ────────────────────────────────────

@pytest.mark.parametrize("moment", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"])
def test_a_date_at_the_end_of_time_is_invalid_not_an_error(client, user, moment):
    with pytest.raises(ValueError):
        parse_time(moment)
    trade = {**manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(1)), "executed_at": moment}
    assert_error(client.post("/api/trades/manual", headers=user.headers, json=trade), 422, "VALIDATION_ERROR")


def test_half_a_character_is_dropped_from_notes_and_refused_elsewhere(client, user):
    assert clean_notes("a\ud800b") == "ab"
    headers = {**user.headers, "Content-Type": "application/json"}
    response = client.post("/api/auth/login", headers=headers, content=b'{"username": "x\\ud800", "password": "y\\ud800"}')
    assert response.status_code in (401, 422), response.text


def test_json_nested_without_end_is_not_valid(client, user):
    response = client.post("/api/trades/import/csv", headers={**user.headers, "Content-Type": "application/json"},
                           content="[" * 200_000)
    assert_error(response, 422, "VALIDATION_ERROR")


def test_the_advisor_has_a_limit_for_all_users_together(client, user, other_user, monkeypatch):
    async def answer(**kwargs):
        return "ok"

    monkeypatch.setattr(type(advisor.gemini_client), "available", property(lambda self: True))
    monkeypatch.setattr(advisor.gemini_client, "generate", answer)
    monkeypatch.setattr(advisor, "ADVISOR_MAX_PER_DAY_ALL_USERS", 1)

    def ask(account):
        return client.post("/api/advisor/chat", headers=account.headers, json={"question": "How am I doing?"})

    assert ask(user).status_code == 200
    assert_error(ask(other_user), 429, "RATE_LIMITED")
