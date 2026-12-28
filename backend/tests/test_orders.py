"""Orders are read, never placed.

VaultX analyses a portfolio. It once had routes that placed, test-placed and
cancelled Binance orders; they are gone, and these tests keep them gone. What
is left in api/orders.py only reads the caller's own account.
"""
import re
from pathlib import Path

import pytest

import main
from tests.fake_binance import FakeBinance
from tests.support import assert_error, days_ago

APP = Path(main.__file__).parent

# Every call on a python-binance client that creates, changes or cancels an order, or moves money.
ACTS_ON_THE_ACCOUNT = re.compile(
    r"\.(create_(test_|oco_|margin_|futures_)?order|order_(market|limit|oco)\w*|cancel_\w*orders?|"
    r"cancel_replace\w*|futures_(create|cancel|change)\w*|withdraw|transfer_dust|make_\w*transfer)\s*[(,]"
)


class OrdersBinance(FakeBinance):
    """The fake exchange, with orders to read and none that can be placed."""

    def get_open_orders(self, **params):
        self._called("get_open_orders")
        self.asked = params
        return [{"symbol": "BTCUSDT", "orderId": 7, "status": "NEW"}]

    def get_all_orders(self, **params):
        self._called("get_all_orders")
        self.asked = params
        return [{"symbol": "BTCUSDT", "orderId": 6, "status": "FILLED"},
                {"symbol": "BTCUSDT", "orderId": 7, "status": "NEW"}]


def test_every_order_route_only_reads():
    routes = {
        (method, path)
        for path, operations in main.app.openapi()["paths"].items() if "/orders" in path
        for method in operations
    }
    assert routes == {("get", "/api/orders/open"), ("get", "/api/orders/history"), ("get", "/api/orders/trades")}


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/orders"), ("POST", "/api/orders/test"), ("DELETE", "/api/orders/BTCUSDT/7"),
])
def test_an_order_can_be_neither_placed_nor_cancelled(client, user, exchange, method, path):
    fake = exchange.connect(user, OrdersBinance())
    before = list(fake.calls)

    response = client.request(method, path, headers=user.headers, json={
        "symbol": "BTCUSDT", "side": "BUY", "order_type": "MARKET", "quantity": "1"})

    assert response.status_code in (404, 405), response.text
    assert list(fake.calls) == before      # Binance was not asked for anything


def test_no_code_in_the_application_acts_on_an_account():
    found = [
        f"{path.relative_to(APP)}:{number}"
        for path in APP.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if ACTS_ON_THE_ACCOUNT.search(line)
    ]
    assert found == []


def test_the_search_would_notice_such_code():
    for line in ("client.create_order(symbol=s)", "run_sync(client.create_test_order, **kw)",
                 "client.order_market_buy(symbol=s)", "run_sync(client.cancel_order, symbol=s)", "client.withdraw(coin=c)"):
        assert ACTS_ON_THE_ACCOUNT.search(line), line


def test_the_callers_orders_and_fills_are_read_from_their_own_account(client, user, exchange):
    fake = exchange.connect(user, OrdersBinance())
    fake.add_trade("BTCUSDT", "BUY", "1", "100", days_ago(2))

    everything = client.get("/api/orders/open", headers=user.headers).json()
    assert fake.asked == {} and everything["count"] == 1 and everything["orders"][0]["orderId"] == 7
    client.get("/api/orders/open", params={"symbol": " btcusdt "}, headers=user.headers)
    assert fake.asked == {"symbol": "BTCUSDT"}

    history = client.get("/api/orders/history", params={"symbol": "BTCUSDT", "limit": 5}, headers=user.headers).json()
    assert fake.asked == {"symbol": "BTCUSDT", "limit": 5}
    assert [order["orderId"] for order in history["orders"]] == [6, 7] and history["count"] == 2

    fills = client.get("/api/orders/trades", params={"symbol": "BTCUSDT"}, headers=user.headers).json()
    assert fills["count"] == 1 and fills["trades"][0]["qty"] == "1"


def test_reading_orders_needs_a_connected_account_and_a_sound_symbol(client, user, exchange):
    assert_error(client.get("/api/orders/open", headers=user.headers), 409, "BINANCE_NOT_CONNECTED")
    exchange.connect(user, OrdersBinance())
    assert client.get("/api/orders/history", params={"symbol": "../x"}, headers=user.headers).status_code == 422
