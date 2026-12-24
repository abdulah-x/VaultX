"""
Modern Portfolio Theory (MPT) analytics — the shared math behind both the
`/api/portfolio/optimize` endpoint and the advisor's risk-metrics context.

Everything here is derived from the `price_history` hypertable (Phase 6): we
turn stored daily closes into a per-asset daily-return series, then compute
volatility, Sharpe ratio, and the risk/reward-optimal weight mix. Built once
and reused so the two callers can't drift apart.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Need at least two distinct trading days to compute a single daily return; a
# covariance matrix needs more, but below this we can't do anything at all.
MIN_TRADING_DAYS = 2

# An asset needs this many daily closes before its returns mean anything.
MIN_ASSET_CLOSES = 3

# An asset must cover this share of the best-covered asset's history, otherwise
# aligning on common days would truncate everyone to its short window.
MIN_COVERAGE_RATIO = 0.8

# Gaps up to this many days are bridged with the previous close; a longer gap
# would flatten the asset's variance, so those days are left out instead.
MAX_FILL_DAYS = 2

# Below this many daily returns the estimate is shown but flagged.
LOW_CONFIDENCE_DAYS = 30

# Crypto trades every calendar day, and the returns below are calendar-day returns.
PERIODS_PER_YEAR = 365
RISK_FREE_RATE = 0.0  # crypto has no meaningful risk-free rate; keep it simple.

# The live feed stores roughly one row per second per symbol, so daily closes
# are picked in SQL: one indexed probe per (asset, UTC day) for that day's last
# row, instead of pulling every tick into Python. Plain PostgreSQL; relies only
# on the (asset_id, timestamp) index.
_DAILY_CLOSES_SQL = text(
    """
    SELECT a.symbol AS symbol, d.day AS day, p.price_usd AS price
    FROM assets a
    CROSS JOIN generate_series(0, :n_days - 1) AS g(n)
    CROSS JOIN LATERAL (
        SELECT CAST(:start AS timestamptz) + g.n * interval '24 hours' AS day
    ) d
    JOIN LATERAL (
        SELECT ph.price_usd
        FROM price_history ph
        WHERE ph.asset_id = a.id
          AND ph.timestamp >= d.day
          AND ph.timestamp < d.day + interval '24 hours'
        ORDER BY ph.timestamp DESC
        LIMIT 1
    ) p ON TRUE
    WHERE a.id IN :asset_ids
    """
).bindparams(bindparam("asset_ids", expanding=True))


def get_daily_prices(db: Session, asset_ids: List[int], lookback_days: int = 90) -> pd.DataFrame:
    """Wide DataFrame of daily closing prices: one column per asset symbol, one row per day.

    A close is the last stored price of a UTC day. Only complete days are
    returned: today's latest tick is not a close. Days an asset has no data for
    are NaN (nothing is filled or dropped here), and an asset with no history in
    the window has no column. Shared by the returns/covariance math below and by
    the DCA backtester in `dca.py`, which needs price levels rather than returns.
    """
    if not asset_ids:
        return pd.DataFrame()

    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=lookback_days)

    rows = db.execute(
        _DAILY_CLOSES_SQL,
        {"start": start, "n_days": lookback_days, "asset_ids": list(asset_ids)},
    ).all()

    if not rows:
        return pd.DataFrame()

    frame = pd.DataFrame(
        [
            {"symbol": symbol, "day": day.astimezone(timezone.utc).date(), "price": float(price)}
            for symbol, day, price in rows
        ]
    )
    return frame.pivot(index="day", columns="symbol", values="price").sort_index()


def prepare_returns(prices: pd.DataFrame) -> Tuple[pd.DataFrame, Dict[str, str]]:
    """Daily returns over the days every usable asset has a price, plus exclusions.

    Returns (returns_df, excluded) where `excluded` maps a symbol to the reason
    it was left out. Assets with too little history are dropped rather than
    allowed to shrink the common window for everyone else.
    """
    excluded: Dict[str, str] = {}
    if prices.empty:
        return pd.DataFrame(), excluded

    counts = prices.notna().sum()
    longest = int(counts.max())
    keep = []
    for symbol in prices.columns:
        n = int(counts[symbol])
        if n < MIN_ASSET_CLOSES:
            excluded[symbol] = f"only {n} day(s) of price history"
        elif n < MIN_COVERAGE_RATIO * longest:
            excluded[symbol] = f"only {n} of {longest} days of price history"
        else:
            keep.append(symbol)

    if not keep:
        return pd.DataFrame(), excluded

    # Bridge short gaps only, and only between known prices, never before the first.
    aligned = prices[keep].ffill(limit=MAX_FILL_DAYS).dropna()
    returns = aligned.pct_change()
    # A row that follows a dropped stretch spans several days; it is not a daily return.
    day_numbers = pd.Series([d.toordinal() for d in aligned.index], index=aligned.index)
    returns = returns[day_numbers.diff() == 1]
    returns = returns.replace([np.inf, -np.inf], np.nan).dropna()

    for symbol in list(returns.columns):
        if len(returns) >= MIN_TRADING_DAYS and not float(returns[symbol].std()) > 0:
            excluded[symbol] = "price did not move over the period"
            returns = returns.drop(columns=[symbol])

    return returns, excluded


def get_daily_returns(db: Session, asset_ids: List[int], lookback_days: int = 90) -> pd.DataFrame:
    """Wide DataFrame of daily returns (one column per asset symbol, one row per day).

    Returns an empty/short frame if coverage is thin — callers must check `len(df)`
    against MIN_TRADING_DAYS rather than assume a usable covariance matrix.
    """
    returns, _excluded = prepare_returns(get_daily_prices(db, asset_ids, lookback_days=lookback_days))
    return returns


def annualized_volatility(returns_df: pd.DataFrame) -> Dict[str, float]:
    """Per-asset annualized volatility (daily std scaled by sqrt(365))."""
    if returns_df.empty or len(returns_df) < MIN_TRADING_DAYS:
        return {}
    vol = returns_df.std() * np.sqrt(PERIODS_PER_YEAR)
    return {symbol: float(v) for symbol, v in vol.items() if np.isfinite(v)}


def _covariance(returns_df: pd.DataFrame) -> Optional[np.ndarray]:
    """Daily covariance matrix, lightly regularized; None when unusable."""
    cov = np.atleast_2d(returns_df.cov().values)
    if not np.all(np.isfinite(cov)):
        return None
    mean_variance = float(np.trace(cov)) / cov.shape[0]
    if not mean_variance > 0:
        return None
    # A tiny ridge keeps near-collinear assets from producing a singular matrix
    # (and with it arbitrarily large "optimal" Sharpe ratios).
    cov = cov + np.eye(cov.shape[0]) * mean_variance * 1e-6
    if not np.isfinite(np.linalg.cond(cov)) or np.linalg.cond(cov) > 1e12:
        return None
    return cov


def portfolio_stats(returns_df: pd.DataFrame, weights: Dict[str, float]) -> Optional[Dict[str, float]]:
    """Annualized return, volatility, and Sharpe ratio for a given weight mix.

    Used both to score the optimizer's result and to score the user's *current*
    allocation for a side-by-side comparison. Weights are renormalized over the
    assets present in `returns_df`. Returns None when the inputs cannot produce
    finite numbers.
    """
    if returns_df.empty or len(returns_df) < MIN_TRADING_DAYS:
        return None

    symbols = list(returns_df.columns)
    w = np.array([weights.get(s, 0.0) for s in symbols], dtype=float)
    total = w.sum()
    if not total > 0:
        return None
    w = w / total  # normalize so weights sum to 1

    mean_daily = returns_df.mean().values
    cov_daily = _covariance(returns_df)
    if cov_daily is None:
        return None

    expected_return = float(np.dot(w, mean_daily) * PERIODS_PER_YEAR)
    variance = float(np.dot(w, np.dot(cov_daily, w)) * PERIODS_PER_YEAR)
    volatility = float(np.sqrt(variance)) if variance > 0 else 0.0
    sharpe = (expected_return - RISK_FREE_RATE) / volatility if volatility > 0 else 0.0

    stats = {
        "expected_annual_return": expected_return,
        "annual_volatility": volatility,
        "sharpe_ratio": float(sharpe),
    }
    if not all(np.isfinite(v) for v in stats.values()):
        return None
    return stats


def optimize_weights(returns_df: pd.DataFrame) -> Optional[Dict[str, float]]:
    """Find the weight mix that maximizes the Sharpe ratio (bounded [0,1], sum=1).

    scipy only minimizes, so we minimize the negative Sharpe. Falls back to an
    equal-weight mix if the solver fails to converge. Returns None when there
    are not more observations than assets or the covariance is unusable: the
    problem is then under-determined and any "optimum" is noise.
    """
    symbols = list(returns_df.columns)
    n = len(symbols)
    if n == 0:
        return None
    if n == 1:
        return {symbols[0]: 1.0}
    if len(returns_df) <= n:
        return None

    mean_daily = returns_df.mean().values
    cov_daily = _covariance(returns_df)
    if cov_daily is None or not np.all(np.isfinite(mean_daily)):
        return None

    def negative_sharpe(w: np.ndarray) -> float:
        exp_return = np.dot(w, mean_daily) * PERIODS_PER_YEAR
        variance = np.dot(w, np.dot(cov_daily, w)) * PERIODS_PER_YEAR
        if not variance > 0:
            return 0.0
        return -(exp_return - RISK_FREE_RATE) / np.sqrt(variance)

    constraints = ({"type": "eq", "fun": lambda w: np.sum(w) - 1.0},)
    bounds = tuple((0.0, 1.0) for _ in range(n))
    initial = np.array([1.0 / n] * n)

    result = minimize(
        negative_sharpe, initial, method="SLSQP", bounds=bounds, constraints=constraints
    )

    if not result.success or not np.all(np.isfinite(result.x)):
        logger.warning("MPT optimizer did not converge: %s — falling back to equal weights", result.message)
        return {symbol: 1.0 / n for symbol in symbols}

    x = np.clip(result.x, 0.0, 1.0)
    if not x.sum() > 0:
        return {symbol: 1.0 / n for symbol in symbols}
    x = x / x.sum()
    return {symbol: float(round(w, 6)) for symbol, w in zip(symbols, x)}
