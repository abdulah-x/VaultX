"""An order placed through the app moves the holdings by the shared fee rule.

`api.orders._record_fill` replays a fill's executions through
`api.trade_import.replay_realized_pnl`, starting from the holdings the fill
touches, so a live fill, a ledger rebuild and the recorded realized P&L cannot
disagree:

  * the base coin moves by the quantity, less a fee charged in it;
  * on a pair not quoted in dollars the quote coin moves too (BUY: quote amount
    + fee goes out at average cost; SELL: quote amount - fee comes in at the
    dollar value of the sale), with no P&L booked on that leg;
  * a fee in a third coin (BNB on BTCUSDT) leaves that coin's holding at its
    average cost with nothing realized; with no holding of it nothing moves
    and no row appears;
  * USD stablecoins are cash, a holding at 1 USD a unit: the quote amount of
    a dollar pair and a stablecoin fee come out of the stablecoin's holding
    (as far as it holds any) and a SELL's quote amount goes into it;
  * taking more than is held leaves zero;
  * a fee never changes the realized P&L of its own trade.

Binance is `tests/fake_binance.py` with the two calls order placement adds.
Every expected figure is worked out by hand in the comment above its assertion.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from api.trade_import import history_usd_rate, load_replay_rows, replay_realized_pnl
from core.cache import user_version
from database.models import Asset, Holding, Trade

from tests.fake_binance import FakeBinance, binance_error, millis
from tests.support import asset, assert_money, days_ago, holding, price_point, set_price

D = Decimal
YEAR_AGO = 365


class TradingBinance(FakeBinance):
    """A fake account that can also be sent orders.

    `answers` are the responses Binance will give, in order; `orders` is what
    the application sent. Nothing is simulated: a test states the fill.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.answers = []
        self.orders = []

    def create_order(self, **kwargs):
        self._called("create_order")
        self.orders.append(kwargs)
        return self.answers.pop(0)

    def get_symbol_ticker(self, symbol):
        self._called("get_symbol_ticker")
        if symbol not in self.prices:
            raise binance_error(-1121, "Invalid symbol.")
        return {"symbol": symbol, "price": self.prices[symbol]}


_ids = iter(range(1, 10_000))


def recently(minutes: int) -> datetime:
    """Naive UTC, whole seconds, `minutes` before now."""
    moment = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    return moment - timedelta(minutes=minutes)


def answer(symbol, side, fills, when, order_type="MARKET", status="FILLED", ordered=None):
    """Binance's response to an order. `fills` are (quantity, price, fee, fee asset)."""
    executed = sum((D(quantity) for quantity, _price, _fee, _asset in fills), D("0"))
    quote = sum((D(quantity) * D(price) for quantity, price, _fee, _asset in fills), D("0"))
    return {
        "symbol": symbol, "orderId": next(_ids), "side": side, "type": order_type, "status": status,
        "origQty": ordered or str(executed), "executedQty": str(executed),
        "cummulativeQuoteQty": str(quote), "transactTime": millis(when),
        "fills": [
            {"price": price, "qty": quantity, "commission": fee, "commissionAsset": fee_asset,
             "tradeId": next(_ids)}
            for quantity, price, fee, fee_asset in fills
        ],
    }


def place(client, account, fake, response, price=None):
    """POST /api/orders for the order `response` answers; returns `portfolio_update`."""
    fake.answers.append(response)
    sent = fake.count("create_order")
    body = {
        "symbol": response["symbol"], "side": response["side"], "order_type": response["type"],
        "quantity": response["origQty"],
    }
    if price is not None:
        body["price"] = price
    result = client.post("/api/orders", json=body, headers=account.headers)
    assert result.status_code == 200, result.text
    assert fake.count("create_order") == sent + 1          # sent to Binance exactly once
    assert result.json()["success"] is True
    return result.json()["portfolio_update"]


def rows(db, account) -> dict:
    """{symbol: (quantity, available, total cost)} of EVERY holding row of the account."""
    db.expire_all()
    found = (
        db.query(Asset.symbol, Holding.total_quantity, Holding.available_quantity, Holding.total_cost_usd)
        .join(Holding, Holding.asset_id == Asset.id)
        .filter(Holding.user_id == account.id)
        .all()
    )
    return {symbol: (quantity, available, cost) for symbol, quantity, available, cost in found}


def trades(db, account) -> list:
    db.expire_all()
    return db.query(Trade).filter(Trade.user_id == account.id).order_by(Trade.id).all()


