"""Money put in, money taken out, and the profit between them.

The rule (services/analytics/money_flow.py): "invested" is the money the user
put into the account, not what trades moved around inside it. P2P purchases,
deposits and opening balances are money in; so is whatever a trade or
withdrawal took beyond the balance the history shows. P2P sales and withdrawals
are money out and never make "invested" smaller. A trade by itself is neither.
A USD stablecoin counts as 1 USD.

    profit = portfolio value (cash included) + taken out - invested

Every test states its arithmetic and asserts exact amounts. `report` checks on
every call that the parts add up and that every endpoint says the same.
"""
import json
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core.cache import user_version
from database.models import HistoricDailyClose, Transfer
from services.analytics.money_flow import MoneyFlow, money_flow
from services.analytics.valuation import AccountHistory
from services.ledger.holdings import HoldingsMode, LedgerReplay, apply_trade_list_change, publish_change

from tests.support import (
    asset, assert_money, days_ago, dec, exchange_trade, exchange_transfer, holding, post_trade, price_point,
    set_price, unique,
)

D = Decimal
LEDGER, EXCHANGE = True, False


def get(client, headers, path):
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def trade(db, account, pair, side, quantity, price, when, fee="0", fee_asset=None):
    base, quote = pair.split("/")
    return exchange_trade(db, account, base + quote, base, quote, side, quantity, price, when,
                          commission=D(fee), commission_asset=fee_asset, import_source="manual")


def transfer(db, account, symbol, direction, amount, when, kind="transfer", fiat=None, usd=None, fee="0", **extra):
    """A stored transfer; `fiat` is what a P2P order was paid in, as "28000 PKR"."""
    fiat_amount, fiat_currency = fiat.split() if fiat else (None, None)
    return exchange_transfer(
        db, account, symbol, direction, amount, when, kind=kind, source="manual", external_id=unique("manual"),
        fiat_amount=D(fiat_amount) if fiat else None, fiat_currency=fiat_currency,
        usd_value=D(usd) if usd is not None else None, fee=D(fee), **extra,
    )


def p2p(db, account, direction, amount, fiat, when, symbol="USDT", **extra):
    return transfer(db, account, symbol, direction, amount, when, kind="p2p", fiat=fiat, **extra)


def settle(db, account, ledger=LEDGER):
    """What every write does after changing the history: replay it, bring the
    holdings up to date (rebuilt in ledger mode, only their cost basis in
    exchange mode) and drop the cached figures."""
    replay = LedgerReplay()
    apply_trade_list_change(db, account.id, HoldingsMode(ledger, "test"), replay)
    db.commit()
    publish_change(account.id, replay)


def report(client, account):
    """The `money` block, checked against itself and every other endpoint."""
    money = get(client, account.headers, "/api/portfolio/money")["money"]
    for total, parts in (("invested_usd", "invested_parts"), ("taken_out_usd", "taken_out_parts")):
        assert dec(money[total]) == sum(dec(part) for part in money[parts].values())
    if money["profit_usd"] is None:
        assert money["profit_percent"] is None and money["note"]
    else:
        assert money["note"] is None
        assert dec(money["profit_usd"]) == (
            dec(money["portfolio_value_usd"]) + dec(money["taken_out_usd"]) - dec(money["invested_usd"]))
    assert money["history_incomplete"] is bool(money["reasons"])

    kpis = get(client, account.headers, "/api/portfolio/kpis")["kpis"]
    assert kpis["money"] == money
    assert kpis["invested_capital_usd"] == money["invested_usd"]
    assert kpis["portfolio_value_usd"] == money["portfolio_value_usd"]
    for path, section in (("/api/pnl", "summary"), ("/api/pnl/summary", "summary"), ("/api/pnl/details", "summary"),
                          ("/api/pnl/comprehensive?days=0", "pnl_summary"), ("/api/pnl/advanced-summary", "summary")):
        summary = get(client, account.headers, path)[section]
        assert summary["total_invested_capital"] == money["invested_usd"], path
        assert summary["total_pnl_percentage"] == kpis["capital_gain"]["total_percent"], path
    return money


def booked(client, account) -> Decimal:
    """Realized + unrealized P&L, all-time."""
    return dec(get(client, account.headers, "/api/pnl/summary")["summary"]["total_pnl"])


def parts(money, group="invested_parts"):
    """The non-zero parts of a figure, by name."""
    return {name.removesuffix("_usd"): dec(value) for name, value in money[group].items() if dec(value) != 0}


def missing(money):
    return {row["asset"]: dec(row["amount"]) for row in money["missing_cash"]}


