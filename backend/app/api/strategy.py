#!/usr/bin/env python3
"""
Auto-Invest Plan Builder — DCA strategy backtesting endpoints.

`GET /api/strategy/dca-backtest` simulates a recurring fixed-size buy for one
symbol over real stored price history, alongside a lump-sum baseline for the same
total capital. `GET /api/strategy/dca-presets` does the same across a grid of
cadences for every asset the caller actually holds, ranked — the "recommended
preset" surface.

The math lives in `services/analytics/dca.py`; price series come from
`services/analytics/mpt.py::get_daily_prices` (shared with the MPT optimizer).
This router only scopes it to the caller and shapes the response.
"""
from decimal import Decimal
from typing import Any, Dict

from fastapi import APIRouter, Depends, Query

from api.portfolio import CACHED_LOOKBACK_DAYS, cached_payload, json_response, user_payload
from core.decimal_utils import stringify_decimals
from core.dependencies import get_current_active_user, get_db
from core.errors import ValidationError
from database.models import User
from services.analytics import dca, mpt
from services.analytics.symbols import resolve_symbol
from services.analytics.valuation import load_positions

router = APIRouter()

# Upper bound on a single recurring buy; keeps the simulated totals inside DECIMAL(20,8).
MAX_CONTRIBUTION = Decimal("1000000")

# Backtests run over stored daily closes, which change once a day; a preset
# ranking also depends on which assets the caller holds, and a change there
# bumps the user's cache version.
BACKTEST_TTL_SECONDS = 300

# Backtests are cached for these per-buy amounts only (the ones the app's
# preset buttons send, written the way they are sent) and for the lookbacks in
# CACHED_LOOKBACK_DAYS. `contribution` is any decimal up to a million: cached
# per value, each distinct amount was one more 5-minute entry (~13 kB for a
# preset ranking) in the Redis that also holds sessions. Other amounts are
# computed for the request and not stored. A result is not derived from a
# cached per-unit one by scaling: the two agreed on every value tried, but
# `amount / price` per buy and `amount * (1 / price)` round in different
# places, so equality after the 8-place rounding cannot be guaranteed.
CACHED_CONTRIBUTIONS = frozenset({"50", "100", "250", "500"})


def _cacheable(contribution: Decimal, lookback_days: int) -> bool:
    return str(contribution) in CACHED_CONTRIBUTIONS and lookback_days in CACHED_LOOKBACK_DAYS

DISCLAIMER = (
    "This is a backtest over historical price data, not a prediction. Past performance "
    "does not indicate future results. Not financial advice."
)


def _insufficient_note(days: int) -> str:
    return (
        f"Based on {days} day(s) of stored price history — need at least "
        f"{mpt.MIN_TRADING_DAYS} distinct days to simulate. Run the price backfill "
        "or let the live feed accumulate more history."
    )


def _closes_for(prices, symbol: str):
    """One asset's daily closes (gaps dropped), or None when it has no history."""
    if prices.empty or symbol not in prices.columns:
        return None
    return prices[symbol].dropna()


def _backtest(db, symbol: str, asset_id: int, contribution: Decimal, frequency: str, lookback_days: int):
    prices = mpt.get_daily_prices(db, [asset_id], lookback_days=lookback_days)
    series = _closes_for(prices, symbol)
    days = int(len(series)) if series is not None else 0

    dca_result = (
        dca.simulate_dca(series, contribution, frequency) if days >= mpt.MIN_TRADING_DAYS else None
    )
    # Capital-matched baseline: the same total the DCA plan actually deployed.
    lump_sum_result = (
        dca.simulate_lump_sum(series, dca_result["total_invested"]) if dca_result else None
    )

    return stringify_decimals({
        "success": True,
        "symbol": symbol,
        "based_on_days": days,
        "lookback_days": lookback_days,
        "frequency": frequency,
        "dca": dca_result,
        "lump_sum": lump_sum_result,
        "note": None if dca_result else _insufficient_note(days),
        "disclaimer": DISCLAIMER,
    })


# Plain `def` handlers: symbol lookup and the simulation block, so FastAPI runs
# them in its threadpool, off the event loop.
@router.get("/strategy/dca-backtest", response_model=Dict[str, Any])
def dca_backtest(
    symbol: str = Query(..., description="Asset or trading pair, e.g. BTC or BTCUSDT"),
    contribution: Decimal = Query(
        Decimal("100"), gt=0, le=MAX_CONTRIBUTION, description="USD amount per recurring buy"
    ),
    frequency: str = Query("weekly", description="daily | weekly | biweekly | monthly"),
    lookback_days: int = Query(90, ge=7, le=365, description="Days of price history to simulate over"),
    current_user: User = Depends(get_current_active_user),
    db=Depends(get_db),
):
    """Backtest a recurring-buy plan for one symbol, vs. a lump-sum baseline."""
    frequency = frequency.strip().lower()
    if frequency not in dca.FREQUENCIES:
        raise ValidationError(
            f"Unknown frequency. Valid options: {', '.join(dca.FREQUENCIES)}"
        )

    resolved = resolve_symbol(db, symbol, required=True)
    base, asset_id = resolved.base, resolved.asset.id
    # Not user data: one entry serves every caller asking for the same backtest.
    key = f"dca_backtest:{asset_id}:{base}:{contribution}:{frequency}:{lookback_days}"
    return json_response(cached_payload(
        db, key, BACKTEST_TTL_SECONDS,
        lambda: _backtest(db, base, asset_id, contribution, frequency, lookback_days),
        owner=current_user.id,
        cacheable=_cacheable(contribution, lookback_days),
    ))


def _presets(db, user_id: int, contribution: Decimal, lookback_days: int):
    positions = load_positions(db, user_id)
    if not positions:
        return stringify_decimals({
            "success": True,
            "based_on_days": 0,
            "lookback_days": lookback_days,
            "contribution_per_buy": contribution,
            "assets": [],
            "note": "No holdings to build a plan for.",
            "disclaimer": DISCLAIMER,
        })

    prices = mpt.get_daily_prices(db, [p.asset_id for p in positions], lookback_days=lookback_days)

    assets = []
    longest = 0
    for position in positions:
        series = _closes_for(prices, position.symbol)
        days = int(len(series)) if series is not None else 0
        longest = max(longest, days)
        ranked = dca.rank_presets(series, contribution) if days >= mpt.MIN_TRADING_DAYS else []
        assets.append({
            "symbol": position.symbol,
            "based_on_days": days,
            "presets": ranked,
            "recommended": ranked[0] if ranked else None,
            "note": None if ranked else _insufficient_note(days),
        })

    return stringify_decimals({
        "success": True,
        "based_on_days": longest,
        "lookback_days": lookback_days,
        "contribution_per_buy": contribution,
        "assets": assets,
        "note": None,
        "disclaimer": DISCLAIMER,
    })


@router.get("/strategy/dca-presets", response_model=Dict[str, Any])
def dca_presets(
    contribution: Decimal = Query(
        Decimal("100"), gt=0, le=MAX_CONTRIBUTION, description="USD amount per recurring buy"
    ),
    lookback_days: int = Query(90, ge=7, le=365, description="Days of price history to simulate over"),
    current_user: User = Depends(get_current_active_user),
    db=Depends(get_db),
):
    """Rank every DCA cadence across the caller's held assets and recommend a preset."""
    user_id = current_user.id
    return json_response(user_payload(
        db, user_id, "dca_presets", (contribution, lookback_days),
        lambda: _presets(db, user_id, contribution, lookback_days),
        ttl_seconds=BACKTEST_TTL_SECONDS,
        cacheable=_cacheable(contribution, lookback_days),
    ))
