"""How the read endpoints avoid repeating work, and what must not change because of it.

  * one computation per user and data version: concurrent requests that find
    nothing cached share it (`core.cache.single_flight`), and a dead Redis or a
    slow or failing first request never blocks or misleads the others;
  * one read of the trade history and one price lookup per request
    (`valuation.AccountHistory`);
  * trade-derived results are kept for minutes only when no price in them can
    still change by itself (`valuation.UNSETTLED_TTL_SECONDS`);
  * /trades/analysis and /trades/fees are cached per user, data version and
    whitelisted window, and a write is visible at once;
  * a response body is encoded once, strictly: a value that is not JSON is an
    error, never a silently converted number.
"""
import json
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event

import api.portfolio as portfolio_api
import api.trade_import as trade_import
import services.analytics.irr as irr
import services.analytics.valuation as valuation
from api.trade_import import history_usd_rate
from core import cache
from core.errors import RateLimitError
from database.connection import SessionLocal, engine
from services.analytics.valuation import AccountHistory, QuoteConverter, load_account_pnl, load_positions
from services.ledger.holdings import replay_positions

from tests.support import (
    assert_error, assert_money, days_ago, exchange_trade, exchange_transfer, holding, post_trade, price_point,
    set_price, utc_now,
)

LONG, SHORT = 300, 30


def get(client, account, path):
    response = client.get(path, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def cache_keys(redis, name: str) -> list:
    return [key for key in redis.scan_iter(match=f"{cache.PREFIX}u:*") if f":{name}" in key]


def ttl_of(redis, name: str) -> int:
    (key,) = cache_keys(redis, name)
    return redis.ttl(key)


def in_threads(*calls) -> list:
    """Run the calls at the same time, one thread each; their results in order."""
    barrier = threading.Barrier(len(calls))
    results = [None] * len(calls)

    def run(index, call):
        barrier.wait(10)
        try:
            results[index] = call()
        except BaseException as e:  # handed back to the test
            results[index] = e

    threads = [threading.Thread(target=run, args=(i, call)) for i, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads)
    return results


@pytest.fixture
def count_calls(monkeypatch):
    """count_calls(module, name, delay) -> a list that grows with every call."""
    def _count(module, name, delay=0.0):
        calls, original = [], getattr(module, name)

        def counted(*args, **kwargs):
            calls.append(name)
            time.sleep(delay)
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, counted)
        return calls

    return _count


@pytest.fixture
def redis_down(monkeypatch):
    def unavailable(_operation):
        raise cache._RedisUnavailable("redis is down")

    return lambda: monkeypatch.setattr(cache.redis_client, "_run", unavailable)


@pytest.fixture
def statements():
    """Every SQL statement the application sends while the test runs."""
    seen = []

    def record(_connection, _cursor, statement, *_rest):
        seen.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", record)
    yield seen
    event.remove(engine, "before_cursor_execute", record)


@pytest.fixture
def bnb_account(db, make_user):
    """BTC bought for dollars, SOL bought and partly sold for BNB (300 USD at the time)."""
    account = make_user()
    for symbol, price in (("BTC", "60000"), ("BNB", "400"), ("SOL", "150")):
        set_price(db, symbol, price)
    price_point(db, "BNB", "300", days_ago(40))
    exchange_trade(db, account, "BNBUSDT", "BNB", "USDT", "BUY", "10", "250", days_ago(50))
    exchange_trade(db, account, "BTCUSDT", "BTC", "USDT", "BUY", "0.1", "50000", days_ago(45),
                   commission=Decimal("0.01"), commission_asset="BNB")
    exchange_trade(db, account, "SOLBNB", "SOL", "BNB", "BUY", "10", "0.4", days_ago(40))
    exchange_trade(db, account, "SOLBNB", "SOL", "BNB", "SELL", "4", "0.5", days_ago(40, hour=13))
    # BNB: 10 - 0.01 - 4 + 2
    for symbol, quantity, cost in (("BTC", "0.1", "50000"), ("SOL", "6", "120"), ("BNB", "7.99", "250")):
        holding(db, account, symbol, quantity, cost)
    return account


# ── Single flight ───────────────────────────────────────────────────────────

