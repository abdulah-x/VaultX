"""
Money-weighted return (XIRR) for a portfolio's dated cash flows.

Separate from mpt.py (which is time-series risk/return over price history); this
is the account-level "Growth Rate (IRR)" — the single annualized rate that makes
the net present value of every cash flow, plus the current value of what those
flows bought, equal zero.

Cash-flow model (`portfolio_growth`)
    Scope is the user's trading of non-stablecoin assets; USD stablecoins are
    the cash side and are never part of the terminal value.

    * Every trade has a base leg and a quote leg. A leg in a USD stablecoin is a
      cash flow (spent = negative, received = positive). A leg in any other
      asset changes that asset's ledger quantity. A crypto-to-crypto trade
      (ETHBTC) is therefore a swap between two ledger positions with no cash
      flow, and a stablecoin-to-stablecoin trade is ignored.
    * Fees: a fee in a USD stablecoin reduces the cash flow; a fee in the
      trade's own base or quote asset reduces that leg's ledger quantity; a fee
      in a third asset (BNB) is a cash outflow at that asset's USD price.
    * Terminal value is the ledger quantity of each non-stablecoin asset at its
      current price, as one final inflow dated now.

    The model only holds when the recorded trades explain the holdings. If the
    ledger ever goes negative (a sale of coins never bought) or ends away from
    the actual holding (deposits, withdrawals, an incomplete import), there is
    no honest rate, and the result is null with a note saying why.
"""
import logging
import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.cache import cache_get, cache_set, user_key
from core.decimal_utils import ZERO, PERCENT_QUANTUM
from services.analytics.symbols import USD_QUOTE_ASSETS

logger = logging.getLogger(__name__)

# Below this span an annualized rate is an extrapolation, not a measurement.
MIN_ANNUALIZE_DAYS = 30

# Ledger-vs-holding slack: covers fee dust and rounding, not real transfers.
LEDGER_TOLERANCE = Decimal("0.01")
LEDGER_DUST = Decimal("0.00000001")

# Rates scanned for a sign change of NPV, from -99.99% to +100,000,000% a year.
_RATE_GRID = [
    -0.9999, -0.999, -0.99, -0.95, -0.9, -0.75, -0.5, -0.25, -0.1, 0.0, 0.1, 0.25, 0.5,
    1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 1e3, 1e4, 1e5, 1e6,
]

_VECTOR_NPV_MIN_FLOWS = 64


def solve_xirr(cashflows: List[Tuple[datetime, float]]) -> Tuple[Optional[float], Optional[str]]:
    """Annualized money-weighted return and, when there is none, the reason.

    Convention: money you put IN is negative (buys), money you take OUT is
    positive (sells, and the current value as a final inflow at "today"). Dates
    may be naive or aware as long as they're consistent.

    Returns (rate, None) with the rate as a decimal (0.12 == 12%), or
    (None, reason) where reason is one of: "too_few_flows", "no_sign_change",
    "single_day", "no_root", "multiple_roots", "solver_failed".
    """
    if len(cashflows) < 2:
        return None, "too_few_flows"

    amounts = [amt for _, amt in cashflows]
    # XIRR needs at least one outflow and one inflow, else there's no root.
    if not (any(a > 0 for a in amounts) and any(a < 0 for a in amounts)):
        return None, "no_sign_change"

    t0 = min(d for d, _ in cashflows)
    years = [(d - t0).days / 365.0 for d, _ in cashflows]
    if all(y == 0 for y in years):
        return None, "single_day"

    def npv_scalar(rate: float) -> float:
        try:
            return sum(amt / (1.0 + rate) ** yr for amt, yr in zip(amounts, years))
        except (OverflowError, ZeroDivisionError):
            return math.nan

    amount_array = np.asarray(amounts, dtype=np.float64)
    year_array = np.asarray(years, dtype=np.float64)

    def npv_vector(rate: float) -> float:
        # One vector expression per evaluation; brentq calls this dozens of
        # times. A discount factor that overflows, or underflows to zero, makes
        # the whole value "not a number", as the scalar loop's OverflowError /
        # ZeroDivisionError does.
        with np.errstate(over="ignore", under="ignore", divide="ignore", invalid="ignore"):
            factors = (1.0 + rate) ** year_array
            if not np.isfinite(factors).all():
                return math.nan
            value = float(np.sum(amount_array / factors))
        return value if math.isfinite(value) else math.nan

    # Below this size the array call overhead costs more than the loop.
    npv = npv_vector if len(amounts) >= _VECTOR_NPV_MIN_FLOWS else npv_scalar

    values = [npv(r) for r in _RATE_GRID]
    brackets = []
    for (lo, f_lo), (hi, f_hi) in zip(zip(_RATE_GRID, values), zip(_RATE_GRID[1:], values[1:])):
        if not (math.isfinite(f_lo) and math.isfinite(f_hi)):
            continue
        if f_lo == 0.0:
            brackets.append((lo, lo))
        elif f_lo * f_hi < 0:
            brackets.append((lo, hi))
    if math.isfinite(values[-1]) and values[-1] == 0.0:
        brackets.append((_RATE_GRID[-1], _RATE_GRID[-1]))

    if not brackets:
        return None, "no_root"
    if len(brackets) > 1:
        # Flows that change sign more than once can have several rates that all
        # zero the NPV; none of them is "the" return.
        return None, "multiple_roots"

    lo, hi = brackets[0]
    if lo == hi:
        return float(lo), None
    try:
        from scipy.optimize import brentq
        root = float(brentq(npv, lo, hi, maxiter=200))
    except Exception as e:
        logger.warning("XIRR did not converge: %s", e)
        return None, "solver_failed"
    if not math.isfinite(root):
        return None, "solver_failed"
    return root, None