def growth(client, account):
    response = client.get("/api/portfolio/kpis", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["kpis"]["growth_rate"]


def assert_rate(actual, expected: str):
    assert actual is not None and abs(D(actual) - D(expected)) < D("0.001"), actual


# ── A fee in a third coin ───────────────────────────────────────────────────

def test_a_bnb_fee_on_a_btc_buy_comes_out_of_the_bnb_held(client, db, user, exchange):
    #   held: 2 BNB costing 600 (300 each)
    #   buy 1 BTC @ 30000 USDT, fee 0.5 BNB
    #       BTC 1, cost 30000 (the fee adds nothing to it)
    #       BNB 2 - 0.5 = 1.5, cost 600 - 0.5 x 300 = 450 (still 300 each)
    #   nothing is realized on the fee
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "BNB", "2", "300")

    update = place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "0.5", "BNB")], recently(5)))

    assert update["recorded"] is True and update["realized_pnl_usd"] is None
    assert rows(db, user) == {"BNB": (D("1.5"), D("1.5"), D("450")), "BTC": (D("1"), D("1"), D("30000"))}
    bnb = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == asset(db, "BNB").id).one()
    assert bnb.average_cost_usd == D("300")
    assert not bnb.realized_pnl_usd                        # NULL or 0: the fee realized nothing
    [trade] = trades(db, user)
    assert trade.realized_pnl_usd is None
    assert (trade.commission, trade.commission_asset, trade.import_source) == (D("0.5"), "BNB", "order_endpoint")


def test_a_bnb_fee_charged_on_each_execution_is_taken_once_each(client, db, user, exchange):
    #   held: 2 BNB costing 600
    #   buy 1 BTC in two executions: 0.6 @ 30000 (fee 0.2 BNB), 0.4 @ 30100 (fee 0.3 BNB)
    #       BTC 1, cost 18000 + 12040 = 30040
    #       BNB 2 - 0.2 = 1.8 costing 540, then 1.8 - 0.3 = 1.5 costing 540 - 0.3 x 300 = 450
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "BNB", "2", "300")

    update = place(client, user, fake, answer(
        "BTCUSDT", "BUY", [("0.6", "30000", "0.2", "BNB"), ("0.4", "30100", "0.3", "BNB")], recently(5),
    ))

    assert len(update["trade_ids"]) == 2
    assert rows(db, user) == {"BNB": (D("1.5"), D("1.5"), D("450")), "BTC": (D("1"), D("1"), D("30040"))}
    assert [(t.quantity, t.commission) for t in trades(db, user)] == [(D("0.6"), D("0.2")), (D("0.4"), D("0.3"))]


def test_a_bnb_fee_with_no_bnb_held_moves_nothing_and_creates_no_row(client, db, user, exchange):
    #   buy 1 BTC @ 30000, fee 0.5 BNB; no BNB is held: BTC 1 at 30000 and nothing else.
    #   No BNB row appears (not at -0.5, not at 0), whether or not the BNB asset is known.
    fake = exchange.connect(user, TradingBinance())

    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "0.5", "BNB")], recently(10)))

    assert rows(db, user) == {"BTC": (D("1"), D("1"), D("30000"))}
    assert db.query(Asset).filter(Asset.symbol == "BNB").first() is None     # no asset invented either

    asset(db, "BNB", "300")                                                  # known and priced, still not held
    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "0.5", "BNB")], recently(5)))

    assert rows(db, user) == {"BTC": (D("2"), D("2"), D("60000"))}


def test_a_bnb_fee_larger_than_the_bnb_held_leaves_none(client, db, user, exchange):
    #   held: 0.2 BNB costing 60; fee 0.5 BNB: all 0.2 go, the holding is empty
    #   (quantity 0, cost 0, never -0.3) and nothing is realized.
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "BNB", "0.2", "300")

    update = place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "0.5", "BNB")], recently(5)))

    assert update["realized_pnl_usd"] is None
    assert rows(db, user) == {"BNB": (D("0"), D("0"), D("0")), "BTC": (D("1"), D("1"), D("30000"))}
    bnb = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == asset(db, "BNB").id).one()
    assert bnb.average_cost_usd == D("0")


# ── A pair not quoted in dollars ────────────────────────────────────────────

