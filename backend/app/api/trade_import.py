"""
Trade History Import Service
Import and process trade history from Binance
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from typing import Dict, Any, Callable, Iterable, List, Optional, Tuple
from decimal import Decimal
from datetime import datetime, timedelta, timezone
import logging
import os

from binance.exceptions import BinanceAPIException

from core.dependencies import get_db, get_current_active_user, require_not_guest
from core.errors import APIError, DatabaseError, ExternalAPIError, ValidationError
from core.audit import log_audit_event
from core.decimal_utils import stringify_decimals
from services.analytics.trade_stats import average_holding_times, fee_breakdown, win_rate
from database.models import User, Trade, Asset, CurrentPrice, Holding, PriceHistory
from services.binance.client import (
    BinanceCredentialsRejectedError,
    cached_symbol_info,
    get_user_connection,
    load_exchange_symbols,
    ms_from_utc,
    run_sync,
    utcnow_naive,
)
from services.binance.account import get_balances
from services.binance.trading import fetch_my_trades, format_trade
from api.portfolio_sync import get_or_create_asset

router = APIRouter()
logger = logging.getLogger(__name__)

# Quotes whose amounts are already US dollars (to stablecoin precision).
USD_QUOTE_ASSETS = ('USDT', 'USDC', 'BUSD', 'FDUSD', 'TUSD', 'DAI', 'USDP')

# Static fallback for splitting a pair when Binance's exchange info is not
# cached. Longest first, so a longer quote wins over a shorter one it ends with.
QUOTE_ASSETS = sorted(
    USD_QUOTE_ASSETS + (
        'BTC', 'ETH', 'BNB',
        'EUR', 'TRY', 'BRL', 'GBP', 'AUD', 'RUB', 'UAH', 'NGN', 'ZAR', 'PLN',
        'RON', 'ARS', 'JPY', 'MXN', 'CZK', 'COP', 'BIDR', 'IDRT', 'EURI', 'AEUR',
    ),
    key=lambda q: (-len(q), q),
)

# Trade.order_type is NOT NULL, and myTrades does not report the order type.
UNKNOWN_ORDER_TYPE = 'UNKNOWN'

MAX_IMPORT_SYMBOLS = int(os.getenv('TRADE_IMPORT_MAX_SYMBOLS', '100'))

# Binance codes that mean "stop calling": IP rate limit / ban.
_RATE_LIMIT_CODES = {-1003, -1015}


class SymbolSplitError(ValueError):
    """A trading pair whose base/quote assets cannot be determined."""


def split_symbol(symbol: str):
    """Split a trading pair like 'BTCUSDT' into ('BTC', 'USDT').

    Uses Binance's exchange info when it is cached in this process, otherwise
    the static QUOTE_ASSETS suffixes. Raises SymbolSplitError rather than
    guessing when neither resolves the pair.
    """
    symbol = (symbol or '').upper()
    info = cached_symbol_info(symbol)
    if info and info.get('base') and info.get('quote'):
        return info['base'], info['quote']
    for quote in QUOTE_ASSETS:
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return symbol[: -len(quote)], quote
    raise SymbolSplitError(f"Cannot determine base/quote assets for symbol '{symbol}'")


def realize_sell(position_qty: Decimal, position_cost_usd: Decimal,
                 sell_qty: Decimal, proceeds_usd: Optional[Decimal]) -> Tuple[Optional[Decimal], Decimal, Decimal]:
    """Moving-average-cost result of selling `sell_qty` out of a tracked position.

    Returns (realized_pnl_usd, covered_qty, cost_removed_usd). Only the part of
    the sale covered by tracked quantity has a known cost basis: the realized
    P&L is that part's share of the proceeds minus its cost, and is None when
    nothing is covered or the proceeds have no USD value. Shared by the live
    order path (orders.py) and the import replay so both book the same number.
    """
    if sell_qty <= 0:
        return None, Decimal('0'), Decimal('0')
    covered = min(sell_qty, position_qty) if position_qty > 0 else Decimal('0')
    if covered <= 0:
        return None, Decimal('0'), Decimal('0')
    cost_removed = position_cost_usd * covered / position_qty
    if proceeds_usd is None:
        return None, covered, cost_removed
    realized = proceeds_usd * covered / sell_qty - cost_removed
    return realized, covered, cost_removed


def replay_realized_pnl(trades: Iterable[Dict[str, Any]],
                        usd_rate: Callable[[str, datetime], Optional[Decimal]]) -> Dict[Any, Optional[Decimal]]:
    """Chronological moving-average replay of one user's trades.

    `trades` are dicts with key, side, base, quote, quantity, quote_quantity,
    commission, commission_asset, executed_at, already in chronological order.
    Positions are tracked per asset across every pair, in USD. Returns
    {key: realized_pnl_usd or None}; BUYs are always None.

    Only quantity with a known USD cost is tracked. A buy whose quote has no USD
    rate adds nothing, so a later sale of it is uncovered (None) rather than
    booked against a zero cost. The quote leg of a non-USD pair moves that
    asset's position too (selling ETH for BTC acquires BTC at its USD value;
    buying ETH with BTC disposes of BTC at its average cost) so later sales of
    the quote asset see the right quantity; no P&L is booked on a trade row for
    that leg.
    """
    positions: Dict[str, List[Decimal]] = {}
    results: Dict[Any, Optional[Decimal]] = {}

    def position(asset):
        return positions.setdefault(asset, [Decimal('0'), Decimal('0')])

    def acquire(asset, qty, cost_usd):
        if qty > 0 and cost_usd is not None:
            pos = position(asset)
            pos[0] += qty
            pos[1] += cost_usd

    def dispose(asset, qty, proceeds_usd):
        pos = position(asset)
        realized, covered, cost_removed = realize_sell(pos[0], pos[1], qty, proceeds_usd)
        pos[0] -= covered
        pos[1] -= cost_removed
        if pos[0] <= 0:
            pos[0], pos[1] = Decimal('0'), Decimal('0')
        return realized

    for trade in trades:
        base, quote = trade['base'], trade['quote']
        qty = trade['quantity'] or Decimal('0')
        quote_qty = trade['quote_quantity'] or Decimal('0')
        commission = trade.get('commission') or Decimal('0')
        base_fee = commission if trade.get('commission_asset') == base else Decimal('0')
        quote_is_usd = quote in USD_QUOTE_ASSETS
        rate = Decimal('1') if quote_is_usd else usd_rate(quote, trade['executed_at'])
        quote_usd = (quote_qty * rate) if rate is not None else None

        if trade['side'] == 'BUY':
            acquire(base, qty - base_fee, quote_usd)
            if not quote_is_usd:
                dispose(quote, quote_qty, quote_usd)
            results[trade['key']] = None
        else:
            results[trade['key']] = dispose(base, qty, quote_usd)
            if base_fee > 0:
                dispose(base, base_fee, None)
            if not quote_is_usd:
                acquire(quote, quote_qty, quote_usd)
    return results


def history_usd_rate(db: Session, max_gap: timedelta = timedelta(hours=48)) -> Callable[[str, datetime], Optional[Decimal]]:
    """USD price of an asset at a past moment, from the stored price history.

    Returns None when no stored price lies within `max_gap` of the moment, so a
    trade is left without a USD value rather than converted at an unrelated rate.
    """
    asset_ids: Dict[str, Optional[int]] = {}
    cache: Dict[Tuple[str, datetime], Optional[Decimal]] = {}

    def lookup(symbol: str, when: datetime) -> Optional[Decimal]:
        if symbol in USD_QUOTE_ASSETS:
            return Decimal('1')
        if symbol not in asset_ids:
            asset = db.query(Asset.id).filter(Asset.symbol == symbol).first()
            asset_ids[symbol] = asset[0] if asset else None
        asset_id = asset_ids[symbol]
        if asset_id is None or when is None:
            return None
        moment = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        bucket = (symbol, moment.replace(minute=0, second=0, microsecond=0))
        if bucket in cache:
            return cache[bucket]
        before = (
            db.query(PriceHistory.price_usd, PriceHistory.timestamp)
            .filter(PriceHistory.asset_id == asset_id, PriceHistory.timestamp <= moment,
                    PriceHistory.timestamp >= moment - max_gap)
            .order_by(PriceHistory.timestamp.desc()).first()
        )
        after = None
        if before is None or (moment - before[1]) > timedelta(hours=1):
            after = (
                db.query(PriceHistory.price_usd, PriceHistory.timestamp)
                .filter(PriceHistory.asset_id == asset_id, PriceHistory.timestamp > moment,
                        PriceHistory.timestamp <= moment + max_gap)
                .order_by(PriceHistory.timestamp.asc()).first()
            )
        candidates = [r for r in (before, after) if r is not None]
        price = None
        if candidates:
            nearest = min(candidates, key=lambda r: abs(r[1] - moment))
            price = Decimal(nearest[0]) if nearest[0] and nearest[0] > 0 else None
        cache[bucket] = price
        return price

    return lookup


def recompute_realized_pnl(db: Session, user_id: int, symbols: Optional[set] = None,
                           usd_rate: Optional[Callable[[str, datetime], Optional[Decimal]]] = None) -> None:
    """Set Trade.realized_pnl_usd on the user's trades by replaying all of them.

    Moving-average cost, per base asset across every pair the user traded (see
    replay_realized_pnl), the same rule orders.py applies to a live fill through
    realize_sell. The whole history is replayed whatever `symbols` says, because
    a trade on one pair changes the position that a sale on another pair is
    measured against. A sale (or the part of one) that exceeds the tracked
    position has no known cost: it is left out, and realized_pnl_usd is NULL
    when nothing is covered or the trade has no USD value.

    Does not touch the Holding table.
    """
    trades = (
        db.query(Trade)
        .filter(Trade.user_id == user_id)
        .order_by(Trade.executed_at.asc(), Trade.id.asc())
        .all()
    )
    if not trades:
        return
    asset_ids = {t.base_asset_id for t in trades} | {t.quote_asset_id for t in trades}
    symbol_by_id = dict(db.query(Asset.id, Asset.symbol).filter(Asset.id.in_(asset_ids)).all())

    rows = [
        {
            'key': t.id,
            'side': t.side,
            'base': symbol_by_id.get(t.base_asset_id),
            'quote': symbol_by_id.get(t.quote_asset_id),
            'quantity': t.quantity,
            'quote_quantity': t.quote_quantity,
            'commission': t.commission,
            'commission_asset': t.commission_asset,
            'executed_at': t.executed_at,
        }
        for t in trades
    ]
    results = replay_realized_pnl(rows, usd_rate or history_usd_rate(db))
    for trade in trades:
        trade.realized_pnl_usd = results.get(trade.id)


def candidate_symbols(exchange_symbols: Dict[str, Dict[str, Any]], assets: Iterable[str],
                      traded_symbols: Iterable[str], max_symbols: int = None) -> Tuple[List[str], List[Dict[str, str]]]:
    """Pairs worth asking Binance for trades on, in a stable priority order.

    Previously traded pairs come first, then every listed pair whose base is one
    of `assets` and whose quote is a known quote asset. Returns (to_process,
    skipped): anything that is not attempted is named in `skipped` with a reason.
    """
    max_symbols = MAX_IMPORT_SYMBOLS if max_symbols is None else max_symbols
    quote_rank = {q: i for i, q in enumerate(
        list(USD_QUOTE_ASSETS) + [q for q in QUOTE_ASSETS if q not in USD_QUOTE_ASSETS]
    )}
    ordered: List[str] = []
    skipped: List[Dict[str, str]] = []

    for symbol in sorted(set(traded_symbols)):
        if symbol in exchange_symbols:
            ordered.append(symbol)
        else:
            skipped.append({"symbol": symbol, "reason": "not_listed_on_exchange"})

    wanted = set(assets)
    derived = [
        (quote_rank[info['quote']], info['base'], symbol)
        for symbol, info in exchange_symbols.items()
        if info.get('base') in wanted and info.get('quote') in quote_rank
    ]
    already = set(ordered)
    ordered.extend(symbol for _, _, symbol in sorted(derived) if symbol not in already)

    for symbol in ordered[max_symbols:]:
        skipped.append({"symbol": symbol, "reason": "symbol_limit_reached"})
    return ordered[:max_symbols], skipped


class TradeHistoryImporter:
    """Trade history import from the calling user's own Binance account."""

    async def import_trade_history(
        self,
        user: User,
        db: Session,
        symbol: Optional[str] = None,
        limit: int = 1000,
        days_back: int = 30
    ) -> Dict[str, Any]:
        """Import every trade in the window. `limit` is the page size per
        request to Binance, not a cap on how many trades are imported.

        Raises an APIError when nothing could be imported; returns a result
        whose `status` is "success" or "partial" otherwise.
        """
        user_id = user.id
        connection = await get_user_connection(user)
        client = connection.client

        logger.info(f"🔄 Starting trade import for user {user_id}")

        end_time = utcnow_naive()
        start_time = end_time - timedelta(days=days_back)
        start_ms, end_ms = ms_from_utc(start_time), ms_from_utc(end_time)

        exchange_symbols = await run_sync(load_exchange_symbols, client, connection.testnet)

        skipped_symbols: List[Dict[str, str]] = []
        if symbol:
            symbol = symbol.upper()
            if symbol not in exchange_symbols:
                raise ValidationError(f"Unknown trading pair: {symbol}")
            symbols_to_process = [symbol]
        else:
            balances = await run_sync(get_balances, client)
            assets = {b['asset'] for b in balances}
            assets.update(
                s for (s,) in db.query(Asset.symbol)
                .join(Holding, Holding.asset_id == Asset.id)
                .filter(Holding.user_id == user_id).all()
            )
            assets.update(
                s for (s,) in db.query(Asset.symbol)
                .join(Trade, Trade.base_asset_id == Asset.id)
                .filter(Trade.user_id == user_id).distinct().all()
            )
            traded = [s for (s,) in db.query(Trade.symbol).filter(Trade.user_id == user_id).distinct().all()]
            symbols_to_process, skipped_symbols = candidate_symbols(exchange_symbols, assets, traded)

        all_trades = []
        processed_symbols = []
        failed_symbols = []
        attempted = 0

        for index, trading_symbol in enumerate(symbols_to_process):
            attempted += 1
            try:
                trades = await run_sync(fetch_my_trades, client, trading_symbol, start_ms, end_ms, limit)
            except BinanceAPIException as e:
                if e.code in (-2014, -2015, -1022):
                    raise BinanceCredentialsRejectedError(details={"binance_code": e.code})
                failed_symbols.append({"symbol": trading_symbol, "error": e.message, "binance_code": e.code})
                logger.warning(f"⚠️ Failed to get trades for {trading_symbol}: {e.code}")
                if e.code in _RATE_LIMIT_CODES or e.status_code in (418, 429):
                    skipped_symbols.extend(
                        {"symbol": s, "reason": "rate_limited"} for s in symbols_to_process[index + 1:]
                    )
                    break
                continue
            except Exception as e:
                failed_symbols.append({"symbol": trading_symbol, "error": type(e).__name__})
                logger.warning(f"⚠️ Failed to get trades for {trading_symbol}: {e}")
                continue

            if trades:
                info = exchange_symbols[trading_symbol]
                for raw in trades:
                    row = format_trade(raw, trading_symbol)
                    row.update(user_id=user_id, base_symbol=info['base'], quote_symbol=info['quote'])
                    all_trades.append(row)
                processed_symbols.append(trading_symbol)
                logger.info(f"✅ Fetched {len(trades)} trades for {trading_symbol}")

        if attempted and len(failed_symbols) == attempted:
            raise ExternalAPIError(
                "Trade import failed: Binance returned an error for every symbol requested.",
                {"failed_symbols": failed_symbols, "skipped_symbols": skipped_symbols},
            )

        import_results = self._import_trades_to_db(all_trades, user_id, db)

        logger.info(f"✅ Trade import completed for user {user_id}")

        complete = not failed_symbols and not skipped_symbols
        return {
            "success": True,
            "status": "success" if complete else "partial",
            "message": "Trade history import completed" if complete else (
                "Trade history import completed with gaps: see failed_symbols and skipped_symbols"
            ),
            "import_results": import_results,
            "symbols_checked": attempted,
            "processed_symbols": processed_symbols,
            "failed_symbols": failed_symbols,
            "skipped_symbols": skipped_symbols,
            "total_trades_found": len(all_trades),
            "time_range": {
                "start": start_time.isoformat() + "Z",
                "end": end_time.isoformat() + "Z",
                "days": days_back
            }
        }

    def _import_trades_to_db(self, trades: List[Dict], user_id: int, db: Session) -> Dict[str, Any]:
        """Import processed trades to database"""
        try:
            imported_count = 0
            updated_count = 0
            skipped_count = 0

            for trade_data in trades:
                # Check if trade already exists. Binance trade IDs are only unique
                # *within a symbol* (BTCUSDT trade #123 and ETHUSDT trade #123 are
                # different trades), so the dedup key must include the symbol.
                existing = db.query(Trade).filter(
                    Trade.user_id == user_id,
                    Trade.symbol == trade_data['symbol'],
                    Trade.binance_trade_id == trade_data['binance_trade_id']
                ).first()

                if existing:
                    if (existing.quantity != trade_data['quantity'] or
                        existing.price != trade_data['price']):

                        existing.quantity = trade_data['quantity']
                        existing.price = trade_data['price']
                        existing.quote_quantity = trade_data['quote_quantity']
                        existing.commission = trade_data['commission']
                        existing.commission_asset = trade_data['commission_asset']
                        existing.is_maker = trade_data.get('is_maker')
                        updated_count += 1
                    else:
                        skipped_count += 1
                else:
                    # Resolve the base/quote assets (required FKs on Trade).
                    base_asset = get_or_create_asset(db, trade_data['base_symbol'])
                    quote_asset = get_or_create_asset(db, trade_data['quote_symbol'])

                    new_trade = Trade(
                        user_id=trade_data['user_id'],
                        binance_order_id=trade_data['binance_order_id'],
                        binance_trade_id=trade_data['binance_trade_id'],
                        symbol=trade_data['symbol'],
                        base_asset_id=base_asset.id,
                        quote_asset_id=quote_asset.id,
                        side=trade_data['side'],
                        order_type=trade_data['order_type'],
                        quantity=trade_data['quantity'],
                        price=trade_data['price'],
                        quote_quantity=trade_data['quote_quantity'],
                        commission=trade_data['commission'],
                        commission_asset=trade_data['commission_asset'],
                        is_maker=trade_data.get('is_maker'),
                        executed_at=trade_data['executed_at'],
                    )
                    # SAVEPOINT + flush per trade, not a single db.add() left
                    # for the batch commit at the end: the app-level "existing"
                    # check above has a race window (two concurrent imports
                    # can both see no existing row), and the
                    # uq_trades_user_symbol_binance_trade_id constraint is
                    # what actually catches that. Without a per-trade
                    # SAVEPOINT, that IntegrityError would only surface at the
                    # final db.commit() below and roll back the *entire*
                    # batch -- discarding every legitimately-new trade in it,
                    # not just the one racy duplicate.
                    try:
                        with db.begin_nested():
                            db.add(new_trade)
                            db.flush()
                        imported_count += 1
                    except IntegrityError:
                        skipped_count += 1

            db.commit()

            # New/updated trades never had realized_pnl_usd set at all -- only
            # live order-endpoint fills did. Recompute per touched symbol so
            # every trade this import created or modified gets a real value.
            touched_symbols = {t['symbol'] for t in trades}
            touched_users = {t['user_id'] for t in trades}
            for uid in touched_users:
                recompute_realized_pnl(db, uid, touched_symbols)
            db.commit()

            return {
                "imported_new": imported_count,
                "updated_existing": updated_count,
                "skipped_duplicates": skipped_count,
                "total_processed": len(trades)
            }

        except Exception as e:
            db.rollback()
            raise e