def cached_answer(key, compute, wait_seconds=cache.SINGLE_FLIGHT_WAIT_SECONDS):
    """The documented pattern."""
    value = cache.cache_get(key)
    if value is None:
        with cache.single_flight(key, wait_seconds):
            value = cache.cache_get(key)
            if value is None:
                value = compute()
                cache.cache_set(key, value, 60)
    return value


def test_concurrent_misses_compute_once():
    computed = []

    def compute():
        computed.append(1)
        time.sleep(0.2)
        return {"n": len(computed)}

    results = in_threads(*[lambda: cached_answer("probe:flight", compute)] * 6)

    assert results == [{"n": 1}] * 6
    assert len(computed) == 1
    assert cache._flights == {}


def test_different_keys_do_not_wait_for_each_other():
    inside = threading.Barrier(2)  # passes only when both computations run at once

    def compute():
        inside.wait(5)
        return 1

    assert in_threads(*[lambda key=key: cached_answer(key, compute) for key in ("probe:a", "probe:b")]) == [1, 1]


def test_with_redis_down_every_request_computes_its_own_answer(redis_down):
    redis_down()
    computed = []

    def compute():
        computed.append(1)
        time.sleep(0.05)
        return threading.get_ident()

    results = in_threads(*[lambda: cached_answer("probe:down", compute)] * 4)

    # Never handed another thread's result: without the cache there is no
    # telling whether that one was read before or after a write.
    assert len(set(results)) == 4 and len(computed) == 4


def test_the_wait_is_bounded():
    entered, release = threading.Event(), threading.Event()

    def slow():
        with cache.single_flight("probe:slow") as first:
            assert first
            entered.set()
            release.wait(10)

    thread = threading.Thread(target=slow)
    thread.start()
    try:
        assert entered.wait(5)
        started = time.monotonic()
        assert cached_answer("probe:slow", lambda: "own", wait_seconds=0.1) == "own"
        assert 0.05 < time.monotonic() - started < 5
    finally:
        release.set()
        thread.join(5)


def test_a_failed_computation_releases_the_waiters():
    attempts = []

    def compute():
        attempts.append(1)
        if len(attempts) == 1:
            time.sleep(0.2)
            raise ValueError("the first one fails")
        return "ok"

    results = in_threads(*[lambda: cached_answer("probe:fail", compute)] * 3)

    assert sorted(str(r) for r in results) == ["ok", "ok", "the first one fails"]
    assert cache._flights == {}


def test_a_dashboard_load_replays_and_totals_the_history_once(bnb_account, count_calls):
    replays = count_calls(trade_import, "replay_realized_pnl", 0.05)
    totals = count_calls(valuation, "invested_capital", 0.05)
    flows = count_calls(irr, "_compute_trade_flows", 0.05)

    def growth():
        with SessionLocal() as db:
            account = load_account_pnl(db, bnb_account.id)
            return irr.portfolio_growth(
                account.trades, account.positions, account.converter, transfers=account.transfers
            )["period_return_percent"]

    def total():
        with SessionLocal() as db:
            return load_account_pnl(db, bnb_account.id).capital.total

    def value():
        with SessionLocal() as db:
            return sum(p.value for p in load_positions(db, bnb_account.id))

    results = in_threads(growth, growth, total, total, value, value)

    # BNB 10 x 250, BTC 0.1 x 50000, SOL 10 x 0.4 BNB x 300
    assert results[2:4] == [Decimal("8700")] * 2
    # BTC 0.1 x 60000, SOL 6 x 150, BNB 7.99 x 400
    assert results[4:] == [Decimal("10096")] * 2
    assert results[0] is not None and results[0] == results[1]
    assert (len(replays), len(totals), len(flows)) == (1, 1, 1)


# ── One read per request ────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "/api/portfolio/kpis", "/api/portfolio/money", "/api/pnl/details", "/api/pnl/comprehensive?days=0", "/api/pnl/SOL",
])
def test_a_request_that_finds_nothing_cached_reads_the_trades_once(client, bnb_account, statements, monkeypatch, path):
    created, original = [], valuation.HistoricPrices

    def counted(*args, **kwargs):
        created.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(valuation, "HistoricPrices", counted)
    monkeypatch.setattr(trade_import, "HistoricPrices", counted)

    get(client, bnb_account, path)

    assert len([s for s in statements if "FROM trades" in s]) == 1
    assert len([s for s in statements if "FROM transfers" in s]) == 1
    assert len(created) == 1


