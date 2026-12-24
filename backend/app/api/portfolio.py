#!/usr/bin/env python3
"""
Portfolio API Endpoints
Summary of holdings and portfolio overview

Holdings are valued through `services/analytics/valuation.py`: a holding with
no price has null value/P&L, is flagged `price_available: false`, and is left
out of every total (the totals list it under `unpriced_assets`).
"""

from fastapi import APIRouter, Depends
from typing import List, Dict, Any, Optional
from decimal import Decimal
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path

# Add database to path
sys.path.append(str(Path(__file__).parent.parent))

from database import User
from core.dependencies import get_db, get_current_active_user
from core.decimal_utils import ZERO, percent, stringify_decimals
from services.analytics.irr import portfolio_growth
from services.analytics.valuation import (
    load_account_pnl,
    load_positions,
    load_prices_at,
    summarize_positions,
    unpriced_fields,
)
from pydantic import BaseModel

router = APIRouter()

# "Today's change" compares against the last price at least 24h old; anything
# older than this before that point is not "yesterday" any more.
PRIOR_PRICE_MAX_AGE = timedelta(days=2)

# Pydantic models for responses
class AssetHolding(BaseModel):
    asset_symbol: str
    asset_name: str
    total_quantity: Decimal
    available_quantity: Decimal
    locked_quantity: Decimal
    average_cost_usd: Decimal
    current_price_usd: Optional[Decimal]
    current_value_usd: Optional[Decimal]
    unrealized_pnl_usd: Optional[Decimal]
    unrealized_pnl_percentage: Optional[Decimal]
    portfolio_percentage: Optional[Decimal]

class PortfolioSummary(BaseModel):
    user_id: int
    total_portfolio_value_usd: Decimal
    total_cost_usd: Decimal
    total_unrealized_pnl_usd: Decimal
    total_unrealized_pnl_percentage: Decimal
    asset_count: int
    last_updated: datetime
    holdings: List[AssetHolding]


def _build_portfolio(db, user_id: int) -> Dict[str, Any]:
    """The /portfolio payload with Decimals intact, for the endpoints derived from it."""
    positions = load_positions(db, user_id)
    totals = summarize_positions(positions)

    holdings_list = []
    for p in positions:
        holdings_list.append({
            "asset_symbol": p.symbol,
            "asset_name": p.name,
            "total_quantity": p.quantity,
            "available_quantity": p.holding.available_quantity,
            "locked_quantity": p.holding.locked_quantity,
            "average_cost_usd": p.average_cost,
            "cost_basis_usd": p.cost_basis,
            "current_price_usd": p.price,
            "price_available": p.price_available,
            "current_value_usd": p.value,
            "unrealized_pnl_usd": p.unrealized,
            "unrealized_pnl_percentage": p.unrealized_pct,
            "portfolio_percentage": percent(p.value, totals.total_value) if p.is_priced else None,
        })

    now = datetime.utcnow().isoformat()
    return {
        "success": True,
        "user_id": user_id,
        "timestamp": now,
        "message": None if positions else "No holdings found for user",
        "portfolio_summary": {
            "total_portfolio_value_usd": totals.total_value,
            "total_cost_usd": totals.cost_basis,
            "total_unrealized_pnl_usd": totals.unrealized,
            "total_unrealized_pnl_percentage": totals.unrealized_pct,
            "asset_count": totals.asset_count,
            **unpriced_fields(totals),
            "last_updated": now,
            "holdings": holdings_list
        }
    }


