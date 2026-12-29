"""Deposits and withdrawals in cost basis, realized P&L and the growth rate.

The rule (services/analytics/valuation.py, "Transfers"): a completed deposit is
acquired at its USD value at the time; a completed withdrawal takes its amount
plus its fee out at the position's average cost and realizes nothing. Trades
and transfers are one time-ordered stream; at the same instant deposits come
first, then trades, then withdrawals. Transfers of USD stablecoins move the
cash balance (1 USD a unit, tests/test_stablecoin_cash.py): they are money put
in (tests/test_money_invested.py), but not spent on coins and not a flow of the
growth rate.

Every test states its arithmetic and asserts exact amounts.
"""
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from api.trade_import import replay_realized_pnl
from core.cache import user_version
from database.models import Holding, Trade, User
from services.ledger import transfers as ledger

from tests.support import (
    asset, assert_money, days_ago, exchange_trade, holding, manual_transfer, post_trade, post_transfer,
    price_point, set_price,
)
from tests.test_transfers import FakeWallet, deposit as binance_deposit, withdrawal as binance_withdrawal

MANUAL_URL = "/api/transfers/manual"


def get(client, account, path):
    response = client.get(path, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def realized_of(db, trade_id):
    db.expire_all()
    return db.query(Trade.realized_pnl_usd).filter(Trade.id == trade_id).scalar()


def position(db, account, symbol):
    """(quantity, total cost, average cost) of a stored holding, or None."""
    db.expire_all()
    row = db.query(Holding).filter(
        Holding.user_id == account.id, Holding.asset_id == asset(db, symbol).id
    ).first()
    return None if row is None else (row.total_quantity, row.total_cost_usd, row.average_cost_usd)


def held(db, account, symbol) -> Decimal:
    """Quantity held; zero when there is no holding row at all."""
    stored = position(db, account, symbol)
    return Decimal("0") if stored is None else stored[0]


def trade_id(response):
    return response["trade"]["id"]


def trade_based(client, account):
    return get(client, account, "/api/pnl/comprehensive?days=0")["detailed_pnl"]["trade_based"]


def growth(client, account):
    return get(client, account, "/api/portfolio/kpis")["kpis"]["growth_rate"]


# ── Deposits ────────────────────────────────────────────────────────────────

def test_a_deposit_is_acquired_at_its_usd_value_and_a_later_sale_is_measured_against_it(client, db, user):
    # deposit 2 BTC worth 300      position 2, cost 300, average 150
    # sell 1 @ 200                 cost out 150 -> realized +50; position 1, cost 150
    post_transfer(client, user, "BTC", "deposit", "2", days_ago(10), usd_value="300")
    assert position(db, user, "BTC") == (Decimal("2"), Decimal("300"), Decimal("150"))

    sale = post_trade(client, user, "BTCUSDT", "SELL", "1", "200", days_ago(9))

    assert_money(sale["trade"]["realized_pnl_usd"], "50")
    assert position(db, user, "BTC") == (Decimal("1"), Decimal("150"), Decimal("150"))


def test_a_deposit_is_averaged_with_what_was_bought(client, db, user):
    # buy 1 BTC @ 100              position 1, cost 100
    # deposit 1 BTC worth 300      position 2, cost 400, average 200
    # sell 1 @ 250                 cost out 200 -> realized +50; position 1, cost 200
    # BTC now 250: unrealized 250 - 200 = +50; total P&L 100
    # capital put in = the 100 bought + the 300 deposited = 400 -> return 100/400 = 25%
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    post_transfer(client, user, "BTC", "deposit", "1", days_ago(9), usd_value="300")
    sale = post_trade(client, user, "BTCUSDT", "SELL", "1", "250", days_ago(8))
    set_price(db, "BTC", "250")

    assert_money(sale["trade"]["realized_pnl_usd"], "50")
    assert position(db, user, "BTC") == (Decimal("1"), Decimal("200"), Decimal("200"))
    summary = get(client, user, "/api/pnl")["summary"]
    assert_money(summary["total_realized_pnl"], "50")
    assert_money(summary["total_unrealized_pnl"], "50")
    assert_money(summary["total_invested_capital"], "400")
    assert_money(summary["total_pnl_percentage"], "25")
    assert summary["deposits_without_usd_value"] == 0


def test_the_usd_value_of_a_deposit_defaults_to_the_stored_price_of_the_day(client, db, user):
    # BTC was 400 that day: 0.5 BTC arrives worth 200. sell 0.5 @ 500 = 250 -> +50
    when = days_ago(10)
    price_point(db, "BTC", "400", when)
    transfer = post_transfer(client, user, "BTC", "deposit", "0.5", when)
    assert_money(transfer["usd_value"], "200")

    sale = post_trade(client, user, "BTCUSDT", "SELL", "0.5", "500", days_ago(9))

    assert_money(sale["trade"]["realized_pnl_usd"], "50")


def test_a_deposit_with_no_known_price_has_no_cost_and_is_never_sold_against_zero(client, db, user):
    # buy 1 ABC @ 40               costed 1, cost 40
    # deposit 1 ABC, value unknown quantity 2, of which 1 has no known cost
    #   held at the average of the rest: 2 x 40 = 80 (the rule for an unpriced BUY)
    # sell 2 @ 50 = 100            only 1 is covered: 100 x 1/2 - 40 = +10
    post_trade(client, user, "ABCUSDT", "BUY", "1", "40", days_ago(10))
    transfer = post_transfer(client, user, "ABC", "deposit", "1", days_ago(9))
    assert transfer["usd_value"] is None
    assert position(db, user, "ABC") == (Decimal("2"), Decimal("80"), Decimal("40"))

    sale = post_trade(client, user, "ABCUSDT", "SELL", "2", "50", days_ago(8))

    assert_money(sale["trade"]["realized_pnl_usd"], "10")
    assert held(db, user, "ABC") == Decimal("0")
    summary = get(client, user, "/api/pnl")["summary"]
    assert summary["deposits_without_usd_value"] == 1
    assert_money(summary["total_invested_capital"], "40")  # the unknown deposit adds nothing


def test_selling_only_what_was_deposited_without_a_value_is_unknown_not_a_profit(client, db, user):
    post_transfer(client, user, "ABC", "deposit", "1", days_ago(9))

    sale = post_trade(client, user, "ABCUSDT", "SELL", "1", "50", days_ago(8))

    assert sale["trade"]["realized_pnl_usd"] is None
    assert get(client, user, "/api/pnl")["summary"]["unknown_realized_trades"] == 1


# ── Withdrawals ─────────────────────────────────────────────────────────────

def test_a_withdrawal_leaves_at_average_cost_and_realizes_nothing(client, db, user):
    # buy 4 BTC @ 100              position 4, cost 400
    # withdraw 1                   position 3, cost 300 (average still 100), no P&L
    # buy 1 @ 200                  position 4, cost 500, average 125
    # sell 2 @ 150 = 300           cost out 250 -> realized +50; position 2, cost 250
    #   (had the withdrawal been ignored: 5 @ 120, and the sale would realize +60)
    post_trade(client, user, "BTCUSDT", "BUY", "4", "100", days_ago(10))
    post_transfer(client, user, "BTC", "withdrawal", "1", days_ago(9), usd_value="110")
    assert position(db, user, "BTC") == (Decimal("3"), Decimal("300"), Decimal("100"))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "200", days_ago(8))
    sale = post_trade(client, user, "BTCUSDT", "SELL", "2", "150", days_ago(7))

    assert_money(sale["trade"]["realized_pnl_usd"], "50")
    assert position(db, user, "BTC") == (Decimal("2"), Decimal("250"), Decimal("125"))
    summary = get(client, user, "/api/pnl")["summary"]
    assert_money(summary["total_realized_pnl"], "50")  # the withdrawal booked none
    assert summary["unknown_realized_trades"] == 0


