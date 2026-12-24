#!/usr/bin/env python3
"""
P&L (Profit & Loss) API Endpoints
Portfolio performance analytics and profit/loss calculations

Valuation, realized totals and percentage bases all come from
`services/analytics/valuation.py`, so these endpoints agree with the portfolio
endpoints by construction. Money is Decimal throughout and serialized as
strings at the response boundary.
"""

from fastapi import APIRouter, Depends, Query
from typing import List, Dict, Any, Optional
from decimal import Decimal
from datetime import datetime, timedelta
import sys
from pathlib import Path

# Add database to path
sys.path.append(str(Path(__file__).parent.parent))

from database import User, Trade
from core.dependencies import get_db, get_current_active_user
from core.decimal_utils import ZERO, percent, stringify_decimals as _stringify_decimals
from services.analytics.symbols import resolve_symbol
from services.analytics.valuation import (
    AccountPnL,
    Position,
    load_account_pnl,
    load_trades,
    realized_totals,
    usd_volume,
)
from pydantic import BaseModel

router = APIRouter()

# Pydantic models
class AssetPnL(BaseModel):
    symbol: str
    quantity: Decimal
    average_buy_price: Decimal
    current_price: Decimal
    total_cost: Decimal
    current_value: Decimal
    unrealized_pnl: Decimal
    unrealized_pnl_percentage: Decimal
    realized_pnl: Decimal
    total_pnl: Decimal

class PnLSummary(BaseModel):
    total_portfolio_value: Decimal
    total_invested: Decimal
    total_unrealized_pnl: Decimal
    total_realized_pnl: Decimal
    total_pnl: Decimal
    total_pnl_percentage: Decimal
    best_performer: Optional[Dict[str, Any]]
    worst_performer: Optional[Dict[str, Any]]


def _asset_row(account: AccountPnL, position: Position) -> Dict[str, Any]:
    realized = account.realized.by_asset.get(position.asset_id, ZERO)
    unrealized = position.unrealized
    # Without a price the unrealized half is unknown, and so is the total.
    total = unrealized + realized if unrealized is not None else None
    return {
        "symbol": position.symbol,
        "quantity": position.quantity,
        "average_buy_price": position.average_cost,
        "current_price": position.price,
        "price_available": position.price_available,
        "total_cost": position.cost_basis,
        "current_value": position.value,
        "unrealized_pnl": unrealized,
        "unrealized_pnl_percentage": position.unrealized_pct,
        "realized_pnl": realized,
        "total_pnl": total,
        "total_pnl_percentage": (
            percent(total, account.asset_invested(position)) if total is not None else None
        ),
    }


def _closed_positions(account: AccountPnL) -> List[Dict[str, Any]]:
    """Realized P&L on assets that are not in the listed positions any more."""
    listed = {p.asset_id for p in account.positions}
    return sorted(
        (
            {"symbol": account.converter.symbol(asset_id), "realized_pnl": realized}
            for asset_id, realized in account.realized.by_asset.items()
            if asset_id not in listed
        ),
        key=lambda row: row["symbol"],
    )


def _value_sort_key(asset: Dict[str, Any]) -> Decimal:
    return asset["current_value"] if asset["current_value"] is not None else Decimal("-1")


def _build_pnl(db, user_id: int, include_zero: bool) -> Dict[str, Any]:
    """The /pnl payload with Decimals intact, for the endpoints that derive from it."""
    account = load_account_pnl(db, user_id, include_zero=include_zero)
    assets = [_asset_row(account, p) for p in account.positions]

    # Best/worst only among positions that are open and can be valued.
    ranked = sorted(
        (a for a in assets if a["quantity"] > 0 and a["total_pnl_percentage"] is not None),
        key=lambda a: a["total_pnl_percentage"],
        reverse=True,
    )
    best_performer = ranked[0] if ranked and ranked[0]["total_pnl_percentage"] > 0 else None
    worst_performer = ranked[-1] if ranked and ranked[-1]["total_pnl_percentage"] < 0 else None

    return {
        "success": True,
        "user_id": user_id,
        "timestamp": datetime.utcnow().isoformat(),
        "summary": account.summary_fields(),
        "performance": {
            "best_performer": best_performer,
            "worst_performer": worst_performer,
        },
        "assets": sorted(assets, key=_value_sort_key, reverse=True),
        "closed_positions": _closed_positions(account),
    }