@router.get("/portfolio", response_model=Dict[str, Any])
async def get_portfolio_summary(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get portfolio summary with all holdings

    Returns:
    - Total portfolio value
    - Individual asset holdings
    - P&L calculations
    - Portfolio allocation percentages

    Totals cover priced holdings only: `total_cost_usd` is their cost basis, and
    the cost of holdings without a price is reported as `unpriced_cost_basis`.
    """
    return stringify_decimals(_build_portfolio(db, current_user.id))

@router.get("/overview", response_model=Dict[str, Any])
async def get_portfolio_overview(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get condensed portfolio overview (just totals, no individual holdings)

    `total_pnl_usd` is the unrealized P&L of current holdings.
    """
    totals = summarize_positions(load_positions(db, current_user.id))

    return stringify_decimals({
        "success": True,
        "user_id": current_user.id,
        "timestamp": datetime.utcnow().isoformat(),
        "summary": {
            "total_value_usd": totals.total_value,
            "total_cost_usd": totals.cost_basis,
            "total_pnl_usd": totals.unrealized,
            "total_pnl_percentage": totals.unrealized_pct,
            "asset_count": totals.asset_count,
            **unpriced_fields(totals),
        }
    })

@router.get("/portfolio/summary", response_model=Dict[str, Any])
async def get_portfolio_summary_alias(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Portfolio summary (alias to main portfolio endpoint)
    Returns the same data as /api/portfolio
    """
    return stringify_decimals(_build_portfolio(db, current_user.id))

@router.get("/portfolio/holdings", response_model=Dict[str, Any])
async def get_portfolio_holdings(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get just the holdings data from portfolio
    """
    portfolio = _build_portfolio(db, current_user.id)
    holdings = portfolio["portfolio_summary"]["holdings"]

    return stringify_decimals({
        "success": True,
        "user_id": current_user.id,
        "timestamp": portfolio["timestamp"],
        "holdings": holdings,
        "total_holdings": len(holdings)
    })

@router.get("/portfolio/performance", response_model=Dict[str, Any])
async def get_portfolio_performance(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get portfolio performance metrics
    """
    portfolio = _build_portfolio(db, current_user.id)
    summary = portfolio["portfolio_summary"]
    unrealized_pnl = summary["total_unrealized_pnl_usd"]

    if unrealized_pnl > 0:
        grade = "Positive"
    elif unrealized_pnl < 0:
        grade = "Negative"
    else:
        # Break-even, or nothing that can be valued.
        grade = "Neutral"

    return stringify_decimals({
        "success": True,
        "user_id": current_user.id,
        "timestamp": portfolio["timestamp"],
        "performance": {
            "total_portfolio_value_usd": summary["total_portfolio_value_usd"],
            "total_cost_usd": summary["total_cost_usd"],
            "total_unrealized_pnl_usd": unrealized_pnl,
            "total_unrealized_pnl_percentage": summary["total_unrealized_pnl_percentage"],
            "asset_count": summary["asset_count"],
            "unpriced_assets": summary["unpriced_assets"],
            "unpriced_cost_basis": summary["unpriced_cost_basis"],
            "performance_summary": {
                "is_profitable": unrealized_pnl > 0,
                "performance_grade": grade,
                "last_updated": summary["last_updated"]
            }
        }
    })

@router.get("/portfolio/kpis", response_model=Dict[str, Any])
async def get_portfolio_kpis(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Header KPI strip for the portfolio dashboard — one call the frontend binds
    the whole top-of-page card row to.

    Returns:
    - portfolio_value_usd: current market value of held positions (qty x live price)
    - invested_usd: cost basis of those held positions
    - capital_gain: total gain (realized + unrealized) in USD and %, the
      unrealized/realized split, and the 24h ("today") change in USD and %.

    Definitions (crypto-appropriate; no IRR, no dividends):
    - unrealized = current value - cost basis of current holdings
    - realized   = sum of Trade.realized_pnl_usd across the user's closed/partial sells
    - total gain = unrealized + realized; percent is total gain / cost basis
    - today's change compares current value to the value of the SAME current
      holdings priced at their close ~24h ago (from the price_history hypertable),
      i.e. a pure price move on today's positions.
    """
    try:
        rows = (
            db.query(Holding, Asset, CurrentPrice)
            .join(Asset, Holding.asset_id == Asset.id)
            .outerjoin(CurrentPrice, Asset.id == CurrentPrice.asset_id)
            .filter(Holding.user_id == current_user.id)
            .filter(Holding.total_quantity > 0)
            .all()
        )

        total_value = Decimal('0')
        total_cost = Decimal('0')
        qty_by_asset: Dict[int, Decimal] = {}
        current_price_by_asset: Dict[int, Decimal] = {}
        holdings_list = []

        for holding, asset, current_price in rows:
            price = current_price.price_usd if (current_price and current_price.price_usd is not None) else Decimal('0')
            qty = holding.total_quantity or Decimal('0')
            cost_basis = holding.total_cost_usd or Decimal('0')
            value = qty * price
            asset_unrealized = value - cost_basis
            asset_unrealized_pct = (asset_unrealized / cost_basis * 100) if cost_basis > 0 else Decimal('0')

            total_value += value
            total_cost += cost_basis
            qty_by_asset[asset.id] = qty
            current_price_by_asset[asset.id] = price

            holdings_list.append({
                "asset_symbol": asset.symbol,
                "asset_name": asset.name,
                "quantity": qty,
                "average_cost_usd": holding.average_cost_usd or Decimal('0'),
                "current_price_usd": price,
                "cost_basis_usd": cost_basis,
                "current_value_usd": value,
                "unrealized_pnl_usd": asset_unrealized,
                "unrealized_pnl_percent": asset_unrealized_pct,
                "allocation_percent": Decimal('0'),  # filled in once total_value is known
            })

        # Allocation is each position's share of current portfolio value; sort
        # biggest-first so the frontend holdings table renders in a sane order.
        for item in holdings_list:
            if total_value > 0:
                item["allocation_percent"] = item["current_value_usd"] / total_value * 100
        holdings_list.sort(key=lambda h: h["current_value_usd"], reverse=True)

        unrealized = total_value - total_cost

        # Realized P&L across all of this user's sells (same source pnl.py uses).
        realized_raw = (
            db.query(func.coalesce(func.sum(Trade.realized_pnl_usd), 0))
            .filter(Trade.user_id == current_user.id, Trade.realized_pnl_usd.isnot(None))
            .scalar()
        )
        realized = Decimal(str(realized_raw)) if realized_raw is not None else Decimal('0')

        capital_gain_total = unrealized + realized
        capital_gain_pct = (capital_gain_total / total_cost * 100) if total_cost > 0 else Decimal('0')

        # Today's change: value of the SAME holdings priced ~24h ago, from
        # price_history (last close at or before the 24h cutoff, per asset).
        value_24h_ago = Decimal('0')
        asset_ids = list(qty_by_asset.keys())
        if asset_ids:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
            prior_rows = (
                db.query(PriceHistory.asset_id, PriceHistory.price_usd)
                .filter(PriceHistory.asset_id.in_(asset_ids), PriceHistory.timestamp <= cutoff)
                .order_by(PriceHistory.asset_id, PriceHistory.timestamp.desc())
                .distinct(PriceHistory.asset_id)
                .all()
            )
            prior_price = {asset_id: price for asset_id, price in prior_rows}
            for asset_id, qty in qty_by_asset.items():
                # No 24h-ago history for this asset -> fall back to its current
                # price so it contributes 0 to the change rather than skewing it.
                price = prior_price.get(asset_id) or current_price_by_asset.get(asset_id) or Decimal('0')
                value_24h_ago += qty * price

        today_usd = (total_value - value_24h_ago) if value_24h_ago > 0 else Decimal('0')
        today_pct = (today_usd / value_24h_ago * 100) if value_24h_ago > 0 else Decimal('0')

        # Growth Rate (IRR): money-weighted annualized return. Each trade is a
        # dated cash flow — a BUY is money out (negative), a SELL is money in
        # (positive) — and the current portfolio value is a final synthetic
        # inflow at "today". quote_quantity is the quote-asset amount, which is
        # USD for the USDT-quoted pairs VaultX records. Returns null when it
        # can't be solved (e.g. no trades, or zero current value).
        irr_percent = None
        if total_value > 0:
            trade_rows = (
                db.query(Trade.side, Trade.quote_quantity, Trade.executed_at)
                .filter(Trade.user_id == current_user.id)
                .order_by(Trade.executed_at)
                .all()
            )
            cashflows = []
            for side, quote_qty, executed_at in trade_rows:
                if quote_qty is None or executed_at is None:
                    continue
                amount = float(quote_qty)
                if side == "BUY":
                    cashflows.append((executed_at, -amount))
                elif side == "SELL":
                    cashflows.append((executed_at, amount))
            cashflows.append((datetime.utcnow(), float(total_value)))
            irr = annualized_xirr(cashflows)
            if irr is not None:
                irr_percent = Decimal(str(round(irr * 100, 4)))

        return stringify_decimals({
            "success": True,
            "user_id": current_user.id,
            "timestamp": datetime.utcnow().isoformat(),
            "kpis": {
                "portfolio_value_usd": total_value,
                "invested_usd": total_cost,
                "capital_gain": {
                    "total_usd": capital_gain_total,
                    "total_percent": capital_gain_pct,
                    "unrealized_usd": unrealized,
                    "realized_usd": realized,
                    "today_usd": today_usd,
                    "today_percent": today_pct,
                },
                "growth_rate": {
                    # Annualized money-weighted return (XIRR); null if not computable.
                    "irr_percent": irr_percent,
                },
            },
            "holdings": holdings_list,
        })

    except Exception as e:
        raise DatabaseError(f"Error building portfolio KPIs: {str(e)}")