"""An in-memory stand-in for the python-binance client.

The application reaches Binance only through `BinanceClientManager._open`,
which builds the client and reads the account once. The `exchange` fixture
(conftest.py) replaces that one method, so everything above it runs for real:
credential decryption, the permission check, the connection cache, the
scheduler's metered wrapper, the sync and the imports.
"""
import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from binance.exceptions import BinanceAPIException

DEFAULT_PAIRS = {
    "BTCUSDT": ("BTC", "USDT"),
    "ETHUSDT": ("ETH", "USDT"),
    "SOLUSDT": ("SOL", "USDT"),
    "BNBUSDT": ("BNB", "USDT"),
    "ETHBTC": ("ETH", "BTC"),
}


def millis(moment: datetime) -> int:
    """Naive UTC datetime -> the epoch milliseconds Binance speaks."""
    return int(moment.replace(tzinfo=timezone.utc).timestamp() * 1000)


def binance_error(code: int, message: str = "error", status: int = 400,
                  headers: Optional[Dict[str, str]] = None) -> BinanceAPIException:
    """The exception python-binance raises for an error answer from Binance."""
    text = json.dumps({"code": code, "msg": message})
    return BinanceAPIException(SimpleNamespace(headers=headers or {}, text=text), status, text)


class FakeBinance:
    """One exchange account: balances, market prices, fills and wallet history."""

    def __init__(self, balances: Optional[Dict[str, Any]] = None, prices: Optional[Dict[str, str]] = None,
                 pairs: Optional[Dict[str, tuple]] = None, can_withdraw: bool = False, can_read: bool = True):
        self.balances: Dict[str, Any] = dict(balances or {})   # asset -> free, or (free, locked)
        self.funding: Dict[str, Dict[str, str]] = {}   # asset -> {"free", "locked", "freeze", "withdrawing"}
        self.prices: Dict[str, str] = dict(prices or {})        # "BTCUSDT" -> "50000"
        self.pairs = dict(DEFAULT_PAIRS if pairs is None else pairs)
        self.can_withdraw, self.can_read = can_withdraw, can_read
        self.key_rights: Dict[str, bool] = {}   # further rights of the key, e.g. {"enableFutures": True}
        self.trades: Dict[str, List[Dict[str, Any]]] = {}
        self.deposits: List[Dict[str, Any]] = []
        self.withdrawals: List[Dict[str, Any]] = []
        self.p2p_orders: List[Dict[str, Any]] = []
        self.p2p_requests: List[Dict[str, Any]] = []   # the parameters of every P2P history call
        self.failures: Dict[str, Any] = {}   # method name -> exception to raise, or a callable returning one
        self.calls: List[str] = []           # every method called, in order
        self.response = None                 # python-binance keeps the last HTTP response here
        self._next_trade_id = 1

    # ── building the account ────────────────────────────────────────────────

    def add_trade(self, symbol: str, side: str, quantity: str, price: str, when: datetime,
                  fee: str = "0", fee_asset: Optional[str] = None) -> Dict[str, Any]:
        trade_id = self._next_trade_id
        self._next_trade_id += 1
        row = {
            "symbol": symbol, "id": trade_id, "orderId": 1000 + trade_id,
            "price": price, "qty": quantity, "quoteQty": str(Decimal(quantity) * Decimal(price)),
            "commission": fee, "commissionAsset": fee_asset or self.pairs[symbol][1],
            "time": millis(when), "isBuyer": side.upper() == "BUY", "isMaker": False,
        }
        self.trades.setdefault(symbol, []).append(row)
        return row

    def add_deposit(self, record_id: str, coin: str, amount: str, when: datetime, status: int = 1) -> None:
        self.deposits.append({
            "id": record_id, "coin": coin, "amount": amount, "insertTime": millis(when), "status": status,
            "network": coin, "txId": f"tx-{record_id}",
        })

    def add_withdrawal(self, record_id: str, coin: str, amount: str, when: datetime, status: int = 6,
                       fee: str = "0") -> None:
        self.withdrawals.append({
            "id": record_id, "coin": coin, "amount": amount, "applyTime": when.strftime("%Y-%m-%d %H:%M:%S"),
            "status": status, "transactionFee": fee, "network": coin, "txId": f"tx-{record_id}",
        })

    def add_p2p(self, number: str, side: str, amount: str, total: str, when: datetime, *, asset: str = "USDT",
                fiat: str = "PKR", status: str = "COMPLETED", commission: str = "0", **extra) -> Dict[str, Any]:
        """A P2P order: `amount` of `asset` for `total` of `fiat`."""
        row = {
            "orderNumber": number, "advNo": f"adv-{number}", "tradeType": side.upper(), "asset": asset,
            "fiat": fiat, "fiatSymbol": "x", "amount": amount, "totalPrice": total,
            "unitPrice": str(Decimal(total) / Decimal(amount)), "orderStatus": status, "createTime": millis(when),
            "commission": commission, "counterPartNickName": "Someone Private", "payMethodName": "SecretBank",
            "advertisementRole": "TAKER", **extra,
        }
        self.p2p_orders.append(row)
        return row

    def fail(self, method: str, error: Any) -> None:
        """Make `method` raise `error` (an exception, or a callable returning one) from now on."""
        self.failures[method] = error

    def recover(self, method: Optional[str] = None) -> None:
        if method is None:
            self.failures.clear()
        else:
            self.failures.pop(method, None)

    def count(self, method: str) -> int:
        return self.calls.count(method)

    # ── the python-binance surface the application uses ─────────────────────

    def _called(self, method: str) -> None:
        self.calls.append(method)
        failure = self.failures.get(method)
        if failure is not None:
            raise failure() if callable(failure) and not isinstance(failure, BaseException) else failure

    def ping(self):
        self._called("ping")
        return {}

    def get_account(self, **params):
        self._called("get_account")
        balances = []
        for asset, held in self.balances.items():
            free, locked = held if isinstance(held, tuple) else (held, "0")
            balances.append({"asset": asset, "free": str(free), "locked": str(locked)})
        return {
            "accountType": "SPOT", "canTrade": True, "canDeposit": True, "canWithdraw": self.can_withdraw,
            "updateTime": 0, "balances": balances,
        }

    def funding_wallet(self, **params):
        self._called("funding_wallet")
        empty = {"free": "0", "locked": "0", "freeze": "0", "withdrawing": "0", "btcValuation": "0"}
        return [{"asset": asset, **empty, **parts} for asset, parts in self.funding.items()]

    def get_account_api_permissions(self, **params):
        self._called("get_account_api_permissions")
        return {
            "enableReading": self.can_read, "enableSpotAndMarginTrading": False,
            "enableWithdrawals": self.can_withdraw, **self.key_rights,
        }

    def get_all_tickers(self):
        self._called("get_all_tickers")
        return [{"symbol": symbol, "price": price} for symbol, price in self.prices.items()]

    def get_exchange_info(self):
        self._called("get_exchange_info")
        return {"symbols": [
            {"symbol": symbol, "baseAsset": base, "quoteAsset": quote, "status": "TRADING", "filters": []}
            for symbol, (base, quote) in self.pairs.items()
        ]}

    def get_my_trades(self, symbol, startTime=None, fromId=None, limit=1000, **params):
        self._called("get_my_trades")
        rows = sorted(self.trades.get(symbol, []), key=lambda row: row["id"])
        if fromId is not None:
            rows = [row for row in rows if row["id"] >= fromId]
        elif startTime is not None:
            rows = [row for row in rows if row["time"] >= startTime]
        else:
            rows = rows[-limit:]  # no anchor: the most recent
        return [dict(row) for row in rows[:limit]]

    def _history(self, rows, moment_of, startTime, endTime, offset=0, limit=1000, **params):
        inside = [row for row in rows if startTime <= moment_of(row) <= endTime]
        return [dict(row) for row in inside[offset:offset + limit]]

    def get_deposit_history(self, **params):
        self._called("get_deposit_history")
        return self._history(self.deposits, lambda row: row["insertTime"], **params)

    def get_withdraw_history(self, **params):
        self._called("get_withdraw_history")
        applied = lambda row: millis(datetime.strptime(row["applyTime"], "%Y-%m-%d %H:%M:%S"))
        return self._history(self.withdrawals, applied, **params)

    def get_c2c_trade_history(self, tradeType, startTimestamp, endTimestamp, page=1, rows=100, **params):
        self._called("get_c2c_trade_history")
        self.p2p_requests.append({
            "tradeType": tradeType, "startTimestamp": startTimestamp, "endTimestamp": endTimestamp,
            "page": page, "rows": rows,
        })
        assert endTimestamp - startTimestamp <= 30 * 86_400_000 and rows <= 100, "Binance refuses this"
        inside = [
            dict(row) for row in self.p2p_orders
            if row["tradeType"] == tradeType and startTimestamp <= row["createTime"] <= endTimestamp
        ]
        return {
            "code": "000000", "message": "success", "data": inside[(page - 1) * rows:page * rows],
            "total": len(inside), "success": True,
        }