# ── P2P ─────────────────────────────────────────────────────────────────────

def test_money_that_is_traded_again_and_again_was_put_in_once(client, db, user):
    # P2P: 100 USDT for 28,000 PKR            100 put in
    # buy 1 BTC @ 100, sell it @ 150          cash 150, realized +50
    # buy 1.5 BTC @ 100                       cash 0; BTC 1.5, cost 150
    # BTC now 120: value 180; profit 180 - 100 = 80 = 50 realized + 30 unrealized; 80%
    # spent on coins: 100 + 150 = 250
    set_price(db, "BTC", "120")
    p2p(db, user, "deposit", "100", "28000 PKR", days_ago(20))
    for number, step in enumerate([("BUY", "1", "100"), ("SELL", "1", "150"), ("BUY", "1.5", "100")]):
        trade(db, user, "BTC/USDT", *step, days_ago(19 - number))
        settle(db, user)
        assert_money(report(client, user)["invested_usd"], "100")

    money = report(client, user)

    assert parts(money) == {"p2p": D("100")} and parts(money, "taken_out_parts") == {}
    assert_money(money["portfolio_value_usd"], "180")
    assert_money(money["profit_usd"], "80")
    assert_money(money["profit_percent"], "80")
    assert booked(client, user) == D("80")
    assert money["history_incomplete"] is False and money["missing_cash"] == []
    kpis = get(client, user.headers, "/api/portfolio/kpis")["kpis"]
    assert_money(kpis["capital_gain"]["total_percent"], "80")
    assert_money(kpis["spent_on_coins_usd"], "250")
    assert_money(kpis["invested_usd"], "150")    # the cost of what is held keeps its meaning


def test_a_sale_back_to_fiat_is_taken_out_and_leaves_invested_alone(client, db, user):
    # 100 USDT for 28,000 PKR, 50 USDT for 14,300 PKR    150 in; rate 42300 / 150 = 282
    # buy 1 BTC @ 100, sell it @ 150                     cash 50 + 150 = 200, realized +50
    # 60 USDT sold to a person for 17,100 PKR            60 out; rate 17100 / 60 = 285; cash 140
    # profit 140 + 60 - 150 = 50, exactly what was realized
    p2p(db, user, "deposit", "100", "28000 PKR", days_ago(20))
    p2p(db, user, "deposit", "50", "14300 PKR", days_ago(19))
    p2p(db, user, "deposit", "999", "1 PKR", days_ago(19), status="pending")     # never completed: nothing moved
    trade(db, user, "BTC/USDT", "BUY", "1", "100", days_ago(18))
    trade(db, user, "BTC/USDT", "SELL", "1", "150", days_ago(17))
    p2p(db, user, "withdrawal", "60", "17100 PKR", days_ago(16))
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"p2p": D("150")}
    assert parts(money, "taken_out_parts") == {"p2p": D("60")}
    assert_money(money["portfolio_value_usd"], "140")
    assert_money(money["profit_usd"], "50")
    assert booked(client, user) == D("50")
    (rupees,) = money["p2p"]
    (usdt,) = rupees["assets"]
    assert rupees["fiat_currency"] == "PKR" and usdt["asset"] == "USDT"
    assert_money(rupees["paid"], "42300")
    assert_money(rupees["received"], "17100")
    assert_money(usdt["bought"], "150")
    assert_money(usdt["average_buy_rate"], "282")
    assert_money(usdt["sold"], "60")
    assert_money(usdt["average_sell_rate"], "285")


def test_a_coin_bought_and_sold_on_p2p_counts_at_its_value_that_day(client, db, user):
    # 0.5 BTC for 140,000 PKR, worth 500 USD that day      500 in
    # 0.25 BTC sold to a person when worth 400 USD         400 out; it cost 250, nothing is realized
    # BTC now 2000: value 0.25 x 2000 = 500; profit 500 + 400 - 500 = 400
    # realized + unrealized = 0 + (500 - 250) = 250: the 150 gained on P2P are not in it
    set_price(db, "BTC", "2000")
    p2p(db, user, "deposit", "0.5", "140000 PKR", days_ago(20), symbol="BTC", usd="500")
    p2p(db, user, "withdrawal", "0.25", "115000 PKR", days_ago(10), symbol="BTC", usd="400")
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"p2p": D("500")} and parts(money, "taken_out_parts") == {"p2p": D("400")}
    assert_money(money["profit_usd"], "400")
    assert booked(client, user) == D("250")
    assert_money(money["p2p"][0]["assets"][0]["average_buy_rate"], "280000")
    assert money["history_incomplete"] is False


