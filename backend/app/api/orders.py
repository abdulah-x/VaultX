#!/usr/bin/env python3
"""
Binance order lifecycle endpoints: validate, place, list, and cancel real
Binance orders, plus order/trade history straight from Binance itself.

Every route acts on the CALLING USER's own connected Binance account (their
stored credentials, testnet or mainnet as they connected it). A user with no
connected account gets BINANCE_NOT_CONNECTED; guests are refused.

A filled order is also recorded into VaultX's own Trade/Holding tables.
"""
from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, validator
from typing import Dict, Any, List, Optional, Tuple
from decimal import Decimal
import logging
import re

from binance.exceptions import BinanceAPIException, BinanceRequestException
from requests.exceptions import RequestException
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from core.cache import bump_user_version
from core.dependencies import get_db, require_not_guest
from core.decimal_utils import stringify_decimals
from core.errors import APIError, ExternalAPIError, ValidationError
from database.models import User, Trade, Holding
from services.binance.client import (
    BinanceCredentialsRejectedError,
    get_user_client,
    get_user_connection,
    load_exchange_symbols,
    release_db,
    run_sync,
    utc_from_ms,
    utcnow_naive,
)
from api.trade_import import USD_QUOTE_ASSETS, realize_sell, split_symbol
from api.portfolio_sync import get_or_create_asset

router = APIRouter()
logger = logging.getLogger(__name__)

SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{5,20}$")
ALLOWED_TIME_IN_FORCE = ("GTC", "IOC", "FOK")
# Far above any real spot order; rejects typos and absurd payloads before they
# reach Binance.
MAX_ORDER_QUANTITY = Decimal("1000000000")
MAX_ORDER_PRICE = Decimal("1000000000")


def clean_symbol(symbol: str) -> str:
    symbol = (symbol or "").strip().upper()
    if not SYMBOL_PATTERN.match(symbol):
        raise ValidationError("symbol must be 5-20 letters or digits, e.g. BTCUSDT")
    return symbol


def format_decimal(value: Decimal) -> str:
    """Plain decimal notation with no exponent and no trailing zeros.

    str(Decimal('0.0000001')) is '1E-7', which Binance rejects.
    """
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class OrderRequest(BaseModel):
    symbol: str
    side: str  # BUY / SELL
    order_type: str = Field("MARKET", description="MARKET or LIMIT")
    quantity: Decimal = Field(..., gt=0, le=MAX_ORDER_QUANTITY, decimal_places=8)
    price: Optional[Decimal] = Field(None, gt=0, le=MAX_ORDER_PRICE, decimal_places=8,
                                     description="Required for LIMIT orders")
    time_in_force: str = "GTC"

    @validator("symbol")
    def uppercase_symbol(cls, v):
        v = v.strip().upper()
        if not SYMBOL_PATTERN.match(v):
            raise ValueError("symbol must be 5-20 letters or digits, e.g. BTCUSDT")
        return v

    @validator("side")
    def validate_side(cls, v):
        v = v.upper()
        if v not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")
        return v

    @validator("order_type")
    def validate_order_type(cls, v):
        v = v.upper()
        if v not in ("MARKET", "LIMIT"):
            raise ValueError("order_type must be MARKET or LIMIT")
        return v

    @validator("price", always=True)
    def require_price_for_limit(cls, v, values):
        if values.get("order_type") == "LIMIT" and v is None:
            raise ValueError("price is required for LIMIT orders")
        return v

    @validator("time_in_force")
    def validate_time_in_force(cls, v):
        v = v.upper()
        if v not in ALLOWED_TIME_IN_FORCE:
            raise ValueError(f"time_in_force must be one of {', '.join(ALLOWED_TIME_IN_FORCE)}")
        return v


def _order_kwargs(payload: OrderRequest) -> Dict[str, Any]:
    kwargs = {
        "symbol": payload.symbol,
        "side": payload.side,
        "type": payload.order_type,
        "quantity": format_decimal(payload.quantity),
    }
    if payload.order_type == "LIMIT":
        kwargs["price"] = format_decimal(payload.price)
        kwargs["timeInForce"] = payload.time_in_force
    return kwargs


