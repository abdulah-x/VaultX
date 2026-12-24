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
    try:
        end_date = datetime.utcnow().date()
        start_date = end_date - timedelta(days=days)
        
        # Get all trades in the period for realized P&L
        trades = db.query(Trade).filter(
            Trade.user_id == current_user.id,
            Trade.executed_at >= start_date,
            Trade.realized_pnl_usd.isnot(None)
        ).order_by(Trade.executed_at).all()
        
        # Group trades by date first (no running total here -- that has to
        # track the day-by-day loop below, not this per-trade one).
        daily_realized_pnl = {}
        for trade in trades:
            trade_date = trade.executed_at.date()
            daily_realized_pnl.setdefault(trade_date, Decimal('0'))
            daily_realized_pnl[trade_date] += trade.realized_pnl_usd

        # Generate daily history. cumulative_realized accumulates as this loop
        # walks forward day by day -- it used to be summed once over *all*
        # trades before the loop even started, then only ever shown on a day
        # that itself had trades, reported as 0 on every quiet day in between
        # instead of carrying the running total forward. A $100 gain on day 1
        # followed by nine quiet days showed cumulative 100,0,0,0,0,0,0,0,0,
        # not 100,100,...,100 -- defeating the entire point of a cumulative
        # P&L chart.
        history = []
        current_date = start_date
        cumulative_realized = Decimal('0')

        while current_date <= end_date:
            daily_realized = daily_realized_pnl.get(current_date, Decimal('0'))
            cumulative_realized += daily_realized

            history.append({
                "date": current_date.isoformat(),
                "daily_realized_pnl": float(daily_realized),
                "cumulative_realized_pnl": float(cumulative_realized)
            })

            current_date += timedelta(days=1)
        
        # Calculate period statistics
        total_realized = sum(daily_realized_pnl.values())
        trading_days = len([day for day in daily_realized_pnl.values() if day != 0])
        
        return {
            "success": True,
            "user_id": current_user.id,
            "period": {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "days": days
            },
            "statistics": {
                "total_realized_pnl": float(total_realized),
                "trading_days": trading_days,
                "average_daily_pnl": float(total_realized / max(trading_days, 1)),
                "best_day": float(max(daily_realized_pnl.values())) if daily_realized_pnl else 0,
                "worst_day": float(min(daily_realized_pnl.values())) if daily_realized_pnl else 0
            },
            "history": history
        }
        
    except Exception as e:
        raise DatabaseError(f"Error fetching P&L history: {str(e)}")