class FakeCandles:
    """Binance's public daily candles (the keyless market-data client).

    `closes` maps a pair to {UTC day: closing price}. A pair that is not in it
    does not exist, as on Binance: -1121 Invalid symbol.
    """

    def __init__(self):
        self.closes: Dict[str, Dict[Any, str]] = {}
        self.failures: Dict[str, Any] = {}
        self.calls: List[Dict[str, Any]] = []

    def add(self, pair: str, first_day, prices: List[str]) -> None:
        """Consecutive daily closes for `pair`, starting at `first_day`."""
        from datetime import timedelta

        days = self.closes.setdefault(pair, {})
        for offset, price in enumerate(prices):
            days[first_day + timedelta(days=offset)] = price

    def fail(self, error: Any) -> None:
        """Make every candle request raise `error` from now on."""
        self.failures["get_klines"] = error

    def recover(self) -> None:
        self.failures.clear()

    def get_klines(self, symbol, interval, startTime=None, endTime=None, limit=500, **params):
        self.calls.append({"symbol": symbol, "startTime": startTime, "endTime": endTime, "limit": limit})
        failure = self.failures.get("get_klines")
        if failure is not None:
            raise failure() if callable(failure) and not isinstance(failure, BaseException) else failure
        assert interval == "1d", interval
        if symbol not in self.closes:
            raise binance_error(-1121, "Invalid symbol.")
        rows = []
        for day in sorted(self.closes[symbol]):
            opened = millis(datetime(day.year, day.month, day.day))
            if (startTime is not None and opened < startTime) or (endTime is not None and opened > endTime):
                continue
            price = self.closes[symbol][day]
            rows.append([opened, price, price, price, price, "0", opened + 86_400_000 - 1, "0", 0, "0", "0", "0"])
        return rows[:limit]
