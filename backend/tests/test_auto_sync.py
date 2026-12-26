"""Automatic sync: the scheduling rules, the per-user run state, the request
weight budget, the scheduler itself (run against the in-memory exchange of
tests/fake_binance.py) and the user's switch, GET/PUT /api/sync/auto."""
import asyncio
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.errors import APIError, ExternalAPIError, ValidationError
from database.models import AuditLog, Holding, ImportRun, Trade, User
from services.binance import client as binance_client
from services.binance import daily_closes
from services.scheduler import auto_sync, config, locks, rules, state, throttle
from services.scheduler.auto_sync import AutoSyncScheduler
from services.scheduler.state import AutoSyncState
from services.scheduler.throttle import JobAborted, JobContext, MeteredClient, WeightBudget

from tests.fake_binance import FakeBinance, binance_error
from tests.support import assert_error, days_ago, utc_now

URL = "/api/sync/auto"


def row(db, account) -> User:
    db.expire_all()
    return db.get(User, account.id)


def set_user(db, account, **columns) -> None:
    db.query(User).filter(User.id == account.id).update(columns)
    db.commit()


# ── Rules: who is eligible, when a user is due ──────────────────────────────

def candidate(**overrides):
    values = dict(
        id=1, is_active=True, is_verified=True, auto_sync_enabled=True, encrypted_api_key="k",
        encrypted_api_secret="s", email="someone@example.com",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_a_connected_verified_user_with_the_switch_on_is_eligible():
    assert rules.is_eligible(candidate()) is True


@pytest.mark.parametrize("overrides", [
    {"is_active": False},
    {"is_verified": False},
    {"auto_sync_enabled": False},
    {"auto_sync_enabled": None},
    {"encrypted_api_key": None},
    {"encrypted_api_secret": ""},
    {"email": "Demo@VaultX.local"},  # the shared demo account, whatever its case
])
def test_who_is_not_eligible(overrides):
    assert rules.is_eligible(candidate(**overrides)) is False


def test_the_stored_interval_is_kept_within_bounds():
    assert config.effective_interval_minutes(45) == 45
    assert config.effective_interval_minutes(None) == config.DEFAULT_INTERVAL_MINUTES
    assert config.effective_interval_minutes(0) == config.DEFAULT_INTERVAL_MINUTES
    assert config.effective_interval_minutes("soon") == config.DEFAULT_INTERVAL_MINUTES
    assert config.effective_interval_minutes(1) == config.MIN_INTERVAL_MINUTES
    assert config.effective_interval_minutes(10 ** 9) == config.MAX_INTERVAL_MINUTES


def test_the_next_run_is_one_interval_later_plus_a_stable_spread():
    last = datetime(2026, 6, 1, 12, 0, 0)

    due = rules.due_at(7, last, 60)

    assert last + timedelta(minutes=60) <= due <= last + timedelta(minutes=66)  # at most 10% late
    assert rules.due_at(7, last, 60) == due  # the same on every scheduler instance
    spreads = {rules.jitter_seconds(user_id, last, 60) for user_id in range(1, 40)}
    assert len(spreads) > 30 and all(0 <= s <= 360 for s in spreads)  # users do not come due together
    assert all(rules.jitter_seconds(u, last, 1440) <= 300 for u in range(1, 40))  # never more than 5 minutes
    assert rules.due_at(7, None, 60) is None  # never synced: due straight away


def test_a_user_is_due_after_the_interval_and_not_during_a_backoff():
    now = datetime(2026, 6, 1, 12, 0, 0)
    now_ts = 1_780_000_000.0
    fresh = AutoSyncState()

    assert rules.is_due(7, None, 60, fresh, now, now_ts) is True
    assert rules.is_due(7, now - timedelta(minutes=30), 60, fresh, now, now_ts) is False
    assert rules.is_due(7, now - timedelta(minutes=67), 60, fresh, now, now_ts) is True
    # A stored interval under the floor is treated as the floor.
    assert rules.is_due(7, now - timedelta(minutes=5), 1, fresh, now, now_ts) is False

    backing_off = AutoSyncState(next_attempt_at=now_ts + 60)
    assert rules.is_due(7, None, 60, backing_off, now, now_ts) is False
    assert rules.is_due(7, now - timedelta(hours=5), 60, backing_off, now, now_ts) is False
    assert rules.is_due(7, None, 60, AutoSyncState(next_attempt_at=now_ts - 1), now, now_ts) is True


def test_next_run_at_is_the_later_of_schedule_and_backoff():
    last = datetime(2026, 6, 1, 12, 0, 0)
    scheduled = rules.due_at(7, last, 60)
    later = (scheduled + timedelta(hours=3)).replace(microsecond=0)
    later_ts = (later - datetime(1970, 1, 1)).total_seconds()

    assert rules.next_run_at(7, last, 60, AutoSyncState()) == scheduled
    assert rules.next_run_at(7, last, 60, AutoSyncState(next_attempt_at=later_ts)) == later
    assert rules.next_run_at(7, last, 60, AutoSyncState(next_attempt_at=1.0)) == scheduled  # backoff long over
    assert rules.next_run_at(7, None, 60, AutoSyncState()) is None
    assert rules.next_run_at(7, None, 60, AutoSyncState(next_attempt_at=later_ts)) == later


class _Fixed:
    """A random source that always answers the middle of the range."""

    def uniform(self, low, high):
        return (low + high) / 2


def test_backoff_doubles_from_the_base_up_to_the_cap():
    minutes = [rules.backoff_seconds(n, _Fixed()) / 60 for n in range(1, 10)]

    base, cap = config.BACKOFF_BASE_MINUTES, config.BACKOFF_MAX_MINUTES
    assert minutes == pytest.approx([min(base * 2 ** n, cap) for n in range(9)])
    assert minutes[0] == pytest.approx(5) and minutes[-1] == pytest.approx(360)  # the shipped settings
    assert rules.backoff_seconds(0, _Fixed()) == rules.backoff_seconds(1, _Fixed())
    assert rules.backoff_seconds(10 ** 6, _Fixed()) / 60 == pytest.approx(cap)  # no overflow


def test_backoff_is_spread_by_fifteen_percent():
    delays = {rules.backoff_seconds(3) for _ in range(200)}

    middle = config.BACKOFF_BASE_MINUTES * 4 * 60
    assert len(delays) > 100
    assert middle * 0.85 <= min(delays) and max(delays) <= middle * 1.15


def test_how_far_back_an_automatic_import_looks():
    now = 1_780_000_000.0
    day = 86_400

    assert rules.import_days_back(None, now) == config.IMPORT_MAX_DAYS_BACK
    assert rules.import_days_back(now - 60, now) == 2            # a day of overlap on top
    assert rules.import_days_back(now - 3 * day, now) == 4
    assert rules.import_days_back(now - 400 * day, now) == config.IMPORT_MAX_DAYS_BACK
    assert rules.import_days_back(now + 500, now) == 1           # a clock that jumped back


@pytest.mark.parametrize("error, kind", [
    (locks.UserSyncBusyError("manual"), "busy"),
    (binance_client.BinanceUnavailableError(error_code="BINANCE_EMERGENCY_DISABLED"), "paused"),
    (binance_client.BinanceUnavailableError(error_code="BINANCE_MAINTENANCE"), "paused"),
    (binance_client.CredentialStoreUnavailableError(), "paused"),
    (ExternalAPIError("Binance API error", {"binance_code": -1003}), "rate_limited"),
    (ExternalAPIError("import failed", {"failed_symbols": [{"symbol": "BTCUSDT", "binance_code": -1015}]}), "rate_limited"),
    (ExternalAPIError("import failed", {"skipped_symbols": [{"symbol": "X", "reason": "rate_limited"}]}), "rate_limited"),
    (binance_client.BinanceCredentialsRejectedError(), "auth"),
    (binance_client.BinanceNotConnectedError(), "auth"),
    (binance_client.BinanceKeyPermissionError("can withdraw"), "auth"),
    (ExternalAPIError("Binance API error", {"binance_code": -2015}), "auth"),
    (binance_client.BinanceUnavailableError("Could not reach Binance."), "transient"),
    (ExternalAPIError("Binance API error", {"binance_code": -1001}), "transient"),
    (ValidationError("bad"), "transient"),
    (RuntimeError("boom"), "transient"),
])
def test_what_kind_of_failure_an_error_is(error, kind):
    assert rules.classify_error(error) == kind


def test_import_gaps_and_error_text():
    assert rules.import_gaps({"failed_symbols": [], "skipped_symbols": []}) == (0, False)
    assert rules.import_gaps({"failed_symbols": [{"symbol": "A", "binance_code": -1001}]}) == (1, False)
    assert rules.import_gaps({"failed_symbols": [{"symbol": "A", "binance_code": -1003}]}) == (1, True)
    assert rules.import_gaps({"skipped_symbols": [{"symbol": "A", "reason": "not_listed_on_exchange"}]}) == (0, False)
    assert rules.import_gaps(None) == (0, False)

    assert rules.error_text(APIError("Binance said no")) == "Binance said no"
    hidden = rules.error_text(RuntimeError("SELECT * FROM users WHERE password = 'x'"))
    assert hidden == "Unexpected error (RuntimeError)"


# ── Run state ───────────────────────────────────────────────────────────────

def test_failures_are_counted_and_a_success_clears_them(redis):
    assert state.read_state(5) == AutoSyncState()

    first = state.record_failure(5, error="timeout", error_code="X", stage="connect", auth=False,
                                 retry_in_seconds=300, now=1000.0)
    second = state.record_failure(5, error="refused", error_code="BINANCE_CREDENTIALS_REJECTED",
                                  stage="portfolio_sync", auth=True, retry_in_seconds=600, now=2000.0)

    assert (first.consecutive_failures, first.auth_failures, first.next_attempt_at) == (1, 0, 1300.0)
    assert (second.consecutive_failures, second.auth_failures, second.next_attempt_at) == (2, 1, 2600.0)
    assert (second.last_result, second.last_stage, second.last_error) == ("failed", "portfolio_sync", "refused")
    assert state.read_state(5) == second
    assert 0 < redis.ttl(state.state_key(5)) <= state.STATE_TTL_SECONDS

    after = state.record_success(5, import_complete=True, now=3000.0)

    assert (after.consecutive_failures, after.auth_failures) == (0, 0)
    assert after.next_attempt_at is None and after.last_error is None and after.last_stage is None
    assert (after.last_result, after.last_success_at, after.last_import_ok_at) == ("success", 3000.0, 3000.0)


def test_an_import_with_gaps_does_not_move_the_import_marker(redis):
    state.record_success(5, import_complete=True, now=1000.0)

    partial = state.record_success(5, import_complete=False, partial=True, note="2 symbol(s) failed", now=2000.0)

    assert partial.last_import_ok_at == 1000.0  # the next run covers the gap again
    assert (partial.last_result, partial.last_note, partial.last_success_at) == ("partial", "2 symbol(s) failed", 2000.0)
    assert state.record_success(5, import_complete=True, now=3000.0).last_note is None


def test_switching_auto_sync_back_on_forgets_failures_but_not_the_import_marker(redis):
    state.record_success(5, import_complete=True, now=1000.0)
    state.record_failure(5, error="refused", error_code="X", stage="connect", auth=True, retry_in_seconds=60)
    state.record_disabled(5, state.DISABLED_AUTH_FAILURES, now=2000.0)
    disabled = state.read_state(5)
    assert disabled.disabled_reason == "auth_failures" and disabled.disabled_at == 2000.0
    assert disabled.next_attempt_at is None

    state.reset_failures(5)

    after = state.read_state(5)
    assert (after.consecutive_failures, after.auth_failures, after.disabled_reason) == (0, 0, None)
    assert after.last_import_ok_at == 1000.0

    state.clear_state(5)
    assert state.read_state(5) == AutoSyncState()


def test_state_is_per_user_and_survives_garbage(redis):
    state.record_failure(5, error="x", error_code=None, stage="connect", auth=False, retry_in_seconds=1)
    redis.hset(state.state_key(6), mapping={"consecutive_failures": "many", "auth_failures": "-3", "bogus": "1"})

    states = state.read_states([5, 6, 7])

    assert states[5].consecutive_failures == 1
    assert states[6] == AutoSyncState()  # unreadable numbers are ignored, negatives floored
    assert states[7] == AutoSyncState()
    assert state.read_states([]) == {}


def test_the_global_pause_only_ever_gets_longer(redis):
    assert state.pause_remaining() == 0

    state.pause_all(120, "rate_limited")
    assert 118 < state.pause_remaining() <= 120
    state.pause_all(10, "exchange_weight")  # a shorter one does not cut it short
    assert state.pause_remaining() > 118
    state.pause_all(300)
    assert 298 < state.pause_remaining() <= 300
    assert 0 < redis.ttl(state.PAUSE_KEY) <= 301  # and it ends by itself


def test_without_redis_the_state_reads_blank_and_writes_say_so(monkeypatch):
    monkeypatch.setattr(state, "raw_redis", lambda: None)

    assert state.read_state(5) == AutoSyncState()
    assert state.scheduler_alive() is None and state.write_heartbeat(30) is False
    with pytest.raises(state.StateStoreUnavailable):
        state.read_states([5])
    with pytest.raises(state.StateStoreUnavailable):
        state.record_success(5, import_complete=True)
    with pytest.raises(state.StateStoreUnavailable):
        state.pause_remaining()
    state.reset_failures(5)  # these two never raise
    state.clear_state(5)


# ── The request-weight budget ───────────────────────────────────────────────

def job_for(user_id=1, stop=None, progress=None) -> JobContext:
    return JobContext(user_id, stop or threading.Event(), progress)


def weight_used(redis) -> int:
    return sum(int(redis.get(key)) for key in redis.scan_iter(throttle.WEIGHT_KEY_PREFIX + "*"))


def test_each_call_is_charged_to_the_shared_minute(redis):
    budget, ticks = WeightBudget(per_minute=100), []
    job = job_for(progress=lambda: ticks.append(1))

    budget.acquire(20, job)
    budget.acquire(30, job)

    assert (job.calls, job.weight) == (2, 50) and len(ticks) == 2
    assert weight_used(redis) == 50
    # One counter per minute, each gone two minutes later.
    assert all(0 < redis.ttl(key) <= 120 for key in redis.scan_iter(throttle.WEIGHT_KEY_PREFIX + "*"))
    # A second scheduler instance draws on the same allowance.
    WeightBudget(per_minute=100).acquire(10, job_for(2))
    assert weight_used(redis) == 60


def test_a_spent_budget_makes_the_call_wait_and_a_shutdown_ends_the_wait(redis):
    budget = WeightBudget(per_minute=40)
    stop = threading.Event()
    job = job_for(stop=stop)
    budget.acquire(30, job)
    threading.Timer(0.2, stop.set).start()
    started = time.monotonic()

    with pytest.raises(JobAborted) as aborted:
        budget.acquire(20, job)  # 50 > 40: would have to wait for the next minute

    assert aborted.value.reason == "stopping"
    assert 0.15 < time.monotonic() - started < 5
    assert (job.calls, job.weight) == (1, 30)  # the refused call was not charged
    assert weight_used(redis) in (30, 0)       # (0 if the minute happened to roll over meanwhile)


def test_a_call_heavier_than_the_whole_budget_is_still_possible(redis):
    budget, job = WeightBudget(per_minute=20), job_for()

    budget.acquire(500, job)

    assert job.weight == 20 and weight_used(redis) == 20


def test_no_call_is_made_while_binance_asked_for_a_pause(redis):
    budget, job = WeightBudget(per_minute=100), job_for()
    state.pause_all(60)

    with pytest.raises(JobAborted) as aborted:
        budget.acquire(1, job)

    assert aborted.value.reason == "rate_limited" and job.abort_reason == "rate_limited"
    assert weight_used(redis) == 0
    with pytest.raises(JobAborted):  # and the run stays stopped
        job.check()


def test_the_emergency_switch_stops_a_run_at_its_next_call(redis):
    budget, job = WeightBudget(per_minute=100), job_for()
    binance_client.set_emergency_disabled(True)

    with pytest.raises(JobAborted) as aborted:
        budget.acquire(1, job)

    assert aborted.value.reason == "paused" and weight_used(redis) == 0


def test_without_redis_nothing_is_called(monkeypatch):
    monkeypatch.setattr(throttle, "raw_redis", lambda: None)

    with pytest.raises(JobAborted) as aborted:
        WeightBudget(per_minute=100).acquire(1, job_for())

    assert aborted.value.reason == "store_unavailable"


def test_job_aborted_is_not_an_ordinary_exception():
    # The import loop swallows Exception per symbol; a stop must pass through it.
    assert not issubclass(JobAborted, Exception) and issubclass(JobAborted, BaseException)


def test_the_metered_client_charges_every_call_by_its_weight(redis):
    fake = FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"})
    fake.some_setting = "plain value"
    fake.brand_new_endpoint = lambda: "ok"
    job = job_for()
    client = MeteredClient(fake, WeightBudget(per_minute=1000), job)

    assert client.get_account()["balances"][0]["asset"] == "BTC"
    assert client.get_all_tickers() == [{"symbol": "BTCUSDT", "price": "100"}]
    assert client.get_my_trades(symbol="BTCUSDT", limit=1) == []
    assert client.brand_new_endpoint() == "ok"       # an unknown method is charged on the high side
    assert client.some_setting == "plain value"      # attributes pass through, free of charge
    assert client.wrapped is fake

    expected = (throttle.METHOD_WEIGHTS["get_account"] + throttle.METHOD_WEIGHTS["get_all_tickers"]
                + throttle.METHOD_WEIGHTS["get_my_trades"] + throttle.DEFAULT_WEIGHT)
    assert (job.calls, job.weight) == (4, expected) and weight_used(redis) == expected


def test_a_rate_limit_answer_pauses_every_scheduler(redis):
    fake = FakeBinance()
    fake.fail("get_account", binance_error(-1003, "Too many requests", status=429, headers={"Retry-After": "45"}))
    job = job_for()
    client = MeteredClient(fake, WeightBudget(per_minute=1000), job)

    with pytest.raises(Exception) as raised:
        client.get_account()

    assert raised.value.code == -1003  # the caller still sees Binance's error
    assert job.rate_limited is True
    assert 43 < state.pause_remaining() <= 45
    with pytest.raises(JobAborted):
        client.get_all_tickers()  # nothing more goes out
    assert fake.count("get_all_tickers") == 0


def test_an_ip_ban_pauses_for_longer_and_other_errors_do_not_pause(redis):
    fake = FakeBinance()
    client = MeteredClient(fake, WeightBudget(per_minute=1000), job_for())

    fake.fail("get_account", binance_error(-1001, "Internal error", status=500))
    with pytest.raises(Exception):
        client.get_account()
    assert state.pause_remaining() == 0

    fake.fail("get_account", binance_error(-1003, "banned", status=418))
    with pytest.raises(Exception):
        client.get_account()
    assert state.pause_remaining() > config.RATE_LIMIT_PAUSE_SECONDS * 3 - 2


def test_the_scheduler_backs_off_when_binance_reports_the_ip_nearly_spent(redis):
    fake = FakeBinance()
    client = MeteredClient(fake, WeightBudget(per_minute=1000), job_for())

    fake.response = SimpleNamespace(headers={"x-mbx-used-weight-1m": str(config.EXCHANGE_WEIGHT_CEILING - 1)})
    client.get_account()
    assert state.pause_remaining() == 0

    fake.response = SimpleNamespace(headers={"x-mbx-used-weight-1m": str(config.EXCHANGE_WEIGHT_CEILING)})
    client.get_account()
    assert 0 < state.pause_remaining() <= 62  # until the minute rolls over


# ── The scheduler, against the fake exchange ────────────────────────────────

@pytest.fixture
def steady(monkeypatch):
    """Take the randomness out: every spread is its lower bound (so the start
    gap between users is 50 ms and a backoff is exactly 85% of its nominal)."""
    monkeypatch.setattr(auto_sync.random, "uniform", lambda low, high: low)
    monkeypatch.setattr(config, "CONCURRENCY", 1)


def drive(action, budget=None):
    """Run `action(scheduler)` on a prepared scheduler, as its own process would."""
    async def main():
        scheduler = AutoSyncScheduler(budget=budget or WeightBudget(per_minute=100_000))
        scheduler.prepare()
        try:
            return await action(scheduler)
        finally:
            binance_client.set_connection_wrapper(None)

    return asyncio.run(main())


def tick():
    return drive(lambda scheduler: scheduler.tick())


def holdings(db, account) -> dict:
    db.expire_all()
    rows = db.query(Holding).filter(Holding.user_id == account.id, Holding.total_quantity != 0).all()
    return {h.asset.symbol: h.total_quantity for h in rows}


def backoff_over(account) -> None:
    state.set_next_attempt(account.id, time.time() - 1)


def test_a_due_user_is_synced_and_their_trades_imported(client, db, redis, user, exchange, steady, candles):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "0.6"}, prices={"BTCUSDT": "150"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))
    fake.add_trade("BTCUSDT", "SELL", "0.4", "150", days_ago(2))
    fake.add_deposit("d1", "BTC", "1", days_ago(6))
    before = utc_now()

    summary = tick()

    assert summary == {"due": 1, "not_started": 0, "synced": 1}
    assert holdings(db, user) == {"BTC": Decimal("0.6")}
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 2
    stored = row(db, user)
    assert stored.last_sync_status == "success" and stored.last_sync_at >= before - timedelta(seconds=1)
    run = db.query(ImportRun).filter(ImportRun.user_id == user.id, ImportRun.kind == "trades").one()
    assert (run.status, run.source, run.imported_count) == ("success", "binance_api", 2)
    after = state.read_state(user.id)
    assert (after.last_result, after.consecutive_failures, after.next_attempt_at) == ("success", 0, None)
    assert after.last_import_ok_at is not None
    assert locks.user_sync_lock_owner(user.id) is None  # the lock was given back

    # Every call after the connection was opened went through the weight budget,
    # and so did the public daily-candle requests for the deposit's missing
    # closes (BTC has no stored price here: one request per dollar market tried).
    connecting = ["ping", "get_account", "get_account_api_permissions"]
    assert fake.calls[:3] == connecting
    charged = sum(throttle.METHOD_WEIGHTS[name] for name in fake.calls[3:])
    assert [call["symbol"] for call in candles.calls] == ["BTCUSDT", "BTCBUSD", "BTCUSDC"]
    charged += daily_closes.KLINE_WEIGHT * len(candles.calls)
    assert weight_used(redis) == throttle.CONNECT_WEIGHT + charged

    calls = len(fake.calls)
    assert tick() == {"due": 0}  # synced a moment ago: not due again
    assert len(fake.calls) == calls


