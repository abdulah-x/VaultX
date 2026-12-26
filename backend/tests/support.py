"""Helpers shared by the test modules (plain functions; fixtures live in conftest.py)."""
import itertools
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Optional

# Satisfies the password policy (8+ characters, upper, lower, digit).
PASSWORD = "Correct-Horse-9"
NEW_PASSWORD = "Battery-Staple-7"

_counter = itertools.count(1)


def reset_counter() -> None:
    global _counter
    _counter = itertools.count(1)


def unique(prefix: str = "user") -> str:
    return f"{prefix}{next(_counter)}"


def bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class Account:
    id: int
    username: str
    email: str
    password: str = PASSWORD
    tokens: Dict[str, Any] = field(default_factory=dict)

    @property
    def headers(self) -> Dict[str, str]:
        """Authorization header. Uses the signed-in session's access token when
        there is one, otherwise a token minted directly (it belongs to no session)."""
        token = self.tokens.get("access_token")
        if not token:
            from core.auth import auth_manager
            token = auth_manager.create_access_token({"sub": str(self.id), "username": self.username})
        return bearer(token)


def insert_user(db, password_hash: str, **overrides) -> Account:
    from database.models import User

    name = overrides.pop("username", None) or unique()
    values = {
        "username": name,
        "email": overrides.pop("email", None) or f"{name}@example.com",
        "hashed_password": password_hash,
        "is_active": True,
        "is_verified": True,
    }
    values.update(overrides)
    row = User(**values)
    db.add(row)
    db.commit()
    return Account(id=row.id, username=row.username, email=row.email)


def registration(**overrides) -> Dict[str, Any]:
    name = overrides.pop("username", None) or unique()
    body = {"username": name, "email": f"{name}@example.com", "password": PASSWORD}
    body.update(overrides)
    return body


def register(client, **overrides) -> Account:
    """Sign up through the API and return the account with its tokens."""
    body = registration(**overrides)
    response = client.post("/api/auth/register", json=body)
    assert response.status_code == 201, response.text
    data = response.json()
    return Account(
        id=data["user"]["id"], username=data["user"]["username"], email=data["user"]["email"],
        password=body["password"], tokens=data,
    )


def login(client, account: Account, identifier: Optional[str] = None, password: Optional[str] = None):
    """POST /api/auth/login; returns the raw response."""
    return client.post("/api/auth/login", json={
        "username": identifier or account.username,
        "password": password if password is not None else account.password,
    })


def sign_in(client, account: Account) -> Account:
    """A new session for an existing account; the account then carries its tokens."""
    response = login(client, account)
    assert response.status_code == 200, response.text
    return Account(account.id, account.username, account.email, account.password, response.json())


def error_of(response) -> Dict[str, Any]:
    """The `error` object of an error response, checked for the project's shape."""
    body = response.json()
    assert set(body) == {"error"}, body
    error = body["error"]
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["code"], str) and error["code"]
    assert error["status"] == response.status_code
    return error


def assert_error(response, status: int, code: Optional[str] = None) -> Dict[str, Any]:
    assert response.status_code == status, f"{response.status_code}: {response.text}"
    error = error_of(response)
    if code is not None:
        assert error["code"] == code, error
    return error


def dec(value: Any) -> Decimal:
    """A money field of a response: must be a string, read back exactly."""
    assert isinstance(value, str), f"money must be serialised as a string, got {value!r}"
    return Decimal(value)


def assert_money(actual: Any, expected: str) -> None:
    """`actual` is a decimal string equal in value to `expected`."""
    assert dec(actual) == Decimal(expected), f"expected {expected}, got {actual}"


# ── Ledger data ─────────────────────────────────────────────────────────────