@router.get("/pnl/unrealized", response_model=Dict[str, Any])
async def get_unrealized_pnl(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get unrealized P&L from current holdings
    
    This shows potential profits/losses from current positions
    based on current market prices vs cost basis
    """
    try:
        # Get current holdings with unrealized P&L
        holdings_query = (
            db.query(Holding, Asset, CurrentPrice)
            .join(Asset, Holding.asset_id == Asset.id)
            .outerjoin(CurrentPrice, Asset.id == CurrentPrice.asset_id)
            .filter(Holding.user_id == current_user.id)
            .filter(Holding.total_quantity > 0)
        )
        
        holdings_data = holdings_query.all()
        
        if not holdings_data:
            return {
                "success": True,
                "user_id": current_user.id,
                "message": "No current holdings with unrealized P&L",
                "summary": {
                    "total_unrealized_pnl_usd": 0,
                    "total_current_value_usd": 0,
                    "total_cost_basis_usd": 0,
                    "total_unrealized_pnl_percentage": 0,
                    "holdings_count": 0
                },
                "holdings": []
            }
        
        # Calculate unrealized P&L for each holding
        total_unrealized = Decimal('0')
        total_current_value = Decimal('0')
        total_cost_basis = Decimal('0')
        holdings_list = []
        
        for holding, asset, current_price in holdings_data:
            # Current market value
            price_usd = current_price.price_usd if current_price else Decimal('0')
            current_value = holding.total_quantity * price_usd if price_usd > 0 else Decimal('0')
            cost_basis = holding.total_cost_usd
            
            # Unrealized P&L calculation
            unrealized_pnl = current_value - cost_basis if current_value > 0 else Decimal('0')
            unrealized_pnl_pct = (unrealized_pnl / cost_basis * 100) if cost_basis > 0 else Decimal('0')
            
            holdings_list.append({
                "asset_symbol": asset.symbol,
                "asset_name": asset.name,
                "quantity": float(holding.total_quantity),
                "cost_basis_usd": float(cost_basis),
                "current_price_usd": float(price_usd) if price_usd else None,
                "current_value_usd": float(current_value) if current_value else None,
                "unrealized_pnl_usd": float(unrealized_pnl),
                "unrealized_pnl_percentage": float(unrealized_pnl_pct),
                "is_profitable": float(unrealized_pnl) > 0
            })
            
            total_unrealized += unrealized_pnl
            total_current_value += current_value
            total_cost_basis += cost_basis
        
        # Overall unrealized P&L percentage
        total_unrealized_pct = (total_unrealized / total_cost_basis * 100) if total_cost_basis > 0 else Decimal('0')
        
        # Count profitable vs losing positions
        profitable_holdings = [h for h in holdings_list if h["is_profitable"]]
        losing_holdings = [h for h in holdings_list if not h["is_profitable"]]
        
        return {
            "success": True,
            "user_id": current_user.id,
            "timestamp": datetime.utcnow().isoformat(),
            "summary": {
                "total_unrealized_pnl_usd": float(total_unrealized),
                "total_current_value_usd": float(total_current_value),
                "total_cost_basis_usd": float(total_cost_basis),
                "total_unrealized_pnl_percentage": float(total_unrealized_pct),
                "holdings_count": len(holdings_list),
                "profitable_holdings": len(profitable_holdings),
                "losing_holdings": len(losing_holdings),
                "win_rate": (len(profitable_holdings) / len(holdings_list) * 100) if holdings_list else 0
            },
            "holdings": holdings_list
        }
        
    except Exception as e:
        raise DatabaseError(f"Error fetching unrealized P&L: {str(e)}")

@router.get("/pnl/{symbol}", response_model=Dict[str, Any])
async def get_asset_pnl(
    symbol: str,
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get detailed P&L analysis for a specific asset
    """
    try:
        # Get asset info
        asset = db.query(Asset).filter(Asset.symbol == symbol.upper()).first()
        if not asset:
            raise NotFoundError(f"Asset {symbol} not found")
        
        # Get holding
        holding = db.query(Holding).filter(
            Holding.user_id == current_user.id,
            Holding.asset_id == asset.id
        ).first()
        
        if not holding:
            return {
                "success": True,
                "symbol": symbol.upper(),
                "user_id": current_user.id,
                "message": "No holdings found for this asset",
                "pnl": {
                    "quantity": 0,
                    "total_cost": 0,
                    "current_value": 0,
                    "unrealized_pnl": 0,
                    "realized_pnl": 0,
                    "total_pnl": 0
                }
            }
        
        # Get current price
        current_price_obj = db.query(CurrentPrice).filter(CurrentPrice.asset_id == asset.id).first()
        current_price = Decimal(str(current_price_obj.price_usd)) if current_price_obj else Decimal('0')
        
        # Get all trades for this asset (match on the base asset, not a symbol
        # prefix, so "BTC" doesn't also pull in BTCUP/BTCDOWN pairs).
        trades = db.query(Trade).filter(
            Trade.user_id == current_user.id,
            Trade.base_asset_id == asset.id
        ).order_by(Trade.executed_at).all()
        
        # Calculate detailed P&L
        quantity = holding.total_quantity
        avg_buy_price = holding.average_cost_usd
        total_cost = holding.total_cost_usd
        current_value = quantity * current_price
        unrealized_pnl = current_value - total_cost
        
        # Realized P&L from trades
        realized_pnl = sum(trade.realized_pnl_usd for trade in trades if trade.realized_pnl_usd)
        realized_pnl = Decimal(str(realized_pnl)) if realized_pnl else Decimal('0')
        
        total_pnl = unrealized_pnl + realized_pnl
        
        # Trade breakdown
        buy_trades = [t for t in trades if t.side == 'BUY']
        sell_trades = [t for t in trades if t.side == 'SELL']
        
        total_bought = sum(t.quantity for t in buy_trades)
        total_sold = sum(t.quantity for t in sell_trades)
        total_buy_cost = sum(t.quote_quantity for t in buy_trades)
        total_sell_revenue = sum(t.quote_quantity for t in sell_trades)
        
        return {
            "success": True,
            "symbol": symbol.upper(),
            "user_id": current_user.id,
            "timestamp": datetime.utcnow().isoformat(),
            "current_holding": {
                "quantity": float(quantity),
                "average_price": float(avg_buy_price),
                "current_price": float(current_price),
                "total_cost": float(total_cost),
                "current_value": float(current_value)
            },
            "pnl": {
                "unrealized_pnl": float(unrealized_pnl),
                "unrealized_pnl_percentage": float((unrealized_pnl / total_cost * 100) if total_cost > 0 else 0),
                "realized_pnl": float(realized_pnl),
                "total_pnl": float(total_pnl),
                "total_pnl_percentage": float((total_pnl / total_cost * 100) if total_cost > 0 else 0)
            },
            "trading_summary": {
                "total_trades": len(trades),
                "buy_trades": len(buy_trades),
                "sell_trades": len(sell_trades),
                "total_bought": float(total_bought),
                "total_sold": float(total_sold),
                "total_buy_cost": float(total_buy_cost),
                "total_sell_revenue": float(total_sell_revenue),
                "net_position": float(total_bought - total_sold)
            }
        }
        
    except (DatabaseError, NotFoundError):
        raise
    except Exception as e:
        raise DatabaseError(f"Error calculating P&L for {symbol}: {str(e)}")

@router.get("/pnl/realized-summary", response_model=Dict[str, Any])
async def get_realized_pnl_summary(
    current_user: User = Depends(get_current_active_user),
    days: int = Query(30, ge=1, le=365, description="Number of days to analyze"),
    db = Depends(get_db)
):
    """
    Get realized P&L from completed trades
    """
    try:
        end_date = datetime.utcnow()
        start_date = end_date - timedelta(days=days)
        
        # Get trades with realized P&L
        trades = db.query(Trade).filter(
            Trade.user_id == current_user.id,
            Trade.executed_at >= start_date,
            Trade.executed_at <= end_date,
            Trade.realized_pnl_usd.isnot(None)
        ).order_by(Trade.executed_at.desc()).all()
        
        if not trades:
            return {
                "success": True,
                "user_id": current_user.id,
                "period_days": days,
                "summary": {
                    "total_realized_pnl": 0,
                    "profitable_trades": 0,
                    "losing_trades": 0,
                    "win_rate": 0,
                    "average_profit": 0,
                    "average_loss": 0
                },
                "trades": []
            }
        
        # Calculate statistics
        total_realized = sum(trade.realized_pnl_usd for trade in trades)
        profitable_trades = [t for t in trades if t.realized_pnl_usd > 0]
        losing_trades = [t for t in trades if t.realized_pnl_usd < 0]
        
        win_rate = len(profitable_trades) / len(trades) * 100 if trades else 0
        avg_profit = sum(t.realized_pnl_usd for t in profitable_trades) / len(profitable_trades) if profitable_trades else 0
        avg_loss = sum(t.realized_pnl_usd for t in losing_trades) / len(losing_trades) if losing_trades else 0
        
        # Format trades
        trades_list = []
        for trade in trades:
            trades_list.append({
                "id": trade.id,
                "symbol": trade.symbol,
                "side": trade.side,
                "quantity": float(trade.quantity),
                "price": float(trade.price),
                "realized_pnl": float(trade.realized_pnl_usd),
                "realized_pnl_percentage": float(trade.realized_pnl_percentage) if trade.realized_pnl_percentage else None,
                "executed_at": trade.executed_at.isoformat()
            })
        
        return {
            "success": True,
            "user_id": current_user.id,
            "period_days": days,
            "period_start": start_date.isoformat(),
            "period_end": end_date.isoformat(),
            "summary": {
                "total_realized_pnl": float(total_realized),
                "total_trades": len(trades),
                "profitable_trades": len(profitable_trades),
                "losing_trades": len(losing_trades),
                "win_rate": round(win_rate, 2),
                "average_profit": float(avg_profit),
                "average_loss": float(avg_loss),
                "profit_loss_ratio": abs(avg_profit / avg_loss) if avg_loss != 0 else 0
            },
            "trades": trades_list
        }
        
    except Exception as e:
        raise DatabaseError(f"Error fetching realized P&L: {str(e)}")