def test_the_run_holds_the_accounts_lock_as_the_scheduler(client, db, user, exchange, steady):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    seen = []
    real = fake.get_all_tickers

    def watched():
        seen.append(locks.user_sync_lock_owner(user.id))
        return real()

    fake.get_all_tickers = watched

    assert tick()["synced"] == 1

    assert seen == ["scheduler"]
    assert locks.user_sync_lock_owner(user.id) is None


def test_an_account_a_manual_run_is_working_on_is_left_alone(client, db, user, exchange, steady):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    token = locks.acquire_user_sync_lock(user.id, "manual")

    summary = tick()

    assert summary == {"due": 1, "not_started": 0, "locked": 1}
    assert fake.calls == [] and holdings(db, user) == {}
    assert locks.user_sync_lock_owner(user.id) == "manual"  # and its lock is not taken from it
    assert state.read_state(user.id) == AutoSyncState()     # nothing is counted against the user
    locks.release_user_sync_lock(user.id, token)

    assert tick()["synced"] == 1


def test_only_eligible_users_are_picked_up(db, make_user, exchange, steady):
    switched_off = make_user()
    unverified = make_user()
    disabled = make_user()
    demo = make_user(email="demo@vaultx.local", username="demo")
    for account in (switched_off, unverified, disabled, demo):
        exchange.connect(account, FakeBinance(balances={"BTC": "1"}))
    set_user(db, switched_off, auto_sync_enabled=False)
    set_user(db, unverified, is_verified=False)
    set_user(db, disabled, is_active=False)
    make_user()  # never connected an exchange account

    assert AutoSyncScheduler.select_due_users() == []
    assert tick() == {"due": 0}
    assert all(fake.calls == [] for fake in exchange.accounts.values())