def test_p2p_orders_are_listed_per_currency_and_asset(client, db, user):
    p2p(db, user, "deposit", "100", "28000 PKR", days_ago(9))
    p2p(db, user, "deposit", "10", "36.8 AED", days_ago(8))
    p2p(db, user, "deposit", "20", "5700 PKR", days_ago(7), symbol="USDC")
    transfer(db, user, "USDT", "deposit", "5", days_ago(6), kind="p2p")          # nobody noted what was paid
    settle(db, user)

    money = report(client, user)

    assert_money(money["invested_usd"], "135")
    assert [(c["fiat_currency"], [a["asset"] for a in c["assets"]]) for c in money["p2p"]] == [
        ("AED", ["USDT"]), ("PKR", ["USDC", "USDT"])]
    assert_money(money["p2p"][1]["paid"], "33700")
    assert_money(money["p2p"][1]["assets"][0]["average_buy_rate"], "285")
    assert money["p2p"][1]["assets"][0]["average_sell_rate"] is None
    assert money["p2p_orders_without_fiat_amount"] == 1


# ── Other wallets ───────────────────────────────────────────────────────────

def test_a_coin_from_another_wallet_and_back(client, db, user):
    # 2 BTC arrive worth 300                     300 in
    # 1 BTC is sent on when worth 250            250 out (cost 150)
    # BTC now 200: profit 200 + 250 - 300 = 150; realized + unrealized = 200 - 150 = 50
    set_price(db, "BTC", "200")
    transfer(db, user, "BTC", "deposit", "2", days_ago(20), usd="300")
    transfer(db, user, "BTC", "withdrawal", "1", days_ago(10), usd="250")
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"other_wallets": D("300")}
    assert parts(money, "taken_out_parts") == {"other_wallets": D("250")}
    assert_money(money["profit_usd"], "150")
    assert booked(client, user) == D("50")


def test_a_deposit_of_unknown_value_is_named_and_not_guessed(client, db, user):
    # 100 USDT and 3 ABC arrive; nobody knows what ABC was worth then. 100 is what is known.
    # ABC has a price today, so the value is 100 + 3 x 7 = 121, but not what was put in.
    set_price(db, "ABC", "7")
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    transfer(db, user, "ABC", "deposit", "3", days_ago(300))
    settle(db, user)

    money = report(client, user)

    assert_money(money["invested_usd"], "100")
    assert_money(money["portfolio_value_usd"], "121")
    assert money["profit_usd"] is None and "ABC" in money["note"]
    assert money["transfers_without_usd_value"] == 1
    assert money["history_incomplete"] is True and "ABC" in money["reasons"][0]
    # Sold later, it is still the same unknown deposit: the 30 it brings are no new money in.
    trade(db, user, "ABC/USDT", "SELL", "3", "10", days_ago(5))
    settle(db, user)
    money = report(client, user)
    assert_money(money["invested_usd"], "100")
    assert money["profit_usd"] is None


def test_an_unpriced_holding_leaves_invested_known_and_the_profit_unknown(client, db, user):
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    trade(db, user, "XYZ/USDT", "BUY", "5", "4", days_ago(8))
    settle(db, user)

    money = report(client, user)

    assert_money(money["invested_usd"], "100")
    assert_money(money["portfolio_value_usd"], "80")
    assert money["profit_usd"] is None and "XYZ" in money["note"]
    assert money["history_incomplete"] is False       # the history is fine, a price is missing


# ── Fiat on the exchange ────────────────────────────────────────────────────

def test_a_purchase_with_fiat_that_no_record_shows_arriving_is_money_in(client, db, user):
    # 1 TRY = 0.04 USD. Buy 1 BTC @ 2500 TRY = 100 USD; BTC now 130: profit 30.
    price_point(db, "TRY", "0.04", days_ago(10))
    set_price(db, "BTC", "130")
    trade(db, user, "BTC/TRY", "BUY", "1", "2500", days_ago(10))
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"exchange_fiat": D("100")}
    assert_money(money["profit_usd"], "30")
    assert booked(client, user) == D("30")
    assert money["history_incomplete"] is False       # a recorded purchase, not an estimate


def test_a_stablecoin_bought_with_fiat_counts_one_dollar_a_unit_with_or_without_a_rate(client, db, user):
    # 100 USDT @ 25 TRY, no TRY rate stored anywhere: 100 USD all the same.
    # Fee 0.1 USDT: 99.9 are left, profit -0.1.
    trade(db, user, "USDT/TRY", "BUY", "100", "25", days_ago(10), fee="0.1", fee_asset="USDT")
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"exchange_fiat": D("100")}
    assert_money(money["profit_usd"], "-0.1")
    assert money["history_incomplete"] is False