def test_a_withdrawal_fee_is_charged_on_top_of_the_amount(client, db, user):
    # buy 2 BTC @ 100              position 2, cost 200
    # withdraw 0.5, fee 0.1        0.6 leaves: position 1.4, cost 140, no P&L on either part
    # sell 1.4 @ 150 = 210         cost out 140 -> realized +70; position closed
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(10))
    post_transfer(client, user, "BTC", "withdrawal", "0.5", days_ago(9), fee="0.1")
    assert position(db, user, "BTC") == (Decimal("1.4"), Decimal("140"), Decimal("100"))

    sale = post_trade(client, user, "BTCUSDT", "SELL", "1.4", "150", days_ago(8))

    assert_money(sale["trade"]["realized_pnl_usd"], "70")
    assert position(db, user, "BTC")[:2] == (Decimal("0"), Decimal("0"))
    assert_money(get(client, user, "/api/pnl")["summary"]["total_realized_pnl"], "70")


def test_a_fee_on_a_deposit_moves_nothing(client, db, user):
    # The amount is what arrived; the fee was paid before it did.
    post_transfer(client, user, "BTC", "deposit", "1", days_ago(9), fee="0.01", usd_value="100")

    assert position(db, user, "BTC") == (Decimal("1"), Decimal("100"), Decimal("100"))