def test_users_come_due_by_their_own_interval_most_overdue_first(db, make_user, exchange):
    now = utc_now()
    accounts = {name: make_user() for name in ("never", "long_ago", "recent", "short_interval", "overdue")}
    for account in accounts.values():
        exchange.connect(account, FakeBinance())
    set_user(db, accounts["long_ago"], last_sync_at=now - timedelta(hours=30), sync_interval_minutes=60)
    set_user(db, accounts["recent"], last_sync_at=now - timedelta(minutes=30), sync_interval_minutes=60)
    # Asks for every minute; the floor of 15 applies.
    set_user(db, accounts["short_interval"], last_sync_at=now - timedelta(minutes=10), sync_interval_minutes=1)
    set_user(db, accounts["overdue"], last_sync_at=now - timedelta(hours=3), sync_interval_minutes=120)

    due = AutoSyncScheduler.select_due_users()

    assert due == [accounts["never"].id, accounts["long_ago"].id, accounts["overdue"].id]
    assert AutoSyncScheduler.select_due_users(limit=1) == [accounts["never"].id]

    state.set_next_attempt(accounts["never"].id, time.time() + 600)  # backing off after a failure
    assert AutoSyncScheduler.select_due_users() == [accounts["long_ago"].id, accounts["overdue"].id]


