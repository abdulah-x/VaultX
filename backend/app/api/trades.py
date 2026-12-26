#!/usr/bin/env python3
"""
Trades API Endpoints
Trade history and transaction management

`quantity`, `price`, `quote_quantity` and `commission` are reported exactly as
stored: `price`/`quote_quantity` in the pair's quote asset, `commission` in
`commission_asset`. USD totals go through `QuoteConverter`, which leaves out
trades whose quote asset cannot be valued in USD and counts them.
"""

from fastapi import APIRouter, Depends, Query, Request
from typing import List, Dict, Any, Optional
from decimal import Decimal
from datetime import datetime, date, timedelta
import sys
from pathlib import Path

# Add database to path
sys.path.append(str(Path(__file__).parent.parent))

from sqlalchemy import func
from sqlalchemy.orm import aliased
from database import User, Asset, Trade
from core.dependencies import get_db, get_current_active_user
from core.decimal_utils import stringify_decimals
from core.errors import NotFoundError, ValidationError
from services.analytics.symbols import resolve_symbol
from services.analytics.valuation import QuoteConverter, usd_volume
from api.portfolio import (
    CACHED_DAY_WINDOWS,
    json_response,
    reject_static_route_name,
    user_payload,
)
from pydantic import BaseModel

router = APIRouter()

# Keeps (page - 1) * page_size well inside a 64-bit OFFSET.
MAX_PAGE = 1_000_000

# Pydantic models
class TradeResponse(BaseModel):
    id: int
    binance_order_id: Optional[str]
    binance_trade_id: Optional[str]
    symbol: str
    base_asset: str
    quote_asset: str
    side: str  # BUY/SELL
    order_type: str
    quantity: Decimal
    price: Decimal
    quote_quantity: Decimal
    commission: Optional[Decimal]
    commission_asset: Optional[str]
    executed_at: datetime
    realized_pnl_usd: Optional[Decimal]
    realized_pnl_percentage: Optional[Decimal]

class TradeHistoryResponse(BaseModel):
    trades: List[TradeResponse]
    total_count: int
    page: int
    page_size: int
    total_pages: int


def _normalize_side(side: Optional[str]) -> Optional[str]:
    if side is None or not side.strip():
        return None
    normalized = side.strip().upper()
    if normalized not in ("BUY", "SELL"):
        raise ValidationError("Invalid side: use BUY or SELL")
    return normalized


def _symbol_condition(db, symbol: str):
    """(filter, resolved) selecting a base asset (all its pairs) or one trading pair."""
    resolved = resolve_symbol(db, symbol)
    if resolved.pair:
        return Trade.symbol == resolved.pair, resolved
    if resolved.asset is None:
        return Trade.symbol == resolved.requested, resolved
    return Trade.base_asset_id == resolved.asset.id, resolved


def _trade_row(row) -> Dict[str, Any]:
    return {
        "id": row.id,
        "binance_order_id": row.binance_order_id,
        "binance_trade_id": row.binance_trade_id,
        "symbol": row.symbol,
        "base_asset": row.base_symbol,
        "quote_asset": row.quote_symbol,
        "side": row.side,
        "order_type": row.order_type,
        "quantity": row.quantity,
        "price": row.price,
        "quote_quantity": row.quote_quantity,
        "commission": row.commission,
        "commission_asset": row.commission_asset,
        "import_source": row.import_source,
        "notes": row.notes,
        "executed_at": row.executed_at.isoformat(),
        "realized_pnl_usd": row.realized_pnl_usd,
        "realized_pnl_percentage": row.realized_pnl_percentage,
    }


def _trades_query(db, user_id: int):
    """The user's trades with their asset symbols, as plain column rows (a page
    can hold 1,000 trades; none of them is needed as an ORM entity)."""
    QuoteAsset = aliased(Asset)
    return (
        db.query(
            Trade.id, Trade.binance_order_id, Trade.binance_trade_id, Trade.symbol,
            Trade.side, Trade.order_type, Trade.quantity, Trade.price, Trade.quote_quantity,
            Trade.commission, Trade.commission_asset, Trade.executed_at,
            Trade.realized_pnl_usd, Trade.realized_pnl_percentage,
            Trade.import_source, Trade.notes,
            Asset.symbol.label('base_symbol'), QuoteAsset.symbol.label('quote_symbol'),
        )
        .join(Asset, Trade.base_asset_id == Asset.id)
        .join(QuoteAsset, Trade.quote_asset_id == QuoteAsset.id)
        .filter(Trade.user_id == user_id)
    )