def test_an_ethbtc_buy_with_a_btc_fee_takes_the_quote_amount_plus_the_fee(client, db, user, exchange):
    #   held: 1 BTC costing 20000; BTC is worth 30000 now
    #   buy 10 ETH @ 0.05 BTC (0.5 BTC), fee 0.01 BTC
    #       ETH 10, cost 0.5 x 30000 = 15000 (the fee adds nothing to it)
    #       BTC 1 - 0.5 - 0.01 = 0.49, cost 20000 x 0.49 = 9800 (still 20000 each)
    #   no P&L is booked on the BTC that left
    fake = exchange.connect(user, TradingBinance(prices={"BTCUSDT": "30000"}))
    holding(db, user, "BTC", "1", "20000")

    update = place(client, user, fake, answer("ETHBTC", "BUY", [("10", "0.05", "0.01", "BTC")], recently(5)))

    assert update["realized_pnl_usd"] is None
    assert_money(update["quote_usd_rate"], "30000")
    assert rows(db, user) == {"BTC": (D("0.49"), D("0.49"), D("9800")), "ETH": (D("10"), D("10"), D("15000"))}
    btc = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == asset(db, "BTC").id).one()
    assert btc.average_cost_usd == D("20000")
    assert not btc.realized_pnl_usd
    assert trades(db, user)[0].realized_pnl_usd is None


def test_an_ethbtc_sell_with_a_btc_fee_adds_the_quote_amount_less_the_fee(client, db, user, exchange):
    #   held: 10 ETH costing 10000, 1 BTC costing 20000; BTC is worth 30000 now
    #   sell 10 ETH @ 0.05 BTC (0.5 BTC), fee 0.02 BTC
    #       proceeds 0.5 x 30000 = 15000 -> realized 15000 - 10000 = +5000
    #       (the fee does not reduce it, as a fee in USDT does not)
    #       ETH 0
    #       BTC 1 + 0.5 - 0.02 = 1.48, cost 20000 + 15000 = 35000
    fake = exchange.connect(user, TradingBinance(prices={"BTCUSDT": "30000"}))
    holding(db, user, "ETH", "10", "1000")
    holding(db, user, "BTC", "1", "20000")

    update = place(client, user, fake, answer("ETHBTC", "SELL", [("10", "0.05", "0.02", "BTC")], recently(5)))

    assert_money(update["realized_pnl_usd"], "5000")
    assert rows(db, user) == {"BTC": (D("1.48"), D("1.48"), D("35000")), "ETH": (D("0"), D("0"), D("0"))}
    assert trades(db, user)[0].realized_pnl_usd == D("5000")
    eth = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == asset(db, "ETH").id).one()
    btc = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == asset(db, "BTC").id).one()
    assert eth.realized_pnl_usd == D("5000")               # booked on the coin that was sold
    assert not btc.realized_pnl_usd                        # none on the quote leg


def test_an_ethbtc_sell_opens_a_btc_holding_for_the_coins_that_arrive(client, db, user, exchange):
    #   held: 10 ETH costing 10000, no BTC; BTC is worth 30000 now
    #   sell 10 ETH @ 0.05 BTC, fee 0.02 BTC: BTC 0.5 - 0.02 = 0.48 arrives costing 15000 (31250 each)
    fake = exchange.connect(user, TradingBinance(prices={"BTCUSDT": "30000"}))
    holding(db, user, "ETH", "10", "1000")
    sold_at = recently(5)

    place(client, user, fake, answer("ETHBTC", "SELL", [("10", "0.05", "0.02", "BTC")], sold_at))

    assert rows(db, user) == {"BTC": (D("0.48"), D("0.48"), D("15000")), "ETH": (D("0"), D("0"), D("0"))}
    btc = db.query(Holding).filter(Holding.user_id == user.id, Holding.asset_id == asset(db, "BTC").id).one()
    assert btc.average_cost_usd == D("31250")
    assert btc.first_acquired_at == sold_at and btc.last_transaction_at == sold_at


def test_an_ethbtc_buy_with_no_btc_held_leaves_btc_without_a_row(client, db, user, exchange):
    #   buy 10 ETH for 0.5 BTC + 0.01 BTC fee with no BTC holding: ETH 10 costing 15000;
    #   there is no BTC to take, and no BTC row at -0.51.
    fake = exchange.connect(user, TradingBinance(prices={"BTCUSDT": "30000"}))

    place(client, user, fake, answer("ETHBTC", "BUY", [("10", "0.05", "0.01", "BTC")], recently(5)))

    assert rows(db, user) == {"ETH": (D("10"), D("10"), D("15000"))}