def test_a_withdrawal_of_more_than_is_held_leaves_the_position_at_zero(client, db, user):
    # buy 1 @ 100, withdraw 3 -> 0 (as an oversized sale does); buy 1 @ 300 -> 1 @ 300
    # sell 1 @ 350 -> +50
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    post_transfer(client, user, "BTC", "withdrawal", "3", days_ago(9))
    assert position(db, user, "BTC")[:2] == (Decimal("0"), Decimal("0"))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "300", days_ago(8))

    sale = post_trade(client, user, "BTCUSDT", "SELL", "1", "350", days_ago(7))

    assert_money(sale["trade"]["realized_pnl_usd"], "50")


# ── What counts, and in which order ─────────────────────────────────────────

@pytest.mark.parametrize("status", ["pending", "failed", "cancelled", "rejected"])
def test_a_transfer_that_did_not_complete_moves_nothing(client, db, user, status):
    # buy 1 @ 100, sell 1 @ 150 -> +50, whatever the unfinished deposit says
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    post_transfer(client, user, "BTC", "deposit", "5", days_ago(9), usd_value="5000", status=status)
    assert position(db, user, "BTC") == (Decimal("1"), Decimal("100"), Decimal("100"))

    sale = post_trade(client, user, "BTCUSDT", "SELL", "1", "150", days_ago(8))

    assert_money(sale["trade"]["realized_pnl_usd"], "50")
    section = trade_based(client, user)
    assert_money(section["realized_pnl"], "50")
    assert section["transfers_counted"] == 0


def test_usd_stablecoin_transfers_move_the_cash_and_are_not_spent_on_coins(client, db, user):
    # deposit 1000 USDT, buy 1 BTC @ 100, withdraw 200 USDT: cash 1000 - 100 - 200 = 700.
    # The 1000 USDT are the money put in; the BUY moves 100 of them inside the account and
    # the withdrawal takes 200 out again without making it less: invested 1000, not 1100 or 800.
    # Spent on coins: 100 (the BUY).
    post_transfer(client, user, "USDT", "deposit", "1000", days_ago(11))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    post_transfer(client, user, "USDT", "withdrawal", "200", days_ago(9))
    set_price(db, "BTC", "100")

    assert position(db, user, "USDT") == (Decimal("700"), Decimal("700"), Decimal("1"))
    assert position(db, user, "BTC") == (Decimal("1"), Decimal("100"), Decimal("100"))
    summary = get(client, user, "/api/pnl")["summary"]
    assert_money(summary["total_invested_capital"], "1000")
    assert_money(summary["total_spent_on_coins"], "100")
    assert_money(summary["total_portfolio_value"], "800")   # 1 x 100 + 700 x 1
    section = trade_based(client, user)
    assert section["transfers_counted"] == 2                 # both moved the cash
    assert_money(next(a for a in section["assets"] if a["symbol"] == "USDT")["current_position"], "700")


