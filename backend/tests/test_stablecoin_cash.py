"""Stablecoin cash: dollar stablecoins are a position tracked in quantity whose
cost is fixed at 1 USD a unit.

The rule (docstring of `api.trade_import.replay_realized_pnl`):

  * the stablecoin leg of a dollar pair, a fee charged in a stablecoin and a
    completed stablecoin deposit or withdrawal (`amount + fee`) move the
    balance; none of them realizes anything, and nothing about the other
    asset's cost or realized P&L changes;
  * the balance never goes below zero: cash spent before the history shows
    where it came from is simply not there to take (no error, no unknown);
  * selling a stablecoin as the BASE of a pair (USDTTRY) realizes proceeds
    minus 1 USD a unit on the whole quantity, covered or not; it is unknown
    only when the proceeds have no USD value;
  * in ledger mode a positive balance is a holding, valued by the usual price
    precedence (live price, else 1 USD);
  * a stablecoin deposit is money the user put in (invested); what was spent
    on coins counts the BUY that spends it instead; the growth rate keeps cash
    outside its boundary.

Every test states its arithmetic and asserts exact amounts.
"""
from datetime import datetime
from decimal import Decimal

from api.trade_import import replay_realized_pnl
from database.models import Holding, Trade
from services.ledger.holdings import holdings_mode

from tests.support import asset, assert_money, days_ago, post_trade, post_transfer, price_point, set_price

D = Decimal
T = [datetime(2026, 1, day, 12) for day in range(1, 29)]


def trade(key, symbol_pair, side, quantity, price, when, fee="0", fee_asset=None):
    base, quote = symbol_pair
    return {
        "key": key, "side": side, "base": base, "quote": quote,
        "quantity": D(quantity), "quote_quantity": D(quantity) * D(price),
        "commission": D(fee), "commission_asset": fee_asset, "executed_at": when,
    }


def transfer(side, asset_symbol, quantity, when, usd_value=None):
    return {
        "key": ("transfer", id(when)), "side": side, "asset": asset_symbol, "quantity": D(quantity),
        "usd_value": D(usd_value) if usd_value is not None else None, "executed_at": when,
    }


def no_rate(_symbol, _when):
    return None


def replay(rows, usd_rate=no_rate, **options):
    positions = {}
    results = replay_realized_pnl(rows, usd_rate, positions, **options)
    return results, {symbol: tuple(position[:3]) for symbol, position in positions.items()}