def test_without_a_dollar_rate_the_coins_still_move_and_no_dollars_are_invented(client, db, user, exchange):
    #   held: 1 BTC costing 20000; nothing says what BTC is worth (no BTCUSDT price)
    #   buy 10 ETH @ 0.05 BTC, fee 0.01 BTC
    #       BTC still leaves at its average cost: 0.49 left costing 9800
    #       ETH 10 arrives with no known cost: carried at the average of the rest, of which there is none: 0
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "BTC", "1", "20000")

    update = place(client, user, fake, answer("ETHBTC", "BUY", [("10", "0.05", "0.01", "BTC")], recently(5)))

    assert update["quote_usd_rate"] is None and update["realized_pnl_usd"] is None
    assert rows(db, user) == {"BTC": (D("0.49"), D("0.49"), D("9800")), "ETH": (D("10"), D("10"), D("0"))}


# ── Stablecoins are cash ────────────────────────────────────────────────────

def test_a_stablecoin_fee_and_the_stablecoin_leg_move_the_cash_held(client, db, user, exchange):
    #   held: 40000 USDT (1 USD each), 2 BNB costing 600
    #   buy 1 BTC @ 30000, fee 30 USDT      BTC 1, cost 30000 (the fee adds nothing to it)
    #                                       USDT 40000 - 30000 - 30 = 9970; BNB untouched
    #   sell 1 BTC @ 31000, fee 31 USDC     realized 31000 - 30000 = +1000 (the fee does not reduce it)
    #                                       BTC 0; USDT 9970 + 31000 = 40970; BNB untouched;
    #                                       no USDC is held, so the fee moves nothing and makes no row
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "USDT", "40000", "1")
    holding(db, user, "BNB", "2", "300")
    untouched = {"BNB": (D("2"), D("2"), D("600"))}

    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "30", "USDT")], recently(10)))

    assert rows(db, user) == {
        **untouched, "BTC": (D("1"), D("1"), D("30000")), "USDT": (D("9970"), D("9970"), D("9970")),
    }

    update = place(client, user, fake, answer("BTCUSDT", "SELL", [("1", "31000", "31", "USDC")], recently(5)))

    assert_money(update["realized_pnl_usd"], "1000")
    assert rows(db, user) == {
        **untouched, "BTC": (D("0"), D("0"), D("0")), "USDT": (D("40970"), D("40970"), D("40970")),
    }


def test_a_buy_that_spends_more_cash_than_is_held_leaves_none_and_is_recorded_all_the_same(
        client, db, user, exchange):
    #   held: 5000 USDT
    #   buy 1 BTC @ 30000, fee 30 USDT      only 5000 are there to take: USDT 0, never negative
    #                                       BTC 1, cost 30000 exactly as if the cash had been there
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "USDT", "5000", "1")

    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "30", "USDT")], recently(10)))

    assert rows(db, user) == {"USDT": (D("0"), D("0"), D("0")), "BTC": (D("1"), D("1"), D("30000"))}


def test_a_fee_in_the_bought_coin_still_reduces_what_arrives(client, db, user, exchange):
    #   buy 1 BTC @ 30000, fee 0.001 BTC     0.999 BTC arrives at the full cost 30000
    #   sell 0.5 BTC @ 32000 (16000), fee 0.0005 BTC
    #       cost out 30000 x 0.5 / 0.999; realized 16000 - 30000 x 0.5 / 0.999 = 984.98498498...
    #       then the fee leaves: 0.999 - 0.5 - 0.0005 = 0.4985 BTC,
    #       cost 30000 x 0.4985 / 0.999 = 14969.96996996...
    fake = exchange.connect(user, TradingBinance())

    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "0.001", "BTC")], recently(10)))

    assert rows(db, user) == {"BTC": (D("0.999"), D("0.999"), D("30000"))}

    place(client, user, fake, answer("BTCUSDT", "SELL", [("0.5", "32000", "0.0005", "BTC")], recently(5)))

    quantity, available, cost = rows(db, user)["BTC"]
    assert (quantity, available) == (D("0.4985"), D("0.4985"))
    assert cost == D("14969.96996997")                      # DECIMAL(20, 8)
    assert trades(db, user)[1].realized_pnl_usd == D("984.98498498")


# ── Partly filled, not filled ───────────────────────────────────────────────

