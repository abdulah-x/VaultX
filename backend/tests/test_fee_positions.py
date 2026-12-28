"""A trading fee paid in a coin takes that coin out of the account.

One rule, in `api.trade_import.replay_realized_pnl`, feeds the recorded realized
P&L, the holdings of an account kept by hand (ledger mode) and, mirrored, the
trade-based section of the P&L report:

  * a fee never changes the realized figure of the trade it was charged on;
  * a fee in a USD stablecoin is cash and moves nothing;
  * a fee in the base asset shrinks what a BUY delivers, and leaves after a SELL;
  * a fee in the quote coin of a pair not quoted in dollars leaves that many
    fewer quote coins (BUY: quote amount + fee goes out; SELL: quote amount -
    fee comes in, at the full dollar value of the sale);
  * a fee in a third coin (BNB on BTCUSDT) leaves that coin's position at its
    average cost, with nothing realized.

Every expected figure is worked out by hand in the comment above its assertion.
"""
from decimal import Decimal

from api.trade_import import replay_realized_pnl
from database.models import Asset, Holding, Trade

from tests.support import assert_money, days_ago, post_trade, price_point

D = Decimal


def held(db, account) -> dict:
    """{symbol: (quantity, total cost in USD)} of the account's open holdings."""
    db.expire_all()
    rows = (
        db.query(Asset.symbol, Holding.total_quantity, Holding.total_cost_usd)
        .join(Holding, Holding.asset_id == Asset.id)
        .filter(Holding.user_id == account.id, Holding.total_quantity != 0)
        .all()
    )
    return {symbol: (quantity, cost) for symbol, quantity, cost in rows}


def recorded(db, account) -> dict:
    """{trade id: recorded realized P&L} of the account."""
    db.expire_all()
    return dict(db.query(Trade.id, Trade.realized_pnl_usd).filter(Trade.user_id == account.id).all())


def trade_based(client, account) -> dict:
    response = client.get("/api/pnl/comprehensive?days=0", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["detailed_pnl"]["trade_based"]


def replayed_asset(report: dict, symbol: str) -> dict:
    return next(a for a in report["assets"] if a["symbol"] == symbol)


def trade_id(response: dict) -> int:
    return response["trade"]["id"]


# ── A fee in a third coin ───────────────────────────────────────────────────

def test_a_bnb_fee_on_a_btc_buy_comes_out_of_the_bnb_held(client, db, user):
    #   buy 2 BNB @ 300 USDT              BNB 2,   cost 600  (300 each)
    #   buy 1 BTC @ 30000, fee 0.5 BNB    BNB 1.5, cost 600 - 0.5 x 300 = 450
    #                                     BTC 1,   cost 30000 (the fee adds nothing to it)
    bnb = trade_id(post_trade(client, user, "BNBUSDT", "BUY", "2", "300", days_ago(10)))
    btc = trade_id(post_trade(client, user, "BTCUSDT", "BUY", "1", "30000", days_ago(9), fee="0.5", fee_asset="BNB"))

    assert held(db, user) == {"BNB": (D("1.5"), D("450")), "BTC": (D("1"), D("30000"))}
    assert recorded(db, user) == {bnb: None, btc: None}       # nothing realized on the fee
    report = trade_based(client, user)
    assert_money(report["realized_pnl"], "0")
    assert_money(replayed_asset(report, "BNB")["current_position"], "1.5")
    assert_money(replayed_asset(report, "BNB")["average_cost"], "300")
    assert_money(replayed_asset(report, "BTC")["current_position"], "1")
    assert_money(replayed_asset(report, "BTC")["average_cost"], "30000")


def test_a_later_sale_of_the_fee_coin_is_measured_against_what_is_left(client, db, user):
    #   buy 2 BNB @ 300; a 0.5 BNB fee on a BTC buy leaves 1.5 BNB costing 450
    #   sell 2 BNB @ 400 (800 USDT): only 1.5 are there
    #       proceeds for them 800 x 1.5 / 2 = 600, cost 450 -> realized +150
    #   (Before the fee left the position this was 800 - 600 = +200.)
    #   The 800 USDT of the sale are cash now held (the buys found none to take).
    post_trade(client, user, "BNBUSDT", "BUY", "2", "300", days_ago(10))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "30000", days_ago(9), fee="0.5", fee_asset="BNB")
    sale = trade_id(post_trade(client, user, "BNBUSDT", "SELL", "2", "400", days_ago(8)))

    assert recorded(db, user)[sale] == D("150")
    assert held(db, user) == {"BTC": (D("1"), D("30000")), "USDT": (D("800"), D("800"))}
    report = trade_based(client, user)
    assert_money(report["realized_pnl"], "150")                # recorded == replayed
    assert_money(replayed_asset(report, "BNB")["realized_pnl"], "150")
    assert_money(replayed_asset(report, "BNB")["unmatched_sell_quantity"], "0.5")
    assert_money(replayed_asset(report, "BNB")["current_position"], "0")


