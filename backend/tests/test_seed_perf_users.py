"""The seed script for the synthetic performance accounts (backend/create_perf_users.py).

It is run here against the test database only, through the same functions its
command line calls. What matters is that the accounts it writes are internally
consistent, which the hand-made ones before it were not: no sale or fee the
history does not cover, so every sale has a realized P&L and the growth rate
is a figure.
"""
import dataclasses
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import create_perf_users as seed
from database.models import Asset, CurrentPrice, Holding, ImportRun, Trade, Transfer, User
from services.ledger.holdings import holdings_mode

from tests import support
from tests.conftest import TEST_DATABASE_NAME

TODAY = datetime.now(timezone.utc).date()
ZERO = Decimal("0")
SPEC = {spec.username: spec for spec in seed.SPECS}


def small(username: str, trades: int = 160, days: int = 60) -> seed.Spec:
    """The same account with a short history, for the tests that are not about size."""
    return dataclasses.replace(SPEC[username], trades=trades, days=days)


@pytest.fixture
def small_specs(monkeypatch):
    specs = (small("perf_user"), small("perf_bnb"))
    monkeypatch.setattr(seed, "SPECS", specs)
    return specs


@pytest.fixture
def bnb_closes(candles):
    """Binance's public daily candles for BNB, following the synthetic market:
    what the application fetches to value BNB-quoted trades in USD."""
    def _add(days: int, until=TODAY):
        first = until - timedelta(days=days + 3)
        prices = [
            str(seed.reference_price("BNB", datetime(day.year, day.month, day.day, 23, 59)))
            for day in (first + timedelta(days=offset) for offset in range(days + 4))
        ]
        candles.add("BNBUSDT", first, prices)

    return _add


def log_lines():
    lines = []
    return lines, lines.append


# ── An independent book of a history ────────────────────────────────────────

def check_covered(events) -> dict:
    """Replay (time, kind, fields) events with a plain running balance per
    asset and fail on the first one the balance does not cover. Returns the
    end balances. Written apart from the generator on purpose."""
    balances = defaultdict(lambda: ZERO)

    def take(asset, amount, what, when):
        assert balances[asset] >= amount, f"{when}: {what} needs {amount} {asset}, the account holds {balances[asset]}"
        balances[asset] -= amount

    previous = None
    for when, kind, row in sorted(events, key=lambda event: event[0]):
        assert previous is None or when > previous, f"two events at {when}"
        previous = when
        if kind == "transfer":
            if row["direction"] == "deposit":
                balances[row["asset"]] += row["amount"]
            else:
                take(row["asset"], row["amount"] + row["fee"], "a withdrawal", when)
            continue
        base, quote, fee, fee_asset = row["base"], row["quote"], row["fee"], row["fee_asset"]
        if row["side"] == "BUY":
            take(quote, row["quote_quantity"], f"buying {base}", when)
            balances[base] += row["quantity"]
        else:
            take(base, row["quantity"], f"selling {base}", when)  # the sale itself, before anything it earns
            balances[quote] += row["quote_quantity"]
        if fee:
            take(fee_asset, fee, f"the {fee_asset} fee", when)
    return {asset: amount for asset, amount in balances.items() if amount}


def generated_events(history) -> list:
    events = []
    for body in history.transfers:
        events.append((body["occurred_at"], "transfer", {
            "asset": body["asset"], "direction": body["direction"], "amount": Decimal(body["amount"]),
            "fee": Decimal(body.get("fee", "0")),
        }))
    for body in history.trades:
        events.append((body["executed_at"], "trade", {
            "base": body["base_asset"], "quote": body["quote_asset"], "side": body["side"],
            "quantity": Decimal(body["quantity"]), "quote_quantity": Decimal(body["quote_quantity"]),
            "fee": Decimal(body.get("fee", "0")), "fee_asset": body.get("fee_asset"),
        }))
    return events


