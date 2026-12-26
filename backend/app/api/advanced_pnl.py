"""
Advanced P&L Calculation Service
Real-time profit/loss calculation with detailed analytics

Positions, realized totals and percentage bases come from
`services/analytics/valuation.py`, the same source pnl.py and portfolio.py use,
so `pnl_summary` here agrees with them. Headline P&L figures are all-time; the
`days` window scopes the *activity* figures (period realized P&L, trade counts,
volume, fees, the daily series).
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
from services.analytics.symbols import resolve_symbol
from services.analytics.trade_stats import fee_breakdown
from services.analytics.valuation import (
    AccountPnL,
    commission_prices,
    load_account_pnl,
    realized_totals,
    unpriced_fields,
    usd_volume,
)
from api.portfolio import json_response, symbol_key, user_payload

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
        has no USD price cannot be costed and is left out (and counted).
        """
        converter = account.converter
        state: Dict[int, Dict[str, Any]] = {}
        excluded = 0

        for trade in account.trades:
            price = converter.price_usd(trade)
            if price is None or trade.quantity is None:
                excluded += 1
                continue

            s = state.setdefault(trade.base_asset_id, {
                "position": ZERO, "average_cost": ZERO,
                "realized_pnl": ZERO, "period_realized_pnl": ZERO,
                "period_bought": ZERO, "period_sold": ZERO,
                "period_trade_count": 0, "trade_count": 0,
                "unmatched_sell_quantity": ZERO,
            })
            in_period = window_start is None or trade.executed_at >= window_start
            quantity = trade.quantity
            s["trade_count"] += 1
            if in_period:
                s["period_trade_count"] += 1

            if trade.side == "BUY":
                held_cost = s["position"] * s["average_cost"]
                s["position"] += quantity
                if s["position"] > 0:
                    s["average_cost"] = (held_cost + quantity * price) / s["position"]
                if in_period:
                    s["period_bought"] += quantity * price
            else:  # SELL
                # Only the quantity matched against the tracked position
                # realizes P&L; the rest was never bought in this history.
                matched = min(quantity, s["position"])
                gain = matched * (price - s["average_cost"])
                s["position"] -= matched
                s["realized_pnl"] += gain
                s["unmatched_sell_quantity"] += quantity - matched
                if in_period:
                    s["period_realized_pnl"] += gain
                    s["period_sold"] += matched * price

        price_by_asset = {p.asset_id: p.price for p in account.positions}
        assets = []
        realized = period_realized = unrealized = ZERO
        unpriced: List[str] = []

        for asset_id, s in state.items():
            symbol = converter.symbol(asset_id)
            current_price = price_by_asset.get(asset_id)
            if current_price is None and asset_id not in price_by_asset:
                current_price = converter.current_price(asset_id)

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
            "assets": sorted(assets, key=lambda a: a["symbol"]),
        }

    def _calculate_realized_unrealized_pnl(
        self, account: AccountPnL, period_trades: List[Trade]
    ) -> Dict[str, Any]:
        """Separate realized vs unrealized P&L.

        Realized P&L comes straight from Trade.realized_pnl_usd, which is
        computed via a moving-average-cost replay at trade time
        (trade_import.py::recompute_realized_pnl / orders.py::_record_fill).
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


def _comprehensive_payload(db: Session, user_id: int, symbol: Optional[str], days: int) -> Dict[str, Any]:
    """The serialized /pnl/comprehensive body, cached briefly per user.

    /pnl/advanced-summary and /pnl/performance are subsets of it, so a
    dashboard that asks for all three replays the trade history once.
    """
    return user_payload(
        db, user_id, "pnl_comprehensive", (days, symbol_key(symbol)),
        lambda: pnl_calculator.calculate_comprehensive_pnl(user_id, db, symbol, days),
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
    result = _comprehensive_payload(db, current_user.id, None, 30)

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
    result = _comprehensive_payload(db, current_user.id, None, days)

    return json_response({
        "success": True,
        "performance_metrics": result["detailed_pnl"]["performance_metrics"],
        "time_series": result["detailed_pnl"]["time_series"],
        "period_days": days,
        "all_history": days == ALL_HISTORY
    })
