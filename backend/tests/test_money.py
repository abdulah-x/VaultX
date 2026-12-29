"""Money maths on small ledgers whose answers are worked out by hand.

The cost rule under test is the one the code documents: MOVING-AVERAGE cost
per asset (api/trade_import.py::replay_realized_pnl), not FIFO. Each test
states its arithmetic; every amount is asserted exactly, and must arrive as a
decimal string.
"""
from datetime import timedelta
from decimal import Decimal

import pytest

from api.trade_import import realize_sell, replay_realized_pnl
from core.decimal_utils import format_decimal, percent, stringify_decimals
from database.models import CurrentPrice, Holding, Trade

from tests.support import (
    asset, assert_error, assert_money, days_ago, holding, post_trade, price_point, set_price, utc_now,
)


def get(client, account, path):
    response = client.get(path, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def realized_of(db, trade_id):
    db.expire_all()
    return db.query(Trade.realized_pnl_usd).filter(Trade.id == trade_id).scalar()


def stored_holding(db, account, symbol):
    db.expire_all()
    return db.query(Holding).filter(
        Holding.user_id == account.id, Holding.asset_id == asset(db, symbol).id
    ).one()


# ── The worked example ──────────────────────────────────────────────────────
#
#   BTC   buy 2 @ 100            position 2, cost 200
#         buy 2 @ 200            position 4, cost 600, average 150
#         sell 1 @ 300           cost out 150 -> realized +150   (FIFO would say +200)
#         sell 1 @ 120           cost out 150 -> realized  -30   position 2, cost 300
#   ETH   buy 10 @ 50            position 10, cost 500
#   SOL   buy 4 @ 10, sell 4 @ 12.5      realized +10, position closed
#   XYZ   buy 5 @ 4              position 5, cost 20, and XYZ has no price anywhere
#
#   prices now: BTC 250, ETH 40
#
#   BTC   value 500, unrealized +200 (200/300 = 66.6667%)
#   ETH   value 400, unrealized -100 (-100/500 = -20%)
#   USDT  cash, never below zero: buys 200, 400 -> 0; sells +300, +120 -> 420;
#         ETH buy 500 -> 0 (only 420 there); SOL buy 40 -> 0; SOL sell +50 -> 50;
#         XYZ buy 20 -> 30.  30 USDT at 1 USD: value 30, cost 30, unrealized 0
#   total value 930, cost basis 830, unrealized +100 (100/830 = 12.0482%)   XYZ left out
#   realized 150 - 30 + 10 = 130;  total P&L 230
#   money put in: no deposit is recorded, so it is the cash the buys needed beyond what
#   there was: 200 + 400 (BTC) + 80 (ETH, 420 there) + 40 (SOL) = 720;  total return
#   230/720 = 31.9444%.  Spent on coins by BUYs = 600 + 500 + 40 + 20 = 1160

@pytest.fixture
def ledger(client, db, user):
    ids = {}
    ids["buy1"] = post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(20))["trade"]["id"]
    ids["buy2"] = post_trade(client, user, "BTCUSDT", "BUY", "2", "200", days_ago(19))["trade"]["id"]
    ids["sell1"] = post_trade(client, user, "BTCUSDT", "SELL", "1", "300", days_ago(18))["trade"]["id"]
    ids["sell2"] = post_trade(client, user, "BTCUSDT", "SELL", "1", "120", days_ago(17))["trade"]["id"]
    post_trade(client, user, "ETHUSDT", "BUY", "10", "50", days_ago(16))
    post_trade(client, user, "SOLUSDT", "BUY", "4", "10", days_ago(15))
    ids["sol_sell"] = post_trade(client, user, "SOLUSDT", "SELL", "4", "12.5", days_ago(14))["trade"]["id"]
    post_trade(client, user, "XYZUSDT", "BUY", "5", "4", days_ago(13))
    set_price(db, "BTC", "250")
    set_price(db, "ETH", "40")
    return ids


def test_realized_pnl_per_trade_uses_the_moving_average_cost(client, db, user, ledger):
    assert realized_of(db, ledger["buy1"]) is None  # a BUY realizes nothing
    assert realized_of(db, ledger["sell1"]) == Decimal("150")
    assert realized_of(db, ledger["sell2"]) == Decimal("-30")
    assert realized_of(db, ledger["sol_sell"]) == Decimal("10")

    listed = {t["id"]: t for t in get(client, user, "/api/trades/manual")["data"]["trades"]}
    assert_money(listed[ledger["sell1"]]["realized_pnl_usd"], "150")
    assert_money(listed[ledger["sell2"]]["realized_pnl_usd"], "-30")
    assert listed[ledger["buy2"]]["realized_pnl_usd"] is None