def get(client, account, path):
    response = client.get(path, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def stored(db, account, symbol):
    """(quantity, total cost, average cost) of a holding row, or None."""
    db.expire_all()
    row = db.query(Holding).filter(
        Holding.user_id == account.id, Holding.asset_id == asset(db, symbol).id
    ).first()
    return None if row is None else (row.total_quantity, row.total_cost_usd, row.average_cost_usd)


def realized_of(db, trade_id):
    db.expire_all()
    return db.query(Trade.realized_pnl_usd).filter(Trade.id == trade_id).scalar()


# ── The replay itself ───────────────────────────────────────────────────────

def test_an_ordinary_dollar_pair_history_keeps_its_figures_and_gains_a_cash_balance():
    # buy 1 BTC @ 100      BTC 1, cost 100. 100 USDT would leave, none is tracked: cash stays 0
    # sell 0.4 @ 150       cost out 40, proceeds 60 -> realized +20; BTC 0.6, cost 60; cash +60
    rows = [
        trade(1, ("BTC", "USDT"), "BUY", "1", "100", T[0]),
        trade(2, ("BTC", "USDT"), "SELL", "0.4", "150", T[1]),
    ]

    with_cash, positions = replay(rows)
    without_cash, old_positions = replay(rows, stablecoin_cash=False)

    assert with_cash == without_cash == {1: None, 2: D("20")}
    assert positions["BTC"] == old_positions["BTC"] == (D("0.6"), D("60"), D("0"))
    assert positions["USDT"] == (D("60"), D("60"), D("0"))   # 60 units costing 60: 1 USD each
    assert "USDT" not in old_positions                        # the older rule tracked no cash


def test_deposits_trades_fees_and_withdrawals_all_move_the_cash():
    # deposit 1000 USDT                      cash 1000
    # buy 2 BTC @ 100, fee 1 USDT            cash 1000 - 200 - 1 = 799; BTC 2, cost 200 (the fee is not in it)
    # sell 1 BTC @ 150, fee 0.5 USDT         cash 799 + 150 - 0.5 = 948.5; realized 150 - 100 = +50
    # withdraw 100 USDT + 1 fee              cash 948.5 - 101 = 847.5
    rows = [
        transfer("DEPOSIT", "USDT", "1000", T[0], usd_value="1003"),   # the stored value is not its cost
        trade(1, ("BTC", "USDT"), "BUY", "2", "100", T[1], fee="1", fee_asset="USDT"),
        trade(2, ("BTC", "USDT"), "SELL", "1", "150", T[2], fee="0.5", fee_asset="USDT"),
        transfer("WITHDRAWAL", "USDT", "101", T[3]),
    ]

    results, positions = replay(rows)

    assert results == {1: None, 2: D("50")}
    assert positions["BTC"] == (D("1"), D("100"), D("0"))
    assert positions["USDT"] == (D("847.5"), D("847.5"), D("0"))


def test_cash_that_was_never_seen_arriving_is_not_taken_and_nothing_becomes_unknown():
    # deposit 100 USDT          cash 100
    # buy 5 BTC @ 100 (500)     only 100 is there to take: cash 0, not -400. BTC 5, cost 500 as always
    # sell 2 BTC @ 150 (300)    realized 300 - 200 = +100; cash 0 + 300 = 300 (not -100)
    rows = [
        transfer("DEPOSIT", "USDT", "100", T[0]),
        trade(1, ("BTC", "USDT"), "BUY", "5", "100", T[1]),
        trade(2, ("BTC", "USDT"), "SELL", "2", "150", T[2]),
    ]

    results, positions = replay(rows)

    assert results == {1: None, 2: D("100")}
    assert positions["BTC"] == (D("3"), D("300"), D("0"))
    assert positions["USDT"] == (D("300"), D("300"), D("0"))


def test_usdt_bought_with_lira_then_spent_on_btc_is_no_longer_a_stale_position():
    # 1 TRY = 0.04 USD throughout.
    # buy 100 USDT @ 25 TRY (2500 TRY = 100 USD)   cash 100 at 1 USD each
    # buy 0.5 BTC @ 120 USDT (60 USDT)             cash 40; BTC 0.5, cost 60
    # sell 40 USDT @ 26 TRY (1040 TRY = 41.60 USD) realized 41.60 - 40 x 1 = +1.60; cash 0
    #                                               TRY: 1040 acquired for 41.60
    rows = [
        trade(1, ("USDT", "TRY"), "BUY", "100", "25", T[0]),
        trade(2, ("BTC", "USDT"), "BUY", "0.5", "120", T[1]),
        trade(3, ("USDT", "TRY"), "SELL", "40", "26", T[2]),
    ]

    results, positions = replay(rows, lambda symbol, _when: D("0.04") if symbol == "TRY" else None)

    assert results == {1: None, 2: None, 3: D("1.60")}
    assert positions["USDT"] == (D("0"), D("0"), D("0"))      # before: 60 USDT were still "held"
    assert positions["BTC"] == (D("0.5"), D("60"), D("0"))
    assert positions["TRY"] == (D("1040"), D("41.60"), D("0"))


def test_btc_sold_for_usdt_and_the_usdt_sold_for_lira_has_a_known_result():
    # 1 TRY = 0.0404 USD.
    # sell 1 BTC @ 200 USDT            BTC was never bought here: that sale stays unknown. Cash 200
    # sell 200 USDT @ 25 TRY           5000 TRY = 202 USD; realized 202 - 200 x 1 = +2 (before: unknown)
    # sell 300 USDT @ 25 TRY           7500 TRY = 303 USD; none is tracked any more, and the cost is
    #                                  still 1 USD a unit: realized 303 - 300 = +3
    rows = [
        trade(1, ("BTC", "USDT"), "SELL", "1", "200", T[0]),
        trade(2, ("USDT", "TRY"), "SELL", "200", "25", T[1]),
        trade(3, ("USDT", "TRY"), "SELL", "300", "25", T[2]),
    ]

    results, positions = replay(rows, lambda symbol, _when: D("0.0404") if symbol == "TRY" else None)

    assert results == {1: None, 2: D("2.0000"), 3: D("3.0000")}
    assert positions["USDT"] == (D("0"), D("0"), D("0"))

    old_results, _ = replay(rows, lambda symbol, _when: D("0.0404") if symbol == "TRY" else None,
                            stablecoin_cash=False)
    assert old_results == {1: None, 2: None, 3: None}          # what the older rule said


def test_a_stablecoin_sale_is_unknown_only_when_its_proceeds_have_no_usd_value():
    # No TRY rate at all.
    # buy 100 USDT @ 25 TRY     the lira cost is unknown, the cash is not: 100 units at 1 USD
    # sell 30 USDT @ 26 TRY     proceeds unknown -> realized unknown; cash 70
    rows = [
        trade(1, ("USDT", "TRY"), "BUY", "100", "25", T[0]),
        trade(2, ("USDT", "TRY"), "SELL", "30", "26", T[1]),
    ]

    results, positions = replay(rows)

    assert results == {1: None, 2: None}
    assert positions["USDT"] == (D("70"), D("70"), D("0"))
    assert positions["TRY"] == (D("0"), D("0"), D("780"))      # 780 TRY arrived without a known cost


def test_a_stablecoin_fee_on_another_pair_leaves_the_cash_and_one_never_held_moves_nothing():
    # deposit 10 USDT                         cash 10
    # buy 1 ETH with 0.05 BTC, fee 2 USDT     cash 8
    # buy 1 ETH with 0.05 BTC, fee 3 USDC     no USDC was ever seen: nothing moves, no USDC position
    rows = [
        transfer("DEPOSIT", "USDT", "10", T[0]),
        trade(1, ("ETH", "BTC"), "BUY", "1", "0.05", T[1], fee="2", fee_asset="USDT"),
        trade(2, ("ETH", "BTC"), "BUY", "1", "0.05", T[2], fee="3", fee_asset="USDC"),
    ]

    _results, positions = replay(rows, lambda symbol, _when: D("1000") if symbol == "BTC" else None)

    assert positions["USDT"] == (D("8"), D("8"), D("0"))
    assert "USDC" not in positions
    assert positions["ETH"] == (D("2"), D("100"), D("0"))      # 2 x 0.05 BTC x 1000, fees not in it


def test_one_stablecoin_traded_for_another_moves_both_and_books_the_difference():
    # deposit 500 USDT                       USDT 500
    # buy 200 USDC @ 1.001 USDT (200.2)      USDC 200, USDT 299.8
    # sell 100 USDC @ 0.999 USDT (99.9)      realized 99.9 - 100 x 1 = -0.1; USDC 100, USDT 399.7
    rows = [
        transfer("DEPOSIT", "USDT", "500", T[0]),
        trade(1, ("USDC", "USDT"), "BUY", "200", "1.001", T[1]),
        trade(2, ("USDC", "USDT"), "SELL", "100", "0.999", T[2]),
    ]

    results, positions = replay(rows)

    assert results == {1: None, 2: D("-0.100")}
    assert positions["USDC"] == (D("100"), D("100"), D("0"))
    assert positions["USDT"] == (D("399.700"), D("399.700"), D("0"))


# ── A ledger-mode account ───────────────────────────────────────────────────

def test_a_ledger_account_holds_its_cash_and_no_dollar_is_counted_twice(client, db, user):
    # deposit 1000 USDT                 cash 1000
    # buy 2 BTC @ 100 (200 USDT)        cash 800; BTC 2, cost 200
    # BTC now 150, USDT has no live price (so 1 USD):
    #   value      2 x 150 + 800 x 1 = 1100
    #   cost       200 + 800         = 1000        unrealized +100 (all of it BTC)
    #   invested   the money put in: the deposit, 1000. The BUY spends that money inside the
    #              account and is NOT added (1200 for 1000 put in)
    #   spent on coins   the BUY, 200
    #   total P&L  100 / 1000 = 10%
    set_price(db, "BTC", "150")
    post_transfer(client, user, "USDT", "deposit", "1000", days_ago(40))
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(39))

    assert stored(db, user, "USDT") == (D("800"), D("800"), D("1"))
    assert stored(db, user, "BTC") == (D("2"), D("200"), D("100"))

    summary = get(client, user, "/api/pnl/summary")["summary"]
    assert_money(summary["total_portfolio_value"], "1100")
    assert_money(summary["total_invested"], "1000")
    assert_money(summary["total_unrealized_pnl"], "100")
    assert_money(summary["total_invested_capital"], "1000")
    assert_money(summary["total_spent_on_coins"], "200")
    assert_money(summary["total_pnl_percentage"], "10")
    assert summary["unpriced_assets"] == [] and summary["cost_basis_estimated_assets"] == []

    cash = next(h for h in get(client, user, "/api/portfolio")["portfolio_summary"]["holdings"]
                if h["asset_symbol"] == "USDT")
    assert_money(cash["current_price_usd"], "1")
    assert cash["price_source"] == "stablecoin"
    assert_money(cash["current_value_usd"], "800")
    assert_money(cash["unrealized_pnl_usd"], "0")

    # The growth rate keeps cash outside: money went in when the 200 USDT were
    # spent, the deposit is not a flow, and the 800 USDT are not in its end
    # value. 200 in, 2 BTC worth 300 now: (300 - 200) / 200 = 50%.
    growth = get(client, user, "/api/portfolio/kpis")["kpis"]["growth_rate"]
    assert_money(growth["period_return_percent"], "50")


