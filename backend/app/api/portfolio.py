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
    - portfolio_value_usd: current market value of priced positions (qty x price)
    - invested_usd: remaining cost basis of those positions
    - invested_capital_usd: USD cost of every BUY, all-time (the base for total %)
    - capital_gain: total gain (realized + unrealized) in USD and %, the
      unrealized/realized split, and the 24h ("today") change in USD and %.
    - growth_rate: money-weighted annualized return, or null with a `note`.

    Definitions:
    - unrealized = current value - cost basis of priced holdings; its percent
      is over that cost basis
    - realized   = sum of Trade.realized_pnl_usd across ALL of the user's trades
    - total gain = unrealized + realized; its percent is over invested capital
    - today's change compares current value to the value of the SAME current
      holdings priced at their close ~24h ago (from price_history), i.e. a pure
      price move on today's positions.
    - growth rate: see `services/analytics/irr.py` for the cash-flow model.
    """
    account = load_account_pnl(db, current_user.id)
    totals = account.totals
    priced = [p for p in account.positions if p.is_priced]

    holdings_list = [
        {
            "asset_symbol": p.symbol,
            "asset_name": p.name,
            "quantity": p.quantity,
            "average_cost_usd": p.average_cost,
            "current_price_usd": p.price,
            "price_available": p.price_available,
            "cost_basis_usd": p.cost_basis,
            "current_value_usd": p.value,
            "unrealized_pnl_usd": p.unrealized,
            "unrealized_pnl_percent": p.unrealized_pct,
            # Each position's share of current portfolio value.
            "allocation_percent": percent(p.value, totals.total_value) if p.is_priced else None,
        }
        for p in account.positions
    ]
    # Biggest-first so the frontend holdings table renders in a sane order;
    # unpriced positions have no value to rank by and go last.
    holdings_list.sort(
        key=lambda h: h["current_value_usd"] if h["current_value_usd"] is not None else Decimal("-1"),
        reverse=True,
    )

    # Today's change: value of the SAME holdings priced ~24h ago.
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    prior_price = load_prices_at(db, [p.asset_id for p in priced], cutoff, PRIOR_PRICE_MAX_AGE)
    # No 24h-ago history for an asset -> fall back to its current price so it
    # contributes 0 to the change rather than skewing it.
    value_24h_ago = sum(
        (p.quantity * prior_price.get(p.asset_id, p.price) for p in priced), ZERO
    )
    today_usd = (totals.total_value - value_24h_ago) if value_24h_ago > 0 else ZERO

    return stringify_decimals({
        "success": True,
        "user_id": current_user.id,
        "timestamp": datetime.utcnow().isoformat(),
        "kpis": {
            "portfolio_value_usd": totals.total_value,
            "invested_usd": totals.cost_basis,
            "invested_capital_usd": account.invested_capital,
            "asset_count": totals.asset_count,
            "capital_gain": {
                "total_usd": account.total_pnl,
                "total_percent": account.total_pnl_pct,
                "unrealized_usd": totals.unrealized,
                "unrealized_percent": totals.unrealized_pct,
                "realized_usd": account.realized.total,
                "today_usd": today_usd,
                "today_percent": percent(today_usd, value_24h_ago),
            },
            "growth_rate": portfolio_growth(account.trades, account.positions, account.converter),
            "unknown_realized_trades": account.realized.unknown_realized_trades,
            "non_usd_trades_excluded": account.capital.non_usd_trades_excluded,
            **unpriced_fields(totals),
        },
        "holdings": holdings_list,
    })