def stored_events(db, user_id) -> list:
    symbols = dict(db.query(Asset.id, Asset.symbol))
    events = []
    for row in db.query(Transfer).filter(Transfer.user_id == user_id):
        assert row.status == "completed" and row.source == "manual" and row.usd_value is not None
        events.append((row.occurred_at, "transfer", {
            "asset": symbols[row.asset_id], "direction": row.direction, "amount": row.amount, "fee": row.fee or ZERO,
        }))
    for row in db.query(Trade).filter(Trade.user_id == user_id):
        events.append((row.executed_at, "trade", {
            "base": symbols[row.base_asset_id], "quote": symbols[row.quote_asset_id], "side": row.side,
            "quantity": row.quantity, "quote_quantity": row.quote_quantity,
            "fee": row.commission or ZERO, "fee_asset": row.commission_asset,
        }))
    return events


def holdings(db, user_id) -> dict:
    return {
        symbol: quantity for symbol, quantity in (
            db.query(Asset.symbol, Holding.total_quantity).join(Holding, Holding.asset_id == Asset.id)
            .filter(Holding.user_id == user_id, Holding.total_quantity > 0)
        )
    }


def account_of(db, username) -> support.Account:
    row = db.query(User).filter(User.username == username).one()
    return support.Account(id=row.id, username=row.username, email=row.email)