def test_holdings_carry_the_remaining_quantity_at_average_cost(client, db, user, ledger):
    btc = stored_holding(db, user, "BTC")
    assert (btc.total_quantity, btc.total_cost_usd, btc.average_cost_usd) == (
        Decimal("2"), Decimal("300"), Decimal("150"))
    assert btc.realized_pnl_usd == Decimal("120")
    eth = stored_holding(db, user, "ETH")
    assert (eth.total_quantity, eth.total_cost_usd, eth.average_cost_usd) == (
        Decimal("10"), Decimal("500"), Decimal("50"))
    sol = stored_holding(db, user, "SOL")
    assert (sol.total_quantity, sol.total_cost_usd) == (Decimal("0"), Decimal("0"))
    # The USDT the sells brought in and the later buys did not spend is cash, at 1 USD a unit.
    usdt = stored_holding(db, user, "USDT")
    assert (usdt.total_quantity, usdt.total_cost_usd, usdt.average_cost_usd) == (
        Decimal("30"), Decimal("30"), Decimal("1"))
    assert db.query(Holding).filter(Holding.user_id == user.id).count() == 5


def test_pnl_summary_totals(client, user, ledger):
    summary = get(client, user, "/api/pnl")["summary"]

    assert_money(summary["total_portfolio_value"], "930")
    assert_money(summary["total_invested"], "830")
    assert_money(summary["total_unrealized_pnl"], "100")
    assert_money(summary["total_unrealized_pnl_percentage"], "12.0482")
    assert_money(summary["total_realized_pnl"], "130")
    assert_money(summary["total_pnl"], "230")
    assert_money(summary["total_invested_capital"], "720")
    assert_money(summary["total_spent_on_coins"], "1160")
    assert_money(summary["total_pnl_percentage"], "31.9444")
    assert summary["asset_count"] == 4  # BTC, ETH, XYZ and the USDT cash
    assert summary["profitable_assets"] == 1 and summary["losing_assets"] == 1
    assert summary["unknown_realized_trades"] == 0 and summary["non_usd_trades_excluded"] == 0
    assert summary["unpriced_assets"] == ["XYZ"]
    assert_money(summary["unpriced_cost_basis"], "20")


def test_pnl_per_asset_rows(client, user, ledger):
    body = get(client, user, "/api/pnl")
    rows = {row["symbol"]: row for row in body["assets"]}

    btc = rows["BTC"]
    assert_money(btc["quantity"], "2")
    assert_money(btc["average_buy_price"], "150")
    assert_money(btc["current_price"], "250")
    assert_money(btc["total_cost"], "300")
    assert_money(btc["current_value"], "500")
    assert_money(btc["unrealized_pnl"], "200")
    assert_money(btc["unrealized_pnl_percentage"], "66.6667")
    assert_money(btc["realized_pnl"], "120")
    assert_money(btc["total_pnl"], "320")
    assert_money(btc["total_pnl_percentage"], "53.3333")  # 320 over the 600 put into BTC

    eth = rows["ETH"]
    assert_money(eth["current_value"], "400")
    assert_money(eth["unrealized_pnl"], "-100")
    assert_money(eth["unrealized_pnl_percentage"], "-20")
    assert_money(eth["total_pnl"], "-100")

    # Largest value first; a holding without a value goes last.
    assert [row["symbol"] for row in body["assets"]] == ["BTC", "ETH", "USDT", "XYZ"]
    assert body["performance"]["best_performer"]["symbol"] == "BTC"
    assert body["performance"]["worst_performer"]["symbol"] == "ETH"
    # Sold out completely, so it is not a position any more, but its gain still counts.
    (closed,) = body["closed_positions"]
    assert closed["symbol"] == "SOL"
    assert_money(closed["realized_pnl"], "10")


