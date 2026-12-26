#!/usr/bin/env python3
"""
Portfolio analytics endpoints (Phase 7) — Modern Portfolio Theory optimizer.

`GET /api/portfolio/optimize` compares the user's *current* allocation against
the risk/reward-optimal (max-Sharpe) allocation computed from real price
history, so they can see current-vs-optimal side by side. This is the analysis
layer no aggregation-only tracker offers.

All the math lives in `services/analytics/mpt.py` (shared with the advisor's
risk-metrics context); this router just scopes it to the caller's holdings.
"""
from typing import Any, Dict

from fastapi import APIRouter, Depends, Query

from api.portfolio import CACHED_LOOKBACK_DAYS, json_response, user_payload
from core.decimal_utils import stringify_decimals
from core.dependencies import get_current_active_user, get_db
from database.models import User
from services.analytics import mpt
from services.analytics.valuation import load_positions, summarize_positions

router = APIRouter()

# The optimizer works on daily closes, which change once a day, and on the
# holdings, whose changes bump the user's cache version. The current-weights
# side moves with live prices, slowly enough for a few minutes' reuse.
OPTIMIZE_TTL_SECONDS = 300


def _base_response(current_weights: Dict[str, float], note, **extra) -> Dict[str, Any]:
    """Every outcome returns the same keys, so the client never branches on shape."""
    body = {
        "success": True,
        "based_on_days": 0,
        "current_weights": current_weights,
        "optimal_weights": None,
        "current_sharpe": None,
        "optimal_sharpe": None,
        "current_expected_annual_return": None,
        "optimal_expected_annual_return": None,
        "current_annual_volatility": None,
        "optimal_annual_volatility": None,
        "per_asset_volatility": {},
        "excluded_assets": {},
        "low_confidence": False,
        "note": note,
    }
    body.update(extra)
    return body


def _optimize(db, user_id: int, lookback_days: int) -> Dict[str, Any]:
    positions = load_positions(db, user_id)
    if not positions:
        return _base_response({}, "No holdings to optimize.")

    # Current weights from live value; an unpriced holding has no known weight.
    totals = summarize_positions(positions)
    if totals.total_value > 0:
        current_weights = {
            p.symbol: float(p.value / totals.total_value) if p.is_priced else 0.0 for p in positions
        }
    else:
        # No priced value yet — fall back to equal weighting for the "current" side.
        current_weights = {p.symbol: 1.0 / len(positions) for p in positions}

    # A single-asset portfolio has nothing to optimize.
    if len(positions) < 2:
        only_symbol = positions[0].symbol
        return _base_response(
            {only_symbol: 1.0},
            "Only one asset held — nothing to optimize.",
            optimal_weights={only_symbol: 1.0},
        )

    prices = mpt.get_daily_prices(db, [p.asset_id for p in positions], lookback_days=lookback_days)
    returns_df, excluded = mpt.prepare_returns(prices)
    for p in positions:
        if p.symbol not in excluded and (prices.empty or p.symbol not in prices.columns):
            excluded[p.symbol] = "no price history"

    usable = len(returns_df.columns) if not returns_df.empty else 0
    days = int(len(returns_df))

    if usable < 2:
        return _base_response(
            current_weights,
            (
                f"Only {usable} held asset(s) have enough price history — need at least 2 "
                "to compare allocations. Run the price backfill or let the live feed "
                "accumulate more history."
            ),
            based_on_days=days,
            excluded_assets=excluded,
        )

    # More observations than assets, or the covariance matrix is rank-deficient
    # and the "optimum" is an artifact.
    required = max(mpt.MIN_TRADING_DAYS, usable + 1)
    optimal_weights = mpt.optimize_weights(returns_df) if days >= required else None
    optimal_stats = mpt.portfolio_stats(returns_df, optimal_weights) if optimal_weights else None

    if optimal_weights is None or optimal_stats is None:
        return _base_response(
            current_weights,
            (
                f"Based on {days} day(s) of price history — need at least {required} daily "
                f"returns to optimize {usable} assets. Run the price backfill or let the "
                "live feed accumulate more history."
            ),
            based_on_days=days,
            excluded_assets=excluded,
        )

    current_stats = mpt.portfolio_stats(returns_df, current_weights) or {}
    low_confidence = days < mpt.LOW_CONFIDENCE_DAYS

    notes = []
    if low_confidence:
        notes.append(
            f"Based on only {days} days of price history; treat these figures as indicative "
            f"until there are at least {mpt.LOW_CONFIDENCE_DAYS}."
        )
    if excluded:
        notes.append("Left out for lack of usable price history: " + ", ".join(sorted(excluded)) + ".")

    return stringify_decimals(_base_response(
        current_weights,
        " ".join(notes) or None,
        based_on_days=days,
        optimal_weights=optimal_weights,
        current_sharpe=current_stats.get("sharpe_ratio"),
        optimal_sharpe=optimal_stats["sharpe_ratio"],
        current_expected_annual_return=current_stats.get("expected_annual_return"),
        optimal_expected_annual_return=optimal_stats["expected_annual_return"],
        current_annual_volatility=current_stats.get("annual_volatility"),
        optimal_annual_volatility=optimal_stats["annual_volatility"],
        per_asset_volatility=mpt.annualized_volatility(returns_df),
        excluded_assets=excluded,
        low_confidence=low_confidence,
    ))


@router.get("/portfolio/optimize", response_model=Dict[str, Any])
def optimize_portfolio(
    lookback_days: int = Query(90, ge=7, le=365, description="Days of price history to analyze"),
    current_user: User = Depends(get_current_active_user),
    db=Depends(get_db),
):
    """Current vs. MPT-optimal allocation for the user's held assets."""
    # A plain `def`: the pandas/scipy work is CPU-bound, so FastAPI runs the
    # handler in its threadpool, off the event loop.
    user_id = current_user.id
    return json_response(user_payload(
        db, user_id, "portfolio_optimize", (lookback_days,),
        lambda: _optimize(db, user_id, lookback_days),
        ttl_seconds=OPTIMIZE_TTL_SECONDS,
        # One entry per common window, not one per value of 7..365.
        cacheable=lookback_days in CACHED_LOOKBACK_DAYS,
    ))