def test_a_failed_run_backs_off_longer_each_time_until_one_succeeds(client, db, user, exchange, steady):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    fake.fail("get_all_tickers", binance_error(-1001, "Internal error"))
    base = config.BACKOFF_BASE_MINUTES * 60 * 0.85  # `steady` pins the spread at its lower bound

    started = time.time()
    assert tick() == {"due": 1, "not_started": 0, "failed": 1}

    first = state.read_state(user.id)
    assert (first.consecutive_failures, first.auth_failures, first.last_stage) == (1, 0, "portfolio_sync")
    assert first.last_error_code == "EXTERNAL_API_ERROR" and first.last_result == "failed"
    assert first.next_attempt_at == pytest.approx(started + base, abs=10)
    stored = row(db, user)
    assert stored.last_sync_status == "failed" and stored.auto_sync_enabled is True
    assert stored.sync_error_message.startswith("Automatic sync failed (portfolio sync)")

    calls = len(fake.calls)
    assert tick() == {"due": 0}  # backing off: Binance is not asked again
    assert len(fake.calls) == calls

    backoff_over(user)
    started = time.time()
    assert tick()["failed"] == 1
    second = state.read_state(user.id)
    assert second.consecutive_failures == 2
    assert second.next_attempt_at == pytest.approx(started + 2 * base, abs=10)
    # Only the first failure of a streak is written to the audit log.
    assert db.query(AuditLog).filter(AuditLog.action_type == "auto_sync", AuditLog.user_id == user.id).count() == 1

    fake.recover()
    backoff_over(user)
    assert tick()["synced"] == 1
    recovered = state.read_state(user.id)
    assert (recovered.consecutive_failures, recovered.next_attempt_at, recovered.last_error) == (0, None, None)
    assert row(db, user).last_sync_status == "success"