def test_an_unpriced_holding_is_flagged_not_valued(client, user, ledger):
    pnl_row = next(r for r in get(client, user, "/api/pnl")["assets"] if r["symbol"] == "XYZ")
    assert pnl_row["price_available"] is False
    for field in ("current_price", "current_value", "unrealized_pnl", "unrealized_pnl_percentage",
                  "total_pnl", "total_pnl_percentage"):
        assert pnl_row[field] is None, field
    assert_money(pnl_row["total_cost"], "20")  # what was paid is still known

    portfolio = get(client, user, "/api/portfolio/summary")["portfolio_summary"]
    held = next(h for h in portfolio["holdings"] if h["asset_symbol"] == "XYZ")
    assert held["price_available"] is False
    assert held["current_value_usd"] is None and held["unrealized_pnl_usd"] is None
    assert held["portfolio_percentage"] is None
    # Never reported as a 100% loss: the totals simply leave it out and say so.
    assert_money(portfolio["total_portfolio_value_usd"], "930")
    assert_money(portfolio["total_cost_usd"], "830")
    assert portfolio["unpriced_assets"] == ["XYZ"]
    assert_money(portfolio["unpriced_cost_basis"], "20")

    unrealized = get(client, user, "/api/pnl/unrealized")
    assert unrealized["summary"]["unpriced_assets"] == ["XYZ"]
    assert_money(unrealized["summary"]["total_current_value_usd"], "930")
    assert unrealized["summary"]["holdings_count"] == 4
    assert_money(unrealized["summary"]["win_rate"], "33.3333")  # 1 of the 3 priced holdings (cash gains nothing)


def test_portfolio_totals_and_allocation(client, user, ledger):
    portfolio = get(client, user, "/api/portfolio/summary")["portfolio_summary"]

    assert_money(portfolio["total_portfolio_value_usd"], "930")
    assert_money(portfolio["total_cost_usd"], "830")
    assert_money(portfolio["total_unrealized_pnl_usd"], "100")
    assert_money(portfolio["total_unrealized_pnl_percentage"], "12.0482")
    assert portfolio["asset_count"] == 4
    held = {h["asset_symbol"]: h for h in portfolio["holdings"]}
    assert set(held) == {"BTC", "ETH", "USDT", "XYZ"}  # the closed SOL position is not a holding
    assert_money(held["USDT"]["current_value_usd"], "30")
    assert_money(held["BTC"]["total_quantity"], "2")
    assert_money(held["BTC"]["average_cost_usd"], "150")
    assert_money(held["BTC"]["cost_basis_usd"], "300")
    assert_money(held["BTC"]["current_value_usd"], "500")
    assert_money(held["BTC"]["portfolio_percentage"], "53.7634")  # 500/930
    assert_money(held["ETH"]["portfolio_percentage"], "43.0108")  # 400/930

    listed = get(client, user, "/api/portfolio/holdings")
    assert listed["total_holdings"] == 4 and listed["holdings"] == portfolio["holdings"]

    overview = get(client, user, "/api/overview")["summary"]
    assert_money(overview["total_value_usd"], "930")
    assert_money(overview["total_cost_usd"], "830")
    assert_money(overview["total_pnl_usd"], "100")
    assert_money(overview["total_pnl_percentage"], "12.0482")


def test_every_summary_endpoint_reports_the_same_totals(client, user, ledger):
    pnl = get(client, user, "/api/pnl")["summary"]

    assert get(client, user, "/api/pnl/summary")["summary"] == pnl
    assert get(client, user, "/api/pnl/details")["summary"] == pnl

    kpis = get(client, user, "/api/portfolio/kpis")["kpis"]
    assert_money(kpis["portfolio_value_usd"], "930")
    assert_money(kpis["invested_usd"], "830")
    assert_money(kpis["invested_capital_usd"], "720")
    assert_money(kpis["money"]["invested_usd"], "720")
    assert_money(kpis["spent_on_coins_usd"], "1160")
    assert_money(kpis["capital_gain"]["total_usd"], "230")
    assert_money(kpis["capital_gain"]["total_percent"], "31.9444")
    assert_money(kpis["capital_gain"]["unrealized_usd"], "100")
    assert_money(kpis["capital_gain"]["realized_usd"], "130")
    assert kpis["unpriced_assets"] == ["XYZ"]

    comprehensive = get(client, user, "/api/pnl/comprehensive?days=0")["pnl_summary"]
    assert_money(comprehensive["total_portfolio_value"], "930")
    assert_money(comprehensive["realized_pnl"], "130")
    assert_money(comprehensive["unrealized_pnl"], "100")
    assert_money(comprehensive["total_pnl"], "230")
    assert_money(comprehensive["total_pnl_percentage"], "31.9444")
    assert_money(comprehensive["total_invested_capital"], "720")
    assert_money(comprehensive["total_spent_on_coins"], "1160")