def test_a_coin_bought_with_fiat_of_unknown_value_is_not_guessed(client, db, user):
    set_price(db, "BTC", "130")
    trade(db, user, "BTC/TRY", "BUY", "1", "2500", days_ago(300))
    settle(db, user)

    money = report(client, user)

    assert_money(money["invested_usd"], "0")
    assert money["profit_usd"] is None and "TRY" in money["note"]
    assert money["history_incomplete"] is True and "TRY" in money["reasons"][0]


@pytest.fixture
def lira_history(db, user):
    """1 TRY = 0.04 USD throughout. 100 USDT deposited, sold for 2500 TRY (= 100 USD)."""
    for days in (9, 8, 7):
        price_point(db, "TRY", "0.04", days_ago(days))
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    db.add(HistoricDailyClose(asset_id=asset(db, "TRY").id, day=yesterday, close_usd=D("0.04"), source="test"))
    db.commit()
    set_price(db, "BTC", "100")
    transfer(db, user, "USDT", "deposit", "100", days_ago(10))
    trade(db, user, "USDT/TRY", "SELL", "100", "25", days_ago(9))


def test_fiat_from_a_sale_stays_inside_until_it_is_spent_or_gone_ledger_mode(client, db, user, lira_history):
    # The ledger holds 2500 TRY, worth 2500 x 0.04 = 100: nothing came in or went out.
    settle(db, user)
    money = report(client, user)
    assert parts(money) == {"other_wallets": D("100")} and parts(money, "taken_out_parts") == {}
    assert_money(money["portfolio_value_usd"], "100")
    assert_money(money["profit_usd"], "0")

    # 0.8 BTC @ 2500 TRY takes 2000 of them: not money in again.
    trade(db, user, "BTC/TRY", "BUY", "0.8", "2500", days_ago(8))
    settle(db, user)
    assert parts(report(client, user)) == {"other_wallets": D("100")}

    # 0.4 BTC @ 2500 TRY needs 1000, 500 are left: the other 500 TRY = 20 USD came in.
    trade(db, user, "BTC/TRY", "BUY", "0.4", "2500", days_ago(7))
    settle(db, user)
    money = report(client, user)
    assert parts(money) == {"other_wallets": D("100"), "exchange_fiat": D("20")}
    assert_money(money["portfolio_value_usd"], "120")
    assert_money(money["profit_usd"], "0")

    # A recorded withdrawal of fiat is money out like any other.
    trade(db, user, "BTC/TRY", "SELL", "0.4", "2500", days_ago(6))
    transfer(db, user, "TRY", "withdrawal", "1000", days_ago(5), usd="40")
    settle(db, user)
    money = report(client, user)
    assert parts(money, "taken_out_parts") == {"other_wallets": D("40")}


@pytest.mark.parametrize("held, came_in, went_out", [
    ("2500", {}, {}),                                   # still on the exchange
    (None, {}, {"estimated": D("100")}),                # sent to the bank, which no record shows
    ("1000", {}, {"estimated": D("60")}),               # 1500 TRY of it
    ("5000", {"estimated": D("100")}, {}),              # 2500 TRY more, at the holding's cost of 0.04
])
def test_fiat_from_a_sale_exchange_mode(client, db, user, lira_history, held, came_in, went_out):
    if held is not None:
        holding(db, user, "TRY", held, "0.04")
    settle(db, user, EXCHANGE)

    money = report(client, user)

    assert parts(money) == {"other_wallets": D("100"), **came_in}
    assert parts(money, "taken_out_parts") == went_out
    assert_money(money["profit_usd"], "0")              # neither lost nor counted twice
    assert money["history_incomplete"] is bool(came_in or went_out)
    assert money["missing_cash"] == []                  # lira is not a dollar stablecoin


# ── Swaps and fees ──────────────────────────────────────────────────────────

def test_a_stablecoin_swap_is_neither_in_nor_out(client, db, user):
    # 500 USDT in. Buy 200 USDC @ 1.001 (200.2 USDT), sell 100 @ 0.999 (99.9 USDT).
    # value 100 USDC + 399.7 USDT = 499.7; profit -0.3. The sale books -0.1; the 0.2 paid
    # above the peg when buying are booked nowhere else.
    transfer(db, user, "USDT", "deposit", "500", days_ago(9))
    trade(db, user, "USDC/USDT", "BUY", "200", "1.001", days_ago(8))
    trade(db, user, "USDC/USDT", "SELL", "100", "0.999", days_ago(7))
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"other_wallets": D("500")} and parts(money, "taken_out_parts") == {}
    assert_money(money["profit_usd"], "-0.3")
    assert booked(client, user) == D("-0.1")