def test_at_the_same_instant_a_deposit_comes_before_a_sale(client, db, user):
    # Both at the same second: the coin can be sold in the second it arrives.
    # deposit 1 BTC worth 100, sell 1 @ 150 -> +50 (the other order: nothing to sell)
    when = days_ago(9)
    sale = post_trade(client, user, "BTCUSDT", "SELL", "1", "150", when)
    assert sale["trade"]["realized_pnl_usd"] is None

    post_transfer(client, user, "BTC", "deposit", "1", when, usd_value="100")

    assert realized_of(db, trade_id(sale)) == Decimal("50")
    assert held(db, user, "BTC") == Decimal("0")


def test_at_the_same_instant_a_withdrawal_comes_after_a_purchase(client, db, user):
    # buy 1 @ 100 and withdraw 1 in the same second: nothing is left
    # (the other order: the withdrawal finds nothing and the purchase stays)
    when = days_ago(9)
    post_transfer(client, user, "BTC", "withdrawal", "1", when)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", when)

    assert held(db, user, "BTC") == Decimal("0")


# ── Changing a transfer recomputes what was recorded ────────────────────────

def test_editing_and_deleting_a_transfer_recompute_recorded_realized_pnl(client, db, user):
    # buy 1 BTC @ 100; sell 1 @ 150 -> +50
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    sale = trade_id(post_trade(client, user, "BTCUSDT", "SELL", "1", "150", days_ago(8)))
    assert realized_of(db, sale) == Decimal("50")

    # a deposit of 1 BTC worth 300 in between: 2 @ 200 -> the sale realizes 150 - 200 = -50
    transfer = post_transfer(client, user, "BTC", "deposit", "1", days_ago(9), usd_value="300")
    assert realized_of(db, sale) == Decimal("-50")
    assert position(db, user, "BTC") == (Decimal("1"), Decimal("200"), Decimal("200"))

    # edited to be worth 100: 2 @ 100 -> +50
    edit = client.put(
        f"{MANUAL_URL}/{transfer['id']}",
        json=manual_transfer("BTC", "deposit", "1", days_ago(9), usd_value="100"),
        headers=user.headers,
    )
    assert edit.status_code == 200, edit.text
    assert edit.json()["holdings"] == {
        "mode": "ledger", "updated": True,
        "reason": "Holdings are derived from this account's manual and CSV trades and its manual transfers.",
    }
    assert realized_of(db, sale) == Decimal("50")
    assert position(db, user, "BTC") == (Decimal("1"), Decimal("100"), Decimal("100"))

    # edited into a withdrawal of 0.5: 0.5 @ 100 left -> only half the sale is
    # covered: 150 x 0.5/1 - 50 = +25
    edit = client.put(
        f"{MANUAL_URL}/{transfer['id']}",
        json=manual_transfer("BTC", "withdrawal", "0.5", days_ago(9)),
        headers=user.headers,
    )
    assert edit.status_code == 200, edit.text
    assert realized_of(db, sale) == Decimal("25")

    # deleted: back to the trades alone
    delete = client.delete(f"{MANUAL_URL}/{transfer['id']}", headers=user.headers)
    assert delete.status_code == 200, delete.text
    assert delete.json()["holdings"]["updated"] is True
    assert realized_of(db, sale) == Decimal("50")
    assert position(db, user, "BTC")[:2] == (Decimal("0"), Decimal("0"))


