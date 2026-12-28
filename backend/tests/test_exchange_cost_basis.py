"""Cost basis of a connected (exchange-mode) account's holdings.

The rule (`services/ledger/holdings.py`, "EXCHANGE MODE"): the QUANTITY of a
holding is the synced balance; its COST BASIS is

  * held quantity x the shared replay's average cost, for an asset the
    recorded trades and completed transfers leave costed quantity for;
  * 1 USD a unit for a USD stablecoin;
  * what the balance sync gave it (an increase priced at the market price of
    the moment the sync saw it) for an asset the history says nothing about.

When the history explains less than the held quantity (beyond a 1% slack), the
rest is carried at the same average (or at the sync's basis when none of it is
explained); the holding is then named in `cost_basis_estimated_assets` and
carries `cost_basis_estimated: true`. It stays in the totals.

Every test states its arithmetic and asserts exact amounts.
"""
from decimal import Decimal

from database.models import Holding
from services.ledger.holdings import history_covers

from tests.fake_binance import FakeBinance
from tests.support import assert_money, days_ago, exchange_trade, exchange_transfer, post_trade

D = Decimal


def sync(client, account):
    response = client.post("/api/portfolio/sync", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def import_trades(client, account, **params):
    response = client.post("/api/trades/import", params=params, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def holdings(db, account) -> dict:
    """{asset: (quantity, cost, average cost)} of the account's non-empty holdings."""
    db.expire_all()
    rows = db.query(Holding).filter(Holding.user_id == account.id, Holding.total_quantity != 0).all()
    return {h.asset.symbol: (h.total_quantity, h.total_cost_usd, h.average_cost_usd) for h in rows}


def portfolio(client, account):
    response = client.get("/api/portfolio", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["portfolio_summary"]


def test_how_much_of_a_holding_the_history_must_explain():
    # Slack: 0.00000001 + 1% of the held quantity.
    assert history_covers(D("1"), D("1")) is True
    assert history_covers(D("1"), D("5")) is True             # more history than balance: explained
    assert history_covers(D("1.005"), D("1")) is True         # 1 + 0.00000001 + 0.01005 >= 1.005
    assert history_covers(D("1.02"), D("1")) is False         # 1 + 0.00000001 + 0.0102 < 1.02
    assert history_covers(D("3"), D("0")) is False


def test_a_synced_holding_takes_its_cost_from_the_imported_trades_not_from_the_sync_price(client, db, user, exchange):
    # Binance: 1 BTC, bought 5 days ago at 100. BTC is 150 when the sync runs.
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "150"}))
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(5))

    # Before any history is imported the sync can only price what it sees: 1 x 150.
    body = sync(client, user)
    assert holdings(db, user) == {"BTC": (D("1"), D("150"), D("150"))}
    assert body["sync_results"]["cost_basis"] == {"applied": True, "from_history": [], "estimated": ["BTC"]}
    assert portfolio(client, user)["cost_basis_estimated_assets"] == ["BTC"]

    # The import brings the trade: cost 1 x 100, and the history explains the holding.
    import_trades(client, user, days_back=30)
    assert holdings(db, user) == {"BTC": (D("1"), D("100"), D("100"))}
    summary = portfolio(client, user)
    assert summary["cost_basis_estimated_assets"] == []
    assert summary["holdings"][0]["cost_basis_estimated"] is False
    assert_money(summary["total_cost_usd"], "100")
    assert_money(summary["total_unrealized_pnl_usd"], "50")   # 1 x 150 - 100

    # A later sync at another price leaves it alone, however often it runs.
    fake.prices = {"BTCUSDT": "400"}
    for _ in range(2):
        body = sync(client, user)
        assert holdings(db, user) == {"BTC": (D("1"), D("100"), D("100"))}
        assert body["sync_results"]["cost_basis"] == {"applied": True, "from_history": ["BTC"], "estimated": []}


def test_the_quantity_stays_the_exchanges_when_the_history_says_more(client, db, user, exchange):
    # History: buy 2 @ 100, buy 2 @ 200 -> 4 BTC costing 600, average 150.
    # Binance holds 1 (the rest left unrecorded): quantity 1, cost 1 x 150. Explained: no flag.
    exchange.connect(user, FakeBinance(balances={"BTC": "1"}, prices={"BTCUSDT": "500"}))
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "2", "100", days_ago(9))
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "2", "200", days_ago(8))

    body = sync(client, user)

    assert holdings(db, user) == {"BTC": (D("1"), D("150"), D("150"))}
    assert body["sync_results"]["cost_basis"]["estimated"] == []
    assert portfolio(client, user)["cost_basis_estimated_assets"] == []