def test_fees_are_a_cost_and_not_money_out(client, db, user):
    # 100 USDT in. Buy 1 BTC @ 90, fee 1 USDT. Withdraw 5 USDT, network fee 1.
    # cash 100 - 90 - 1 - 5 - 1 = 3; BTC still 90; out 5; profit 93 + 5 - 100 = -2: the two fees
    set_price(db, "BTC", "90")
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    trade(db, user, "BTC/USDT", "BUY", "1", "90", days_ago(8), fee="1", fee_asset="USDT")
    transfer(db, user, "USDT", "withdrawal", "5", days_ago(7), fee="1")
    settle(db, user)

    money = report(client, user)

    assert_money(money["invested_usd"], "100")
    assert parts(money, "taken_out_parts") == {"other_wallets": D("5")}
    assert_money(money["profit_usd"], "-2")
    assert booked(client, user) == D("0")
    assert money["history_incomplete"] is False


def test_a_fee_in_a_coin_that_was_never_recorded_came_in_and_was_spent(client, db, user):
    # 0.01 BNB @ 500 = 5 USD paid as a fee, and no BNB was ever recorded.
    set_price(db, "BTC", "100")
    price_point(db, "BNB", "500", days_ago(8))
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    trade(db, user, "BTC/USDT", "BUY", "1", "100", days_ago(8), fee="0.01", fee_asset="BNB")
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"other_wallets": D("100"), "estimated": D("5")}
    assert_money(money["profit_usd"], "-5")
    assert "0.01 BNB" in money["reasons"][0]
    # Without a BNB price that day the cost, and so the profit, is unknown.
    trade(db, user, "BTC/USDT", "BUY", "0", "100", days_ago(200), fee="0.01", fee_asset="BNB")
    settle(db, user)
    money = report(client, user)
    assert_money(money["invested_usd"], "105")
    assert money["profit_usd"] is None and "BNB" in money["note"]


def test_a_coin_used_to_pay_books_its_gain_only_here(client, db, user):
    # 100 USDT in, 1 BTC @ 100. BTC at 400: 10 ETH @ 0.1 BTC, worth 400. ETH now 40.
    # value 400, profit 300. The replay moves the BTC out at cost and takes the ETH in at 400:
    # realized + unrealized = 0.
    price_point(db, "BTC", "400", days_ago(7))
    set_price(db, "ETH", "40")
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    trade(db, user, "BTC/USDT", "BUY", "1", "100", days_ago(8))
    trade(db, user, "ETH/BTC", "BUY", "10", "0.1", days_ago(7))
    settle(db, user)

    money = report(client, user)

    assert_money(money["invested_usd"], "100")
    assert_money(money["profit_usd"], "300")
    assert booked(client, user) == D("0")


# ── What no record shows ────────────────────────────────────────────────────

def test_trades_without_deposits_need_only_the_cash_they_ran_short_of(client, db, user):
    # buy 1 BTC @ 100      nothing there: 100 short
    # sell it @ 150        cash 150
    # buy 2 BTC @ 100      150 there: 50 short
    # invested 150, not the 300 of the two buys. BTC now 110: 220 - 150 = 70 = 50 + 20
    set_price(db, "BTC", "110")
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(9))
    post_trade(client, user, "BTCUSDT", "SELL", "1", "150", days_ago(8))
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(7))

    before = report(client, user)

    assert parts(before) == {"estimated": D("150")}
    assert missing(before) == {"USDT": D("150")}
    assert before["history_incomplete"] is True
    assert before["reasons"] == ["150 USDT more was spent, sold or sent than the history shows arriving."]
    assert_money(before["profit_usd"], "70")
    assert booked(client, user) == D("70")

    # A cent less than that as an opening balance leaves a cent unexplained ...
    opening = transfer(db, user, "USDT", "deposit", "149.99", days_ago(10), kind="opening")
    settle(db, user)
    almost = report(client, user)
    assert parts(almost) == {"opening_balances": D("149.99"), "estimated": D("0.01")}
    assert missing(almost) == {"USDT": D("0.01")}
    # ... and exactly that explains everything, with the same figures.
    db.query(Transfer).filter(Transfer.id == opening.id).update({"amount": D("150")})
    db.commit()
    settle(db, user)
    after = report(client, user)
    assert parts(after) == {"opening_balances": D("150")}
    assert after["history_incomplete"] is False and after["missing_cash"] == []
    for figure in ("invested_usd", "taken_out_usd", "portfolio_value_usd", "profit_usd"):
        assert dec(after[figure]) == dec(before[figure]), figure