def test_a_key_that_keeps_being_refused_switches_auto_sync_off(client, db, user, exchange, steady):
    exchange.connect(user, FakeBinance(balances={"BTC": "1"}))
    exchange.accounts.clear()  # the key was revoked at Binance
    assert config.MAX_AUTH_FAILURES == 3

    outcomes = []
    for _ in range(3):
        backoff_over(user)
        outcomes.append(tick())

    assert [set(o) - {"due", "not_started"} for o in outcomes] == [{"failed"}, {"failed"}, {"disabled"}]
    stored = row(db, user)
    assert stored.auto_sync_enabled is False and stored.last_sync_status == "failed"
    assert "turned off" in stored.sync_error_message and "3 times" in stored.sync_error_message
    after = state.read_state(user.id)
    assert (after.auth_failures, after.disabled_reason, after.last_stage) == (3, "auth_failures", "connect")
    assert after.last_error_code == "BINANCE_CREDENTIALS_REJECTED"
    audit = db.query(AuditLog).filter(AuditLog.action_type == "auto_sync_disabled").one()
    assert audit.user_id == user.id and audit.success is False
    backoff_over(user)
    assert tick() == {"due": 0}  # no longer picked up

    shown = client.get(URL, headers=user.headers).json()["auto_sync"]
    assert shown["enabled"] is False and shown["auto_disabled"] is True
    assert shown["auto_disabled_reason"] == "auth_failures" and shown["auto_disabled_at"] is not None
    assert shown["auth_failures"] == 3 and shown["max_auth_failures"] == 3
    assert shown["last_run"]["error_code"] == "BINANCE_CREDENTIALS_REJECTED"