def _check_step(value: Decimal, minimum: Decimal, maximum: Decimal, step: Decimal, label: str, symbol: str) -> None:
    if minimum > 0 and value < minimum:
        raise ValidationError(f"{label} {format_decimal(value)} is below the minimum {format_decimal(minimum)} for {symbol}")
    if maximum > 0 and value > maximum:
        raise ValidationError(f"{label} {format_decimal(value)} is above the maximum {format_decimal(maximum)} for {symbol}")
    if step > 0 and (value - minimum) % step != 0:
        raise ValidationError(
            f"{label} {format_decimal(value)} is not a multiple of the {label} step {format_decimal(step)} for {symbol}"
        )


def validate_against_symbol_rules(payload: OrderRequest, symbol_info: Optional[Dict[str, Any]]) -> None:
    """Reject an order that breaks the symbol's lot/tick rules.

    The order is refused, never rounded: silently changing the size or price of
    a real order is worse than asking the user to correct it.
    """
    if symbol_info is None:
        raise ValidationError(f"Unknown trading pair: {payload.symbol}")
    if symbol_info.get("status") and symbol_info["status"] != "TRADING":
        raise ValidationError(f"{payload.symbol} is not currently trading (status {symbol_info['status']})")

    filters = symbol_info.get("filters") or {}

    def numbers(name, *keys):
        f = filters.get(name) or {}
        return [Decimal(str(f.get(k, "0"))) for k in keys]

    if "LOT_SIZE" in filters:
        _check_step(payload.quantity, *numbers("LOT_SIZE", "minQty", "maxQty", "stepSize"), "quantity", payload.symbol)
    if payload.order_type == "MARKET" and "MARKET_LOT_SIZE" in filters:
        _check_step(payload.quantity, *numbers("MARKET_LOT_SIZE", "minQty", "maxQty", "stepSize"), "quantity", payload.symbol)
    if payload.order_type == "LIMIT" and "PRICE_FILTER" in filters:
        _check_step(payload.price, *numbers("PRICE_FILTER", "minPrice", "maxPrice", "tickSize"), "price", payload.symbol)


async def _symbol_rules(connection, payload: OrderRequest) -> Optional[Tuple[str, str]]:
    """Check the order against exchange info when it can be loaded; returns the
    pair's (base, quote) or None when exchange info is unavailable."""
    try:
        symbols = await run_sync(load_exchange_symbols, connection.client, connection.testnet)
    except (BinanceAPIException, BinanceRequestException, RequestException) as e:
        logger.warning("Exchange info unavailable, relying on Binance to validate the order: %s", type(e).__name__)
        return None
    info = symbols.get(payload.symbol)
    validate_against_symbol_rules(payload, info)
    return info["base"], info["quote"]


def _order_error(e: BinanceAPIException) -> APIError:
    if e.code in (-2014, -2015, -1022):
        return BinanceCredentialsRejectedError(
            "Binance refused this API key for trading. Check that the key has spot trading enabled.",
            details={"binance_code": e.code},
        )
    return APIError(
        f"Binance rejected the order: {e.message}",
        status_code=400,
        error_code="ORDER_REJECTED",
        details={"binance_code": e.code},
    )


def _fill_legs(order_result: Dict[str, Any], executed_qty: Decimal, cummulative_quote: Decimal) -> List[Dict[str, Any]]:
    """The executions making up a filled order, one per Binance trade when the
    response lists them, so each row matches what trade import fetches later."""
    fills = order_result.get("fills") or []
    legs = [
        {
            "quantity": Decimal(str(f.get("qty", "0"))),
            "price": Decimal(str(f.get("price", "0"))),
            "commission": Decimal(str(f.get("commission", "0"))),
            "commission_asset": f.get("commissionAsset"),
            "trade_id": str(f["tradeId"]) if f.get("tradeId") is not None else None,
        }
        for f in fills
    ]
    if legs and sum((leg["quantity"] for leg in legs), Decimal("0")) == executed_qty:
        for leg in legs:
            leg["quote_quantity"] = leg["quantity"] * leg["price"]
        return legs
    return [{
        "quantity": executed_qty,
        "price": cummulative_quote / executed_qty,
        "quote_quantity": cummulative_quote,
        "commission": Decimal("0"),
        "commission_asset": None,
        "trade_id": None,
    }]