def test_the_shared_history_replays_exactly_as_the_ledger_does(db, bnb_account):
    exchange_transfer(db, bnb_account, "SOL", "deposit", "3", days_ago(40, hour=15))        # valued through no price: unknown
    exchange_transfer(db, bnb_account, "BNB", "deposit", "1.5", days_ago(40, hour=16))      # at the stored 300
    exchange_transfer(db, bnb_account, "BTC", "withdrawal", "0.01", days_ago(30), fee=Decimal("0.0001"))
    exchange_trade(db, bnb_account, "SOLBNB", "SOL", "BNB", "BUY", "2", "0.3", days_ago(200))  # no price then

    ledger = replay_positions(db, bnb_account.id)
    sol = db.query(valuation.Asset.id).filter(valuation.Asset.symbol == "SOL").scalar()

    assert ledger["SOL"][0] == 6 and ledger["SOL"][2] == 5
    for asset_id in (None, sol):
        history = AccountHistory(db, bnb_account.id, asset_id)
        assert repr(history.replay()) == repr(ledger)  # digits and exponents, not only values
        assert history.trades() == valuation.load_trades(db, bnb_account.id, asset_id)
        assert history.transfers() == valuation.load_transfer_events(db, bnb_account.id, asset_id)
        assert (history.converter.current_price_fallbacks, history.converter.unsettled_prices) == (0, 0)


def test_the_converter_and_the_replay_rate_agree(db, bnb_account):
    converter, recorded = QuoteConverter(db), history_usd_rate(db)
    for symbol in ("BNB", "USDT", "SOL", "NOPE"):
        for moment in (days_ago(40), days_ago(300), utc_now()):
            assert converter.history_rate(symbol, moment) == recorded(symbol, moment)


def test_a_dollar_rate_keeps_the_amounts_exponent(db, bnb_account):
    converter = QuoteConverter(db)
    dollars, coins = [t for t in valuation.load_trades(db, bnb_account.id) if t.symbol in ("BTCUSDT", "SOLBNB")][:2]

    for _ in range(2):  # looked up, then remembered
        assert str(converter.quote_usd(dollars)) == str(dollars.quote_quantity * Decimal("1")) == "5000.00000000"
        assert converter.quote_usd(coins) == Decimal("4") * Decimal("300")


def test_a_remembered_price_is_still_counted_on_every_use(db, bnb_account):
    converter = QuoteConverter(db)
    bnb = converter.asset_id("BNB")

    for uses in (1, 2, 3):
        assert converter.asset_usd_price(bnb, utc_now().replace(minute=0)) == Decimal("400")
        assert (converter.current_price_fallbacks, converter.unsettled_prices) == (uses, uses)


# ── How long a trade-derived result is kept ─────────────────────────────────

NAMES = ("trade_totals", "irr_flows")


def test_results_that_can_no_longer_change_are_kept_for_minutes(client, bnb_account, redis):
    get(client, bnb_account, "/api/portfolio/kpis")

    for name in NAMES:
        assert SHORT < ttl_of(redis, name) <= LONG


def test_a_recent_moment_priced_from_a_tick_is_kept_briefly(client, db, bnb_account, redis):
    # 47 hours ago with a tick two hours before it: a later tick can still be nearer.
    moment = utc_now() - timedelta(hours=47)
    price_point(db, "BNB", "310", moment - timedelta(hours=2))
    exchange_trade(db, bnb_account, "SOLBNB", "SOL", "BNB", "BUY", "1", "0.4", moment)

    before = get(client, bnb_account, "/api/portfolio/kpis")["kpis"]["spent_on_coins_usd"]

    assert_money(before, "8824")  # 8700 + 0.4 x 310
    assert 0 < ttl_of(redis, "trade_totals") <= SHORT

    # That is the case the short expiry is for: the figure moves with no write
    # by the user, and so with no new data version.
    version = cache.user_version(bnb_account.id)
    price_point(db, "BNB", "320", moment + timedelta(minutes=5))
    redis.delete(*cache_keys(redis, "trade_totals"), *cache_keys(redis, "portfolio_kpis"))
    after = get(client, bnb_account, "/api/portfolio/kpis")["kpis"]["spent_on_coins_usd"]

    assert_money(after, "8828")  # 8700 + 0.4 x 320
    assert cache.user_version(bnb_account.id) == version