def annualized_xirr(cashflows: List[Tuple[datetime, float]]) -> Optional[float]:
    """`solve_xirr` without the reason, for callers that only need the rate."""
    rate, _reason = solve_xirr(cashflows)
    return rate


_SOLVER_NOTES = {
    "too_few_flows": "Not enough cash flows to compute a growth rate.",
    "no_sign_change": "A growth rate needs both money in and money out (or a current value).",
    "single_day": "All cash flows fall on one day, so a rate cannot be annualized.",
    "no_root": "No rate of return reproduces these cash flows.",
    "multiple_roots": "These cash flows are consistent with more than one rate of return.",
    "solver_failed": "The growth-rate calculation did not converge.",
}


def _naive_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def _empty_result(note: Optional[str]) -> Dict[str, Any]:
    return {
        "irr_percent": None,
        "period_return_percent": None,
        "period_days": None,
        "note": note,
    }


# The trade-derived half of `portfolio_growth` (cash flows, ledger, oversold
# assets) is cached per user for this long; see `_trade_flows`.
TRADE_FLOWS_TTL_SECONDS = 30


def _compute_trade_flows(trades, converter):
    """Replay the trades into dated USD cash flows and a per-asset ledger."""
    ledger: Dict[int, Decimal] = {}
    peak: Dict[int, Decimal] = {}
    oversold = set()
    flows: List[Tuple[datetime, Decimal]] = []

    def move(asset_id: int, delta: Decimal) -> None:
        quantity = ledger.get(asset_id, ZERO) + delta
        ledger[asset_id] = quantity
        peak[asset_id] = max(peak.get(asset_id, ZERO), quantity)
        if quantity < -(LEDGER_DUST + peak[asset_id] * LEDGER_TOLERANCE):
            oversold.add(asset_id)

    # Fees charged in a third asset are priced at the trade's moment: resolve
    # all of those prices in one statement instead of one query per trade.
    preload_prices = getattr(converter, "preload_prices", None)
    if preload_prices is not None:
        fee_ids: Dict[str, Optional[int]] = {}
        pairs = []
        for t in trades:
            fee_asset = t.commission_asset
            if (
                not fee_asset
                or fee_asset in USD_QUOTE_ASSETS
                or t.executed_at is None
                or not (t.commission or ZERO) > 0
            ):
                continue
            if fee_asset in (converter.symbol(t.base_asset_id), converter.symbol(t.quote_asset_id)):
                continue  # taken out of that leg's quantity, never priced
            if fee_asset not in fee_ids:
                fee_ids[fee_asset] = converter.asset_id(fee_asset)
            if fee_ids[fee_asset]:
                pairs.append((fee_ids[fee_asset], t.executed_at))
        preload_prices(pairs)

    for t in trades:
        if t.executed_at is None or t.quantity is None or t.quote_quantity is None:
            continue
        if t.side not in ("BUY", "SELL"):
            continue
        base_symbol = converter.symbol(t.base_asset_id)
        quote_symbol = converter.symbol(t.quote_asset_id)
        base_is_cash = base_symbol in USD_QUOTE_ASSETS
        quote_is_cash = quote_symbol in USD_QUOTE_ASSETS
        if base_is_cash and quote_is_cash:
            continue

        sign = Decimal(1) if t.side == "BUY" else Decimal(-1)
        base_delta = sign * t.quantity          # base asset received on a BUY
        quote_delta = -sign * t.quote_quantity  # quote asset spent on a BUY
        cash = ZERO

        commission = t.commission or ZERO
        fee_asset = t.commission_asset
        if commission > 0 and fee_asset:
            if fee_asset in USD_QUOTE_ASSETS:
                cash -= commission
            elif fee_asset == base_symbol:
                base_delta -= commission
            elif fee_asset == quote_symbol:
                quote_delta -= commission
            else:
                fee_asset_id = converter.asset_id(fee_asset)
                fee_price = (
                    converter.asset_usd_price(fee_asset_id, t.executed_at) if fee_asset_id else None
                )
                if fee_price is not None:
                    cash -= commission * fee_price

        if base_is_cash:
            cash += base_delta
        else:
            move(t.base_asset_id, base_delta)
        if quote_is_cash:
            cash += quote_delta
        else:
            move(t.quote_asset_id, quote_delta)

        if cash != 0:
            flows.append((_naive_utc(t.executed_at), cash))

    return flows, ledger, oversold