def _record_fill(db: Session, user_id: int, order_result: Dict[str, Any],
                 quote_usd_rate: Optional[Decimal] = None,
                 pair: Optional[Tuple[str, str]] = None) -> Dict[str, Any]:
    """Record an executed order into VaultX's own Trade + Holding tables.

    Only the filled portion is recorded (a resting LIMIT order is a no-op until
    it fills). Trade.price / quote_quantity stay in the quote asset; everything
    written to a *_usd column is converted with `quote_usd_rate` (USD per unit
    of the quote asset; 1 for USD stablecoin quotes). When the rate is unknown
    a BUY is carried at the holding's existing average cost and a SELL's
    realized P&L is left NULL, rather than writing quote-currency amounts as
    dollars. Realized P&L uses realize_sell, the same rule as the import replay.
    """
    executed_qty = Decimal(str(order_result.get("executedQty", "0")))
    if executed_qty <= 0:
        return {"recorded": False, "reason": "order not filled yet"}

    symbol = order_result["symbol"]
    side = order_result.get("side", "BUY")
    base_symbol, quote_symbol = pair or split_symbol(symbol)
    if quote_symbol in USD_QUOTE_ASSETS:
        quote_usd_rate = Decimal("1")
    cummulative_quote = Decimal(str(order_result.get("cummulativeQuoteQty", "0")))
    avg_price = cummulative_quote / executed_qty

    transact_ms = order_result.get("transactTime") or order_result.get("workingTime")
    executed_at = utc_from_ms(transact_ms) if transact_ms else utcnow_naive()

    base_asset = get_or_create_asset(db, base_symbol)
    quote_asset = get_or_create_asset(db, quote_symbol)

    # with_for_update() locks the matched row for the rest of this transaction,
    # so a second concurrent fill (or portfolio_sync) for the same user+asset
    # waits here instead of reading the same pre-update quantity/cost.
    holding = (
        db.query(Holding)
        .filter(Holding.user_id == user_id, Holding.asset_id == base_asset.id)
        .with_for_update()
        .first()
    )

    if side == "BUY" and holding is None:
        # with_for_update() cannot lock a row that does not exist yet, so two
        # concurrent first-ever buys can both try to insert one. The
        # UNIQUE(user_id, asset_id) constraint turns the loser into an
        # IntegrityError; the SAVEPOINT confines it and the winner's row is
        # updated instead of failing an order that already executed.
        try:
            with db.begin_nested():
                holding = Holding(
                    user_id=user_id, asset_id=base_asset.id,
                    total_quantity=Decimal("0"), available_quantity=Decimal("0"),
                    locked_quantity=Decimal("0"), average_cost_usd=Decimal("0"),
                    total_cost_usd=Decimal("0"),
                )
                db.add(holding)
                db.flush()
        except IntegrityError:
            holding = (
                db.query(Holding)
                .filter(Holding.user_id == user_id, Holding.asset_id == base_asset.id)
                .with_for_update()
                .first()
            )
        if holding.first_acquired_at is None:
            holding.first_acquired_at = executed_at

    if side == "SELL" and holding is None:
        logger.warning(
            "SELL fill for %s (user %s) with no existing Holding -- "
            "realized_pnl_usd left null, cost basis unknown",
            symbol, user_id,
        )

    zero = Decimal("0")
    total_realized = None
    trades = []

    for leg in _fill_legs(order_result, executed_qty, cummulative_quote):
        qty = leg["quantity"]
        # A fee charged in the base asset comes out of the base balance itself.
        base_fee = leg["commission"] if leg["commission_asset"] == base_symbol else zero
        leg_usd = (leg["quote_quantity"] * quote_usd_rate) if quote_usd_rate is not None else None
        realized = None

        if holding is not None:
            old_qty = holding.total_quantity or zero
            old_cost = holding.total_cost_usd or zero
            available = holding.available_quantity or zero

            if side == "BUY":
                net_qty = max(qty - base_fee, zero)
                new_qty = old_qty + net_qty
                if leg_usd is not None:
                    new_cost = old_cost + leg_usd
                else:
                    new_cost = old_cost + ((old_cost / old_qty) * net_qty if old_qty > 0 else zero)
                holding.available_quantity = available + net_qty
            else:
                realized, _, _ = realize_sell(old_qty, old_cost, qty, leg_usd)
                new_qty = max(old_qty - qty - base_fee, zero)
                # The remainder keeps its average cost.
                new_cost = (old_cost * new_qty / old_qty) if old_qty > 0 else zero
                holding.available_quantity = min(max(available - qty - base_fee, zero), new_qty)
                if realized is not None:
                    holding.realized_pnl_usd = (holding.realized_pnl_usd or zero) + realized
                    total_realized = (total_realized or zero) + realized

            holding.total_quantity = new_qty
            holding.total_cost_usd = new_cost
            holding.average_cost_usd = (new_cost / new_qty) if new_qty > 0 else zero
            holding.last_transaction_at = executed_at

        trade = Trade(
            user_id=user_id,
            binance_order_id=str(order_result.get("orderId", "")),
            binance_trade_id=leg["trade_id"],
            symbol=symbol,
            base_asset_id=base_asset.id,
            quote_asset_id=quote_asset.id,
            side=side,
            order_type=order_result.get("type", "MARKET"),
            quantity=qty,
            price=leg["price"],
            quote_quantity=leg["quote_quantity"],
            commission=leg["commission"],
            commission_asset=leg["commission_asset"],
            status=order_result.get("status", "FILLED"),
            executed_at=executed_at,
            realized_pnl_usd=realized,
            import_source="order_endpoint",
        )
        db.add(trade)
        trades.append(trade)

    # Ids are read after the flush and before the commit: afterwards each
    # object is expired and reading its id would cost a SELECT per trade.
    db.flush()
    trade_ids = [t.id for t in trades]
    db.commit()
    try:
        bump_user_version(user_id)
    except Exception as e:  # the fill is recorded; a stale cache must not undo that
        logger.warning("Could not invalidate cached results for user %s: %s", user_id, type(e).__name__)

    return {
        "recorded": True,
        "trade_id": trade_ids[0],
        "trade_ids": trade_ids,
        "executed_qty": format_decimal(executed_qty),
        "avg_price": format_decimal(avg_price),
        "quote_asset": quote_symbol,
        "quote_usd_rate": format_decimal(quote_usd_rate) if quote_usd_rate is not None else None,
        "realized_pnl_usd": format_decimal(total_realized) if total_realized is not None else None,
    }


