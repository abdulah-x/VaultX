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
    * Fees are money that left, so the rate is net of every fee, each counted
      exactly once:
        - a fee in a USD stablecoin is cash: it adds to what a buy cost and
          comes off what a sale returned;
        - a fee in the trade's own base or quote asset reduces that leg's
          ledger quantity (the coins never arrived, or left with the trade);
        - a fee in a third asset (BNB on a BTCUSDT trade) is taken out of that
          asset's ledger position as far as the ledger holds it. No cash flow
          is booked for that part: the money left when those coins were
          bought or deposited, and they no longer count in the terminal
          value. Booking their USD value as well would count the fee twice.
          Whatever part the ledger does not hold was brought in from outside
          the recorded history and spent at once: a cash outflow at the
          asset's USD price at that moment;
        - a withdrawal's fee leaves the ledger with the withdrawal and is
          nobody's inflow.
      A fee that cannot be valued (the part paid from outside the ledger in an
      asset with no USD price at that time, or a fee recorded without its
      asset) leaves the rate unknown; it is never dropped.
    * Transfers (completed deposits and withdrawals of non-stablecoin assets)
      cross the same boundary the stablecoin legs do, in kind instead of in
      cash. A deposit is a contribution: the ledger gains its amount and its
      USD value at that time is an outflow (money put in). A withdrawal is a
      distribution: the ledger loses amount + fee, and the USD value of the
      amount at that time is an inflow (money taken out); the fee is simply
      lost, as a fee paid in the traded asset is. Both are valued at the
      market price of the day, never at cost. Transfers of USD stablecoins are
      ignored: stablecoins are the cash side, which this model never holds, so
      a USDT deposit is counted when (and only when) a trade spends it.
      Counting it at the deposit as well would put the same money in twice.
    * Trades and transfers are replayed in one time-ordered stream
      (`valuation.merged_events`).
    * Terminal value is the ledger quantity of each non-stablecoin asset at its
      current price, as one final inflow dated now.

    The model only holds when the recorded trades and transfers explain the
    holdings and every amount in it is known. There is no honest rate, and the
    result is null with a note naming the assets concerned (never a figure
    built on the part that could be valued), when:

    * the ledger ever goes negative (coins sold or withdrawn that were never
      bought or deposited);
    * the ledger ends away from the actual holding (unrecorded deposits or
      withdrawals, an incomplete import). Fees taken out of the ledger in a
      trade's quote asset or in a third asset widen the allowed difference
      upwards by exactly their amount, for a holding written before those
      fees were taken out of holdings. Every current writer takes them out,
      and its holding equals the ledger: a synced balance, a holding rebuilt
      from the trade list (`api/trade_import.replay_realized_pnl`) and a
      live order fill (`api/orders._record_fill`, which applies that same
      replay to the holdings it touches). What the allowance still explains
      is older data only: a ledger-mode holding rebuilt before the replay
      deducted these fees keeps them until that account's next ledger write,
      and an order filled before `_record_fill` moved the fee coin keeps
      them until that account's next balance sync;
    * a transfer has no known USD value;
    * a fee cannot be valued (see above);
    * a held asset has no current price, so the terminal value is unknown.

    A `None` from the converter (`asset_usd_price`, `transfer_usd`) always
    means "unknown" here, never zero.