def test_completing_a_pending_transfer_brings_it_into_the_cost_basis(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    transfer = post_transfer(client, user, "BTC", "deposit", "1", days_ago(9), usd_value="300", status="pending")
    assert position(db, user, "BTC") == (Decimal("1"), Decimal("100"), Decimal("100"))

    client.put(
        f"{MANUAL_URL}/{transfer['id']}",
        json=manual_transfer("BTC", "deposit", "1", days_ago(9), usd_value="300", status="completed"),
        headers=user.headers,
    )

    assert position(db, user, "BTC") == (Decimal("2"), Decimal("400"), Decimal("200"))


# ── Holdings: the account's own ledger, or the exchange's balances ──────────

def test_an_account_with_only_transfers_holds_what_they_leave(client, db, user):
    # deposit 3 ETH worth 600 -> 3 @ 200; withdraw 1 -> 2, cost 400
    first = days_ago(10)
    post_transfer(client, user, "ETH", "deposit", "3", first, usd_value="600")
    response = client.post(
        MANUAL_URL, json=manual_transfer("ETH", "withdrawal", "1", days_ago(5)), headers=user.headers
    )

    assert response.status_code == 201, response.text
    assert response.json()["holdings"]["mode"] == "ledger" and response.json()["holdings"]["updated"] is True
    assert position(db, user, "ETH") == (Decimal("2"), Decimal("400"), Decimal("200"))
    row = db.query(Holding).filter(Holding.user_id == user.id).one()
    assert row.first_acquired_at == first and row.last_transaction_at == days_ago(5)
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 0


def test_an_exchange_account_keeps_its_synced_holdings_but_its_trades_follow(client, db, user):
    # Synced: 5 BTC at 100. An imported sale of 1 @ 200 has no recorded purchase.
    # A deposit of 1 BTC worth 120 the day before explains it: 200 - 120 = +80.
    db.query(User).filter(User.id == user.id).update({"last_sync_at": datetime.utcnow()})
    db.commit()
    holding(db, user, "BTC", "5", "100")
    sale = exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "SELL", "1", "200", days_ago(5))
    assert realized_of(db, sale.id) is None

    response = client.post(
        MANUAL_URL, json=manual_transfer("BTC", "deposit", "1", days_ago(6), usd_value="120"),
        headers=user.headers,
    )

    assert response.status_code == 201, response.text
    note = response.json()["holdings"]
    assert note["mode"] == "exchange" and note["updated"] is False
    assert "this transfer only affects" in note["reason"]
    assert position(db, user, "BTC") == (Decimal("5"), Decimal("500"), Decimal("100"))
    assert realized_of(db, sale.id) == Decimal("80")


def test_a_binance_import_recomputes_realized_pnl_and_never_rebuilds_holdings(client, db, user):
    # An imported sale of 1 BTC @ 200 with nothing behind it; then the import
    # brings a deposit of 1 BTC from the day before, when BTC was 150: +50.
    sale = exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "SELL", "1", "200", days_ago(5))
    when = days_ago(6)
    price_point(db, "BTC", "150", when)

    counts = ledger.store_binance_transfers(
        db, user.id, [ledger.deposit_record(binance_deposit("d1", "BTC", "1", when))]
    )

    assert counts["imported"] == 1
    assert realized_of(db, sale.id) == Decimal("50")
    assert position(db, user, "BTC") is None


def test_the_import_a_sync_runs_recomputes_and_drops_cached_results(client, db, user):
    # What `portfolio_sync` calls after a balance sync (no route in between).
    # buy 2 BTC @ 100; Binance reports a withdrawal of 0.9 with a fee of 0.1
    # (1 leaves: 1 @ 100) and then a deposit of 1 worth 300 (2 @ 200);
    # the sale of 1 @ 250 afterwards realizes 250 - 200 = +50.
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "2", "100", days_ago(10))
    sale_id = exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "SELL", "1", "250", days_ago(5)).id
    price_point(db, "BTC", "300", days_ago(7))
    wallet = FakeWallet(
        deposits=[binance_deposit("d1", "BTC", "1", days_ago(7))],
        withdrawals=[binance_withdrawal("w1", "BTC", "0.9", days_ago(8), transactionFee="0.1")],
    )
    assert_money(get(client, user, "/api/pnl")["summary"]["total_realized_pnl"], "0")  # now cached
    version = user_version(user.id)

    result = asyncio.run(ledger.import_binance_transfers(
        db, user.id, SimpleNamespace(client=wallet, testnet=False),
        start=days_ago(30), end=datetime.utcnow() + timedelta(minutes=1),
    ))

    assert result["status"] == "success" and result["imported"] == 2
    assert realized_of(db, sale_id) == Decimal("50")
    assert user_version(user.id) > version
    assert_money(get(client, user, "/api/pnl")["summary"]["total_realized_pnl"], "50")


