"""
Builds the "RAG" context for the portfolio advisor: the current user's own
holdings, realized P&L, and recent trades, read straight from stored DB
columns (no live Binance calls - fast, deterministic, no rate-limit risk).

Every query below is filtered by user_id, so it is structurally impossible
for one user's context to include another user's rows.
"""
from decimal import Decimal
from typing import List

from sqlalchemy.orm import Session

from database.models import Asset, Trade
from services.analytics import mpt
from services.analytics.valuation import load_positions, load_realized_totals, summarize_positions

RECENT_TRADES_LIMIT = 20


def _fmt(value) -> str:
    if value is None:
        return "unknown"
    return format(Decimal(str(value)).normalize(), "f")


def build_portfolio_context(db: Session, user_id: int) -> tuple[str, List[str]]:
    """Returns (context_text, referenced_symbols).

    Synchronous and CPU/DB-bound: call it through `run_in_threadpool` from an
    async handler.
    """
    positions = load_positions(db, user_id)

    if not positions:
        return (
            "The user currently has no holdings recorded in their portfolio.",
            [],
        )

    totals = summarize_positions(positions)
    realized_totals = load_realized_totals(db, user_id)
    symbols: List[str] = []
    lines = ["User's current holdings:"]

    for p in positions:
        symbols.append(p.symbol)
        realized = realized_totals.by_asset.get(p.asset_id, Decimal("0"))
        if p.is_priced:
            valuation = (
                f"current_price=${_fmt(p.price)}, current_value=${_fmt(p.value)}, "
                f"unrealized_pnl_pct={_fmt(p.unrealized_pct)}%"
            )
        else:
            valuation = "current_price=unknown (no price available; excluded from totals)"
        lines.append(
            f"- {p.symbol}: qty={_fmt(p.quantity)}, avg_buy_price=${_fmt(p.average_cost)}, "
            f"{valuation}, realized_pnl=${_fmt(realized)}"
        )

    lines.append(
        f"Portfolio total (priced holdings): value=${_fmt(totals.total_value)}, "
        f"cost_basis=${_fmt(totals.cost_basis)}, unrealized_pnl=${_fmt(totals.unrealized)}, "
        f"all_time_realized_pnl=${_fmt(realized_totals.total)}"
    )
    if totals.unpriced_assets:
        lines.append(
            f"Holdings without a price (not in the totals): {', '.join(totals.unpriced_assets)}, "
            f"cost_basis=${_fmt(totals.unpriced_cost_basis)}"
        )

    # Risk metrics (Phase 7): volatility per asset + a portfolio-level Sharpe
    # ratio, computed from real price history. If we don't have enough distinct
    # trading days yet, say so plainly rather than inventing numbers — same
    # "be honest about missing data" pattern as the zero-holdings case above.
    lines.append("\nRisk metrics:")
    returns_df = mpt.get_daily_returns(db, [p.asset_id for p in positions])
    if totals.total_value > 0:
        current_weights = {
            p.symbol: float(p.value / totals.total_value) for p in positions if p.is_priced
        }
    else:
        current_weights = {p.symbol: 1.0 / len(positions) for p in positions}
    stats = (
        mpt.portfolio_stats(returns_df, current_weights)
        if len(returns_df) >= mpt.MIN_TRADING_DAYS else None
    )
    if stats is None:
        lines.append(
            "- Not enough price history yet to compute volatility/Sharpe "
            "(need at least a couple of distinct trading days)."
        )
    else:
        lines.append(f"- Based on {len(returns_df)} days of price history.")
        if len(returns_df) < mpt.LOW_CONFIDENCE_DAYS:
            lines.append("- Low confidence: fewer than a month of daily returns.")
        for symbol, v in mpt.annualized_volatility(returns_df).items():
            lines.append(f"- {symbol}: annualized_volatility={v:.2%}")
        lines.append(
            f"- Portfolio (current allocation): expected_annual_return={stats['expected_annual_return']:.2%}, "
            f"annual_volatility={stats['annual_volatility']:.2%}, sharpe_ratio={stats['sharpe_ratio']:.2f}"
        )

    # Newest first: the tail of the history in (executed_at, id) order.
    recent_trades = (
        db.query(
            Trade.executed_at, Trade.side, Trade.quantity, Trade.symbol, Trade.price, Asset.symbol
        )
        .outerjoin(Asset, Trade.quote_asset_id == Asset.id)
        .filter(Trade.user_id == user_id)
        .order_by(Trade.executed_at.desc(), Trade.id.desc())
        .limit(RECENT_TRADES_LIMIT)
        .all()
    )
    if recent_trades:
        lines.append(f"\nMost recent trades (up to {RECENT_TRADES_LIMIT}):")
        for executed_at, side, quantity, symbol, price, quote in recent_trades:
            lines.append(
                f"- {executed_at.isoformat()}: {side} {_fmt(quantity)} "
                f"{symbol} @ {_fmt(price)} {quote or ''}"
            )
    else:
        lines.append("\nNo trade history recorded.")

    return "\n".join(lines), symbols