def test_cash_held_is_valued_at_its_live_price_when_there_is_one(client, db, user):
    # sell 1 BTC @ 500 with no recorded buy: cash 500 at 1 USD each = cost 500.
    # USDT trades at 0.999: value 499.5, unrealized -0.5 (the same precedence a synced balance gets).
    set_price(db, "USDT", "0.999")
    post_trade(client, user, "BTCUSDT", "SELL", "1", "500", days_ago(3))

    assert stored(db, user, "USDT") == (D("500"), D("500"), D("1"))
    cash = get(client, user, "/api/portfolio")["portfolio_summary"]["holdings"][0]
    assert cash["asset_symbol"] == "USDT" and cash["price_source"] == "live"
    assert_money(cash["current_value_usd"], "499.5")
    assert_money(cash["unrealized_pnl_usd"], "-0.5")


def test_the_lira_round_trip_through_the_api_agrees_everywhere(client, db, user):
    # 1 TRY = 0.04 USD on both days (stored prices).
    # buy 100 USDT @ 25 TRY          cash 100
    # buy 0.5 BTC @ 120 USDT         cash 40; BTC 0.5, cost 60
    # sell 40 USDT @ 26 TRY          1040 TRY = 41.60 USD; realized 41.60 - 40 = +1.60; cash 0
    price_point(db, "TRY", "0.04", days_ago(10))
    price_point(db, "TRY", "0.04", days_ago(8))
    post_trade(client, user, "USDTTRY", "BUY", "100", "25", days_ago(10))
    post_trade(client, user, "BTCUSDT", "BUY", "0.5", "120", days_ago(9))
    sale = post_trade(client, user, "USDTTRY", "SELL", "40", "26", days_ago(8))

    assert realized_of(db, sale["trade"]["id"]) == D("1.6")
    assert stored(db, user, "USDT")[0] == D("0")
    assert stored(db, user, "BTC") == (D("0.5"), D("60"), D("120"))
    assert stored(db, user, "TRY") == (D("1040"), D("41.6"), D("0.04"))

    # The replayed section says the same as the recorded figure.
    replayed = get(client, user, "/api/pnl/comprehensive?days=0")["detailed_pnl"]["trade_based"]
    by_symbol = {row["symbol"]: row for row in replayed["assets"]}
    assert_money(by_symbol["USDT"]["realized_pnl"], "1.6")
    assert_money(by_symbol["USDT"]["current_position"], "0")
    assert_money(by_symbol["USDT"]["average_cost"], "1")
    assert_money(by_symbol["USDT"]["unmatched_sell_quantity"], "0")
    assert_money(by_symbol["BTC"]["current_position"], "0.5")
    assert_money(replayed["realized_pnl"], "1.6")
    assert_money(get(client, user, "/api/pnl/summary")["summary"]["total_realized_pnl"], "1.6")