def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def days_ago(days: float, hour: int = 12) -> datetime:
    """Naive UTC, `days` back from today at `hour`:00 (stable within a test)."""
    day = (datetime.now(timezone.utc) - timedelta(days=days)).replace(tzinfo=None)
    return day.replace(hour=hour, minute=0, second=0, microsecond=0)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def asset(db, symbol: str, price: Optional[str] = None):
    """Get or create an asset; with `price`, set its live USD price."""
    from database.models import Asset, CurrentPrice

    row = db.query(Asset).filter(Asset.symbol == symbol).first()
    if row is None:
        row = Asset(symbol=symbol, name=symbol)
        db.add(row)
        db.flush()
    if price is not None:
        current = db.query(CurrentPrice).filter(CurrentPrice.asset_id == row.id).first()
        if current is None:
            db.add(CurrentPrice(asset_id=row.id, price_usd=Decimal(price)))
        else:
            current.price_usd = Decimal(price)
    db.commit()
    return row


def set_price(db, symbol: str, price: str) -> None:
    asset(db, symbol, price)


def price_point(db, symbol: str, price: str, at: datetime) -> None:
    """One stored historical price (a `price_history` row)."""
    from database.models import PriceHistory

    row = asset(db, symbol)
    stamp = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    db.add(PriceHistory(asset_id=row.id, price_usd=Decimal(price), timestamp=stamp))
    db.commit()


def manual_trade(symbol: str, side: str, quantity: str, price: str, executed_at: datetime, **extra) -> Dict[str, Any]:
    """Request body for POST /api/trades/manual. Amounts are exact decimal strings."""
    body = {
        "symbol": symbol, "side": side, "quantity": quantity, "price": price,
        "executed_at": iso(executed_at),
    }
    body.update(extra)
    return body


def post_trade(client, account: Account, *args, **extra):
    response = client.post("/api/trades/manual", json=manual_trade(*args, **extra), headers=account.headers)
    assert response.status_code == 201, response.text
    return response.json()


def exchange_trade(db, account: Account, symbol: str, base: str, quote: str, side: str,
                   quantity: str, price: str, executed_at: datetime, **extra):
    """A trade row as an exchange import would have written it (read-only through the ledger API)."""
    from database.models import Trade

    base_row, quote_row = asset(db, base), asset(db, quote)
    values = dict(
        user_id=account.id, binance_order_id=unique("order"), binance_trade_id=unique("fill"),
        symbol=symbol, base_asset_id=base_row.id, quote_asset_id=quote_row.id, side=side,
        order_type="MARKET", quantity=Decimal(quantity), price=Decimal(price),
        quote_quantity=Decimal(quantity) * Decimal(price), commission=Decimal("0"),
        status="FILLED", executed_at=executed_at, import_source="binance_api",
    )
    values.update(extra)
    row = Trade(**values)
    db.add(row)
    db.commit()
    return row


def holding(db, account: Account, symbol: str, quantity: str, average_cost: str, **extra):
    """A holding row as a balance sync would have written it."""
    from database.models import Holding

    row = Holding(
        user_id=account.id, asset_id=asset(db, symbol).id,
        total_quantity=Decimal(quantity), available_quantity=Decimal(quantity), locked_quantity=Decimal("0"),
        average_cost_usd=Decimal(average_cost), total_cost_usd=Decimal(quantity) * Decimal(average_cost),
        **extra,
    )
    db.add(row)
    db.commit()
    return row


def manual_transfer(asset_symbol: str, direction: str, amount: str, occurred_at: datetime, **extra) -> Dict[str, Any]:
    """Request body for POST /api/transfers/manual."""
    body = {"asset": asset_symbol, "direction": direction, "amount": amount, "occurred_at": iso(occurred_at)}
    body.update(extra)
    return body


def post_transfer(client, account: Account, *args, **extra):
    response = client.post("/api/transfers/manual", json=manual_transfer(*args, **extra), headers=account.headers)
    assert response.status_code == 201, response.text
    return response.json()["transfer"]


def exchange_transfer(db, account: Account, symbol: str, direction: str, amount: str,
                      occurred_at: datetime, **extra):
    """A transfer row as a Binance import would have written it (read-only through the API)."""
    from database.models import Transfer

    values = dict(
        user_id=account.id, asset_id=asset(db, symbol).id, direction=direction, amount=Decimal(amount),
        fee=Decimal("0"), status="completed", occurred_at=occurred_at, completed_at=occurred_at,
        source="binance", external_id=unique("transfer"),
    )
    values.update(extra)
    row = Transfer(**values)
    db.add(row)
    db.commit()
    return row