def test_the_same_moment_is_settled_once_it_is_48_hours_old(client, db, bnb_account, redis):
    moment = utc_now() - timedelta(hours=49)
    price_point(db, "BNB", "310", moment - timedelta(hours=2))
    exchange_trade(db, bnb_account, "SOLBNB", "SOL", "BNB", "BUY", "1", "0.4", moment)

    get(client, bnb_account, "/api/portfolio/kpis")

    assert SHORT < ttl_of(redis, "trade_totals") <= LONG


def test_a_recent_sale_does_not_shorten_totals_that_never_value_it(client, db, bnb_account, redis):
    # What was spent on coins counts buys and deposits, money in only what the balance does
    # not cover; the realized figure is stored on the sale.
    moment = utc_now() - timedelta(hours=5)
    price_point(db, "BNB", "310", moment)
    exchange_trade(db, bnb_account, "SOLBNB", "SOL", "BNB", "SELL", "1", "0.4", moment)

    get(client, bnb_account, "/api/pnl/details")

    assert SHORT < ttl_of(redis, "trade_totals") <= LONG


def test_an_unknown_price_is_kept_briefly_however_old(client, db, bnb_account, redis):
    exchange_trade(db, bnb_account, "SOLBNB", "SOL", "BNB", "BUY", "1", "0.4", days_ago(300))

    kpis = get(client, bnb_account, "/api/portfolio/kpis")["kpis"]

    assert kpis["non_usd_trades_excluded"] == 1
    assert 0 < ttl_of(redis, "trade_totals") <= SHORT


def test_a_value_taken_from_the_current_price_is_not_kept(client, db, bnb_account, redis):
    exchange_trade(db, bnb_account, "SOLBNB", "SOL", "BNB", "BUY", "1", "0.4", utc_now() - timedelta(minutes=5))

    assert_money(get(client, bnb_account, "/api/portfolio/kpis")["kpis"]["spent_on_coins_usd"], "8860")
    assert cache_keys(redis, "trade_totals") == []


# ── /trades/analysis and /trades/fees ───────────────────────────────────────

def test_analysis_and_fees_are_cached_until_the_next_write(client, db, user, count_calls):
    set_price(db, "BTC", "60000")
    analyses, reports = count_calls(trade_import, "_trade_analysis"), count_calls(trade_import, "_fee_report")
    post_trade(client, user, "BTCUSDT", "BUY", "0.1", "50000", days_ago(5), fee="1", fee_asset="USDT")

    for _ in range(2):
        analysis = get(client, user, "/api/trades/analysis")["analysis"]
        fees = get(client, user, "/api/trades/fees")["fees"]
        assert analysis["total_trades"] == 1
        assert_money(analysis["total_volume"], "5000")
        assert_money(fees["total_usd"], "1")
    assert (len(analyses), len(reports)) == (1, 1)

    post_trade(client, user, "BTCUSDT", "SELL", "0.1", "55000", days_ago(4), fee="2", fee_asset="USDT")

    analysis = get(client, user, "/api/trades/analysis")["analysis"]
    assert analysis["total_trades"] == 2 and analysis["sell_trades"] == 1
    assert_money(analysis["total_volume"], "10500")
    assert_money(analysis["win_rate"]["total_realized_pnl_usd"], "500")
    assert_money(get(client, user, "/api/trades/fees")["fees"]["total_usd"], "3")
    assert (len(analyses), len(reports)) == (2, 2)