def test_a_partially_filled_order_records_only_what_executed(client, db, user, exchange):
    #   held: 2 BNB costing 600
    #   limit buy 2 BTC @ 30000; 0.5 executed so far, fee 0.1 BNB
    #       BTC 0.5, cost 15000;  BNB 1.9, cost 600 - 0.1 x 300 = 570
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "BNB", "2", "300")

    update = place(client, user, fake, answer(
        "BTCUSDT", "BUY", [("0.5", "30000", "0.1", "BNB")], recently(5),
        order_type="LIMIT", status="PARTIALLY_FILLED", ordered="2",
    ), price="30000")

    assert update["recorded"] is True
    assert_money(update["executed_qty"], "0.5")
    assert rows(db, user) == {"BNB": (D("1.9"), D("1.9"), D("570")), "BTC": (D("0.5"), D("0.5"), D("15000"))}
    [trade] = trades(db, user)
    assert (trade.quantity, trade.status, trade.order_type) == (D("0.5"), "PARTIALLY_FILLED", "LIMIT")
    assert fake.orders[0]["quantity"] == "2" and fake.orders[0]["price"] == "30000"   # what was sent is unchanged


def test_an_unfilled_order_records_nothing_and_moves_nothing(client, db, user, exchange):
    #   limit buy resting on the book: nothing executed, so no trade, no BTC row,
    #   BNB untouched, and the cached results stay valid.
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "BNB", "2", "300")
    version = user_version(user.id)

    update = place(client, user, fake, answer(
        "BTCUSDT", "BUY", [], recently(5), order_type="LIMIT", status="NEW", ordered="2",
    ), price="30000")

    assert update == {"recorded": False, "reason": "order not filled yet"}
    assert trades(db, user) == []
    assert rows(db, user) == {"BNB": (D("2"), D("2"), D("600"))}
    assert user_version(user.id) == version


def test_a_fill_without_its_executions_listed_moves_the_traded_coin_only(client, db, user, exchange):
    #   Binance answered without the list of executions, so no fee is known:
    #   buy 1 BTC for 30000 in all: BTC 1, cost 30000; BNB untouched.
    fake = exchange.connect(user, TradingBinance())
    holding(db, user, "BNB", "2", "300")
    response = answer("BTCUSDT", "BUY", [("1", "30000", "0.5", "BNB")], recently(5))
    del response["fills"]

    place(client, user, fake, response)

    assert rows(db, user) == {"BNB": (D("2"), D("2"), D("600")), "BTC": (D("1"), D("1"), D("30000"))}
    [trade] = trades(db, user)
    assert (trade.commission, trade.commission_asset) == (D("0"), None)


# ── The same numbers as the replay, and the cache ───────────────────────────

def test_every_recorded_fill_carries_what_the_replay_gives_for_the_same_history(client, db, user, exchange):
    #   BTC is worth 30000 throughout (the rate of both ETHBTC trades)
    #   1  buy 2 BNB @ 300                      BNB 2, cost 600
    #   2  buy 1 BTC @ 20000, fee 0.5 BNB       BTC 1, cost 20000;  BNB 1.5, cost 450
    #   3  buy 10 ETH @ 0.05 BTC, fee 0.01 BTC  ETH 10, cost 15000; BTC 0.49, cost 9800
    #   4  sell 2 BNB @ 400 (800)               only 1.5 held: 800 x 1.5 / 2 - 450 = +150;  BNB 0
    #   5  sell 0.5 BTC @ 40000 (20000)         only 0.49 held: 20000 x 0.49 / 0.5 - 9800 = +9800;  BTC 0
    #   6  sell 10 ETH @ 0.06 BTC (0.6 BTC), fee 0.02 BTC
    #                                           0.6 x 30000 - 15000 = +3000;  ETH 0
    #                                           BTC 0.6 - 0.02 = 0.58 arrives, cost 18000
    #   cash: no USDT is held when the buys run; sells 4 and 5 bring 800 + 20000 = 20800 USDT
    fake = exchange.connect(user, TradingBinance(prices={"BTCUSDT": "30000"}))
    price_point(db, "BTC", "30000", recently(40))

    for minutes, order in (
        (60, ("BNBUSDT", "BUY", [("2", "300", "0", "BNB")])),
        (50, ("BTCUSDT", "BUY", [("1", "20000", "0.5", "BNB")])),
        (40, ("ETHBTC", "BUY", [("10", "0.05", "0.01", "BTC")])),
        (30, ("BNBUSDT", "SELL", [("2", "400", "0", "USDT")])),
        (20, ("BTCUSDT", "SELL", [("0.5", "40000", "0", "USDT")])),
        (10, ("ETHBTC", "SELL", [("10", "0.06", "0.02", "BTC")])),
    ):
        place(client, user, fake, answer(*order, recently(minutes)))

    recorded = [t.realized_pnl_usd for t in trades(db, user)]
    assert recorded == [None, None, None, D("150"), D("9800"), D("3000")]
    assert rows(db, user) == {
        "BNB": (D("0"), D("0"), D("0")), "ETH": (D("0"), D("0"), D("0")),
        "BTC": (D("0.58"), D("0.58"), D("18000")),
        "USDT": (D("20800"), D("20800"), D("20800")),
    }

    # The whole history through the replay that imports and ledger writes use.
    stored, replay_rows = load_replay_rows(db, user.id)
    positions = {}
    replayed = replay_realized_pnl(replay_rows, history_usd_rate(db), positions)

    assert [replayed[t.id] for t in stored] == recorded
    assert {symbol: (p[0] + p[2], p[1]) for symbol, p in positions.items() if p[0] + p[2] > 0} == {
        "BTC": (D("0.58"), D("18000")), "USDT": (D("20800"), D("20800")),
    }