def _trade_history(
    db,
    user_id: int,
    page: int,
    page_size: int,
    symbol: Optional[str],
    side: Optional[str],
    start_date: Optional[date],
    end_date: Optional[date],
) -> Dict[str, Any]:
    side = _normalize_side(side)
    if start_date and end_date and start_date > end_date:
        raise ValidationError("start_date must not be after end_date")

    conditions = []

    if symbol:
        condition, _resolved = _symbol_condition(db, symbol)
        conditions.append(condition)

    if side:
        conditions.append(Trade.side == side)

    if start_date:
        conditions.append(Trade.executed_at >= start_date)

    if end_date:
        # Up to the last instant of the end date, so the whole day is included.
        end_datetime = datetime.combine(end_date, datetime.max.time())
        conditions.append(Trade.executed_at <= end_datetime)

    # Total for pagination, counted on `trades` alone: both asset joins are
    # inner joins over NOT NULL foreign keys, so they cannot change the count.
    total_count = (
        db.query(func.count(Trade.id)).filter(Trade.user_id == user_id, *conditions).scalar()
    )

    # Most recent first; id breaks ties so pages never overlap or skip rows.
    query = _trades_query(db, user_id).filter(*conditions)
    query = query.order_by(Trade.executed_at.desc(), Trade.id.desc())
    offset = (page - 1) * page_size
    trades_list = [_trade_row(row) for row in query.offset(offset).limit(page_size).all()]

    total_pages = (total_count + page_size - 1) // page_size

    return stringify_decimals({
        "success": True,
        "timestamp": datetime.utcnow().isoformat(),
        "data": {
            "trades": trades_list,
            "pagination": {
                "total_count": total_count,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "has_next": page < total_pages,
                "has_previous": page > 1
            },
            "filters": {
                "symbol": symbol.strip().upper() if symbol else None,
                "side": side,
                "start_date": start_date.isoformat() if start_date else None,
                "end_date": end_date.isoformat() if end_date else None
            }
        }
    })