def test_a_holding_larger_than_the_history_explains_is_carried_at_the_same_average_and_flagged(
        client, db, user, exchange):
    # History: buy 1 BTC @ 100. Binance holds 3 at a market price of 500.
    #   explained 1 at 100; the other 2 are carried at the same 100: cost 3 x 100 = 300
    #   (the sync alone would have said 3 x 500 = 1500)
    # ETH: 10 held, no history at all: the sync's basis stays, 10 x 20 = 200.
    # Both are estimates and are named; both stay in the totals:
    #   value 3 x 500 + 10 x 20 = 1700, cost 300 + 200 = 500, unrealized 1200
    exchange.connect(user, FakeBinance(
        balances={"BTC": "3", "ETH": "10"}, prices={"BTCUSDT": "500", "ETHUSDT": "20"},
    ))
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(9))

    body = sync(client, user)

    assert holdings(db, user) == {
        "BTC": (D("3"), D("300"), D("100")),
        "ETH": (D("10"), D("200"), D("20")),
    }
    assert body["sync_results"]["cost_basis"] == {
        "applied": True, "from_history": ["BTC"], "estimated": ["BTC", "ETH"],
    }
    summary = portfolio(client, user)
    assert summary["cost_basis_estimated_assets"] == ["BTC", "ETH"]
    assert {h["asset_symbol"]: h["cost_basis_estimated"] for h in summary["holdings"]} == {"BTC": True, "ETH": True}
    assert_money(summary["total_portfolio_value_usd"], "1700")
    assert_money(summary["total_cost_usd"], "500")
    assert_money(summary["total_unrealized_pnl_usd"], "1200")
    pnl = client.get("/api/pnl/summary", headers=user.headers).json()["summary"]
    assert pnl["cost_basis_estimated_assets"] == ["BTC", "ETH"]


def test_fee_dust_between_the_balance_and_the_history_is_not_an_estimate(client, db, user, exchange):
    # History: buy 1 BTC @ 100. Binance holds 1.005 (within the 1% slack).
    #   cost 1.005 x 100 = 100.5, not flagged
    exchange.connect(user, FakeBinance(balances={"BTC": "1.005"}, prices={"BTCUSDT": "500"}))
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(9))

    sync(client, user)

    assert holdings(db, user) == {"BTC": (D("1.005"), D("100.5"), D("100"))}
    assert portfolio(client, user)["cost_basis_estimated_assets"] == []


def test_a_deposit_gives_the_synced_holding_its_value_at_the_time(client, db, user, exchange):
    # Deposit of 2 BTC worth 300 when it arrived (150 each); BTC is 500 at the sync.
    #   cost 2 x 150 = 300 (the sync alone would have said 2 x 500 = 1000)
    # Then 0.5 is sold at 400: realized 0.5 x (400 - 150) = 125. Binance now holds 1.5:
    #   cost 1.5 x 150 = 225
    fake = exchange.connect(user, FakeBinance(balances={"BTC": "2"}, prices={"BTCUSDT": "500"}))
    exchange_transfer(db, user, "BTC", "deposit", "2", days_ago(9), usd_value=D("300"))

    sync(client, user)
    assert holdings(db, user) == {"BTC": (D("2"), D("300"), D("150"))}
    assert portfolio(client, user)["cost_basis_estimated_assets"] == []

    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "SELL", "0.5", "400", days_ago(2))
    fake.balances = {"BTC": "1.5", "USDT": "200"}
    sync(client, user)

    assert holdings(db, user) == {
        "BTC": (D("1.5"), D("225"), D("150")),
        "USDT": (D("200"), D("200"), D("1")),     # cash: 1 USD a unit, never an estimate
    }
    assert portfolio(client, user)["cost_basis_estimated_assets"] == []


def test_a_manual_trade_on_a_connected_account_moves_the_cost_basis_but_never_the_quantity(
        client, db, user, exchange):
    # Synced: 2 BTC at a market price of 500 -> cost 1000 (nothing recorded yet, an estimate).
    exchange.connect(user, FakeBinance(balances={"BTC": "2"}, prices={"BTCUSDT": "500"}))
    sync(client, user)
    assert holdings(db, user) == {"BTC": (D("2"), D("1000"), D("500"))}

    # The owner records the purchase by hand: 2 BTC @ 120.
    #   quantity stays the exchange's 2 (not 4); cost 2 x 120 = 240
    body = post_trade(client, user, "BTCUSDT", "BUY", "2", "120", days_ago(3))

    assert body["holdings"]["mode"] == "exchange" and body["holdings"]["updated"] is False
    assert holdings(db, user) == {"BTC": (D("2"), D("240"), D("120"))}
    assert portfolio(client, user)["cost_basis_estimated_assets"] == []