"""
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

from core.cache import cache_get, cache_set, single_flight
from core.decimal_utils import ZERO, PERCENT_QUANTUM
from services.analytics.symbols import USD_QUOTE_ASSETS
from services.analytics.valuation import (
    TRANSFER_DEPOSIT, UNSETTLED_TTL_SECONDS, merged_events, transfer_quantity,
)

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
# assets) is cached per user for this long, or for `UNSETTLED_TTL_SECONDS` when
# a price in it can still change by itself; see `_trade_flows`.
TRADE_FLOWS_TTL_SECONDS = 300


# Named in the note when a fee was recorded with an amount but no asset.
UNKNOWN_FEE_ASSET = "an unrecorded asset"


@dataclass
class TradeFlows:
    """What the trades and transfers replay into (`_compute_trade_flows`)."""
    # Dated USD cash flows: money put in is negative, money taken out positive.
    flows: List[Tuple[datetime, Decimal]] = field(default_factory=list)
    # Quantity of each non-stablecoin asset the history leaves, by asset id.
    ledger: Dict[int, Decimal] = field(default_factory=dict)
    # Assets whose ledger went negative at some point.
    oversold: Set[int] = field(default_factory=set)
    # Assets with a transfer whose USD value is unknown.
    unvalued: Set[int] = field(default_factory=set)
    # Symbols of fee assets a fee could not be valued in.
    unpriced_fees: Set[str] = field(default_factory=set)
    # Fee quantity taken out of the ledger in a quote or third asset, by asset
    # id: what a holding written before holdings lost these fees may still carry.
    fee_spent: Dict[int, Decimal] = field(default_factory=dict)


def _compute_trade_flows(trades, converter, transfers=None) -> TradeFlows:
    """Replay the trades and transfers into dated USD cash flows and a
    per-asset ledger, per the model in the module docstring."""
    result = TradeFlows()
    ledger = result.ledger
    flows = result.flows
    peak: Dict[int, Decimal] = {}

    def move(asset_id: int, delta: Decimal) -> None:
        quantity = ledger.get(asset_id, ZERO) + delta
        ledger[asset_id] = quantity
        peak[asset_id] = max(peak.get(asset_id, ZERO), quantity)
        if quantity < -(LEDGER_DUST + peak[asset_id] * LEDGER_TOLERANCE):
            result.oversold.add(asset_id)

    def spend_fee(asset_id: int, quantity: Decimal) -> None:
        result.fee_spent[asset_id] = result.fee_spent.get(asset_id, ZERO) + quantity

    # A fee charged in a third asset is priced at the trade's moment when the
    # ledger cannot cover it: resolve all of those prices in one statement
    # instead of one query per trade. (Which fees the ledger covers is only
    # known during the replay, so this asks for every candidate.)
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

    for is_transfer, t in merged_events(trades, transfers):
        if is_transfer:
            if t.occurred_at is None or t.amount is None or t.amount <= 0:
                continue
            if converter.symbol(t.asset_id) in USD_QUOTE_ASSETS:
                continue  # cash: counted when a trade spends or produces it
            value = converter.transfer_usd(t)
            deposit = t.direction == TRANSFER_DEPOSIT
            moved = transfer_quantity(t.direction, t.amount, t.fee)
            move(t.asset_id, moved if deposit else -moved)
            if value is None:
                result.unvalued.add(t.asset_id)
            elif value != 0:
                flows.append((_naive_utc(t.occurred_at), -value if deposit else value))
            continue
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
        if commission > 0:
            if not fee_asset:
                # An amount without a currency cannot be valued at all.
                result.unpriced_fees.add(UNKNOWN_FEE_ASSET)
            elif fee_asset in USD_QUOTE_ASSETS:
                cash -= commission
            elif fee_asset == base_symbol:
                base_delta -= commission
            elif fee_asset == quote_symbol:
                quote_delta -= commission
                spend_fee(t.quote_asset_id, commission)
            else:
                fee_asset_id = converter.asset_id(fee_asset)
                # Paid out of what the ledger holds of that asset first: those
                # coins were already paid for, and stop counting as held.
                covered = ZERO
                if fee_asset_id:
                    covered = min(commission, max(ledger.get(fee_asset_id, ZERO), ZERO))
                    if covered > 0:
                        move(fee_asset_id, -covered)
                        spend_fee(fee_asset_id, covered)
                uncovered = commission - covered
                if uncovered > 0:
                    # The rest came from outside the recorded history and was
                    # spent here: money in and gone at once, at market value.
                    fee_price = (
                        converter.asset_usd_price(fee_asset_id, t.executed_at) if fee_asset_id else None
                    )
                    if fee_price is None:
                        result.unpriced_fees.add(fee_asset)
                    else:
                        cash -= uncovered * fee_price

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

    return result


def _trade_flows(trades, converter, transfers=None) -> TradeFlows:
    """`_compute_trade_flows`, cached per user when that is safe.

    Cached only for a history that can name its own cache key
    (`valuation.TradeHistory.cache_key`: whose trades these are and the data
    version they were read under), and only when no fee had to be priced at a
    *current* price, so the cached part depends on trades and stored historical
    prices alone. It is kept for `TRADE_FLOWS_TTL_SECONDS` when all of those
    prices are settled, briefly otherwise (the rule is at
    `valuation.UNSETTLED_TTL_SECONDS`). Concurrent requests compute it once.
    Decimals and datetimes are stored as their exact strings.
    Transfers are part of the cached result: a write to them bumps the same
    data version the key carries.

    The key comes from the history, never from `core.cache.user_key` here: that
    reads the user's data version as it is now, and a write that landed after
    the rows were loaded has bumped it. Keying these (older) flows by the new
    version would serve them as current until the entry expired.

    The key's name changes whenever the cached shape or its meaning does
    (`irr_flows3`: third-asset fees come out of the ledger, unvalued fees and
    the fee quantities are part of the result).
    """
    cache_key = getattr(trades, "cache_key", None)
    key = cache_key("irr_flows3") if callable(cache_key) else None
    if key is None or not hasattr(converter, "unsettled_prices"):
        return _compute_trade_flows(trades, converter, transfers)

    result = _restore_trade_flows(cache_get(key))
    if result is not None:
        return result
    with single_flight(key):
        result = _restore_trade_flows(cache_get(key))
        if result is not None:
            return result
        fallbacks, unsettled = converter.current_price_fallbacks, converter.unsettled_prices
        result = _compute_trade_flows(trades, converter, transfers)
        if converter.current_price_fallbacks == fallbacks:
            settled = converter.unsettled_prices == unsettled
            cache_set(
                key,
                {
                    "flows": [[moment.isoformat(), str(amount)] for moment, amount in result.flows],
                    "ledger": [[asset, str(quantity)] for asset, quantity in result.ledger.items()],
                    "oversold": sorted(result.oversold),
                    "unvalued": sorted(result.unvalued),
                    "unpriced_fees": sorted(result.unpriced_fees),
                    "fee_spent": [[asset, str(quantity)] for asset, quantity in result.fee_spent.items()],
                },
                TRADE_FLOWS_TTL_SECONDS if settled else UNSETTLED_TTL_SECONDS,
            )
        return result


def _restore_trade_flows(cached: Any) -> Optional[TradeFlows]:
    """The cached flows, or None when they are missing or malformed."""
    if not isinstance(cached, dict):
        return None
    try:
        return TradeFlows(
            flows=[(datetime.fromisoformat(moment), Decimal(amount)) for moment, amount in cached["flows"]],
            ledger={int(asset): Decimal(quantity) for asset, quantity in cached["ledger"]},
            oversold={int(asset) for asset in cached["oversold"]},
            unvalued={int(asset) for asset in cached["unvalued"]},
            unpriced_fees={str(symbol) for symbol in cached["unpriced_fees"]},
            fee_spent={int(asset): Decimal(quantity) for asset, quantity in cached["fee_spent"]},
        )
    except (KeyError, TypeError, ValueError, ArithmeticError) as e:
        logger.warning("ignoring malformed cached cash flows: %s", e)
        return None


def portfolio_growth(trades, positions, converter, now: Optional[datetime] = None,
                     transfers=None) -> Dict[str, Any]:
    """Growth-rate block for the KPI endpoint, per the model in the module docstring.

    `trades` is the user's full history in execution order, `positions` their
    current holdings (`valuation.Position`), `converter` a `QuoteConverter`,
    `transfers` their completed transfers (`valuation.load_transfer_events`).
    """
    now = _naive_utc(now or datetime.utcnow())

    replayed = _trade_flows(trades, converter, transfers)
    flows, ledger, oversold, unvalued = replayed.flows, replayed.ledger, replayed.oversold, replayed.unvalued

    if unvalued:
        names = ", ".join(sorted(converter.symbol(a) for a in unvalued))
        return _empty_result(
            f"A deposit or withdrawal of {names} has no known USD value, so what was put in "
            "or taken out is unknown. Set its USD value to see a growth rate."
        )

    if replayed.unpriced_fees:
        names = ", ".join(sorted(replayed.unpriced_fees))
        return _empty_result(
            f"A trading fee was paid in {names}, which has no known USD price at that time, so "
            "what the trades cost is unknown and there is no growth rate."
        )

    if not flows:
        return _empty_result(
            "No trades against a USD stablecoin and no deposits or withdrawals are recorded, "
            "so there is no growth rate yet."
        )

    if oversold:
        names = ", ".join(sorted(converter.symbol(a) for a in oversold))
        return _empty_result(
            f"Recorded sells and withdrawals exceed recorded buys and deposits for {names}, so the "
            "history does not explain what was invested. Import the full history to see a growth rate."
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
        # A holding written before holdings lost these fees may still carry
        # what this ledger took out of it in a quote or third asset (rebuilt
        # before the replay deducted them, or filled by an order before
        # `orders._record_fill` did; nothing written today does): anywhere in
        # between is explained.
        fees_out = replayed.fee_spent.get(asset_id, ZERO)
        if held_qty < ledger_qty - slack or held_qty > ledger_qty + fees_out + slack:
            mismatched.append(symbol)
    if mismatched:
        return _empty_result(
            "Recorded trades and transfers do not account for the current holdings of "
            f"{', '.join(sorted(mismatched))} (unrecorded deposits or withdrawals, or missing "
            "history), so a growth rate would be misleading."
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