def test_the_replayed_section_follows_the_same_cash_as_the_holdings(client, db, user):
    # deposit 1000 USDT; buy 2 BTC @ 100, fee 1 USDT; sell 1 @ 150; withdraw 100 + 1 fee
    #   cash 1000 - 200 - 1 + 150 - 101 = 848
    post_transfer(client, user, "USDT", "deposit", "1000", days_ago(20))
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(19), fee="1", fee_asset="USDT")
    post_trade(client, user, "BTCUSDT", "SELL", "1", "150", days_ago(18))
    post_transfer(client, user, "USDT", "withdrawal", "100", days_ago(17), fee="1")
    set_price(db, "BTC", "150")

    assert stored(db, user, "USDT") == (D("848"), D("848"), D("1"))
    replayed = get(client, user, "/api/pnl/comprehensive?days=0")["detailed_pnl"]["trade_based"]
    by_symbol = {row["symbol"]: row for row in replayed["assets"]}
    assert_money(by_symbol["USDT"]["current_position"], "848")
    assert_money(by_symbol["USDT"]["realized_pnl"], "0")
    assert_money(by_symbol["USDT"]["unrealized_pnl"], "0")      # 848 x (1 - 1)
    assert_money(by_symbol["BTC"]["realized_pnl"], "50")        # 150 - 100, exactly as without cash
    assert_money(replayed["realized_pnl"], "50")
    assert replayed["transfers_counted"] == 2 and replayed["unpriced_assets"] == []