def test_a_coin_sold_without_ever_having_been_bought_came_in_at_what_it_brought(client, db, user):
    # sell 1 BTC @ 200, never bought: a BTC worth 200 came in. What it cost is unknown, so no
    # profit is made up. buy 1 ETH @ 150 out of it: no cash is missing.
    # Then 3 ETH @ 100 are sold, 1 is there (cost 150): 2 came in worth 200; realized 100 - 150 = -50
    trade(db, user, "BTC/USDT", "SELL", "1", "200", days_ago(9))
    trade(db, user, "ETH/USDT", "BUY", "1", "150", days_ago(8))
    trade(db, user, "ETH/USDT", "SELL", "3", "100", days_ago(7))
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"estimated": D("400")}
    assert money["missing_cash"] == []
    assert_money(money["portfolio_value_usd"], "350")
    assert_money(money["profit_usd"], "-50")
    assert booked(client, user) == D("-50")
    assert [reason.split(" more")[0] for reason in money["reasons"]] == ["1 BTC", "2 ETH"]


def test_a_withdrawal_of_more_than_was_recorded_came_in_first(client, db, user):
    # 1 BTC recorded at 100; 3 BTC worth 900 are sent on, fee 0.3 BTC. 2.3 BTC @ 300 = 690 came in.
    # out 900; profit 0 + 900 - 790 = 110: the gain on the recorded BTC (200) less the fee (90)
    # 40 USDT are sold on P2P without a balance: 40 in, 40 out
    transfer(db, user, "BTC", "deposit", "1", days_ago(9), usd="100")
    transfer(db, user, "BTC", "withdrawal", "3", days_ago(8), usd="900", fee="0.3")
    p2p(db, user, "withdrawal", "40", "11400 PKR", days_ago(7))
    settle(db, user)

    money = report(client, user)

    assert parts(money) == {"other_wallets": D("100"), "estimated": D("730")}
    assert parts(money, "taken_out_parts") == {"other_wallets": D("900"), "p2p": D("40")}
    assert missing(money) == {"USDT": D("40")}
    assert_money(money["profit_usd"], "110")


# ── Synced balances ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("held, came_in, went_out, absent", [
    ("40", "0", "0", {}),
    ("40.3", "0", "0", {}),                       # within the 1% slack a cost basis has
    ("100", "60", "0", {"USDT": D("60")}),        # 60 more than the history explains
    ("10", "0", "30", {}),                        # 30 left without a record
    (None, "0", "40", {}),
])
def test_synced_cash_above_and_below_the_recorded_balance(client, db, user, held, came_in, went_out, absent):
    # 100 USDT in, 0.6 BTC @ 100: the history ends with 40 USDT.
    set_price(db, "BTC", "100")
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    trade(db, user, "BTC/USDT", "BUY", "0.6", "100", days_ago(8))
    holding(db, user, "BTC", "0.6", "100")
    if held is not None:
        holding(db, user, "USDT", held, "1")
    settle(db, user, EXCHANGE)

    money = report(client, user)

    assert parts(money).get("estimated", D("0")) == D(came_in)
    assert parts(money, "taken_out_parts").get("estimated", D("0")) == D(went_out)
    assert missing(money) == absent
    if held != "40.3":
        assert_money(money["profit_usd"], "0")
        assert booked(client, user) == D("0")


def test_spent_cash_and_held_cash_without_a_record_are_two_different_sums(client, db, user):
    # No deposit recorded. buy 1 BTC @ 100: 100 were spent. The account still holds 25 USDT, so
    # 125 came in. As an opening balance those 125 explain it all and change nothing.
    set_price(db, "BTC", "130")
    trade(db, user, "BTC/USDT", "BUY", "1", "100", days_ago(8))
    holding(db, user, "BTC", "1", "100")
    holding(db, user, "USDT", "25", "1")
    settle(db, user, EXCHANGE)

    before = report(client, user)

    assert parts(before) == {"estimated": D("125")} and missing(before) == {"USDT": D("125")}
    assert_money(before["profit_usd"], "30")
    assert booked(client, user) == D("30")

    transfer(db, user, "USDT", "deposit", "125", days_ago(9), kind="opening")
    settle(db, user, EXCHANGE)
    after = report(client, user)
    assert parts(after) == {"opening_balances": D("125")}
    assert after["history_incomplete"] is False
    assert_money(after["profit_usd"], "30")