def test_a_recorded_fill_drops_the_cached_results(client, db, user, exchange):
    fake = exchange.connect(user, TradingBinance())
    before = user_version(user.id)

    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "30000", "0.5", "BNB")], recently(5)))

    assert user_version(user.id) > before


# ── The growth rate sees the same holdings at once ──────────────────────────

def test_the_growth_rate_after_a_fill_with_a_bnb_fee_needs_no_sync(client, db, user, exchange):
    # a year ago  buy 1 BNB @ 10                      -10
    #             buy 1 BTC @ 100, fee 0.5 BNB       -100, and 0.5 BNB is gone
    # now         BTC 121, BNB 12.1                   121 + 0.5 x 12.1 = 127.05
    # 127.05 / 110 - 1 = 15.5%
    # The BNB holding is 0.5 straight after the fill, exactly what the history leaves.
    fake = exchange.connect(user, TradingBinance())
    at = days_ago(YEAR_AGO, hour=0)
    place(client, user, fake, answer("BNBUSDT", "BUY", [("1", "10", "0", "BNB")], at))
    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "100", "0.5", "BNB")], at))
    set_price(db, "BTC", "121")
    set_price(db, "BNB", "12.1")

    assert rows(db, user) == {"BNB": (D("0.5"), D("0.5"), D("5")), "BTC": (D("1"), D("1"), D("100"))}
    rate = growth(client, user)

    assert rate["note"] is None, rate
    assert_rate(rate["irr_percent"], "15.5")
    assert_money(rate["period_return_percent"], "15.5")


def test_the_growth_rate_after_a_crypto_pair_fill_needs_no_sync(client, db, user, exchange):
    # a year ago  buy 1 BTC @ 100 USDT                              -100
    #             buy 2 ETH @ 0.25 BTC (0.5 BTC), fee 0.1 BTC       no cash: BTC 1 - 0.5 - 0.1 = 0.4, ETH 2
    # now         BTC 110, ETH 30.25      0.4 x 110 + 2 x 30.25 = 104.5
    # 104.5 / 100 - 1 = 4.5%
    # Before the fill moved the quote coin the BTC holding stayed at 1 until the
    # next sync, 0.6 more than the history explains, and there was no rate.
    fake = exchange.connect(user, TradingBinance(prices={"BTCUSDT": "100"}))
    at = days_ago(YEAR_AGO, hour=0)
    place(client, user, fake, answer("BTCUSDT", "BUY", [("1", "100", "0", "BTC")], at))
    place(client, user, fake, answer("ETHBTC", "BUY", [("2", "0.25", "0.1", "BTC")], at))
    set_price(db, "BTC", "110")
    set_price(db, "ETH", "30.25")

    #   BTC cost 100 x 0.4 = 40;  ETH cost 0.5 BTC x 100 = 50
    assert rows(db, user) == {"BTC": (D("0.4"), D("0.4"), D("40")), "ETH": (D("2"), D("2"), D("50"))}
    rate = growth(client, user)

    assert rate["note"] is None, rate
    assert_rate(rate["irr_percent"], "4.5")
    assert_money(rate["period_return_percent"], "4.5")