def test_a_bnb_fee_with_no_bnb_held_moves_nothing(client, db, user):
    #   buy 1 BTC @ 30000, fee 0.5 BNB    no BNB to take it from: BTC 1 at 30000 only
    #   buy 1 BNB @ 300, sell 1 BNB @ 400 the earlier fee left no debt: +100
    post_trade(client, user, "BTCUSDT", "BUY", "1", "30000", days_ago(10), fee="0.5", fee_asset="BNB")

    assert held(db, user) == {"BTC": (D("1"), D("30000"))}
    report = trade_based(client, user)
    assert [a["symbol"] for a in report["assets"]] == ["BTC"]
    assert_money(report["realized_pnl"], "0")

    post_trade(client, user, "BNBUSDT", "BUY", "1", "300", days_ago(9))
    sale = trade_id(post_trade(client, user, "BNBUSDT", "SELL", "1", "400", days_ago(8)))

    assert recorded(db, user)[sale] == D("100")
    assert_money(trade_based(client, user)["realized_pnl"], "100")
    # ... and the 400 USDT of the BNB sale are cash.
    assert held(db, user) == {"BTC": (D("1"), D("30000")), "USDT": (D("400"), D("400"))}


def test_a_bnb_fee_larger_than_the_bnb_held_leaves_none(client, db, user):
    #   buy 0.2 BNB @ 300 (cost 60); fee 0.5 BNB on a BTC buy: all 0.2 go, the
    #   position is empty and nothing is realized
    #   buy 1 BNB @ 300, sell 1 BNB @ 400: +100 against the new coin alone
    post_trade(client, user, "BNBUSDT", "BUY", "0.2", "300", days_ago(10))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "30000", days_ago(9), fee="0.5", fee_asset="BNB")

    assert held(db, user) == {"BTC": (D("1"), D("30000"))}

    post_trade(client, user, "BNBUSDT", "BUY", "1", "300", days_ago(8))
    sale = trade_id(post_trade(client, user, "BNBUSDT", "SELL", "1", "400", days_ago(7)))

    assert recorded(db, user)[sale] == D("100")
    assert_money(trade_based(client, user)["realized_pnl"], "100")


def test_a_third_coin_fee_leaves_even_when_the_trade_itself_cannot_be_priced(client, db, user):
    #   buy 2 BNB @ 300                              BNB 2, cost 600
    #   buy 1 ETH for 0.05 BTC, fee 0.5 BNB; nothing says what BTC was worth
    #   then: the trade is not valued, the fee still left: BNB 1.5, cost 450
    #   sell 2 BNB @ 400                             800 x 1.5 / 2 - 450 = +150
    post_trade(client, user, "BNBUSDT", "BUY", "2", "300", days_ago(400))
    post_trade(client, user, "ETHBTC", "BUY", "1", "0.05", days_ago(395), fee="0.5", fee_asset="BNB")
    sale = trade_id(post_trade(client, user, "BNBUSDT", "SELL", "2", "400", days_ago(390)))

    assert recorded(db, user)[sale] == D("150")
    report = trade_based(client, user)
    assert_money(report["realized_pnl"], "150")
    assert report["non_usd_trades_excluded"] == 1


# ── A fee in the quote coin of a pair not quoted in dollars ─────────────────