def test_the_single_asset_report(client, user, ledger):
    by_asset = get(client, user, "/api/pnl/BTC")
    by_pair = get(client, user, "/api/pnl/btcusdt")

    assert by_asset["symbol"] == by_pair["symbol"] == "BTC"
    assert by_asset["pnl"] == by_pair["pnl"]
    assert_money(by_asset["current_holding"]["quantity"], "2")
    assert_money(by_asset["current_holding"]["average_price"], "150")
    assert_money(by_asset["pnl"]["unrealized_pnl"], "200")
    assert_money(by_asset["pnl"]["realized_pnl"], "120")
    assert_money(by_asset["pnl"]["total_pnl"], "320")
    assert_money(by_asset["pnl"]["total_pnl_percentage"], "53.3333")
    summary = by_asset["trading_summary"]
    assert (summary["total_trades"], summary["buy_trades"], summary["sell_trades"]) == (4, 2, 2)
    assert_money(summary["total_bought"], "4")
    assert_money(summary["total_sold"], "2")
    assert_money(summary["total_buy_cost"], "600")       # 2x100 + 2x200
    assert_money(summary["total_sell_revenue"], "420")   # 300 + 120
    assert_money(summary["net_position"], "2")

    assert_error(client.get("/api/pnl/NOSUCHCOIN", headers=user.headers), 404, "NOT_FOUND")


def test_todays_change_reprices_current_holdings_at_yesterdays_price(client, db, user):
    # 2 BTC, worth 200 each thirty hours ago and 250 now: +100, which is 25%.
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(5))
    price_point(db, "BTC", "200", utc_now() - timedelta(hours=30))
    set_price(db, "BTC", "250")

    gain = get(client, user, "/api/portfolio/kpis")["kpis"]["capital_gain"]

    assert_money(gain["today_usd"], "100")
    assert_money(gain["today_percent"], "25")


# ── Selling what was never bought ───────────────────────────────────────────

def test_a_sale_with_no_recorded_purchase_has_unknown_pnl_not_zero(client, db, user):
    response = post_trade(client, user, "BTCUSDT", "SELL", "1", "100", days_ago(3))

    assert response["trade"]["realized_pnl_usd"] is None
    assert response["warnings"]
    summary = get(client, user, "/api/pnl")["summary"]
    assert summary["unknown_realized_trades"] == 1
    assert_money(summary["total_realized_pnl"], "0")


def test_only_the_covered_part_of_an_oversized_sale_is_realized(client, db, user):
    # Bought 1 @ 100, sold 3 @ 200. Only 1 of the 3 has a known cost:
    # its share of the proceeds is 600 x 1/3 = 200, less its cost 100 = +100.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(3))
    sale = post_trade(client, user, "BTCUSDT", "SELL", "3", "200", days_ago(2))

    assert_money(sale["trade"]["realized_pnl_usd"], "100")
    assert stored_holding(db, user, "BTC").total_quantity == Decimal("0")


# ── Fees ────────────────────────────────────────────────────────────────────

def test_a_fee_paid_in_the_base_asset_reduces_what_was_received(client, db, user):
    # Buy 1 BTC for 99.9, fee 0.001 BTC: 0.999 BTC arrive, costing 99.9 -> 100 each.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "99.9", days_ago(10), fee="0.001", fee_asset="BTC")
    btc = stored_holding(db, user, "BTC")
    assert (btc.total_quantity, btc.total_cost_usd, btc.average_cost_usd) == (
        Decimal("0.999"), Decimal("99.9"), Decimal("100"))

    # Sell 0.5 @ 120: proceeds 60, cost 50 -> +10. (Ignoring the fee would give +10.05.)
    first = post_trade(client, user, "BTCUSDT", "SELL", "0.5", "120", days_ago(9))
    assert_money(first["trade"]["realized_pnl_usd"], "10")

    # Sell 0.2 @ 150 with a 0.001 BTC fee: proceeds 30, cost 20 -> +10, and the
    # fee takes another 0.001 BTC (cost 0.1) out of the position without proceeds.
    second = post_trade(client, user, "BTCUSDT", "SELL", "0.2", "150", days_ago(8), fee="0.001", fee_asset="BTC")
    assert_money(second["trade"]["realized_pnl_usd"], "10")
    btc = stored_holding(db, user, "BTC")
    assert (btc.total_quantity, btc.total_cost_usd, btc.average_cost_usd) == (
        Decimal("0.298"), Decimal("29.8"), Decimal("100"))