def growth(client, account) -> dict:
    response = client.get("/api/portfolio/kpis", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["kpis"]


# ── The generator (no database) ─────────────────────────────────────────────

@pytest.mark.parametrize("username", sorted(SPEC))
def test_every_generated_sale_fee_and_withdrawal_is_covered(username):
    spec = SPEC[username]

    history = seed.generate(spec, TODAY)

    assert len(history.trades) == spec.trades >= 3000  # enough for the performance checks
    assert check_covered(generated_events(history)) == {a: q for a, q in history.balances.items() if q}
    end = datetime(TODAY.year, TODAY.month, TODAY.day)
    times = [body["executed_at"] for body in history.trades] + [body["occurred_at"] for body in history.transfers]
    assert max(times) < end.strftime("%Y-%m-%dT%H:%M:%SZ")  # nothing in the future
    assert min(times) >= (end - timedelta(days=spec.days, hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    directions = {(body["direction"], body["asset"] in seed.STABLECOINS) for body in history.transfers}
    assert directions >= {("deposit", True), ("deposit", False), ("withdrawal", False)}  # cash in, coins in and out
    sides = {body["side"] for body in history.trades}
    assert sides == {"BUY", "SELL"}


def test_perf_user_trades_a_mix_of_dollar_pairs():
    history = seed.generate(SPEC["perf_user"], TODAY)

    quotes = {body["quote_asset"] for body in history.trades}
    bases = {body["base_asset"] for body in history.trades}
    assert quotes == {"USDT", "USDC"} and len(bases) >= 10
    # Fees are in the coin received, as on Binance without the BNB discount.
    assert all(
        body["fee_asset"] == (body["base_asset"] if body["side"] == "BUY" else body["quote_asset"])
        for body in history.trades
    )


def test_perf_bnb_buys_bnb_before_it_spends_any():
    history = seed.generate(SPEC["perf_bnb"], TODAY)

    assert not any(body["asset"] == "BNB" and body["direction"] == "deposit" for body in history.transfers)
    first = history.trades[0]
    assert (first["base_asset"], first["quote_asset"], first["side"]) == ("BNB", "USDT", "BUY")
    bnb_quoted = [body for body in history.trades if body["quote_asset"] == "BNB"]
    assert len(bnb_quoted) > 300 and {body["side"] for body in bnb_quoted} == {"BUY", "SELL"}
    assert {body["base_asset"] for body in bnb_quoted} == {"SOL", "ADA"}
    # Nearly every fee is paid in BNB (all of them, unless BNB ran out for a moment),
    # including on trades that do not involve BNB at all.
    in_bnb = [body for body in history.trades if body.get("fee_asset") == "BNB"]
    assert len(in_bnb) > 0.95 * len(history.trades)
    assert any(body["base_asset"] == "BTC" and body["quote_asset"] == "USDT" for body in in_bnb)
    # check_covered (above) is what proves each of those fees was covered when charged.


def test_the_history_depends_only_on_the_seed_and_the_day():
    spec = small("perf_bnb", trades=400)
    day = datetime(2026, 12, 1).date()

    one, again = seed.generate(spec, day), seed.generate(spec, day)
    other_seed = seed.generate(spec, day, seed=7)
    other_day = seed.generate(spec, day - timedelta(days=1))

    assert one.trades == again.trades and one.transfers == again.transfers and one.balances == again.balances
    assert one.trades != other_seed.trades
    assert [body["executed_at"] for body in one.trades] != [body["executed_at"] for body in other_day.trades]
    assert one.trades[0]["external_id"] == "perfseed-1" and one.trades[-1]["external_id"] == "perfseed-400"
    # A fixed point, so a change to the generator that alters every history is noticed.
    assert one.trades[0]["executed_at"].startswith("2026-10-02T") and one.trades[0]["side"] == "BUY"


def test_the_synthetic_market_is_repeatable_and_stays_near_its_reference():
    noon = datetime(2026, 6, 1, 12)

    assert seed.reference_price("BTC", noon) == seed.reference_price("BTC", noon)
    assert seed.reference_price("USDT", noon) == Decimal("1")
    for symbol, (reference, decimals, _lot) in seed.ASSETS.items():
        for day in range(0, 900, 37):
            price = seed.reference_price(symbol, noon - timedelta(days=day))
            assert Decimal(reference) * Decimal("0.7") < price < Decimal(reference) * Decimal("1.4")
            assert price == price.quantize(Decimal(1).scaleb(-decimals))


# ── Written through the application ─────────────────────────────────────────

@pytest.mark.parametrize("username", sorted(SPEC))
def test_a_seeded_account_is_consistent_and_has_a_growth_rate(client, db, bnb_closes, username):
    spec = SPEC[username]
    bnb_closes(spec.days)
    lines, log = log_lines()

    summary = seed.seed_account(db, spec, TODAY, log=log)

    assert summary["problems"] == [] and summary["unvalued_sells"] == 0, lines
    account = account_of(db, username)
    assert summary["user_id"] == account.id and account.email == f"{username}@perf.vaultx.local"
    history = seed.generate(spec, TODAY)

    # What is stored is the generated history, written by the import path.
    trades = db.query(Trade).filter(Trade.user_id == account.id)
    assert trades.count() == spec.trades == summary["trades"]
    assert {row.import_source for row in trades} == {"csv"} and {row.status for row in trades} == {"FILLED"}
    assert db.query(Transfer).filter(Transfer.user_id == account.id).count() == len(history.transfers)

    # No uncovered sale: the stored rows replay without a balance going negative ...
    ends = check_covered(stored_events(db, account.id))
    # ... the application agrees, having given every sale a realized P&L ...
    sells = trades.filter(Trade.side == "SELL")
    assert sells.count() > 1000 and sells.filter(Trade.realized_pnl_usd.is_(None)).count() == 0
    # ... and the holdings it rebuilt are exactly what the history ends with.
    assert holdings(db, account.id) == ends == {a: q for a, q in history.balances.items() if q}
    mode = holdings_mode(db, account.id)
    assert mode.ledger, mode.reason  # a ledger account: never connected to an exchange
    for row in db.query(Holding).filter(Holding.user_id == account.id, Holding.total_quantity > 0):
        assert row.total_cost_usd is not None and row.total_cost_usd > 0

    kpis = growth(client, account)
    rate = kpis["growth_rate"]
    assert rate["irr_percent"] is not None and rate.get("note") is None, rate
    assert -100 < Decimal(rate["irr_percent"]) < 1000
    assert kpis["unknown_realized_trades"] == 0 and kpis["deposits_without_usd_value"] == 0
    assert Decimal(kpis["portfolio_value_usd"]) > 10000 and kpis["asset_count"] == len(ends)


def test_seeding_twice_leaves_the_same_account(db, bnb_closes, small_specs):
    bnb_closes(60)

    def snapshot(user_id):
        db.expire_all()
        trades = [
            (row.symbol, row.side, row.quantity, row.price, row.executed_at, row.commission, row.commission_asset,
             row.realized_pnl_usd, row.binance_trade_id)
            for row in db.query(Trade).filter(Trade.user_id == user_id).order_by(Trade.executed_at)
        ]
        transfers = [
            (row.asset_id, row.direction, row.amount, row.fee, row.occurred_at, row.usd_value)
            for row in db.query(Transfer).filter(Transfer.user_id == user_id).order_by(Transfer.occurred_at)
        ]
        held = [
            (row.asset_id, row.total_quantity, row.total_cost_usd, row.realized_pnl_usd)
            for row in db.query(Holding).filter(Holding.user_id == user_id).order_by(Holding.asset_id)
        ]
        return trades, transfers, held

    for spec in small_specs:
        first = seed.seed_account(db, spec, TODAY, log=lambda line: None)
        before = snapshot(first["user_id"])
        hashed = db.get(User, first["user_id"]).hashed_password
        lines, log = log_lines()

        second = seed.seed_account(db, spec, TODAY, log=log)

        assert second["user_id"] == first["user_id"] and second["problems"] == []
        assert snapshot(first["user_id"]) == before
        assert len(before[0]) == spec.trades and len(before[2]) >= 3
        assert db.get(User, first["user_id"]).hashed_password == hashed  # an existing account keeps its password
        assert lines[0] == f"{spec.username}: existing account (id={first['user_id']}), history will be replaced"
    assert db.query(User).count() == 2 and db.query(Trade).count() == sum(spec.trades for spec in small_specs)


def test_a_rerun_replaces_whatever_the_account_held_before(db, bnb_closes, small_specs, make_user):
    """The accounts made by hand before this script: seeded trades the history
    could not cover, and holdings from nowhere."""
    bnb_closes(60)
    old = make_user(username="perf_bnb", email="perf_bnb@example.invalid")
    support.exchange_trade(db, old, "BNBUSDT", "BNB", "USDT", "SELL", "500", "600", support.days_ago(5),
                           import_source="perf_seed_bnb")
    support.holding(db, old, "DOGE", "12345", "0.1")
    db.add(ImportRun(user_id=old.id, kind="trades", source="csv", status="success",
                     started_at=support.days_ago(5), finished_at=support.days_ago(5)))
    db.commit()

    summary = seed.seed_account(db, small("perf_bnb"), TODAY, log=lambda line: None)

    assert summary["user_id"] == old.id and summary["problems"] == []
    assert db.query(Trade).filter(Trade.user_id == old.id, Trade.import_source != "csv").count() == 0
    assert "DOGE" not in holdings(db, old.id)
    assert db.query(ImportRun).filter(ImportRun.user_id == old.id).count() == 0
    assert holdings_mode(db, old.id).ledger


def test_a_new_account_gets_the_configured_password_or_a_random_one(client, db, small_specs, monkeypatch):
    monkeypatch.setenv("PERF_USER_PASSWORD", support.PASSWORD)
    seed.seed_account(db, small("perf_user"), TODAY, log=lambda line: None)
    monkeypatch.delenv("PERF_USER_PASSWORD")
    lines, log = log_lines()
    seed.seed_account(db, small("perf_bnb"), TODAY, log=log)

    perf_user = account_of(db, "perf_user")
    assert support.login(client, perf_user).status_code == 200
    (shown,) = [line for line in lines if "password (shown only now)" in line]
    generated = shown.rsplit(": ", 1)[1]
    assert len(generated) >= 20
    assert support.login(client, account_of(db, "perf_bnb"), password=generated).status_code == 200
    row = db.query(User).filter(User.username == "perf_user").one()
    assert row.is_verified and row.is_active and row.encrypted_api_key is None and row.auto_sync_enabled is False


def test_current_prices_are_filled_in_but_never_replaced(db, small_specs):
    support.asset(db, "BTC", "70000")  # the live feed already priced it
    lines, log = log_lines()

    seed.seed_account(db, small("perf_user"), TODAY, log=log)

    prices = {
        symbol: (price, source) for symbol, price, source in
        db.query(Asset.symbol, CurrentPrice.price_usd, CurrentPrice.data_source)
        .join(CurrentPrice, CurrentPrice.asset_id == Asset.id)
    }
    assert prices["BTC"][0] == Decimal("70000") and prices["BTC"][1] != "perf_seed"
    held = holdings(db, account_of(db, "perf_user").id)
    assert set(held) <= set(prices)  # every holding can be valued
    assert prices["ETH"][1] == "perf_seed" and prices["USDT"] == (Decimal("1"), "perf_seed")
    assert any("no current price was stored for" in line and "BTC" not in line.split("for", 1)[1] for line in lines)


def test_without_bnb_prices_the_script_says_what_is_missing(db, small_specs):
    """No network (here: no BNB candles at all): BNB-quoted sales stay unvalued."""
    lines, log = log_lines()

    summary = seed.seed_account(db, small("perf_bnb"), TODAY - timedelta(days=30), log=log)

    assert summary["problems"] == []          # the books still balance
    assert summary["unvalued_sells"] > 0
    assert any("have no realized P&L yet" in line and "historic-prices/refresh" in line for line in lines)


# ── What it may touch ───────────────────────────────────────────────────────

def test_only_its_own_accounts_are_touched(db, bnb_closes, small_specs, make_user):
    bnb_closes(60)
    alice = make_user(username="alice")
    support.exchange_trade(db, alice, "BTCUSDT", "BTC", "USDT", "BUY", "1", "50000", support.days_ago(9))
    support.holding(db, alice, "BTC", "1", "50000")
    stranger = make_user(username="perf_old")       # the prefix alone does not make it this script's
    support.holding(db, stranger, "ETH", "2", "3000")
    db.rollback()

    assert seed.main(["--as-of", TODAY.isoformat()]) == 0

    assert {row.username for row in db.query(User)} == {"alice", "perf_old", "perf_user", "perf_bnb"}
    assert db.query(Trade).filter(Trade.user_id == alice.id).count() == 1
    assert holdings(db, alice.id) == {"BTC": Decimal("1")}
    assert holdings(db, stranger.id) == {"ETH": Decimal("2")}
    with pytest.raises(seed.Refused, match="not an account this script owns"):
        seed.seed_account(db, dataclasses.replace(small("perf_user"), username="alice"), TODAY)
    with pytest.raises(seed.Refused, match="not an account this script owns"):
        seed.seed_account(db, dataclasses.replace(small("perf_user"), username="perf_old"), TODAY)
    assert db.query(Trade).filter(Trade.user_id == alice.id).count() == 1


def test_a_perf_account_connected_to_an_exchange_is_refused(db, small_specs, make_user, capsys):
    real = make_user(username="perf_user", encrypted_api_key="ciphertext", encrypted_api_secret="ciphertext")
    support.holding(db, real, "BTC", "3", "40000")
    db.rollback()

    assert seed.main([]) == 2

    assert "Refusing to touch 'perf_user'" in capsys.readouterr().out
    assert holdings(db, real.id) == {"BTC": Decimal("3")}
    assert db.query(User).count() == 1 and db.query(Trade).count() == 0  # stopped before perf_bnb as well


def test_a_database_that_may_be_a_real_one_needs_its_name_confirmed(db, small_specs, monkeypatch, capsys):
    assert any(word in TEST_DATABASE_NAME for word in seed.SAFE_DATABASE_WORDS)
    assert seed.check_database(None) == TEST_DATABASE_NAME  # a test database needs no flag
    monkeypatch.setattr(seed, "database_name", lambda: "crypto_portfolio")

    assert seed.main([]) == 2
    refusal = capsys.readouterr().out
    assert "Refusing to run: the database is named 'crypto_portfolio'" in refusal
    assert "--confirm-database crypto_portfolio" in refusal
    assert seed.main(["--confirm-database", "vaultx"]) == 2      # some other name does not do
    assert seed.main(["--confirm-database", "CRYPTO_PORTFOLIO"]) == 2
    assert db.query(User).count() == 0

    assert seed.main(["--confirm-database", "crypto_portfolio", "--only", "perf_user"]) == 0
    assert [row.username for row in db.query(User)] == ["perf_user"]


def test_prune_removes_leftover_perf_accounts_only(db, small_specs, make_user):
    make_user(username="alice")
    make_user(username="perfect")                 # no underscore: not a perf_ account
    make_user(username="perfXuser")               # "_" is not a wildcard here
    leftover = make_user(username="perf_bnb2")
    support.holding(db, leftover, "BNB", "5", "500")
    make_user(username="perf_real", encrypted_api_key="ciphertext", encrypted_api_secret="ciphertext")
    db.rollback()
    lines, log = log_lines()

    removed = seed.prune(db, log=log)

    assert removed == ["perf_bnb2"]
    assert {row.username for row in db.query(User)} == {"alice", "perfect", "perfXuser", "perf_real"}
    assert db.query(Holding).count() == 0
    assert "perf_real: left alone (it has exchange credentials or has synced)" in lines

    assert seed.main(["--as-of", TODAY.isoformat(), "--prune"]) == 0  # and it never removes its own
    assert {row.username for row in db.query(User)} == {
        "alice", "perfect", "perfXuser", "perf_real", "perf_user", "perf_bnb",
    }


def test_check_reports_and_changes_nothing(db, bnb_closes, small_specs, make_user, capsys):
    bnb_closes(60)
    old = make_user(username="perf_bnb")
    support.exchange_trade(db, old, "BNBUSDT", "BNB", "USDT", "SELL", "500", "600", support.days_ago(5),
                           import_source="perf_seed_bnb")
    db.rollback()

    assert seed.main(["--check"]) == 1

    output = capsys.readouterr().out
    assert "perf_user: not present" in output
    assert f"perf_bnb (id={old.id}): 1 trades (sources: perf_seed_bnb), 0 transfers, 0 holdings, 1 sale(s) without realized P&L" in output
    assert "perf_bnb: not what this script writes (160 trades, source csv): run it to replace" in output
    assert db.query(User).count() == 1 and db.query(Trade).count() == 1

    assert seed.main(["--as-of", TODAY.isoformat()]) == 0
    capsys.readouterr()
    assert seed.main(["--check"]) == 0
    assert "160 trades (sources: csv)" in capsys.readouterr().out


def test_the_script_runs_from_the_command_line(db, make_user):
    """`python create_perf_users.py --check`, as the owner runs it: its own
    path bootstrap, no pytest around it. (--check only reads.)"""
    import os
    import subprocess
    import sys

    from tests.conftest import BACKEND_DIR

    make_user(username="alice")
    db.rollback()
    environment = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}

    result = subprocess.run(
        [sys.executable, "create_perf_users.py", "--check"],
        cwd=str(BACKEND_DIR), env=environment, capture_output=True, text=True, timeout=120,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-2:] == ["perf_user: not present", "perf_bnb: not present"]
    assert db.query(User).count() == 1