def _trade_flows(trades, converter):
    """`_compute_trade_flows`, cached per user when that is safe.

    Cached only for a history that says whose it is (`cache_scope`, set by
    `valuation.TradeHistory`) and only when no fee had to be priced at a
    *current* price, so the cached part depends on trades and stored historical
    prices alone. Decimals and datetimes are stored as their exact strings.
    """
    scope = getattr(trades, "cache_scope", None)
    if scope is None or not hasattr(converter, "current_price_fallbacks"):
        return _compute_trade_flows(trades, converter)

    user_id, asset_id = scope
    key = user_key(user_id, "irr_flows1", asset_id if asset_id is not None else "all")
    cached = cache_get(key)
    if isinstance(cached, dict):
        try:
            return (
                [(datetime.fromisoformat(moment), Decimal(amount)) for moment, amount in cached["flows"]],
                {int(asset): Decimal(quantity) for asset, quantity in cached["ledger"]},
                {int(asset) for asset in cached["oversold"]},
            )
        except (KeyError, TypeError, ValueError, ArithmeticError) as e:
            logger.warning("ignoring malformed cached cash flows: %s", e)

    fallbacks_before = converter.current_price_fallbacks
    flows, ledger, oversold = _compute_trade_flows(trades, converter)
    if converter.current_price_fallbacks == fallbacks_before:
        cache_set(
            key,
            {
                "flows": [[moment.isoformat(), str(amount)] for moment, amount in flows],
                "ledger": [[asset, str(quantity)] for asset, quantity in ledger.items()],
                "oversold": sorted(oversold),
            },
            TRADE_FLOWS_TTL_SECONDS,
        )
    return flows, ledger, oversold


def portfolio_growth(trades, positions, converter, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Growth-rate block for the KPI endpoint, per the model in the module docstring.

    `trades` is the user's full history in execution order, `positions` their
    current holdings (`valuation.Position`), `converter` a `QuoteConverter`.
    """
    now = _naive_utc(now or datetime.utcnow())

    flows, ledger, oversold = _trade_flows(trades, converter)

    if not flows:
        return _empty_result("No trades against a USD stablecoin are recorded, so there is no growth rate yet.")

    if oversold:
        names = ", ".join(sorted(converter.symbol(a) for a in oversold))
        return _empty_result(
            f"Recorded sells exceed recorded buys for {names}, so the trade history "
            "does not explain what was invested. Import the full history to see a growth rate."
        )

    held = {
        p.asset_id: p for p in positions if p.symbol not in USD_QUOTE_ASSETS and p.quantity > 0
    }
    mismatched = []
    for asset_id in set(ledger) | set(held):
        symbol = converter.symbol(asset_id)
        if symbol in USD_QUOTE_ASSETS:
            continue
        ledger_qty = ledger.get(asset_id, ZERO)
        held_qty = held[asset_id].quantity if asset_id in held else ZERO
        slack = LEDGER_DUST + max(abs(ledger_qty), held_qty) * LEDGER_TOLERANCE
        if abs(ledger_qty - held_qty) > slack:
            mismatched.append(symbol)
    if mismatched:
        return _empty_result(
            "Recorded trades do not account for the current holdings of "
            f"{', '.join(sorted(mismatched))} (deposits, withdrawals or missing history), "
            "so a growth rate would be misleading."
        )

    terminal = ZERO
    unpriced = []
    for asset_id, quantity in ledger.items():
        if quantity <= LEDGER_DUST or asset_id not in held:
            continue
        price = held[asset_id].price
        if price is None:
            unpriced.append(held[asset_id].symbol)
            continue
        terminal += quantity * price
    if unpriced:
        return _empty_result(
            f"No current price for {', '.join(sorted(unpriced))}, so the portfolio's "
            "current value, and with it the growth rate, is unknown."
        )

    outflow = sum((-amount for _, amount in flows if amount < 0), ZERO)
    inflow = sum((amount for _, amount in flows if amount > 0), ZERO)
    first = min(moment for moment, _ in flows)
    period_days = max((now - first).days, 0)

    result = _empty_result(None)
    result["period_days"] = period_days
    if outflow > 0:
        result["period_return_percent"] = (
            (terminal + inflow - outflow) / outflow * 100
        ).quantize(PERCENT_QUANTUM)

    if period_days < MIN_ANNUALIZE_DAYS:
        result["note"] = (
            f"Only {period_days} day(s) of trading history; a growth rate is annualized "
            f"once there are at least {MIN_ANNUALIZE_DAYS} days. See period_return_percent "
            "for the return so far."
        )
        return result

    cashflows = [(moment, float(amount)) for moment, amount in flows]
    if terminal > 0:
        cashflows.append((now, float(terminal)))
    rate, reason = solve_xirr(cashflows)
    if rate is None:
        result["note"] = _SOLVER_NOTES.get(reason, _SOLVER_NOTES["solver_failed"])
        return result

    result["irr_percent"] = Decimal(str(round(rate * 100, 4)))
    return result