def test_holdings_rebuilt_before_cash_was_tracked_still_count_as_the_ledgers_own(client, db, user):
    # buy 1 BTC @ 100, sell 0.4 @ 150: BTC 0.6 and, now, 60 USDT of cash.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(6))
    post_trade(client, user, "BTCUSDT", "SELL", "0.4", "150", days_ago(5))
    assert stored(db, user, "USDT") == (D("60"), D("60"), D("1"))

    # As an account rebuilt under the older rule looks: no stablecoin holding.
    db.query(Holding).filter(
        Holding.user_id == user.id, Holding.asset_id == asset(db, "USDT").id
    ).delete()
    db.commit()
    assert holdings_mode(db, user.id).ledger is True

    # Its next ledger write brings it to the current rule:
    # sell 0.1 @ 200 -> 20 more USDT: cash 80.
    body = post_trade(client, user, "BTCUSDT", "SELL", "0.1", "200", days_ago(4))
    assert body["holdings"]["mode"] == "ledger" and body["holdings"]["updated"] is True
    assert stored(db, user, "USDT") == (D("80"), D("80"), D("1"))
    assert stored(db, user, "BTC")[0] == D("0.5")


def test_a_stablecoin_bought_with_fiat_is_money_in_once_and_spent_on_a_coin_once(client, db, user):
    # 1 TRY = 0.04 USD.
    # buy 100 USDT @ 25 TRY (100 USD of lira)     100 came in; cash 100; nothing spent on coins
    # buy 0.5 BTC @ 120 USDT (60 USDT)            60 spent on coins; cash 40
    # BTC now 120: value 0.5 x 120 + 40 = 100; invested 100 (not 100 + 60 = 160, the same
    # dollars counted at both steps); spent on coins 60
    price_point(db, "TRY", "0.04", days_ago(10))
    set_price(db, "BTC", "120")
    post_trade(client, user, "USDTTRY", "BUY", "100", "25", days_ago(10))
    post_trade(client, user, "BTCUSDT", "BUY", "0.5", "120", days_ago(9))

    summary = get(client, user, "/api/pnl/summary")["summary"]
    assert_money(summary["total_invested_capital"], "100")
    assert_money(summary["total_spent_on_coins"], "60")
    assert stored(db, user, "USDT") == (D("40"), D("40"), D("1"))
    # TRY was spent without ever having been seen arriving: nothing is held of it.
    assert stored(db, user, "TRY") is None or stored(db, user, "TRY")[0] == D("0")