def test_connecting_a_working_key_switches_auto_sync_back_on(client, db, user, exchange, steady):
    exchange.connect(user, FakeBinance())
    exchange.accounts.clear()
    for _ in range(3):
        backoff_over(user)
        tick()
    assert row(db, user).auto_sync_enabled is False
    new_key = "a-new-working-api-key-0002"
    exchange.accounts[new_key] = FakeBinance(balances={"ETH": "2"}, prices={"ETHUSDT": "10"})

    response = client.post(
        "/api/binance/connect", headers=user.headers,
        json={"api_key": new_key, "api_secret": "a-new-working-api-secret-0002", "testnet": False},
    )

    assert response.status_code == 200 and response.json()["auto_sync_enabled"] is True
    assert row(db, user).auto_sync_enabled is True
    assert state.read_state(user.id) == AutoSyncState()  # nothing about the old key applies
    assert tick()["synced"] == 1
    assert holdings(db, user) == {"ETH": Decimal("2")}


def test_a_rate_limit_from_binance_defers_everyone_and_blames_nobody(client, db, make_user, exchange, steady):
    first, second = make_user(), make_user()
    limited = exchange.connect(first, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    waiting = exchange.connect(second, FakeBinance(balances={"ETH": "1"}, prices={"ETHUSDT": "10"}))
    limited.fail("get_all_tickers", binance_error(-1003, "Too many requests", status=429, headers={"Retry-After": "40"}))

    summary = tick()

    assert summary == {"due": 2, "not_started": 1, "deferred": 1}
    assert waiting.calls == []  # the tick stopped there
    assert 38 < state.pause_remaining() <= 40
    blamed = state.read_state(first.id)
    assert (blamed.consecutive_failures, blamed.next_attempt_at) == (0, None)
    assert row(db, first).auto_sync_enabled is True

    assert tick() == {"idle": "paused after a Binance rate-limit response"}
    shown = client.get(URL, headers=first.headers).json()["auto_sync"]
    assert shown["paused"] == "rate_limited"

    limited.recover()
    state._connection().delete(state.PAUSE_KEY)  # the pause runs out
    assert tick() == {"due": 2, "not_started": 0, "synced": 2}


def test_an_import_with_gaps_is_a_partial_run_that_is_covered_again(client, db, user, exchange, steady):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1", "ETH": "1"}, prices={"BTCUSDT": "100", "ETHUSDT": "10"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))
    real = fake.get_my_trades

    def flaky(symbol, **params):
        if symbol == "ETHUSDT":
            raise binance_error(-1001, "Internal error")
        return real(symbol=symbol, **params)

    fake.get_my_trades = flaky

    assert tick() == {"due": 1, "not_started": 0, "partial": 1}

    after = state.read_state(user.id)
    assert after.last_result == "partial" and "1 symbol(s) failed" in after.last_note
    assert after.last_import_ok_at is None  # so the next run looks back over the full window again
    assert after.consecutive_failures == 0
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 1


def test_the_scheduler_idles_while_binance_access_is_switched_off(client, db, user, exchange, steady):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))
    binance_client.set_emergency_disabled(True)

    assert tick() == {"idle": "Binance access is disabled (emergency switch)"}
    assert fake.calls == [] and state.read_state(user.id) == AutoSyncState()
    assert client.get(URL, headers=user.headers).json()["auto_sync"]["paused"] == "emergency_disabled"

    binance_client.set_emergency_disabled(False)
    assert tick()["synced"] == 1