@router.get("/pnl", response_model=Dict[str, Any])
async def get_portfolio_pnl(
    current_user: User = Depends(get_current_active_user),
    include_zero: bool = Query(False, description="Include assets with zero holdings"),
    db = Depends(get_db)
):
    """
    Get comprehensive Profit & Loss analysis for the portfolio

    Returns:
    - Per-asset P&L breakdown
    - Portfolio-wide P&L summary
    - Best and worst performing assets
    - Realized vs unrealized gains/losses

    `summary.total_realized_pnl` is all-time and includes assets that have been
    sold out completely; those are itemized under `closed_positions`.
    `summary.total_invested` is the remaining cost basis of priced holdings;
    `total_pnl_percentage` is measured against `total_invested_capital`.
    """
    return _stringify_decimals(_build_pnl(db, current_user.id, include_zero))


@router.get("/pnl/summary", response_model=Dict[str, Any])
async def get_pnl_summary(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get P&L summary overview (simplified version of main P&L endpoint)
    """
    full_pnl = _build_pnl(db, current_user.id, include_zero=False)

    def brief(asset: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if asset is None:
            return None
        return {key: asset[key] for key in ("symbol", "total_pnl", "total_pnl_percentage")}

    return _stringify_decimals({
        "success": True,
        "user_id": current_user.id,
        "timestamp": full_pnl["timestamp"],
        "summary": full_pnl["summary"],
        "performance": {
            "best_performer": brief(full_pnl["performance"]["best_performer"]),
            "worst_performer": brief(full_pnl["performance"]["worst_performer"]),
        },
    })


@router.get("/pnl/details", response_model=Dict[str, Any])
async def get_pnl_details(
    current_user: User = Depends(get_current_active_user),
    include_zero: bool = Query(False, description="Include assets with zero holdings"),
    db = Depends(get_db)
):
    """
    Get detailed P&L breakdown with all asset information
    """
    full_pnl = _build_pnl(db, current_user.id, include_zero)
    assets = full_pnl["assets"]
    valued = [a for a in assets if a["total_pnl"] is not None]
    by_value = sorted(
        (a for a in assets if a["current_value"] is not None and a["quantity"] > 0),
        key=lambda a: a["current_value"],
        reverse=True,
    )

    return _stringify_decimals({
        **full_pnl,
        "breakdown": {
            "by_profit_loss": {
                "profitable": [a for a in valued if a["total_pnl"] > 0],
                "breakeven": [a for a in valued if a["total_pnl"] == 0],
                "losing": [a for a in valued if a["total_pnl"] < 0],
                "unpriced": [a for a in assets if a["total_pnl"] is None],
            },
            "by_allocation": {
                "top_holdings": by_value[:5],
                "smallest_holdings": by_value[::-1][:5],
            },
        },
    })


def _realized_trade_stats(trades: List[Trade]) -> Dict[str, Any]:
    """Win/loss statistics over trades that carry a realized P&L."""
    realized = [t for t in trades if t.realized_pnl_usd is not None]
    wins = [t.realized_pnl_usd for t in realized if t.realized_pnl_usd > 0]
    losses = [t.realized_pnl_usd for t in realized if t.realized_pnl_usd < 0]
    average_profit = sum(wins, ZERO) / len(wins) if wins else ZERO
    average_loss = sum(losses, ZERO) / len(losses) if losses else ZERO
    return {
        "total_realized_pnl": sum((t.realized_pnl_usd for t in realized), ZERO),
        "total_trades": len(realized),
        "profitable_trades": len(wins),
        "losing_trades": len(losses),
        "breakeven_trades": len(realized) - len(wins) - len(losses),
        "win_rate": percent(Decimal(len(wins)), Decimal(len(realized))),
        "average_profit": average_profit,
        "average_loss": average_loss,
        # Null when there are no losses: the ratio is undefined, not zero.
        "profit_loss_ratio": abs(average_profit / average_loss) if average_loss != 0 else None,
    }


def _realized_report(
    db, user_id: int, days: int, symbol: Optional[str]
) -> Dict[str, Any]:
    end_date = datetime.utcnow()
    start_date = end_date - timedelta(days=days)

    resolved = resolve_symbol(db, symbol) if symbol else None
    if resolved is not None and resolved.asset is None:
        all_trades: List[Trade] = []
    else:
        all_trades = load_trades(db, user_id, asset_id=resolved.asset.id if resolved else None)
        if resolved is not None and resolved.pair:
            all_trades = [t for t in all_trades if t.symbol == resolved.pair]

    in_period = [t for t in all_trades if start_date <= t.executed_at <= end_date]
    all_time = realized_totals(all_trades)
    period = realized_totals(in_period)

    summary = _realized_trade_stats(in_period)
    summary["all_time_realized_pnl"] = all_time.total
    summary["unknown_realized_trades"] = period.unknown_realized_trades

    trades_data = [
        {
            "id": t.id,
            "symbol": t.symbol,
            "side": t.side,
            "quantity": t.quantity,
            "price": t.price,
            "realized_pnl": t.realized_pnl_usd,
            "realized_pnl_percentage": t.realized_pnl_percentage,
            "executed_at": t.executed_at.isoformat(),
            "commission": t.commission,
            "commission_asset": t.commission_asset,
        }
        for t in reversed(in_period)
        if t.realized_pnl_usd is not None
    ]

    return _stringify_decimals({
        "success": True,
        "user_id": user_id,
        "timestamp": end_date.isoformat(),
        "period_days": days,
        "period_start": start_date.isoformat(),
        "period_end": end_date.isoformat(),
        "symbol_filter": resolved.requested if resolved else None,
        "summary": summary,
        "trades": trades_data,
    })


@router.get("/pnl/realized", response_model=Dict[str, Any])
async def get_realized_pnl(
    current_user: User = Depends(get_current_active_user),
    symbol: Optional[str] = Query(None, description="Filter by asset or trading pair (BTC or BTCUSDT)"),
    days: int = Query(30, ge=1, le=365, description="Number of days to look back"),
    db = Depends(get_db)
):
    """
    Get realized P&L from completed trades

    `summary.total_realized_pnl` covers the requested period;
    `summary.all_time_realized_pnl` is the same figure /pnl and /portfolio/kpis report.
    """
    return _realized_report(db, current_user.id, days, symbol)


# Declared before /pnl/{symbol}: a static path after the catch-all is unreachable.
@router.get("/pnl/realized-summary", response_model=Dict[str, Any])
async def get_realized_pnl_summary(
    current_user: User = Depends(get_current_active_user),
    days: int = Query(30, ge=1, le=365, description="Number of days to analyze"),
    db = Depends(get_db)
):
    """
    Get realized P&L from completed trades
    """
    return _realized_report(db, current_user.id, days, None)


@router.get("/pnl/history", response_model=Dict[str, Any])
async def get_pnl_history(
    current_user: User = Depends(get_current_active_user),
    days: int = Query(30, ge=1, le=365, description="Number of days for historical analysis"),
    db = Depends(get_db)
):
    """
    Get historical P&L performance over time

    Returns daily P&L snapshots for the specified period
    """
    end_date = datetime.utcnow().date()
    start_date = end_date - timedelta(days=days)

    all_trades = load_trades(db, current_user.id)
    all_time = realized_totals(all_trades)

    # Group trades by date first (no running total here -- that has to
    # track the day-by-day loop below, not this per-trade one).
    daily_realized_pnl: Dict[Any, Decimal] = {}
    unknown_in_period = 0
    for trade in all_trades:
        trade_date = trade.executed_at.date()
        if trade_date < start_date:
            continue
        if trade.realized_pnl_usd is None:
            if trade.side == "SELL":
                unknown_in_period += 1
            continue
        daily_realized_pnl[trade_date] = daily_realized_pnl.get(trade_date, ZERO) + trade.realized_pnl_usd

    # cumulative_realized carries the running total forward across quiet days.
    history = []
    current_date = start_date
    cumulative_realized = ZERO

    while current_date <= end_date:
        daily_realized = daily_realized_pnl.get(current_date, ZERO)
        cumulative_realized += daily_realized

        history.append({
            "date": current_date.isoformat(),
            "daily_realized_pnl": daily_realized,
            "cumulative_realized_pnl": cumulative_realized
        })

        current_date += timedelta(days=1)

    # Calculate period statistics
    total_realized = sum(daily_realized_pnl.values(), ZERO)
    trading_days = len([day for day in daily_realized_pnl.values() if day != 0])

    return _stringify_decimals({
        "success": True,
        "user_id": current_user.id,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "days": days
        },
        "statistics": {
            "total_realized_pnl": total_realized,
            "all_time_realized_pnl": all_time.total,
            "unknown_realized_trades": unknown_in_period,
            "trading_days": trading_days,
            "average_daily_pnl": total_realized / max(trading_days, 1),
            "best_day": max(daily_realized_pnl.values()) if daily_realized_pnl else ZERO,
            "worst_day": min(daily_realized_pnl.values()) if daily_realized_pnl else ZERO
        },
        "history": history
    })


@router.get("/pnl/unrealized", response_model=Dict[str, Any])
async def get_unrealized_pnl(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get unrealized P&L from current holdings

    This shows potential profits/losses from current positions
    based on current market prices vs cost basis. A holding without a price has
    null value and P&L and is left out of the totals (see `unpriced_assets`).
    """
    account = load_account_pnl(db, current_user.id)
    totals = account.totals

    holdings_list = [
        {
            "asset_symbol": p.symbol,
            "asset_name": p.name,
            "quantity": p.quantity,
            "cost_basis_usd": p.cost_basis,
            "current_price_usd": p.price,
            "price_available": p.price_available,
            "current_value_usd": p.value,
            "unrealized_pnl_usd": p.unrealized,
            "unrealized_pnl_percentage": p.unrealized_pct,
            "is_profitable": p.unrealized > 0 if p.unrealized is not None else None,
        }
        for p in account.positions
    ]
    priced = totals.asset_count - len(totals.unpriced_assets)

    return _stringify_decimals({
        "success": True,
        "user_id": current_user.id,
        "timestamp": datetime.utcnow().isoformat(),
        "message": None if holdings_list else "No current holdings with unrealized P&L",
        "summary": {
            "total_unrealized_pnl_usd": totals.unrealized,
            "total_current_value_usd": totals.total_value,
            "total_cost_basis_usd": totals.cost_basis,
            "total_unrealized_pnl_percentage": totals.unrealized_pct,
            "holdings_count": totals.asset_count,
            "profitable_holdings": totals.profitable,
            "losing_holdings": totals.losing,
            "win_rate": percent(Decimal(totals.profitable), Decimal(priced)),
            "unpriced_assets": totals.unpriced_assets,
            "unpriced_cost_basis": totals.unpriced_cost_basis,
        },
        "holdings": holdings_list
    })


@router.get("/pnl/{symbol}", response_model=Dict[str, Any])
async def get_asset_pnl(
    symbol: str,
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get detailed P&L analysis for a specific asset

    `symbol` may be the asset (BTC) or any of its trading pairs (BTCUSDT); the
    analysis always covers every pair of that asset.
    """
    resolved = resolve_symbol(db, symbol, required=True)
    account = load_account_pnl(db, current_user.id, include_zero=True, asset_id=resolved.asset.id)
    position = account.positions[0] if account.positions else None
    trades = account.trades

    realized = account.realized.total
    unrealized = position.unrealized if position else ZERO
    total_pnl = unrealized + realized if unrealized is not None else None
    cost_basis = position.cost_basis if position else ZERO
    invested = account.asset_invested(position) if position else account.capital.total

    # Trade breakdown
    buy_trades = [t for t in trades if t.side == 'BUY']
    sell_trades = [t for t in trades if t.side == 'SELL']
    total_bought = sum((t.quantity for t in buy_trades), ZERO)
    total_sold = sum((t.quantity for t in sell_trades), ZERO)
    buy_cost = usd_volume(buy_trades, account.converter)
    sell_revenue = usd_volume(sell_trades, account.converter)

    return _stringify_decimals({
        "success": True,
        "symbol": resolved.base,
        "user_id": current_user.id,
        "timestamp": datetime.utcnow().isoformat(),
        "message": None if position else "No holdings found for this asset",
        "current_holding": {
            "quantity": position.quantity if position else ZERO,
            "average_price": position.average_cost if position else ZERO,
            "current_price": position.price if position else None,
            "price_available": position.price_available if position else False,
            "total_cost": cost_basis,
            "current_value": position.value if position else ZERO,
        },
        "pnl": {
            "unrealized_pnl": unrealized,
            "unrealized_pnl_percentage": position.unrealized_pct if position else percent(ZERO, ZERO),
            "realized_pnl": realized,
            "total_pnl": total_pnl,
            "total_pnl_percentage": percent(total_pnl, invested) if total_pnl is not None else None,
            "total_invested_capital": invested,
            "unknown_realized_trades": account.realized.unknown_realized_trades,
        },
        "trading_summary": {
            "total_trades": len(trades),
            "buy_trades": len(buy_trades),
            "sell_trades": len(sell_trades),
            "total_bought": total_bought,
            "total_sold": total_sold,
            "total_buy_cost": buy_cost.total_usd,
            "total_sell_revenue": sell_revenue.total_usd,
            "non_usd_trades_excluded": (
                buy_cost.non_usd_trades_excluded + sell_revenue.non_usd_trades_excluded
            ),
            "net_position": total_bought - total_sold,
        }
    })
