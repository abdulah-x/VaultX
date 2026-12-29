"""
Advanced P&L Calculation Service
Real-time profit/loss calculation with detailed analytics

Positions, realized totals and percentage bases come from
`services/analytics/valuation.py`, the same source pnl.py and portfolio.py use,
so `pnl_summary` here agrees with them. Headline P&L figures are all-time; the
`days` window scopes the *activity* figures (period realized P&L, trade counts,
volume, fees, the daily series). `total_invested_capital` is the money the user
put in; with a symbol filter, what was spent on that asset.
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from typing import Dict, Any, List, Optional
from decimal import Decimal
from datetime import datetime, timedelta
import logging

from core.dependencies import get_db, get_current_active_user
from core.decimal_utils import ZERO, percent, stringify_decimals
from database.models import User, Trade
from services.analytics.symbols import USD_QUOTE_ASSETS, resolve_symbol
from services.analytics.trade_stats import fee_breakdown
from services.analytics.valuation import (
    TRANSFER_DEPOSIT,
    AccountPnL,
    commission_prices,
    load_account_pnl,
    merged_events,
    realized_totals,
    transfer_quantity,
    unpriced_fields,
    usd_volume,
)
from api.portfolio import CACHED_DAY_WINDOWS, JsonPayload, json_response, user_payload

router = APIRouter()
logger = logging.getLogger(__name__)

# `days=0` asks for the whole history.
ALL_HISTORY = 0
DAYS_DESCRIPTION = "Analysis period in days; 0 = all history"

# Matches no asset: a symbol filter naming an unknown asset selects nothing.
_NO_ASSET_ID = -1


class AdvancedPnLCalculator:
    """Advanced P&L calculation with real-time data"""

    def calculate_comprehensive_pnl(
        self,
        user_id: int,
        db: Session,
        symbol: Optional[str] = None,
        days: int = 30
    ) -> Dict[str, Any]:
        """
        Calculate comprehensive P&L with multiple methodologies
        """
        resolved = resolve_symbol(db, symbol) if symbol else None
        asset_id = None
        if resolved is not None:
            # A pair resolves to its base asset: holdings and every pair of it.
            asset_id = resolved.asset.id if resolved.asset else _NO_ASSET_ID

        # Always the full history: positions and average cost depend on trades
        # that predate the reporting window.
        account = load_account_pnl(db, user_id, asset_id=asset_id)

        window_start = None if days == ALL_HISTORY else datetime.utcnow() - timedelta(days=days)
        period_trades = [
            t for t in account.trades if window_start is None or t.executed_at >= window_start
        ]

        pnl_results = {
            "portfolio_based": self._calculate_portfolio_pnl(account),
            "trade_based": self._calculate_trade_based_pnl(account, window_start),
            "realized_vs_unrealized": self._calculate_realized_unrealized_pnl(account, period_trades),
            "time_series": self._calculate_time_series_pnl(period_trades),
            "performance_metrics": self._calculate_performance_metrics(db, account, period_trades),
        }

        has_data = bool(account.positions or account.trades)
        return stringify_decimals({
            "success": True,
            "message": None if has_data else "No portfolio or trade data found",
            "pnl_summary": self._create_pnl_summary(account, pnl_results, has_data),
            "detailed_pnl": pnl_results,
            "calculation_time": datetime.utcnow().isoformat(),
            "period_days": days,
            "all_history": days == ALL_HISTORY,
            "symbol_filter": resolved.base if resolved else None
        })

    def _calculate_portfolio_pnl(self, account: AccountPnL) -> Dict[str, Any]:
        """Calculate P&L based on current portfolio holdings"""
        totals = account.totals
        assets = [
            {
                "asset": p.symbol,
                "quantity": p.quantity,
                "average_price": p.average_cost,
                "current_price": p.price,
                "price_available": p.price_available,
                "price_source": p.price_source,
                "cost_basis_estimated": p.basis_estimated,
                "invested_value": p.cost_basis,
                "current_value": p.value,
                "pnl": p.unrealized,
                "pnl_percentage": p.unrealized_pct,
            }
            for p in account.positions
        ]

        return {
            "total_current_value": totals.total_value,
            "total_invested": totals.cost_basis,
            "unrealized_pnl": totals.unrealized,
            "unrealized_pnl_percentage": totals.unrealized_pct,
            "realized_pnl": account.realized.total,
            "total_pnl": account.total_pnl,
            "total_pnl_percentage": account.total_pnl_pct,
            **unpriced_fields(totals),
            "assets": assets
        }

    def _calculate_trade_based_pnl(
        self, account: AccountPnL, window_start: Optional[datetime]
    ) -> Dict[str, Any]:
        """Calculate P&L by replaying trades (moving-average cost method).

        This tracks a running average cost per base asset in USD, not FIFO
        lot-matching -- consistent with Holding.average_cost_usd elsewhere in
        the schema, which is itself an average, not a queue of lots.

        The replay always starts from the first trade, so a SELL inside the
        window is matched against buys that predate it; `period_*` fields then
        report only what happened inside the window. A trade whose quote asset
        has no USD price at the time (services/analytics/historic_prices.py)
        cannot be costed: it is counted in `non_usd_trades_excluded`, books no
        P&L, and only takes what it spent or sold out of the tracked position.

        Fees follow `trade_import.replay_realized_pnl` exactly: none changes
        the P&L of its own trade. A fee in the base asset or in the quote coin
        of a pair not quoted in dollars changes how much of that coin is left,
        a fee in a third coin leaves that coin's tracked position at its
        average cost.

        USD stablecoins are cash, by the rule in that same docstring: a
        position tracked in quantity at a fixed cost of 1 USD a unit, moved by
        the stablecoin leg of a dollar pair, by stablecoin fees and by
        stablecoin transfers, never below zero and never realizing anything,
        except that selling a stablecoin as the BASE of a pair (USDTTRY)
        realizes proceeds minus 1 USD a unit on the whole quantity. When the
        analysis is filtered to one asset only that asset's trades are
        replayed, so the cash legs of other assets' trades are not followed.

        Completed deposits and withdrawals are part of the same replay, by the
        rule in `services/analytics/valuation.py`: a deposit is acquired at
        its USD value at the time, a withdrawal takes its amount plus its fee
        out at average cost with no P&L. A deposit whose USD value is unknown
        cannot be costed and is left out (and counted), like such a trade.
        """
        converter = account.converter
        state: Dict[int, Dict[str, Any]] = {}
        excluded = 0
        transfers_counted = 0
        deposits_excluded = 0

        tracked: Dict[str, Dict[str, Any]] = {}  # the same entries, by symbol
        one = Decimal("1")
        # A history filtered to one asset holds only that asset's trades: the
        # cash legs it shows are a fraction of the cash that moved.
        scope = getattr(account.trades, "cache_scope", None)
        follow_cash = scope is None or scope[1] is None

        def entry(asset_id: int) -> Dict[str, Any]:
            s = state.get(asset_id)
            if s is None:
                symbol = converter.symbol(asset_id)
                s = state[asset_id] = {
                    "position": ZERO,
                    # Cash costs 1 USD a unit, always.
                    "average_cost": one if symbol in USD_QUOTE_ASSETS else ZERO,
                    "realized_pnl": ZERO, "period_realized_pnl": ZERO,
                    "period_bought": ZERO, "period_sold": ZERO,
                    "period_trade_count": 0, "trade_count": 0,
                    "unmatched_sell_quantity": ZERO,
                }
                tracked[symbol] = s
            return s

        def cash_in(s: Dict[str, Any], received: Decimal) -> None:
            if received > 0:
                s["position"] += received

        def acquire(s: Dict[str, Any], received: Decimal, cost_usd: Decimal) -> None:
            if received <= 0:
                return
            held_cost = s["position"] * s["average_cost"]
            s["position"] += received
            s["average_cost"] = (held_cost + cost_usd) / s["position"]

        def remove(s: Dict[str, Any], quantity: Decimal) -> None:
            """Take quantity out at its average cost: no P&L is booked."""
            s["position"] = max(s["position"] - quantity, ZERO)

        for is_transfer, trade in merged_events(account.trades, account.transfers):
            if is_transfer:
                transfer = trade
                moved = transfer_quantity(transfer.direction, transfer.amount, transfer.fee)
                if moved <= 0:
                    continue
                if converter.symbol(transfer.asset_id) in USD_QUOTE_ASSETS:
                    # Cash in or out, at 1 USD a unit.
                    if transfer.direction == TRANSFER_DEPOSIT:
                        cash_in(entry(transfer.asset_id), moved)
                    else:
                        remove(entry(transfer.asset_id), moved)
                    transfers_counted += 1
                    continue
                if transfer.direction == TRANSFER_DEPOSIT:
                    cost_usd = converter.transfer_usd(transfer)
                    if cost_usd is None:
                        deposits_excluded += 1
                        continue
                    acquire(entry(transfer.asset_id), moved, cost_usd)
                else:
                    remove(entry(transfer.asset_id), moved)
                transfers_counted += 1
                continue

            # Which coin the fee was charged in decides what it moves.
            commission = getattr(trade, "commission", None) or ZERO
            fee_asset = getattr(trade, "commission_asset", None)
            quote_id = trade.quote_asset_id
            quote_symbol = converter.symbol(quote_id) if quote_id is not None else None
            base_fee = quote_fee = ZERO
            base_symbol = converter.symbol(trade.base_asset_id)
            base_is_cash = base_symbol in USD_QUOTE_ASSETS
            quote_is_cash = quote_symbol in USD_QUOTE_ASSETS
            if commission > 0 and fee_asset:
                if fee_asset == base_symbol:
                    base_fee = commission
                elif fee_asset in USD_QUOTE_ASSETS:
                    # Cash that left, as far as any is tracked.
                    if follow_cash and fee_asset in tracked:
                        remove(tracked[fee_asset], commission)
                elif fee_asset == quote_symbol:
                    quote_fee = commission
                elif fee_asset in tracked:
                    # A third coin: gone at its average cost, priced or not.
                    remove(tracked[fee_asset], commission)

            price = converter.price_usd(trade)
            if price is None or trade.quantity is None:
                excluded += 1
                # Not valued, but it still happened. What left the account
                # leaves the replay too, at average cost and with no P&L, as
                # in trade_import.replay_realized_pnl: otherwise a later sale
                # would be matched against coins that were already gone. What
                # arrived has no known cost and is not tracked.
                if trade.quantity is not None:
                    if trade.side == "BUY":
                        if base_is_cash:
                            # Cash costs 1 USD a unit whatever was paid for it.
                            cash_in(entry(trade.base_asset_id), trade.quantity - base_fee)
                        spent = state.get(trade.quote_asset_id)
                        if spent is not None:
                            remove(spent, (trade.quote_quantity or ZERO) + quote_fee)
                    else:
                        sold = state.get(trade.base_asset_id)
                        if sold is not None:
                            remove(sold, trade.quantity + base_fee)
                continue

            s = entry(trade.base_asset_id)
            in_period = window_start is None or trade.executed_at >= window_start
            quantity = trade.quantity
            # The dollar value of the trade is its recorded quote amount (what
            # the replay uses); price x quantity only when that is missing.
            value_usd = converter.quote_usd(trade)
            if value_usd is None:
                value_usd = quantity * price
            elif quantity > 0:
                price = value_usd / quantity
            # The same rules as trade_import.replay_realized_pnl, so this
            # section cannot disagree with the recorded realized P&L:
            # a fee charged in the traded asset changes how much of it is
            # held, and on a pair not quoted in dollars the quote asset moves
            # too (buying ETH with BTC spends BTC; selling ETH for BTC
            # acquires BTC at its dollar value). No P&L is booked on that leg.
            # A fee in that quote coin leaves that many fewer of them.
            quote_moves = quote_id is not None and quote_symbol not in USD_QUOTE_ASSETS
            quote_quantity = trade.quote_quantity
            if quote_quantity is None and trade.price is not None:
                quote_quantity = quantity * trade.price

            s["trade_count"] += 1
            if in_period:
                s["period_trade_count"] += 1

            if trade.side == "BUY":
                if base_is_cash:
                    cash_in(s, quantity - base_fee)
                else:
                    acquire(s, quantity - base_fee, value_usd)
                if in_period:
                    s["period_bought"] += value_usd
                if quote_moves and (quote_quantity or quote_fee):
                    remove(entry(quote_id), (quote_quantity or ZERO) + quote_fee)
                elif follow_cash and quote_is_cash and quote_symbol in tracked and quote_quantity:
                    # Cash never seen arriving has no entry and gets none.
                    remove(tracked[quote_symbol], quote_quantity)
            elif base_is_cash:
                # A stablecoin sold as the base: its cost is 1 USD a unit by
                # definition, so the whole sale is matched.
                gain = value_usd - quantity * one
                remove(s, quantity + base_fee)
                s["realized_pnl"] += gain
                if in_period:
                    s["period_realized_pnl"] += gain
                    s["period_sold"] += value_usd
                if quote_moves and quote_quantity:
                    acquire(entry(quote_id), quote_quantity - quote_fee, value_usd)
                elif follow_cash and quote_is_cash and quote_id is not None and quote_quantity:
                    cash_in(entry(quote_id), quote_quantity)
            else:  # SELL
                # Only the quantity matched against the tracked position
                # realizes P&L; the rest was never bought in this history.
                matched = min(quantity, s["position"])
                gain = matched * (price - s["average_cost"])
                s["position"] -= matched
                s["realized_pnl"] += gain
                s["unmatched_sell_quantity"] += quantity - matched
                if base_fee > 0:
                    remove(s, base_fee)
                if in_period:
                    s["period_realized_pnl"] += gain
                    s["period_sold"] += matched * price
                if quote_moves and quote_quantity:
                    acquire(entry(quote_id), quote_quantity - quote_fee, value_usd)
                elif follow_cash and quote_is_cash and quote_id is not None and quote_quantity:
                    cash_in(entry(quote_id), quote_quantity)

        price_by_asset = {p.asset_id: p.price for p in account.positions}
        assets = []
        realized = period_realized = unrealized = ZERO
        unpriced: List[str] = []

        for asset_id, s in state.items():
            symbol = converter.symbol(asset_id)
            current_price = price_by_asset.get(asset_id)
            if current_price is None and asset_id not in price_by_asset:
                current_price = converter.current_price(asset_id)
            if current_price is None and symbol in USD_QUOTE_ASSETS:
                current_price = one  # the last step of the price precedence

            if s["position"] == 0:
                asset_unrealized = ZERO
            elif current_price is None:
                asset_unrealized = None
                unpriced.append(symbol)
            else:
                asset_unrealized = s["position"] * (current_price - s["average_cost"])

            assets.append({
                "symbol": symbol,
                "current_position": s["position"],
                "average_cost": s["average_cost"],
                "current_price": current_price,
                "price_available": current_price is not None,
                "realized_pnl": s["realized_pnl"],
                "period_realized_pnl": s["period_realized_pnl"],
                "unrealized_pnl": asset_unrealized,
                "total_pnl": (
                    s["realized_pnl"] + asset_unrealized if asset_unrealized is not None else None
                ),
                "total_bought": s["period_bought"],
                "total_sold": s["period_sold"],
                "trade_count": s["period_trade_count"],
                "unmatched_sell_quantity": s["unmatched_sell_quantity"],
            })
            realized += s["realized_pnl"]
            period_realized += s["period_realized_pnl"]
            unrealized += asset_unrealized or ZERO

        return {
            "realized_pnl": realized,
            "period_realized_pnl": period_realized,
            "unrealized_pnl": unrealized,
            "total_pnl": realized + unrealized,
            "unpriced_assets": sorted(unpriced),
            "non_usd_trades_excluded": excluded,
            "transfers_counted": transfers_counted,
            "deposits_without_usd_value": deposits_excluded,
            "assets": sorted(assets, key=lambda a: a["symbol"]),
        }

    def _calculate_realized_unrealized_pnl(
        self, account: AccountPnL, period_trades: List[Trade]
    ) -> Dict[str, Any]:
        """Separate realized vs unrealized P&L.

        Realized P&L comes straight from Trade.realized_pnl_usd, which is
        computed via a moving-average-cost replay whenever the history changes
        (trade_import.py::recompute_realized_pnl).
        """
        realized = account.realized.total
        unrealized = account.totals.unrealized
        total = realized + unrealized

        return {
            "realized_pnl": realized,
            "period_realized_pnl": realized_totals(period_trades).total,
            "unrealized_pnl": unrealized,
            "total_pnl": total,
            "realized_percentage": (realized / total * 100) if total != 0 else ZERO,
            "unknown_realized_trades": account.realized.unknown_realized_trades,
        }

    def _calculate_time_series_pnl(self, period_trades: List[Trade]) -> Dict[str, Any]:
        """Realized P&L per day inside the window, from actual trade.realized_pnl_usd"""
        daily_pnl: Dict[str, Decimal] = {}
        for trade in period_trades:
            if trade.realized_pnl_usd is None:
                continue
            date_key = trade.executed_at.strftime('%Y-%m-%d')
            daily_pnl[date_key] = daily_pnl.get(date_key, ZERO) + trade.realized_pnl_usd

        return {
            "daily_pnl": dict(sorted(daily_pnl.items())),
            "cumulative_pnl": sum(daily_pnl.values(), ZERO),
            "trading_days": len(daily_pnl)
        }

    def _calculate_performance_metrics(
        self, db: Session, account: AccountPnL, period_trades: List[Trade]
    ) -> Dict[str, Any]:
        """Trading-activity metrics for the window"""
        total_trades = len(period_trades)
        volume = usd_volume(period_trades, account.converter)
        fees = fee_breakdown(period_trades, commission_prices(db, period_trades))

        if period_trades:
            first_trade = min(t.executed_at for t in period_trades)
            last_trade = max(t.executed_at for t in period_trades)
            trading_period = (last_trade - first_trade).days + 1
            avg_trades_per_day = (Decimal(total_trades) / trading_period).quantize(Decimal("0.01"))
        else:
            trading_period = 0
            avg_trades_per_day = Decimal("0.00")

        return {
            "total_trades": total_trades,
            "buy_trades": len([t for t in period_trades if t.side == "BUY"]),
            "sell_trades": len([t for t in period_trades if t.side == "SELL"]),
            "total_volume": volume.total_usd,
            "non_usd_trades_excluded": volume.non_usd_trades_excluded,
            "total_fees": fees["total_usd"],
            "fees_unpriced_assets": fees["unpriced_assets"],
            "trading_period_days": trading_period,
            "avg_trades_per_day": avg_trades_per_day,
            "current_portfolio_value": account.totals.total_value,
            "fee_percentage": percent(fees["total_usd"], volume.total_usd)
        }

    def _create_pnl_summary(
        self, account: AccountPnL, pnl_results: Dict[str, Any], has_data: bool
    ) -> Dict[str, Any]:
        """Create a comprehensive P&L summary"""
        totals = account.totals
        performance = pnl_results["performance_metrics"]
        total_pnl_pct = account.total_pnl_pct

        return {
            "total_portfolio_value": totals.total_value,
            "total_invested": totals.cost_basis,
            "total_invested_capital": account.invested_capital,
            "total_spent_on_coins": account.spent_on_coins,
            "realized_pnl": account.realized.total,
            "period_realized_pnl": pnl_results["realized_vs_unrealized"]["period_realized_pnl"],
            "unrealized_pnl": totals.unrealized,
            "unrealized_pnl_percentage": totals.unrealized_pct,
            "total_pnl": account.total_pnl,
            "total_pnl_percentage": total_pnl_pct,
            "asset_count": totals.asset_count,
            "total_trades": performance["total_trades"],
            "total_volume": performance["total_volume"],
            "total_fees": performance["total_fees"],
            "unknown_realized_trades": account.realized.unknown_realized_trades,
            "non_usd_trades_excluded": account.capital.non_usd_trades_excluded,
            **unpriced_fields(totals),
            "performance_rating": self._get_performance_rating(total_pnl_pct) if has_data else None
        }

    def _get_performance_rating(self, pnl_percentage: Decimal) -> str:
        """Get performance rating based on P&L percentage"""
        if pnl_percentage >= 50:
            return "🚀 Excellent"
        elif pnl_percentage >= 20:
            return "📈 Very Good"
        elif pnl_percentage >= 10:
            return "✅ Good"
        elif pnl_percentage >= 0:
            return "🔄 Break Even"
        elif pnl_percentage >= -10:
            return "⚠️ Minor Loss"
        elif pnl_percentage >= -25:
            return "📉 Moderate Loss"
        else:
            return "🔴 Significant Loss"

# Global P&L calculator instance
pnl_calculator = AdvancedPnLCalculator()


def _comprehensive_payload(db: Session, user_id: int, symbol: Optional[str], days: int) -> JsonPayload:
    """The serialized /pnl/comprehensive body, cached briefly per user.

    /pnl/advanced-summary and /pnl/performance are subsets of it, so a
    dashboard that asks for all three replays the trade history once.

    Cached for the unfiltered analysis over a common window only (`days` runs
    to 3650 and `symbol` is free text: a key per combination would be
    unbounded); anything else is computed for the request and not stored.
    """
    return user_payload(
        db, user_id, "pnl_comprehensive", (days,),
        lambda: pnl_calculator.calculate_comprehensive_pnl(user_id, db, symbol, days),
        cacheable=not symbol and days in CACHED_DAY_WINDOWS,
    )


# Plain `def` handlers: the calculation blocks on the database and on Python
# aggregation, so FastAPI runs them in its threadpool, off the event loop.
@router.get("/pnl/comprehensive", response_model=Dict[str, Any])
def get_comprehensive_pnl(
    symbol: Optional[str] = Query(None, description="Filter by asset or trading pair (BTC or BTCUSDT)"),
    days: int = Query(30, ge=0, le=3650, description=DAYS_DESCRIPTION),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get comprehensive P&L analysis with multiple calculation methods
    """
    return json_response(_comprehensive_payload(db, current_user.id, symbol, days))

@router.get("/pnl/advanced-summary", response_model=Dict[str, Any])
def get_advanced_pnl_summary(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get quick advanced P&L summary for dashboard
    """
    result = _comprehensive_payload(db, current_user.id, None, 30).data

    return json_response({
        "success": True,
        "summary": result["pnl_summary"],
        "period_days": result["period_days"],
        "last_updated": datetime.utcnow().isoformat()
    })

@router.get("/pnl/performance", response_model=Dict[str, Any])
def get_performance_analytics(
    days: int = Query(30, ge=0, le=3650, description=DAYS_DESCRIPTION),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get detailed performance analytics and metrics
    """
    result = _comprehensive_payload(db, current_user.id, None, days).data

    return json_response({
        "success": True,
        "performance_metrics": result["detailed_pnl"]["performance_metrics"],
        "time_series": result["detailed_pnl"]["time_series"],
        "period_days": days,
        "all_history": days == ALL_HISTORY
    })