def test_synced_coins_the_history_does_not_explain(client, db, user):
    # 700 USDT in: 2 BTC @ 100, 1 SOL @ 100, 4 LTC @ 100 (2 @ 50, 2 @ 150) and cash 0.
    # held                              estimated
    #   BTC 5 (3 more) @ 100            in   3 x 100 = 300
    #   ETH 10, no history, basis 20    in  10 x 20  = 200
    #   LTC 1 (3 less), average 100     out  3 x 100 = 300
    #   SOL none (1 less)               out          = 100
    # 400 of the 500 are taken for unrecorded swaps of LTC and SOL, 100 came in.
    # invested 700 + 100 = 800; value 5 x 120 + 10 x 30 + 1 x 100 = 1000
    # profit 1000 - 800 = 200 = BTC 5 x 20 + ETH 10 x 10
    for symbol, price in (("BTC", "120"), ("ETH", "30"), ("LTC", "100"), ("SOL", "999")):
        set_price(db, symbol, price)
    transfer(db, user, "USDT", "deposit", "700", days_ago(20))
    trade(db, user, "BTC/USDT", "BUY", "2", "100", days_ago(19))
    trade(db, user, "SOL/USDT", "BUY", "1", "100", days_ago(18))
    trade(db, user, "LTC/USDT", "BUY", "2", "50", days_ago(17))
    trade(db, user, "LTC/USDT", "BUY", "2", "150", days_ago(16))
    for symbol, quantity, cost in (("BTC", "5", "111"), ("ETH", "10", "20"), ("LTC", "1", "100")):
        holding(db, user, symbol, quantity, cost)
    settle(db, user, EXCHANGE)

    money = report(client, user)

    assert parts(money) == {"other_wallets": D("700"), "estimated": D("100")}
    assert parts(money, "taken_out_parts") == {}
    assert_money(money["profit_usd"], "200")
    assert booked(client, user) == D("200")
    assert money["missing_cash"] == [] and len(money["reasons"]) == 5
    assert "(about 400.00 USD)" in money["reasons"][-1]
    assert "The account holds 3 BTC more than the history explains." in money["reasons"]
    assert "The account holds 1 SOL less than the history explains." in money["reasons"]


def test_a_swap_that_binance_convert_made_is_not_money_put_in_twice(client, db, user):
    # 100 USDT bought from a person, all of it converted to 1 BTC @ 100. VaultX
    # has no record of the conversion: it sees no USDT and an unexplained BTC.
    set_price(db, "BTC", "130")
    p2p(db, user, "deposit", "100", "28000 PKR", days_ago(9))
    holding(db, user, "BTC", "1", "100")
    settle(db, user, EXCHANGE)

    money = report(client, user)

    assert parts(money) == {"p2p": D("100")} and parts(money, "taken_out_parts") == {}
    assert_money(money["profit_usd"], "30")
    assert money["history_incomplete"] is True and "Binance Convert" in money["reasons"][-1]


def test_a_synced_coin_without_any_cost_is_unknown_not_free(client, db, user):
    transfer(db, user, "USDT", "deposit", "10", days_ago(20))
    set_price(db, "NEW", "5")
    holding(db, user, "USDT", "10", "1")
    holding(db, user, "NEW", "3", "0")
    settle(db, user, EXCHANGE)

    money = report(client, user)

    assert_money(money["invested_usd"], "10")
    assert money["profit_usd"] is None and "NEW" in money["note"]


# ── The pass over the history ───────────────────────────────────────────────

def random_history(db, account, rng):
    """A history that sells, spends and sends more than it has, with fees in every coin."""
    price = {"BTC": 100, "ETH": 10, "BNB": 5, "USDC": 1}
    for day in range(60, 0, -1):
        when = days_ago(day, hour=rng.randint(0, 23))
        amount = str(round(rng.uniform(0.1, 40), 4))
        if rng.random() < 0.25:
            transfer(db, account, rng.choice(["USDT", "USDC", "BTC", "BNB"]), rng.choice(["deposit", "withdrawal"]),
                     amount, when, usd=rng.choice([None, "50"]), fee=rng.choice(["0", "0.3"]))
            continue
        base, quote = rng.choice([("BTC", "USDT"), ("ETH", "USDT"), ("ETH", "BTC"), ("BNB", "USDC"),
                                  ("USDC", "USDT"), ("USDT", "TRY"), ("BTC", "TRY")])
        rate = str(round(price.get(base, 1) / price.get(quote, 1) * rng.uniform(0.8, 1.2), 4))
        trade(db, account, f"{base}/{quote}", rng.choice(["BUY", "SELL"]), amount, rate, when,
              fee=rng.choice(["0", "0.02"]), fee_asset=rng.choice([base, quote, "BNB", "USDT"]))