def test_a_fee_paid_in_bnb_moves_no_position(client, db, user):
    post_trade(client, user, "ETHUSDT", "BUY", "1", "100", days_ago(10), fee="0.01", fee_asset="BNB")
    sale = post_trade(client, user, "ETHUSDT", "SELL", "1", "130", days_ago(9), fee="0.01", fee_asset="BNB")

    assert_money(sale["trade"]["realized_pnl_usd"], "30")  # exactly 130 - 100
    held = {symbol for (symbol,) in db.query(Holding.asset_id).filter(
        Holding.user_id == user.id, Holding.total_quantity != 0).all()}
    # No ETH left, and no BNB position, positive or negative: only the 130 USDT the sale brought in.
    assert held == {asset(db, "USDT").id}
    assert stored_holding(db, user, "USDT").total_quantity == Decimal("130")


def test_a_fee_paid_in_the_quote_stablecoin_does_not_change_cost(client, db, user):
    post_trade(client, user, "ETHUSDT", "BUY", "1", "100", days_ago(10), fee="0.1", fee_asset="USDT")

    assert stored_holding(db, user, "ETH").total_cost_usd == Decimal("100")


def test_fee_breakdown_values_each_fee_in_usd(client, db, user):
    # 0.001 BTC at 200 = 0.20;  0.01 BNB twice at 300 = 6.00;  0.1 USDT = 0.10
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10), fee="0.001", fee_asset="BTC")
    post_trade(client, user, "ETHUSDT", "BUY", "1", "100", days_ago(9), fee="0.01", fee_asset="BNB")
    post_trade(client, user, "ETHUSDT", "SELL", "1", "130", days_ago(8), fee="0.01", fee_asset="BNB")
    post_trade(client, user, "SOLUSDT", "BUY", "1", "10", days_ago(7), fee="0.1", fee_asset="USDT")
    post_trade(client, user, "SOLUSDT", "BUY", "1", "10", days_ago(6))  # no fee
    set_price(db, "BTC", "200")
    set_price(db, "BNB", "300")

    fees = get(client, user, "/api/trades/fees")["fees"]

    assert_money(fees["total_usd"], "6.3")
    assert_money(fees["by_asset"]["BTC"]["amount"], "0.001")
    assert_money(fees["by_asset"]["BTC"]["usd_value"], "0.2")
    assert_money(fees["by_asset"]["BNB"]["amount"], "0.02")
    assert_money(fees["by_asset"]["BNB"]["usd_value"], "6")
    assert fees["by_asset"]["BNB"]["count"] == 2
    assert_money(fees["by_asset"]["USDT"]["usd_value"], "0.1")
    assert_money(fees["bnb"]["fees_paid_usd"], "6")
    assert_money(fees["bnb"]["estimated_savings_usd"], "2")  # 6 x 0.25/0.75
    # Manual trades do not say maker or taker, and are not guessed into either.
    assert_money(fees["unknown_maker_taker_usd"], "6.3")
    assert_money(fees["maker_usd"], "0")
    assert fees["unpriced_assets"] == []

    metrics = get(client, user, "/api/pnl/performance?days=0")["performance_metrics"]
    assert_money(metrics["total_fees"], "6.3")
    assert_money(metrics["total_volume"], "350")        # 100 + 100 + 130 + 10 + 10
    assert_money(metrics["fee_percentage"], "1.8")      # 6.3 / 350


def test_a_fee_in_an_asset_without_a_price_is_named_not_dropped(client, db, user):
    post_trade(client, user, "ETHUSDT", "BUY", "1", "100", days_ago(9), fee="0.01", fee_asset="BNB")
    post_trade(client, user, "ETHUSDT", "BUY", "1", "100", days_ago(8), fee="0.5", fee_asset="USDT")

    fees = get(client, user, "/api/trades/fees")["fees"]

    assert fees["unpriced_assets"] == ["BNB"]
    assert_money(fees["by_asset"]["BNB"]["amount"], "0.01")  # the amount is real
    assert_money(fees["total_usd"], "0.5")                   # but has no USD value to add