async def _quote_usd_rate(client, quote_symbol: str) -> Optional[Decimal]:
    """Current USD price of the quote asset, or None if it cannot be priced."""
    if quote_symbol in USD_QUOTE_ASSETS:
        return Decimal("1")
    try:
        ticker = await run_sync(client.get_symbol_ticker, symbol=f"{quote_symbol}USDT")
        rate = Decimal(str(ticker["price"]))
        return rate if rate > 0 else None
    except Exception as e:
        logger.warning("No USD rate for quote asset %s: %s", quote_symbol, type(e).__name__)
        return None


@router.post("/orders/test", response_model=Dict[str, Any])
async def validate_order(
    payload: OrderRequest,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Dry-run order validation -- checks the order against exchange rules without executing it."""
    release_db(db)  # no pooled connection is held while Binance is called
    connection = await get_user_connection(current_user)
    await _symbol_rules(connection, payload)
    try:
        await run_sync(connection.client.create_test_order, **_order_kwargs(payload))
    except BinanceAPIException as e:
        raise _order_error(e)
    return {
        "success": True,
        "valid": True,
        "message": "Order passes exchange validation (not executed).",
        "order": stringify_decimals(payload.dict()),
    }


@router.post("/orders", response_model=Dict[str, Any])
async def place_order(
    payload: OrderRequest,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Place a real order on the caller's own Binance account.

    On a fill, the trade is also recorded into VaultX's own Trade/Holding tables
    so the app's portfolio view stays in sync. Recording is best-effort: the
    order has already executed on Binance, so a bookkeeping error is reported in
    `portfolio_update` rather than raised (which would wrongly imply the order failed).
    """
    user_id = current_user.id
    # The auth lookup's connection goes back to the pool before any Binance
    # call; recording the fill below takes a fresh one.
    release_db(db)
    connection = await get_user_connection(current_user, for_trading=True)
    client = connection.client
    pair = await _symbol_rules(connection, payload)

    # Sent exactly once: an order is not idempotent, so there is no retry here
    # and a lost response is reported as unknown rather than re-sent.
    try:
        result = await run_sync(client.create_order, **_order_kwargs(payload))
    except BinanceAPIException as e:
        raise _order_error(e)
    except (BinanceRequestException, RequestException) as e:
        logger.error("Order outcome unknown for user %s: %s", user_id, type(e).__name__)
        raise ExternalAPIError(
            "No usable response from Binance. The order may or may not have been placed: "
            "check your open orders before trying again.",
            {"outcome": "unknown"},
        )

    try:
        if pair is None:
            pair = split_symbol(payload.symbol)
        rate = await _quote_usd_rate(client, pair[1])
        portfolio_update = await run_in_threadpool(_record_fill, db, user_id, result, rate, pair)
    except Exception as e:
        await run_in_threadpool(db.rollback)
        logger.error("Failed to record order fill for user %s: %s", user_id, e)
        portfolio_update = {"recorded": False, "error": "The order executed but could not be recorded; run a trade import."}

    return {
        "success": True,
        "order": result,
        "portfolio_update": portfolio_update,
    }


@router.get("/orders/open", response_model=Dict[str, Any])
async def get_open_orders(
    symbol: Optional[str] = Query(None),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Currently open (unfilled) orders on the caller's account."""
    release_db(db)
    kwargs = {"symbol": clean_symbol(symbol)} if symbol else {}
    client = await get_user_client(current_user)
    orders = await run_sync(client.get_open_orders, **kwargs)
    return {
        "success": True,
        "orders": orders,
        "count": len(orders),
    }


@router.delete("/orders/{symbol}/{order_id}", response_model=Dict[str, Any])
async def cancel_order(
    symbol: str,
    order_id: int,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Cancel an open order on the caller's account."""
    release_db(db)
    symbol = clean_symbol(symbol)
    client = await get_user_client(current_user)
    try:
        result = await run_sync(client.cancel_order, symbol=symbol, orderId=order_id)
    except BinanceAPIException as e:
        raise _order_error(e)
    return {
        "success": True,
        "order": result,
    }


@router.get("/orders/history", response_model=Dict[str, Any])
async def get_order_history(
    symbol: str = Query(..., description="Order history requires a symbol"),
    limit: int = Query(50, ge=1, le=1000),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Full order history (all statuses) for a symbol, straight from the caller's Binance account."""
    release_db(db)
    symbol = clean_symbol(symbol)
    client = await get_user_client(current_user)
    orders = await run_sync(client.get_all_orders, symbol=symbol, limit=limit)
    return {
        "success": True,
        "symbol": symbol,
        "orders": orders,
        "count": len(orders),
    }


@router.get("/orders/trades", response_model=Dict[str, Any])
async def get_trade_fills(
    symbol: str = Query(..., description="Trade history requires a symbol"),
    limit: int = Query(50, ge=1, le=1000),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Executed trade fills for a symbol, straight from the caller's Binance account."""
    release_db(db)
    symbol = clean_symbol(symbol)
    client = await get_user_client(current_user)
    trades = await run_sync(client.get_my_trades, symbol=symbol, limit=limit)
    return {
        "success": True,
        "symbol": symbol,
        "trades": trades,
        "count": len(trades),
    }