# Global trade importer instance
trade_importer = TradeHistoryImporter()

@router.post("/trades/import", response_model=Dict[str, Any])
async def import_trade_history(
    symbol: Optional[str] = Query(None, description="Specific symbol to import (e.g., BTCUSDT)"),
    limit: int = Query(500, ge=1, le=1000, description="Maximum trades per symbol"),
    days_back: int = Query(30, ge=1, le=365, description="Days of history to import"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Import trade history from Binance
    """
    try:
        result = await trade_importer.import_trade_history(
            current_user.id, db, symbol, limit, days_back
        )
        log_audit_event(db, current_user.id, "trade_import",
                         f"Trade import for '{current_user.username}': {result.get('message', '')}",
                         entity_type="user", entity_id=current_user.id,
                         success=bool(result.get("success", False)),
                         error_message=None if result.get("success") else str(result.get("message")))
        return result

    except Exception as e:
        log_audit_event(db, current_user.id, "trade_import", f"Trade import failed for '{current_user.username}'",
                         entity_type="user", entity_id=current_user.id, success=False, error_message=str(e))
        raise HTTPException(status_code=500, detail=f"Import failed: {str(e)}")

def _commission_prices(db: Session, trades) -> Dict[str, Decimal]:
    """USD price for each asset fees were charged in, in one query.

    Stablecoins are handled inside `fee_breakdown` and don't need a row here.
    """
    assets = {t.commission_asset for t in trades if t.commission_asset}
    if not assets:
        return {}
    rows = (
        db.query(Asset.symbol, CurrentPrice.price_usd)
        .join(CurrentPrice, Asset.id == CurrentPrice.asset_id)
        .filter(Asset.symbol.in_(assets))
        .all()
    )
    return {symbol: price for symbol, price in rows}


@router.get("/trades/analysis", response_model=Dict[str, Any])
async def get_trade_analysis(
    symbol: Optional[str] = Query(None, description="Filter by symbol"),
    days: int = Query(30, ge=1, le=365, description="Analysis period in days"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get comprehensive trade analysis and statistics
    """
    try:
        # Build query
        query = db.query(Trade).filter(Trade.user_id == current_user.id)
        
        # Date filter
        start_date = datetime.utcnow() - timedelta(days=days)
        query = query.filter(Trade.executed_at >= start_date)
        
        # Symbol filter
        if symbol:
            query = query.filter(Trade.symbol == symbol.upper())
        
        trades = query.all()
        
        if not trades:
            return {
                "success": True,
                "message": "No trades found for analysis",
                "analysis": {},
                "trades_count": 0
            }
        
        # Perform analysis (kept in Decimal throughout; stringified at the
        # response boundary below to avoid float precision loss on money fields)
        analysis = {
            "total_trades": len(trades),
            "total_volume": sum((trade.quote_quantity for trade in trades if trade.quote_quantity), Decimal('0')),
            "total_commission": sum((trade.commission for trade in trades if trade.commission), Decimal('0')),
            "buy_trades": len([t for t in trades if t.side == "BUY"]),
            "sell_trades": len([t for t in trades if t.side == "SELL"]),
            "symbols_traded": len(set(trade.symbol for trade in trades)),
            "average_trade_size": Decimal('0'),
            "largest_trade": Decimal('0'),
            "smallest_trade": None,
            "trading_frequency": {},
            "symbol_breakdown": {},
            "daily_volume": {}
        }

        # Calculate averages and extremes
        if trades:
            volumes = [trade.quote_quantity for trade in trades if trade.quote_quantity]
            if volumes:
                analysis["average_trade_size"] = sum(volumes, Decimal('0')) / len(volumes)
                analysis["largest_trade"] = max(volumes)
                analysis["smallest_trade"] = min(volumes)

        # Symbol breakdown
        symbol_stats = {}
        for trade in trades:
            symbol = trade.symbol
            if symbol not in symbol_stats:
                symbol_stats[symbol] = {
                    "trades": 0,
                    "volume": Decimal('0'),
                    "buy_trades": 0,
                    "sell_trades": 0
                }

            symbol_stats[symbol]["trades"] += 1
            symbol_stats[symbol]["volume"] += trade.quote_quantity or Decimal('0')
            if trade.side == "BUY":
                symbol_stats[symbol]["buy_trades"] += 1
            else:
                symbol_stats[symbol]["sell_trades"] += 1

        analysis["symbol_breakdown"] = symbol_stats

        # Daily volume
        daily_volumes = {}
        for trade in trades:
            date_key = trade.executed_at.strftime('%Y-%m-%d')
            if date_key not in daily_volumes:
                daily_volumes[date_key] = Decimal('0')
            daily_volumes[date_key] += trade.quote_quantity or Decimal('0')

        analysis["daily_volume"] = daily_volumes

        # The three questions this endpoint exists to answer, all over the same
        # filtered trade set: how long you hold, how often you're right, and what
        # it costs you.
        analysis["holding_time"] = average_holding_times(trades)
        analysis["win_rate"] = win_rate(trades)
        analysis["fees"] = fee_breakdown(trades, _commission_prices(db, trades))

        return stringify_decimals({
            "success": True,
            "analysis": analysis,
            "period": {
                "days": days,
                "start_date": start_date.isoformat(),
                "end_date": datetime.utcnow().isoformat()
            },
            "symbol_filter": symbol
        })

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")


@router.get("/trades/fees", response_model=Dict[str, Any])
async def get_fee_breakdown(
    days: int = Query(365, ge=1, le=3650, description="Look-back window in days"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Spot fee breakdown: total fees, maker-vs-taker split, fees grouped by the
    asset they were paid in, and an estimated saving from paying fees in BNB.

    This is the fee section of `/trades/analysis` on its own, for callers that
    only want fees over a longer window than the analysis default. Both share
    `services.analytics.trade_stats.fee_breakdown`, so the numbers can't drift.
    """
    try:
        start_date = datetime.utcnow() - timedelta(days=days)
        trades = (
            db.query(Trade)
            .filter(Trade.user_id == current_user.id, Trade.executed_at >= start_date)
            .all()
        )
        if not trades:
            return {"success": True, "message": "No trades in range", "fees": {}}

        return stringify_decimals({
            "success": True,
            "period": {"days": days, "start_date": start_date.isoformat()},
            "fees": fee_breakdown(trades, _commission_prices(db, trades)),
        })

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Fee breakdown failed: {str(e)}")

@router.get("/trades/import/status", response_model=Dict[str, Any])
async def get_import_status(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get trade import status and statistics
    """
    try:
        # Get trade counts
        total_trades = db.query(Trade).filter(Trade.user_id == current_user.id).count()
        
        # Get recent imports
        recent_trades = db.query(Trade).filter(
            Trade.user_id == current_user.id,
            Trade.created_at >= datetime.utcnow() - timedelta(days=7)
        ).count()
        
        # Get symbols with trades
        symbols_with_trades = db.query(Trade.symbol).filter(
            Trade.user_id == current_user.id
        ).distinct().all()
        
        return {
            "success": True,
            "status": {
                "total_trades": total_trades,
                "recent_imports": recent_trades,
                "symbols_with_trades": len(symbols_with_trades),
                "symbols": [s[0] for s in symbols_with_trades],
                "last_import": None  # Would need additional tracking
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Status check failed: {str(e)}")