def test_the_trade_based_section_agrees_with_recorded_realized_pnl(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "99.9", days_ago(10), fee="0.001", fee_asset="BTC")
    post_trade(client, user, "BTCUSDT", "SELL", "0.5", "120", days_ago(9))
    set_price(db, "BTC", "120")

    detail = get(client, user, "/api/pnl/comprehensive?days=0")["detailed_pnl"]

    assert_money(detail["realized_vs_unrealized"]["realized_pnl"], "10")
    assert_money(detail["trade_based"]["realized_pnl"], "10")
    assert_money(detail["trade_based"]["assets"][0]["current_position"], "0.499")


# ── Pairs not quoted in dollars ─────────────────────────────────────────────

def test_a_crypto_quoted_pair_moves_both_assets_at_the_usd_rate_of_the_time(client, db, user):
    # buy 2 BTC @ 100 USDT              BTC: 2, cost 200
    # buy 10 ETH @ 0.05 BTC = 0.5 BTC, when BTC was 400 USD -> 200 USD
    #                                   ETH: 10, cost 200;  BTC: 1.5, cost 150
    # sell 10 ETH @ 30 USDT = 300       realized 300 - 200 = +100
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(10))
    price_point(db, "BTC", "400", days_ago(9))
    swap = post_trade(client, user, "ETH/BTC", "BUY", "10", "0.05", days_ago(9))
    assert swap["trade"]["symbol"] == "ETHBTC" and swap["trade"]["quote_asset"] == "BTC"
    assert_money(swap["trade"]["quote_quantity"], "0.5")

    btc, eth = stored_holding(db, user, "BTC"), stored_holding(db, user, "ETH")
    assert (btc.total_quantity, btc.total_cost_usd) == (Decimal("1.5"), Decimal("150"))
    assert (eth.total_quantity, eth.total_cost_usd, eth.average_cost_usd) == (
        Decimal("10"), Decimal("200"), Decimal("20"))

    sale = post_trade(client, user, "ETHUSDT", "SELL", "10", "30", days_ago(8))
    assert_money(sale["trade"]["realized_pnl_usd"], "100")

    summary = get(client, user, "/api/pnl")["summary"]
    assert_money(summary["total_realized_pnl"], "100")
    assert summary["non_usd_trades_excluded"] == 0
    # Capital put in: 200 USDT for BTC, and the ETH purchase valued at 200 USD.
    capital = get(client, user, "/api/pnl/ETH")["pnl"]
    assert_money(capital["total_invested_capital"], "200")


def test_a_crypto_quoted_trade_without_a_usd_rate_is_unknown_not_guessed(client, db, user):
    # No BTC price is stored anywhere, so 0.5 BTC has no dollar value.
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(10))
    post_trade(client, user, "ETH/BTC", "BUY", "10", "0.05", days_ago(9))
    sale = post_trade(client, user, "ETHUSDT", "SELL", "10", "30", days_ago(8))

    assert sale["trade"]["realized_pnl_usd"] is None
    assert sale["warnings"]
    summary = get(client, user, "/api/pnl")["summary"]
    assert summary["unknown_realized_trades"] == 1
    assert summary["non_usd_trades_excluded"] == 1
    assert_money(summary["total_realized_pnl"], "0")
    # The BTC that paid for it still left the position.
    assert stored_holding(db, user, "BTC").total_quantity == Decimal("1.5")


# ── Reporting windows ───────────────────────────────────────────────────────
#
#   400 days ago  buy 1 BTC @ 100
#   380 days ago  sell 0.5 @ 160     realized 80 - 50 = +30
#     5 days ago  sell 0.25 @ 200    realized 50 - 25 = +25
#   all time: realized 55, volume 100 + 80 + 50 = 230, 3 trades
#   last 30 days: realized 25, volume 50, 1 trade

@pytest.fixture
def long_history(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(400))
    post_trade(client, user, "BTCUSDT", "SELL", "0.5", "160", days_ago(380))
    post_trade(client, user, "BTCUSDT", "SELL", "0.25", "200", days_ago(5))
    set_price(db, "BTC", "200")


def test_days_zero_means_all_history(client, user, long_history):
    everything = get(client, user, "/api/pnl/comprehensive?days=0")

    assert everything["all_history"] is True and everything["period_days"] == 0
    summary = everything["pnl_summary"]
    assert summary["total_trades"] == 3
    assert_money(summary["total_volume"], "230")
    assert_money(summary["realized_pnl"], "55")
    assert_money(summary["period_realized_pnl"], "55")
    series = everything["detailed_pnl"]["time_series"]
    assert series["trading_days"] == 2
    assert_money(series["cumulative_pnl"], "55")
    assert sorted(Decimal(v) for v in series["daily_pnl"].values()) == [Decimal("25"), Decimal("30")]

    performance = get(client, user, "/api/pnl/performance?days=0")
    assert performance["all_history"] is True and performance["period_days"] == 0
    assert performance["performance_metrics"]["total_trades"] == 3