def test_a_btc_fee_on_an_ethbtc_buy_takes_the_quote_amount_plus_the_fee(client, db, user):
    #   buy 1 BTC @ 20000 USDT                       BTC 1, cost 20000
    #   buy 10 ETH @ 0.05 BTC (0.5 BTC), fee 0.01 BTC, BTC worth 30000 then
    #       ETH 10, cost 0.5 x 30000 = 15000 (the fee adds nothing to it)
    #       BTC 1 - 0.5 - 0.01 = 0.49, cost 20000 x 0.49 = 9800
    #   sell 0.5 BTC @ 40000 (20000 USDT): only 0.49 are there
    #       proceeds for them 20000 x 0.49 / 0.5 = 19600, cost 9800 -> +9800
    #   (Without the fee leaving: 20000 - 0.5 x 20000 = +10000.)
    swap_at = days_ago(9)
    price_point(db, "BTC", "30000", swap_at)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "20000", days_ago(10))
    swap = trade_id(post_trade(client, user, "ETHBTC", "BUY", "10", "0.05", swap_at, fee="0.01", fee_asset="BTC"))

    assert held(db, user) == {"BTC": (D("0.49"), D("9800")), "ETH": (D("10"), D("15000"))}
    assert recorded(db, user)[swap] is None
    report = trade_based(client, user)
    assert_money(replayed_asset(report, "BTC")["current_position"], "0.49")
    assert_money(replayed_asset(report, "BTC")["average_cost"], "20000")
    assert_money(replayed_asset(report, "ETH")["average_cost"], "1500")

    sale = trade_id(post_trade(client, user, "BTCUSDT", "SELL", "0.5", "40000", days_ago(8)))

    assert recorded(db, user)[sale] == D("9800")
    report = trade_based(client, user)
    assert_money(report["realized_pnl"], "9800")               # recorded == replayed
    assert_money(replayed_asset(report, "BTC")["unmatched_sell_quantity"], "0.01")
    # ... and the 20000 USDT of that sale are cash.
    assert held(db, user) == {"ETH": (D("10"), D("15000")), "USDT": (D("20000"), D("20000"))}


def test_a_btc_fee_on_an_ethbtc_sell_adds_the_quote_amount_less_the_fee(client, db, user):
    #   buy 10 ETH @ 1000 USDT                       ETH 10, cost 10000
    #   sell 10 ETH @ 0.05 BTC (0.5 BTC), fee 0.02 BTC, BTC worth 30000 then
    #       proceeds 0.5 x 30000 = 15000 -> realized +5000 (the fee does not reduce it,
    #       as a fee in USDT does not)
    #       BTC arrives: 0.5 - 0.02 = 0.48, cost 15000 (31250 each)
    #   sell 0.48 BTC @ 40000 (19200 USDT)           19200 - 15000 = +4200
    #   total 9200
    swap_at = days_ago(9)
    price_point(db, "BTC", "30000", swap_at)
    post_trade(client, user, "ETHUSDT", "BUY", "10", "1000", days_ago(10))
    swap = trade_id(post_trade(client, user, "ETHBTC", "SELL", "10", "0.05", swap_at, fee="0.02", fee_asset="BTC"))

    assert recorded(db, user)[swap] == D("5000")
    assert held(db, user) == {"BTC": (D("0.48"), D("15000"))}
    report = trade_based(client, user)
    assert_money(report["realized_pnl"], "5000")
    assert_money(replayed_asset(report, "BTC")["current_position"], "0.48")
    assert_money(replayed_asset(report, "BTC")["average_cost"], "31250")

    sale = trade_id(post_trade(client, user, "BTCUSDT", "SELL", "0.48", "40000", days_ago(8)))

    assert recorded(db, user)[sale] == D("4200")
    report = trade_based(client, user)
    assert_money(report["realized_pnl"], "9200")               # recorded == replayed
    assert_money(replayed_asset(report, "BTC")["unmatched_sell_quantity"], "0")
    assert held(db, user) == {"USDT": (D("19200"), D("19200"))}   # the cash of the last sale


# ── What must not change ────────────────────────────────────────────────────

def test_an_account_with_only_dollar_pairs_and_base_or_dollar_fees_is_unchanged(client, db, user):
    #   buy 1 BTC @ 100, fee 0.2 BTC       0.8 BTC, cost 100
    #   buy 1.2 BTC @ 250, fee 3 USDT      2.0 BTC, cost 100 + 300 = 400 (200 each); the 3 USDT is cash
    #   sell 1 BTC @ 300, fee 0.5 BTC      realized 300 - 200 = +100; then the fee leaves:
    #                                      2 - 1 - 0.5 = 0.5 BTC, cost 100
    #   cash: the buys (and the 3 USDT fee) found none to take; the sale brings 300 USDT
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10), fee="0.2", fee_asset="BTC")
    post_trade(client, user, "BTCUSDT", "BUY", "1.2", "250", days_ago(9), fee="3", fee_asset="USDT")
    sale = trade_id(post_trade(client, user, "BTCUSDT", "SELL", "1", "300", days_ago(8), fee="0.5", fee_asset="BTC"))

    assert recorded(db, user)[sale] == D("100")
    assert held(db, user) == {"BTC": (D("0.5"), D("100")), "USDT": (D("300"), D("300"))}
    report = trade_based(client, user)
    assert_money(report["realized_pnl"], "100")
    assert_money(replayed_asset(report, "BTC")["current_position"], "0.5")
    assert_money(replayed_asset(report, "BTC")["average_cost"], "200")