# Handlers in this module are plain `def`: they block on the database, so
# FastAPI runs them in its threadpool instead of on the event loop.
@router.get("/trades", response_model=Dict[str, Any])
def get_trade_history(
    request: Request,
    current_user: User = Depends(get_current_active_user),
    page: int = Query(1, ge=1, le=MAX_PAGE, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Items per page"),
    limit: Optional[int] = Query(
        None, ge=1, le=1000,
        description="Alias for page_size (the name /trades/{symbol} uses); page_size wins when both are sent",
    ),
    symbol: Optional[str] = Query(None, description="Filter by asset or trading pair (BTC or BTCUSDT)"),
    side: Optional[str] = Query(None, description="Filter by side (BUY/SELL)"),
    start_date: Optional[date] = Query(None, description="Start date filter (YYYY-MM-DD)"),
    end_date: Optional[date] = Query(None, description="End date filter (YYYY-MM-DD)"),
    db = Depends(get_db)
):
    """
    Get paginated trade history with filtering options

    Query Parameters:
    - page: Page number (default: 1)
    - page_size: Items per page (default: 50, max: 1000)
    - limit: Alias for page_size; ignored when page_size is sent as well
    - symbol: An asset (BTC: every BTC pair) or one trading pair (BTCUSDT)
    - side: Filter by BUY/SELL (optional)
    - start_date: Start date filter (optional)
    - end_date: End date filter (optional, inclusive)
    """
    if limit is not None and "page_size" not in request.query_params:
        page_size = limit
    # Not cached: a page of up to 1,000 trades costs more to store and reload
    # than the indexed query that produces it.
    return _trade_history(
        db, current_user.id, page, page_size, symbol, side, start_date, end_date
    )


# The same handler under its older path: one implementation. Declared before
# /trades/{trade_id:int} and /trades/{symbol}, which would otherwise catch it.
router.get(
    "/trades/history",
    response_model=Dict[str, Any],
    deprecated=True,
    summary="Get Trade History (deprecated alias)",
    description="Deprecated alias of `GET /api/trades`: same handler, same parameters, "
                "same response. Use `/api/trades`.",
)(get_trade_history)


def _trade_statistics(db, user_id: int, days: int) -> Dict[str, Any]:
    # Calculate date range
    end_date = datetime.utcnow()
    start_date = end_date - timedelta(days=days)

    # Trades in the period, as plain column rows (attribute access works the
    # same as on a Trade; hydrating thousands of entities for counting is waste).
    trades = db.query(
        Trade.id, Trade.symbol, Trade.side, Trade.quantity, Trade.price, Trade.quote_quantity,
        Trade.executed_at, Trade.base_asset_id, Trade.quote_asset_id,
        Trade.commission, Trade.commission_asset, Trade.realized_pnl_usd,
    ).filter(
        Trade.user_id == user_id,
        Trade.executed_at >= start_date,
        Trade.executed_at <= end_date
    ).all()

    total_trades = len(trades)
    buy_trades = len([t for t in trades if t.side == 'BUY'])
    sell_trades = len([t for t in trades if t.side == 'SELL'])

    volume = usd_volume(trades, QuoteConverter(db).preload(trades))

    # Most traded symbols
    symbol_counts: Dict[str, int] = {}
    for trade in trades:
        symbol_counts[trade.symbol] = symbol_counts.get(trade.symbol, 0) + 1

    most_traded = sorted(symbol_counts.items(), key=lambda x: (-x[1], x[0]))[:10]

    # Trading days (unique dates)
    trading_days = len(set(trade.executed_at.date() for trade in trades))

    return stringify_decimals({
        "success": True,
        "user_id": user_id,
        "period_days": days,
        "period_start": start_date.isoformat(),
        "period_end": end_date.isoformat(),
        "stats": {
            "total_trades": total_trades,
            "buy_trades": buy_trades,
            "sell_trades": sell_trades,
            "buy_sell_ratio": f"{buy_trades}:{sell_trades}",
            "total_volume_usd": volume.total_usd,
            "average_trade_size_usd": volume.average_usd,
            "non_usd_trades_excluded": volume.non_usd_trades_excluded,
            "most_traded_symbols": [{"symbol": symbol, "count": count} for symbol, count in most_traded],
            "trading_days": trading_days,
            "trades_per_day": round(total_trades / max(trading_days, 1), 2)
        }
    })


@router.get("/trades/stats", response_model=Dict[str, Any])
def get_trade_statistics(
    current_user: User = Depends(get_current_active_user),
    days: int = Query(30, ge=1, le=365, description="Number of days to analyze"),
    db = Depends(get_db)
):
    """
    Get trading statistics for the specified period

    Returns:
    - Total trades count
    - Buy vs Sell ratio
    - Most traded symbols
    - Trading volume (USD; trades whose quote asset has no USD price are
      counted in `non_usd_trades_excluded` instead)
    - Average trade size
    """
    user_id = current_user.id
    return json_response(user_payload(
        db, user_id, "trade_stats", (days,), lambda: _trade_statistics(db, user_id, days),
        cacheable=days in CACHED_DAY_WINDOWS,
    ))

# NOTE: Route ordering matters. Static paths (/trades/history, /trades/stats)
# and the typed integer id route (/trades/{trade_id:int}) must be declared
# BEFORE the greedy string route (/trades/{symbol}); otherwise the symbol route
# swallows them. The real trade-import endpoints live in trade_import.py.

@router.get("/trades/{trade_id:int}", response_model=Dict[str, Any])
def get_trade_by_id(
    trade_id: int,
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get specific trade by ID
    """
    # Above the INTEGER range the lookup itself would fail; no such row can exist.
    row = (
        _trades_query(db, current_user.id).filter(Trade.id == trade_id).first()
        if trade_id <= 2_147_483_647 else None
    )

    if not row:
        raise NotFoundError(f"Trade with ID {trade_id} not found")

    return stringify_decimals({
        "success": True,
        "trade": _trade_row(row)
    })

def _trades_by_symbol(db, user_id: int, symbol: str, limit: int) -> Dict[str, Any]:
    condition, resolved = _symbol_condition(db, symbol)
    rows = (
        _trades_query(db, user_id)
        .filter(condition)
        .order_by(Trade.executed_at.desc(), Trade.id.desc())
        .limit(limit)
        .all()
    )
    trades_list = [_trade_row(row) for row in rows]

    # Neither a known asset nor a pair of one, and nothing traded under that
    # name: there is no such symbol. (A known asset with no trades is a 200
    # with an empty list.)
    if not trades_list and resolved.asset is None:
        raise NotFoundError(f"Unknown symbol: {resolved.requested}")

    return stringify_decimals({
        "success": True,
        "symbol": resolved.requested,
        "user_id": user_id,
        "total_trades": len(trades_list),
        "trades": trades_list
    })


@router.get("/trades/{symbol}", response_model=Dict[str, Any])
def get_trades_by_symbol(
    symbol: str,
    request: Request,
    current_user: User = Depends(get_current_active_user),
    limit: int = Query(100, ge=1, le=1000, description="Maximum number of trades to return"),
    db = Depends(get_db)
):
    """
    Get trade history for an asset (BTC: every BTC pair) or one trading pair (BTCUSDT)

    An unknown symbol is a 404, and a path that belongs to another route (such
    as `/trades/import`, which is a POST) a 405: this route matches every
    single-segment path under /trades/ that no earlier route claimed.
    """
    reject_static_route_name(request)
    return _trades_by_symbol(db, current_user.id, symbol, limit)