def test_a_window_limits_the_period_figures_but_not_the_cost_basis(client, user, long_history):
    recent = get(client, user, "/api/pnl/comprehensive?days=30")

    assert recent["all_history"] is False and recent["period_days"] == 30
    summary = recent["pnl_summary"]
    assert summary["total_trades"] == 1
    assert_money(summary["total_volume"], "50")
    assert_money(summary["period_realized_pnl"], "25")
    # All-time figures are unchanged, and the sale inside the window was costed
    # against the purchase 400 days ago.
    assert_money(summary["realized_pnl"], "55")
    assert_money(summary["unrealized_pnl"], "25")   # 0.25 BTC: worth 50, cost 25
    assert_money(summary["total_pnl"], "80")


def test_the_realized_report_covers_its_window_and_states_the_all_time_total(client, user, long_history):
    report = get(client, user, "/api/pnl/realized")  # 30 days

    assert report["period_days"] == 30
    assert_money(report["summary"]["total_realized_pnl"], "25")
    assert_money(report["summary"]["all_time_realized_pnl"], "55")
    assert report["summary"]["total_trades"] == 1 and report["summary"]["profitable_trades"] == 1
    assert_money(report["summary"]["win_rate"], "100")
    assert report["summary"]["profit_loss_ratio"] is None  # no losses: undefined, not zero
    (trade,) = report["trades"]
    assert_money(trade["realized_pnl"], "25")
    assert_money(trade["quantity"], "0.25")

    history = get(client, user, "/api/pnl/history?days=7")
    assert_money(history["statistics"]["total_realized_pnl"], "25")
    assert_money(history["statistics"]["all_time_realized_pnl"], "55")
    assert len(history["history"]) == 8
    assert_money(history["history"][-1]["cumulative_realized_pnl"], "25")


@pytest.mark.parametrize("path", [
    "/api/pnl/comprehensive?days=-1",
    "/api/pnl/comprehensive?days=3651",
    "/api/pnl/performance?days=-1",
    "/api/pnl/realized?days=0",      # this report has no "all history" mode
    "/api/pnl/history?days=0",
    "/api/pnl/realized?days=366",
])
def test_out_of_range_windows_are_rejected(client, user, path):
    assert_error(client.get(path, headers=user.headers), 422, "VALIDATION_ERROR")


# ── Price precedence ────────────────────────────────────────────────────────

def test_price_precedence_live_then_snapshot_then_stablecoin_then_unpriced(client, db, user):
    holding(db, user, "AAA", "2", "10", current_price_usd=Decimal("15"))   # live 20 wins over snapshot 15
    holding(db, user, "BBB", "2", "10", current_price_usd=Decimal("15"))   # no live price: snapshot 15
    holding(db, user, "USDC", "50", "1")                                    # stablecoin: 1
    holding(db, user, "CCC", "2", "10")                                     # nothing: unpriced
    holding(db, user, "DDD", "2", "10")                                     # a live price of 0 is not a price
    set_price(db, "AAA", "20")
    set_price(db, "DDD", "0")

    portfolio = get(client, user, "/api/portfolio/summary")["portfolio_summary"]

    held = {h["asset_symbol"]: h for h in portfolio["holdings"]}
    assert_money(held["AAA"]["current_price_usd"], "20")
    assert_money(held["BBB"]["current_price_usd"], "15")
    assert_money(held["USDC"]["current_price_usd"], "1")
    assert held["CCC"]["current_price_usd"] is None and held["DDD"]["current_price_usd"] is None
    assert portfolio["unpriced_assets"] == ["CCC", "DDD"]
    assert_money(portfolio["unpriced_cost_basis"], "40")
    assert_money(portfolio["total_portfolio_value_usd"], "120")   # 40 + 30 + 50
    assert_money(portfolio["total_cost_usd"], "90")               # 20 + 20 + 50
    assert_money(portfolio["total_unrealized_pnl_usd"], "30")
    assert portfolio["asset_count"] == 5