def test_an_account_with_imported_transfers_is_not_a_ledger_account(client, db, user):
    ledger.store_binance_transfers(
        db, user.id, [ledger.deposit_record(binance_deposit("d1", "BTC", "1", days_ago(6)))]
    )

    response = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(3))

    assert response["holdings"]["mode"] == "exchange" and response["holdings"]["updated"] is False
    assert "imported from an exchange" in response["holdings"]["reason"]
    assert position(db, user, "BTC") is None


def test_somebody_elses_transfers_do_not_touch_this_account(client, db, user, other_user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    sale = trade_id(post_trade(client, user, "BTCUSDT", "SELL", "0.5", "150", days_ago(8)))

    post_transfer(client, other_user, "BTC", "deposit", "9", days_ago(9), usd_value="9000")

    assert realized_of(db, sale) == Decimal("25")
    assert position(db, user, "BTC") == (Decimal("0.5"), Decimal("50"), Decimal("100"))
    assert trade_based(client, user)["transfers_counted"] == 0


# ── The replayed section agrees with what was recorded ──────────────────────

def test_the_trade_based_section_agrees_with_recorded_pnl_when_there_are_transfers(client, db, user):
    # deposit 2 BTC worth 300      2, cost 300
    # buy 2 @ 250                  4, cost 800, average 200
    # withdraw 0.9, fee 0.1        1 leaves: 3, cost 600
    # sell 1 @ 260                 cost out 200 -> +60;  2, cost 400
    # buy 2 ETH @ 0.1 BTC = 0.2 BTC, BTC then 300 -> 60 USD
    #                              ETH 2, cost 60;  BTC 1.8, cost 360
    # sell 1 ETH @ 50 USDT         cost out 30 -> +20;  ETH 1, cost 30
    # recorded and replayed realized: 60 + 20 = 80
    # now BTC 250, ETH 40: unrealized 1.8 x (250 - 200) + 1 x (40 - 30) = 90 + 10 = 100
    post_transfer(client, user, "BTC", "deposit", "2", days_ago(12), usd_value="300")
    post_trade(client, user, "BTCUSDT", "BUY", "2", "250", days_ago(11))
    post_transfer(client, user, "BTC", "withdrawal", "0.9", days_ago(10), fee="0.1")
    post_trade(client, user, "BTCUSDT", "SELL", "1", "260", days_ago(9))
    price_point(db, "BTC", "300", days_ago(8))
    post_trade(client, user, "ETH/BTC", "BUY", "2", "0.1", days_ago(8))
    post_trade(client, user, "ETHUSDT", "SELL", "1", "50", days_ago(7))
    set_price(db, "BTC", "250")
    set_price(db, "ETH", "40")

    detail = get(client, user, "/api/pnl/comprehensive?days=0")["detailed_pnl"]

    assert_money(detail["realized_vs_unrealized"]["realized_pnl"], "80")
    section = detail["trade_based"]
    assert_money(section["realized_pnl"], "80")
    assert_money(section["unrealized_pnl"], "100")
    assert section["transfers_counted"] == 2 and section["deposits_without_usd_value"] == 0
    rows = {row["symbol"]: row for row in section["assets"]}
    assert_money(rows["BTC"]["current_position"], "1.8")
    assert_money(rows["BTC"]["average_cost"], "200")
    assert_money(rows["BTC"]["realized_pnl"], "60")
    assert_money(rows["ETH"]["current_position"], "1")
    assert_money(rows["ETH"]["average_cost"], "30")
    assert_money(rows["ETH"]["realized_pnl"], "20")
    # ... and with the holdings rebuilt from the same replay.
    assert position(db, user, "BTC") == (Decimal("1.8"), Decimal("360"), Decimal("200"))
    assert position(db, user, "ETH") == (Decimal("1"), Decimal("30"), Decimal("30"))


def test_the_trade_based_section_leaves_out_a_deposit_it_cannot_value(client, db, user):
    post_transfer(client, user, "ABC", "deposit", "1", days_ago(9))
    post_trade(client, user, "ABCUSDT", "SELL", "1", "50", days_ago(8))

    section = trade_based(client, user)

    assert section["deposits_without_usd_value"] == 1 and section["transfers_counted"] == 0
    assert_money(section["realized_pnl"], "0")
    assert_money(section["assets"][0]["unmatched_sell_quantity"], "1")


# ── Growth rate (IRR) ───────────────────────────────────────────────────────
#
# Dates are taken at 00:00 so that "365 days ago" is 365 whole days whatever
# the time of day the test runs at.

def assert_rate(actual, expected: str):
    assert actual is not None and abs(Decimal(actual) - Decimal(expected)) < Decimal("0.001"), actual


def test_a_trade_only_account_has_the_growth_rate_it_always_had(client, db, user):
    # 100 in a year ago, worth 121 now: 21% a year
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(365, hour=0))
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "21")
    assert_money(rate["period_return_percent"], "21")
    assert rate["period_days"] == 365 and rate["note"] is None
    assert get(client, user, "/api/portfolio/kpis")["kpis"]["deposits_without_usd_value"] == 0