@pytest.mark.parametrize("seed", range(6))
def test_the_balances_are_the_replays_and_the_missing_cash_is_the_smallest_that_helps(db, user, seed):
    random_history(db, user, random.Random(seed))

    def read():
        history = AccountHistory(db, user.id)
        return money_flow(history.trades(), history.transfers(), history.converter), history.replay()

    flow, positions = read()
    assert flow.balances == {
        symbol: position[0] + position[2] for symbol, position in positions.items() if position[0] + position[2] > 0
    }
    assert flow.missing_cash    # these histories always run short of something
    assert MoneyFlow.restore(json.loads(json.dumps(flow.dump()))) == flow

    total = sum(flow.missing_cash.values())
    openings = [transfer(db, user, symbol, "deposit", str(amount), days_ago(99), kind="opening")
                for symbol, amount in flow.missing_cash.items()]
    explained, _ = read()
    assert explained.missing_cash == {} and explained.opening_in == total
    assert (explained.coins_in, explained.fiat_in, explained.balances) == (flow.coins_in, flow.fiat_in, flow.balances)
    for opening in openings:
        opening.amount -= D("0.00000001")
    db.commit()
    assert set(read()[0].missing_cash.values()) == {D("0.00000001")}


# ── Endpoints ───────────────────────────────────────────────────────────────

def test_an_empty_account(client, user):
    money = report(client, user)

    assert_money(money["invested_usd"], "0")
    assert_money(money["taken_out_usd"], "0")
    assert_money(money["portfolio_value_usd"], "0")
    assert money["profit_usd"] is None and money["profit_percent"] is None
    assert money["p2p"] == [] and money["missing_cash"] == [] and money["history_incomplete"] is False


def test_guests_can_read_it_and_nobody_sees_anothers_money(client, db, user, other_user, demo_user, guest_headers):
    p2p(db, user, "deposit", "123.45", "34566 PKR", days_ago(9))
    p2p(db, demo_user, "deposit", "70", "19600 PKR", days_ago(9))
    settle(db, user)
    settle(db, demo_user)

    assert_money(report(client, user)["invested_usd"], "123.45")
    assert_money(get(client, guest_headers, "/api/portfolio/money")["money"]["invested_usd"], "70")
    others = report(client, other_user)
    assert others["p2p"] == [] and dec(others["invested_usd"]) == 0
    assert client.get("/api/portfolio/money").status_code == 401


def test_a_write_is_visible_at_once_and_nothing_is_computed_twice(client, db, user, monkeypatch):
    import services.analytics.money_flow as module

    calls, original = [], module.money_flow
    monkeypatch.setattr(module, "money_flow", lambda *args: calls.append(1) or original(*args))
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    settle(db, user)
    for _ in range(2):
        assert_money(report(client, user)["invested_usd"], "100")
    assert len(calls) == 1

    version = user_version(user.id)
    post_trade(client, user, "BTCUSDT", "BUY", "3", "50", days_ago(8))
    assert user_version(user.id) > version
    assert_money(report(client, user)["invested_usd"], "150")
    assert len(calls) == 2


def test_one_coins_invested_is_still_what_was_spent_on_it(client, db, user):
    # 100 USDT in; 1 BTC @ 100, sold @ 150, 1 BTC @ 120, now 120: BTC took 220, the account 100.
    set_price(db, "BTC", "120")
    transfer(db, user, "USDT", "deposit", "100", days_ago(9))
    for number, step in enumerate([("BUY", "1", "100"), ("SELL", "1", "150"), ("BUY", "1", "120")]):
        trade(db, user, "BTC/USDT", *step, days_ago(8 - number))
    settle(db, user)

    assert_money(report(client, user)["invested_usd"], "100")
    single = get(client, user.headers, "/api/pnl/BTC")["pnl"]
    assert_money(single["total_invested_capital"], "220")
    assert_money(single["total_pnl_percentage"], "22.7273")       # 50 / 220
    filtered = get(client, user.headers, "/api/pnl/comprehensive?days=0&symbol=BTC")["pnl_summary"]
    assert_money(filtered["total_invested_capital"], "220")
    row = get(client, user.headers, "/api/pnl")["assets"]
    assert_money(next(a for a in row if a["symbol"] == "BTC")["total_pnl_percentage"], "22.7273")