def test_only_whitelisted_windows_make_cache_entries(client, user, redis):
    for path in ("/api/trades/analysis?days=30&symbol=BTC", "/api/trades/analysis?days=31",
                 "/api/trades/fees?days=31", "/api/trades/fees?days=3650"):
        get(client, user, path)
    assert cache_keys(redis, "trade_") == []

    for path in ("/api/trades/analysis?days=90", "/api/trades/fees?days=90"):
        get(client, user, path)
    assert sorted(key.split(":", 5)[-1] for key in cache_keys(redis, "trade_")) == [
        "trade_analysis:90", "trade_fees:90",
    ]


@pytest.mark.parametrize("path", ["/api/trades/analysis", "/api/trades/fees"])
def test_a_refused_admission_is_a_429_not_a_failed_analysis(client, user, monkeypatch, path):
    def full(*_args, **_kwargs):
        raise RateLimitError("Too many concurrent analytics requests.", retry_after=1)

    monkeypatch.setattr(portfolio_api._COMPUTE_GATE, "slot", full)

    response = client.get(path, headers=user.headers)

    assert_error(response, 429, "RATE_LIMITED")
    assert response.headers["Retry-After"] == "1"


# ── Encoded once, strictly ──────────────────────────────────────────────────

@pytest.mark.parametrize("value, error", [
    (Decimal("1.10"), TypeError), (datetime(2026, 1, 1), TypeError), ({1, 2}, TypeError), (object(), TypeError),
    (float("nan"), ValueError), (float("inf"), ValueError),
])
@pytest.mark.parametrize("cacheable", [True, False])
def test_a_value_that_is_not_json_fails_loudly_and_is_not_cached(db, redis, value, error, cacheable):
    def payload():
        return portfolio_api.user_payload(db, 7, "probe", (), lambda: {"rows": [{"x": value}]}, cacheable=cacheable)

    for _ in range(2):  # the failure is not remembered as an answer either
        with pytest.raises(error):
            payload()
    assert cache_keys(redis, "probe") == []
    assert portfolio_api._in_flight == {}
    assert portfolio_api._COMPUTE_GATE.snapshot() == {"running": 0, "waiting": 0, "in_flight": 0}


def test_the_cached_body_is_the_body_that_was_sent(db, redis):
    body = {"text": "naïve ₿ \"quoted\"", "money": "0.10000000", "n": 1, "f": 0.1, "none": None, "list": [True, []]}
    calls = []

    def compute():
        calls.append(1)
        return body

    first, second = (portfolio_api.user_payload(db, 7, "probe", (), compute) for _ in range(2))

    assert len(calls) == 1
    # What starlette's JSONResponse sends for the same content, byte for byte.
    expected = portfolio_api.JSONResponse(content=body)
    for payload in (first, second):
        response = portfolio_api.json_response(payload)
        assert response.body == expected.body
        assert response.headers["content-type"] == expected.headers["content-type"] == "application/json"
        assert payload.data == body
    (key,) = cache_keys(redis, "probe")
    assert json.loads(redis.get(key)) == body


def test_holdings_are_listed_in_a_fixed_order(client, db, user):
    """By when each was created, whatever order the rows lie in on disk. An
    UPDATE moves a row (and every price tick is one), so an unordered query
    returns a different list from one refresh to the next."""
    from sqlalchemy import text

    symbols = ["SOL", "BTC", "ETH", "ADA"]
    for symbol in ["ADA", "ETH", "SOL", "BTC"]:  # asset ids in another order than the holdings
        set_price(db, symbol, "10")
    for symbol in symbols:
        holding(db, user, symbol, "2", "5")

    for moved in symbols[:3]:
        for statement in (
            "UPDATE holdings SET locked_quantity = locked_quantity WHERE asset_id = (SELECT id FROM assets WHERE symbol = :s)",
            "UPDATE current_prices SET price_usd = price_usd WHERE asset_id = (SELECT id FROM assets WHERE symbol = :s)",
        ):
            db.execute(text(statement), {"s": moved})
        db.commit()
        cache.bump_user_version(user.id)

        listed = get(client, user, "/api/portfolio/summary")["portfolio_summary"]["holdings"]
        assert [h["asset_symbol"] for h in listed] == symbols
        assert [h["asset_symbol"] for h in get(client, user, "/api/pnl/unrealized")["holdings"]] == symbols