def test_base_and_dollar_fees_replay_exactly_as_they_did_before():
    # The same rows through the replay with and without the two new fee kinds:
    # for a history of dollar pairs with base or stablecoin fees the results
    # and every position are identical, digit for digit.
    def row(key, side, quantity, quote_quantity, day, fee, fee_asset):
        return {
            "key": key, "side": side, "base": "BTC", "quote": "USDT", "quantity": D(quantity),
            "quote_quantity": D(quote_quantity), "commission": D(fee), "commission_asset": fee_asset,
            "executed_at": days_ago(day),
        }

    rows = [
        row(1, "BUY", "1", "100", 10, "0.2", "BTC"),
        row(2, "BUY", "3", "1000", 9, "7", "USDT"),
        row(3, "SELL", "1.7", "731.13", 8, "0.03", "BTC"),
        row(4, "SELL", "0.9", "410", 7, "1.3", "USDC"),
    ]

    def replay(**options):
        positions = {}
        results = replay_realized_pnl(rows, lambda _symbol, _when: None, positions, **options)
        return results, positions

    now, before = replay(), replay(fees_in_other_coins=False)

    assert now == before
    #   0.8 @ 100, then 3.8 BTC costing 1100; sell 1.7: 731.13 - 1100 x 1.7 / 3.8
    assert now[0][3] == D("731.13") - D("1100") * D("1.7") / D("3.8")
    #   cash: the buys find none to take; the sells bring 731.13 + 410; the USDC fee has no USDC to leave
    assert set(now[1]) == {"BTC", "USDT"}
    assert now[1]["USDT"][:3] == [D("1141.13"), D("1141.13"), D("0")]
    #   BTC itself is what it was before cash was tracked
    assert replay(stablecoin_cash=False)[0] == now[0]
    assert replay(stablecoin_cash=False)[1]["BTC"] == now[1]["BTC"]


def test_holdings_rebuilt_under_the_older_rule_are_still_recognised_and_brought_up_to_date(client, db, user):
    #   buy 2 BNB @ 300; buy 1 BTC @ 30000 with a 0.5 BNB fee.
    # A rebuild before fees in a third coin left the ledger stored 2 BNB
    # costing 600. Those holdings did come from the trade list: the account is
    # still kept by its ledger, and its next write stores 1.5 BNB costing 450.
    post_trade(client, user, "BNBUSDT", "BUY", "2", "300", days_ago(10))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "30000", days_ago(9), fee="0.5", fee_asset="BNB")
    bnb = db.query(Asset).filter(Asset.symbol == "BNB").one()
    stale = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == bnb.id).one()
    stale.total_quantity, stale.available_quantity, stale.total_cost_usd = D("2"), D("2"), D("600")
    db.commit()

    written = post_trade(client, user, "ETHUSDT", "BUY", "1", "1000", days_ago(8))

    assert written["holdings"]["mode"] == "ledger" and written["holdings"]["updated"] is True
    assert held(db, user) == {
        "BNB": (D("1.5"), D("450")), "BTC": (D("1"), D("30000")), "ETH": (D("1"), D("1000")),
    }


def test_holdings_the_ledger_cannot_explain_either_way_are_left_alone(client, db, user):
    # 3 BNB is neither what the ledger produces now (1.5) nor what it produced
    # before (2): they came from somewhere else and are not overwritten.
    post_trade(client, user, "BNBUSDT", "BUY", "2", "300", days_ago(10))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "30000", days_ago(9), fee="0.5", fee_asset="BNB")
    bnb = db.query(Asset).filter(Asset.symbol == "BNB").one()
    foreign = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == bnb.id).one()
    foreign.total_quantity, foreign.available_quantity, foreign.total_cost_usd = D("3"), D("3"), D("900")
    db.commit()

    written = post_trade(client, user, "ETHUSDT", "BUY", "1", "1000", days_ago(8))

    assert written["holdings"]["mode"] == "exchange" and written["holdings"]["updated"] is False
    assert held(db, user)["BNB"] == (D("3"), D("900"))
    assert "ETH" not in held(db, user)