def test_the_scheduler_does_nothing_when_switched_off_or_without_redis(db, user, exchange, steady, monkeypatch):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}))

    monkeypatch.setattr(config, "ENABLED", False)
    assert tick() == {"idle": "AUTO_SYNC_ENABLED is false"}

    monkeypatch.setattr(config, "ENABLED", True)
    monkeypatch.setattr(binance_client, "raw_redis", lambda: None)
    assert tick() == {"idle": "Redis is unavailable"}
    assert fake.calls == []


def test_a_stop_request_abandons_a_run_at_its_next_call_and_counts_nothing(client, db, user, exchange, steady):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"}))

    async def stop_mid_run(scheduler):
        real = fake.get_all_tickers

        def stop_then_answer():
            scheduler.request_stop()
            return real()

        fake.get_all_tickers = stop_then_answer
        return await scheduler.process_user(user.id)

    outcome = drive(stop_mid_run)

    assert outcome == "abandoned"
    assert fake.count("get_deposit_history") == 0 and fake.count("get_my_trades") == 0  # nothing after the stop
    assert state.read_state(user.id).consecutive_failures == 0
    assert locks.user_sync_lock_owner(user.id) is None


def test_a_user_who_stopped_being_due_while_waiting_is_skipped(client, db, user, exchange, steady):
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}))
    set_user(db, user, auto_sync_enabled=False)  # switched off between selection and the run

    outcome = drive(lambda scheduler: scheduler.process_user(user.id))

    assert outcome == "not_due" and fake.calls == []
    assert locks.user_sync_lock_owner(user.id) is None


# ── The user's switch: GET / PUT /api/sync/auto ─────────────────────────────

def test_an_account_without_an_exchange_connection_has_nothing_to_sync(client, user):
    shown = client.get(URL, headers=user.headers)

    assert shown.status_code == 200
    auto = shown.json()["auto_sync"]
    assert auto["connected"] is False and auto["active"] is False and auto["due_now"] is False
    assert auto["next_run_at"] is None and auto["sync_in_progress"] is False
    assert (auto["min_interval_minutes"], auto["max_interval_minutes"]) == (
        config.MIN_INTERVAL_MINUTES, config.MAX_INTERVAL_MINUTES)
    assert_error(client.put(URL, json={"enabled": True}, headers=user.headers), 409, "BINANCE_NOT_CONNECTED")
    assert_error(client.get(URL), 401, "AUTH_ERROR")


def test_a_connected_account_is_due_until_its_first_sync_and_then_on_schedule(client, db, user, exchange):
    exchange.connect(user, FakeBinance())

    fresh = client.get(URL, headers=user.headers).json()["auto_sync"]
    assert fresh["enabled"] is True and fresh["connected"] is True and fresh["active"] is True
    assert fresh["due_now"] is True and fresh["next_run_at"] is None  # at the scheduler's next tick
    assert fresh["interval_minutes"] == 60 and fresh["scheduler_running"] is False

    last = utc_now() - timedelta(minutes=20)
    set_user(db, user, last_sync_at=last, last_sync_status="success")
    state.write_heartbeat(30)
    synced = client.get(URL, headers=user.headers).json()["auto_sync"]

    assert synced["due_now"] is False and synced["last_sync_status"] == "success"
    assert synced["last_sync_at"] == last.isoformat() + "Z"
    next_run = datetime.fromisoformat(synced["next_run_at"].rstrip("Z"))
    assert last + timedelta(minutes=60) - timedelta(seconds=1) <= next_run <= last + timedelta(minutes=66)
    assert synced["scheduler_running"] is True