def test_a_deposit_is_money_put_in_at_its_market_value(client, db, user):
    # 1 BTC worth 100 arrives a year ago and is worth 121 now: 21% a year,
    # exactly as if it had been bought for 100.
    post_transfer(client, user, "BTC", "deposit", "1", days_ago(365, hour=0), usd_value="100")
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "21")
    assert_money(rate["period_return_percent"], "21")
    assert rate["period_days"] == 365


def test_a_stablecoin_deposit_is_not_counted_on_top_of_the_purchase_it_pays_for(client, db, user):
    # 100 USDT arrives and buys 1 BTC the same day; BTC is 121 a year later.
    # Money in is 100 once (the purchase): 21%. Counted twice it would be
    # 121 back on 200 in: a loss.
    post_transfer(client, user, "USDT", "deposit", "100", days_ago(365, hour=0))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(365, hour=0))
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "21")
    assert_money(rate["period_return_percent"], "21")


def test_a_withdrawal_is_money_taken_out_at_its_market_value(client, db, user):
    # two years ago  buy 2 BTC @ 100        -200
    # one year ago   withdraw 1, worth 120  +120   (at market, not at its cost of 100)
    # now            1 BTC left @ 144       +144
    # -200 + 120/(1+r) + 144/(1+r)^2 = 0  ->  1/(1+r) = 240/288  ->  r = 20%
    # period return (144 + 120 - 200) / 200 = 32%
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(730, hour=0))
    post_transfer(client, user, "BTC", "withdrawal", "1", days_ago(365, hour=0), usd_value="120")
    set_price(db, "BTC", "144")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "20")
    assert_money(rate["period_return_percent"], "32")
    assert rate["period_days"] == 730


def test_a_withdrawal_fee_leaves_the_ledger_without_being_money_taken_out(client, db, user):
    # buy 2 @ 100 (-200); withdraw 0.9 worth 108 with a fee of 0.1 (+108, 1 BTC gone);
    # 1 BTC left @ 144.  period return (144 + 108 - 200) / 200 = 26%
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(730, hour=0))
    post_transfer(client, user, "BTC", "withdrawal", "0.9", days_ago(365, hour=0), fee="0.1", usd_value="108")
    set_price(db, "BTC", "144")

    rate = growth(client, user)

    assert rate["note"] is None
    assert_money(rate["period_return_percent"], "26")