def test_an_empty_account_reports_zeros_not_errors(client, user):
    summary = get(client, user, "/api/pnl")["summary"]
    assert_money(summary["total_portfolio_value"], "0")
    assert_money(summary["total_pnl_percentage"], "0")
    assert summary["asset_count"] == 0 and summary["unpriced_assets"] == []

    portfolio = get(client, user, "/api/portfolio/summary")
    assert portfolio["message"] == "No holdings found for user"
    assert_money(portfolio["portfolio_summary"]["total_portfolio_value_usd"], "0")

    comprehensive = get(client, user, "/api/pnl/comprehensive?days=0")
    assert comprehensive["message"] == "No portfolio or trade data found"
    assert comprehensive["pnl_summary"]["performance_rating"] is None


# ── The arithmetic itself ───────────────────────────────────────────────────

def test_realize_sell():
    D = Decimal
    # 4 held at a cost of 600; sell 1 for 300: cost out 150, gain 150.
    assert realize_sell(D("4"), D("600"), D("1"), D("300")) == (D("150"), D("1"), D("150"))
    # Selling more than is held: only the held part is costed.
    assert realize_sell(D("1"), D("100"), D("3"), D("600")) == (D("100"), D("1"), D("100"))
    # Nothing held, or no USD value for the proceeds: unknown.
    assert realize_sell(D("0"), D("0"), D("1"), D("100")) == (None, D("0"), D("0"))
    assert realize_sell(D("2"), D("100"), D("1"), None) == (None, D("1"), D("50"))
    assert realize_sell(D("2"), D("100"), D("0"), D("0")) == (None, D("0"), D("0"))


def test_replay_is_per_asset_across_pairs():
    D = Decimal
    when = days_ago(1)

    def trade(key, side, base, quote, quantity, quote_quantity, **extra):
        return dict(key=key, side=side, base=base, quote=quote, quantity=D(quantity),
                    quote_quantity=D(quote_quantity), commission=D("0"), commission_asset=None,
                    executed_at=when, **extra)

    positions = {}
    results = replay_realized_pnl([
        trade(1, "BUY", "BTC", "USDT", "1", "100"),
        trade(2, "BUY", "BTC", "USDC", "1", "300"),     # another pair, same asset: average 200
        trade(3, "SELL", "BTC", "FDUSD", "1", "250"),   # +50 against the blended cost
    ], lambda symbol, at: None, positions)

    assert results == {1: None, 2: None, 3: D("50")}
    assert positions["BTC"][0] == D("1") and positions["BTC"][1] == D("200")


def test_percent_rounds_half_even_to_four_places_and_has_no_base_below_zero():
    assert percent(Decimal("1"), Decimal("3")) == Decimal("33.3333")
    assert percent(Decimal("2"), Decimal("3")) == Decimal("66.6667")
    assert percent(Decimal("1"), Decimal("800000")) == Decimal("0.0001")   # 0.000125 -> 0.0001
    assert percent(Decimal("3"), Decimal("800000")) == Decimal("0.0004")   # 0.000375 -> 0.0004
    assert percent(Decimal("5"), Decimal("0")) == Decimal("0")
    assert percent(Decimal("5"), Decimal("-10")) == Decimal("0")
    assert percent(None, Decimal("10")) == Decimal("0")


def test_money_is_serialised_as_plain_decimal_strings():
    assert format_decimal(Decimal("0E-8")) == "0.00000000"
    assert format_decimal(Decimal("-0.00000000")) == "0.00000000"
    assert format_decimal(Decimal("1.3E-7")) == "0.00000013"
    assert format_decimal(Decimal("1E+3")) == "1000"
    assert format_decimal(Decimal("0.123456789")) == "0.12345679"
    assert format_decimal(Decimal("0.1") + Decimal("0.2")) == "0.3"
    assert format_decimal(Decimal("NaN")) is None
    assert stringify_decimals({"a": [Decimal("1.50"), 2, None], "b": float("inf"), "c": 0.5}) == {
        "a": ["1.50", 2, None], "b": None, "c": 0.5,
    }


def test_no_live_price_row_is_needed_for_the_ledger_to_work(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(2))

    assert db.query(CurrentPrice).count() == 0
    summary = get(client, user, "/api/pnl")["summary"]
    assert summary["unpriced_assets"] == ["BTC"]
    assert_money(summary["total_portfolio_value"], "0")
    assert_money(summary["total_pnl"], "0")