def test_automatic_sync_is_off_until_the_user_switches_it_on(client, db, user, exchange, steady):
    """Opt-in: neither a new account nor connecting Binance starts background syncing."""
    assert row(db, user).auto_sync_enabled is False
    api_key = "a-working-api-key-for-opt-in-0001"
    exchange.accounts[api_key] = FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "100"})

    connected = client.post(
        "/api/binance/connect", headers=user.headers,
        json={"api_key": api_key, "api_secret": "a-working-api-secret-opt-in-0001", "testnet": False},
    )

    assert connected.status_code == 200 and connected.json()["auto_sync_enabled"] is False
    assert row(db, user).auto_sync_enabled is False
    shown = client.get(URL, headers=user.headers).json()["auto_sync"]
    assert shown["enabled"] is False and shown["connected"] is True and shown["active"] is False
    assert shown["auto_disabled"] is False and shown["due_now"] is False
    assert AutoSyncScheduler.select_due_users() == [] and tick() == {"due": 0}
    assert holdings(db, user) == {}  # nothing was synced behind the user's back

    on = client.put(URL, json={"enabled": True}, headers=user.headers)

    assert on.status_code == 200 and on.json()["auto_sync"]["active"] is True
    assert AutoSyncScheduler.select_due_users() == [user.id]
    assert tick()["synced"] == 1 and holdings(db, user) == {"BTC": Decimal("1")}


def test_disconnecting_switches_automatic_sync_off_for_the_next_account(client, db, user, exchange):
    exchange.connect(user, FakeBinance())
    assert row(db, user).auto_sync_enabled is True

    assert client.delete("/api/binance/connection", headers=user.headers).status_code == 200

    assert row(db, user).auto_sync_enabled is False
    api_key = "another-working-api-key-0003"
    exchange.accounts[api_key] = FakeBinance()
    again = client.post(
        "/api/binance/connect", headers=user.headers,
        json={"api_key": api_key, "api_secret": "another-working-api-secret-0003", "testnet": False},
    )
    assert again.status_code == 200 and again.json()["auto_sync_enabled"] is False
    assert AutoSyncScheduler.select_due_users() == []


def test_the_switch_and_the_interval_can_be_changed(client, db, user, exchange):
    exchange.connect(user, FakeBinance())

    slower = client.put(URL, json={"interval_minutes": 240}, headers=user.headers)
    off = client.put(URL, json={"enabled": False}, headers=user.headers)

    assert slower.status_code == 200 and slower.json()["auto_sync"]["interval_minutes"] == 240
    auto = off.json()["auto_sync"]
    assert auto["enabled"] is False and auto["active"] is False and auto["interval_minutes"] == 240
    assert auto["auto_disabled"] is False  # the user's own choice, not the scheduler's
    stored = row(db, user)
    assert stored.auto_sync_enabled is False and stored.sync_interval_minutes == 240
    assert AutoSyncScheduler.select_due_users() == []
    changes = [a.action_description for a in db.query(AuditLog).filter(AuditLog.action_type == "auto_sync_settings")]
    assert len(changes) == 2 and "interval 240 min" in changes[0] and "disabled" in changes[1]

    on = client.put(URL, json={"enabled": True, "interval_minutes": 15}, headers=user.headers)
    assert on.json()["auto_sync"]["enabled"] is True and on.json()["auto_sync"]["interval_minutes"] == 15
    assert AutoSyncScheduler.select_due_users() == [user.id]


@pytest.mark.parametrize("body", [
    {},
    {"interval_minutes": 14},
    {"interval_minutes": 1441},
    {"interval_minutes": "often"},
    {"enabled": "perhaps"},
    {"enabled": True, "user_id": 2},
])
def test_invalid_settings_are_refused(client, db, user, exchange, body):
    exchange.connect(user, FakeBinance())

    assert_error(client.put(URL, json=body, headers=user.headers), 422, "VALIDATION_ERROR")

    stored = row(db, user)
    assert stored.auto_sync_enabled is True and stored.sync_interval_minutes == 60


def test_switching_auto_sync_on_again_clears_what_held_it_back(client, db, user, exchange):
    exchange.connect(user, FakeBinance())
    set_user(db, user, auto_sync_enabled=False)
    state.record_failure(user.id, error="refused", error_code="BINANCE_CREDENTIALS_REJECTED", stage="connect",
                         auth=True, retry_in_seconds=3600)
    state.record_disabled(user.id, state.DISABLED_AUTH_FAILURES)
    assert client.get(URL, headers=user.headers).json()["auto_sync"]["auto_disabled"] is True

    auto = client.put(URL, json={"enabled": True}, headers=user.headers).json()["auto_sync"]

    assert auto["enabled"] is True and auto["auto_disabled"] is False and auto["auto_disabled_reason"] is None
    assert (auto["consecutive_failures"], auto["auth_failures"]) == (0, 0)
    assert auto["due_now"] is True
    assert AutoSyncScheduler.select_due_users() == [user.id]


def test_one_accounts_switch_does_not_move_anothers(client, db, user, other_user, exchange):
    exchange.connect(user, FakeBinance())
    exchange.connect(other_user, FakeBinance())
    state.record_failure(other_user.id, error="x", error_code="X", stage="connect", auth=False, retry_in_seconds=60)

    client.put(URL, json={"enabled": False, "interval_minutes": 30}, headers=user.headers)

    theirs = row(db, other_user)
    assert theirs.auto_sync_enabled is True and theirs.sync_interval_minutes == 60
    assert state.read_state(other_user.id).consecutive_failures == 1
    mine = client.get(URL, headers=user.headers).json()["auto_sync"]
    assert mine["consecutive_failures"] == 0 and mine["last_run"]["error"] is None