def test_a_deposit_explains_a_synced_holding_the_trades_do_not(client, db, user):
    # An exchange account holding 1 BTC with no trade behind it has no growth
    # rate; the stored deposit (worth 100 a year ago, 121 now) gives it one.
    db.query(User).filter(User.id == user.id).update({"last_sync_at": datetime.utcnow()})
    db.commit()
    holding(db, user, "BTC", "1", "100")
    exchange_trade(db, user, "ETHUSDT", "ETH", "USDT", "BUY", "1", "50", days_ago(400, hour=0))
    exchange_trade(db, user, "ETHUSDT", "ETH", "USDT", "SELL", "1", "50", days_ago(399, hour=0))
    set_price(db, "BTC", "121")
    before = growth(client, user)
    assert before["irr_percent"] is None and "BTC" in before["note"]

    post_transfer(client, user, "BTC", "deposit", "1", days_ago(365, hour=0), usd_value="100")

    after = growth(client, user)
    # -50 and +50 a day apart 400 days ago, -100 a year ago, +121 now.
    assert after["note"] is None and after["irr_percent"] is not None
    assert_money(after["period_return_percent"], "14")  # (121 + 50 - 150) / 150


def test_a_transfer_without_a_usd_value_means_no_growth_rate(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(365, hour=0))
    post_transfer(client, user, "ABC", "deposit", "5", days_ago(200, hour=0))
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert rate["irr_percent"] is None and rate["period_return_percent"] is None
    assert "ABC" in rate["note"] and "no known USD value" in rate["note"]


# ── The replay itself ───────────────────────────────────────────────────────

def test_replay_with_transfers():
    at = datetime(2026, 1, 1)
    rates = {"BTC": Decimal("400")}
    positions = {}

    results = replay_realized_pnl([
        # worth 300 as stored
        {"key": ("transfer", 1), "side": "DEPOSIT", "asset": "BTC", "quantity": Decimal("2"),
         "usd_value": Decimal("300"), "executed_at": at},
        # no stored value: priced at the rate of the time, 1 x 400
        {"key": ("transfer", 2), "side": "DEPOSIT", "asset": "BTC", "quantity": Decimal("1"),
         "usd_value": None, "executed_at": at},
        # cash: 1000 units at 1 USD each
        {"key": ("transfer", 3), "side": "DEPOSIT", "asset": "USDT", "quantity": Decimal("1000"),
         "usd_value": Decimal("1000"), "executed_at": at},
        # 3 BTC, cost 700; 1.5 leaves with half the cost
        {"key": ("transfer", 4), "side": "WITHDRAWAL", "asset": "BTC", "quantity": Decimal("1.5"),
         "usd_value": None, "executed_at": at},
        # 1.5 BTC, cost 350; sell 1.5 for 500 -> +150; the 500 USDT join the cash: 1500
        {"key": 1, "side": "SELL", "base": "BTC", "quote": "USDT", "quantity": Decimal("1.5"),
         "quote_quantity": Decimal("500"), "commission": None, "commission_asset": None, "executed_at": at},
        # no rate for XYZ: quantity without a cost
        {"key": ("transfer", 5), "side": "DEPOSIT", "asset": "XYZ", "quantity": Decimal("4"),
         "usd_value": None, "executed_at": at},
        # more than is held: the position is emptied, nothing else happens
        {"key": ("transfer", 6), "side": "WITHDRAWAL", "asset": "XYZ", "quantity": Decimal("9"),
         "usd_value": None, "executed_at": at},
    ], lambda symbol, when: rates.get(symbol), positions)

    assert results == {1: Decimal("150")}  # transfers get no entry and realize nothing
    assert positions["BTC"][:3] == [Decimal("0"), Decimal("0"), Decimal("0")]
    assert positions["XYZ"][:3] == [Decimal("0"), Decimal("0"), Decimal("0")]
    assert positions["USDT"][:3] == [Decimal("1500"), Decimal("1500"), Decimal("0")]
