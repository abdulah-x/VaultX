"""
Trade History Import Service
Import and process trade history from Binance
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from typing import Dict, Any, Callable, Iterable, List, Optional, Tuple
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timedelta, timezone
import logging
import os

from binance.exceptions import BinanceAPIException

from core.dependencies import get_db, get_current_active_user, require_not_guest
from core.errors import APIError, DatabaseError, ExternalAPIError, ValidationError
from core.audit import log_audit_event
from core.cache import bump_user_version
from core.decimal_utils import stringify_decimals
from services.analytics.trade_stats import average_holding_times, fee_breakdown, win_rate
from services.analytics.symbols import resolve_symbol
from services.analytics.valuation import QuoteConverter, usd_volume
from database.models import User, Trade, Asset, CurrentPrice, Holding, PriceHistory
from services.binance.client import (
    BinanceCredentialsRejectedError,
    cached_symbol_info,
    get_user_connection,
    load_exchange_symbols,
    ms_from_utc,
    release_db,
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

# Rows per statement for the bulk insert / bulk update / existing-row lookup.
_BULK_CHUNK = 1000
_RATE_LOOKUP_CHUNK = 500
# trades.realized_pnl_usd is DECIMAL(20, 8); PostgreSQL rounds half away from zero.
_PNL_QUANTUM = Decimal('0.00000001')
_TRADE_FIELDS_UPDATED_ON_REIMPORT = (
    'quantity', 'price', 'quote_quantity', 'commission', 'commission_asset', 'is_maker',
)

# Nearest stored price to each moment, for one asset, in one round trip. The
# "after" side is only searched when the "before" side is missing or more than
# an hour old, exactly as the single-moment lookup does.
_RATE_LOOKUP_SQL = text("""
    SELECT m.i, b.price_usd, b.ts, a.price_usd, a.ts
    FROM unnest(CAST(:moments AS timestamptz[])) WITH ORDINALITY AS m(moment, i)
    LEFT JOIN LATERAL (
        SELECT price_usd, "timestamp" AS ts FROM price_history
        WHERE asset_id = :asset_id AND "timestamp" <= m.moment
          AND "timestamp" >= m.moment - CAST(:gap AS interval)
        ORDER BY "timestamp" DESC LIMIT 1
    ) b ON TRUE
    LEFT JOIN LATERAL (
        SELECT price_usd, "timestamp" AS ts FROM price_history
        WHERE asset_id = :asset_id AND "timestamp" > m.moment
          AND "timestamp" <= m.moment + CAST(:gap AS interval)
          AND (b.ts IS NULL OR m.moment - b.ts > interval '1 hour')
        ORDER BY "timestamp" ASC LIMIT 1
    ) a ON TRUE
""")

_PNL_UPDATE_SQL = text("""
    UPDATE trades SET realized_pnl_usd = CAST(v.pnl AS NUMERIC(20, 8))
    FROM unnest(CAST(:ids AS integer[]), CAST(:pnls AS numeric[])) AS v(id, pnl)
    WHERE trades.id = v.id AND trades.user_id = :user_id
""")


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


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

    def as_utc(when: datetime) -> datetime:
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)

    def pick(moment: datetime, before, after) -> Optional[Decimal]:
        candidates = [r for r in (before, after) if r is not None]
        if not candidates:
            return None
        nearest = min(candidates, key=lambda r: abs(r[1] - moment))
        return Decimal(nearest[0]) if nearest[0] and nearest[0] > 0 else None

    def lookup(symbol: str, when: datetime) -> Optional[Decimal]:
        if symbol in USD_QUOTE_ASSETS:
            return Decimal('1')
        if symbol not in asset_ids:
            asset = db.query(Asset.id).filter(Asset.symbol == symbol).first()
            asset_ids[symbol] = asset[0] if asset else None
        asset_id = asset_ids[symbol]
        if asset_id is None or when is None:
            return None
        moment = as_utc(when)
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
        price = pick(moment, before, after)
        cache[bucket] = price
        return price

    def preload(requests: Iterable[Tuple[str, datetime]]) -> None:
        """Answer many lookups up front, in a few queries instead of two per
        symbol-hour. `requests` are (symbol, when) in the order `lookup` will
        be called: an hour bucket is priced at the first moment asked for in
        it, as it is when the lookups are made one at a time.
        """
        wanted: Dict[str, Dict[datetime, datetime]] = {}
        for symbol, when in requests:
            if symbol is None or when is None or symbol in USD_QUOTE_ASSETS:
                continue
            moment = as_utc(when)
            hour = moment.replace(minute=0, second=0, microsecond=0)
            if (symbol, hour) not in cache:
                wanted.setdefault(symbol, {}).setdefault(hour, moment)
        if not wanted:
            return

        unknown = [symbol for symbol in wanted if symbol not in asset_ids]
        if unknown:
            found = dict(db.query(Asset.symbol, Asset.id).filter(Asset.symbol.in_(unknown)).all())
            for symbol in unknown:
                asset_ids[symbol] = found.get(symbol)

        for symbol, buckets in wanted.items():
            asset_id = asset_ids[symbol]
            if asset_id is None:
                continue
            pending = list(buckets.items())
            for chunk in _chunks(pending, _RATE_LOOKUP_CHUNK):
                rows = db.execute(_RATE_LOOKUP_SQL, {
                    "moments": [moment for _hour, moment in chunk],
                    "asset_id": asset_id,
                    "gap": max_gap,
                }).all()
                for i, before_price, before_ts, after_price, after_ts in rows:
                    hour, moment = chunk[i - 1]
                    before = (before_price, before_ts) if before_ts is not None else None
                    after = (after_price, after_ts) if after_ts is not None else None
                    cache[(symbol, hour)] = pick(moment, before, after)

    lookup.preload = preload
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
        db.query(
            Trade.id, Trade.side, Trade.base_asset_id, Trade.quote_asset_id,
            Trade.quantity, Trade.quote_quantity, Trade.commission,
            Trade.commission_asset, Trade.executed_at, Trade.realized_pnl_usd,
        )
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
    if usd_rate is None:
        usd_rate = history_usd_rate(db)
        # The replay asks for the quote asset's rate once per non-USD trade.
        usd_rate.preload((row['quote'], row['executed_at']) for row in rows)
    results = replay_realized_pnl(rows, usd_rate)

    # Write only the rows whose stored value actually changes, in bulk.
    ids: List[int] = []
    values: List[Optional[Decimal]] = []
    for trade in trades:
        new_value = results.get(trade.id)
        stored = trade.realized_pnl_usd
        if new_value is not None:
            try:
                new_value = new_value.quantize(_PNL_QUANTUM, rounding=ROUND_HALF_UP)
            except InvalidOperation:
                pass  # too wide to round here; the database decides, as before
        if new_value is None:
            if stored is None:
                continue
        elif stored is not None and stored == new_value:
            continue
        ids.append(trade.id)
        values.append(new_value)

    if ids:
        # Pending ORM changes go first so the bulk statement sees them, and any
        # Trade objects already loaded in this session are refreshed afterwards.
        db.flush()
        for start in range(0, len(ids), _BULK_CHUNK * 5):
            db.execute(_PNL_UPDATE_SQL, {
                "ids": ids[start:start + _BULK_CHUNK * 5],
                "pnls": values[start:start + _BULK_CHUNK * 5],
                "user_id": user_id,
            })
        for obj in list(db.identity_map.values()):
            if isinstance(obj, Trade):
                db.expire(obj, ['realized_pnl_usd'])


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
        # Nothing below may hold a pooled connection across a Binance call: an
        # import makes up to MAX_IMPORT_SYMBOLS of them, one after another.
        release_db(db)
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
            known_assets, traded = await run_in_threadpool(self._known_assets_and_pairs, db, user_id)
            assets.update(known_assets)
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

        import_results = await run_in_threadpool(self._import_trades_to_db, all_trades, user_id, db)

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

    @staticmethod
    def _known_assets_and_pairs(db: Session, user_id: int) -> Tuple[set, List[str]]:
        """Assets the user holds or has traded, and the pairs already traded.
        Blocking; leaves no transaction open on the session."""
        try:
            assets = {
                s for (s,) in db.query(Asset.symbol)
                .join(Holding, Holding.asset_id == Asset.id)
                .filter(Holding.user_id == user_id).all()
            }
            assets.update(
                s for (s,) in db.query(Asset.symbol)
                .join(Trade, Trade.base_asset_id == Asset.id)
                .filter(Trade.user_id == user_id).distinct().all()
            )
            traded = [s for (s,) in db.query(Trade.symbol).filter(Trade.user_id == user_id).distinct().all()]
            return assets, traded
        finally:
            release_db(db)

    @staticmethod
    def _existing_trades(db: Session, user_id: int, trades: List[Dict]) -> Dict[Tuple[str, str], list]:
        """{(symbol, binance_trade_id): [id, quantity, price]} for the stored
        rows any of `trades` could collide with. Binance trade IDs are only
        unique *within a symbol* (BTCUSDT trade #123 and ETHUSDT trade #123 are
        different trades), so the dedup key includes the symbol."""
        symbols = sorted({t['symbol'] for t in trades})
        trade_ids = sorted({t['binance_trade_id'] for t in trades})
        existing: Dict[Tuple[str, str], list] = {}
        for chunk in _chunks(trade_ids, _BULK_CHUNK * 5):
            rows = (
                db.query(Trade.id, Trade.symbol, Trade.binance_trade_id, Trade.quantity, Trade.price)
                .filter(
                    Trade.user_id == user_id,
                    Trade.symbol.in_(symbols),
                    Trade.binance_trade_id.in_(chunk),
                )
                .all()
            )
            for trade_id, symbol, binance_trade_id, quantity, price in rows:
                existing[(symbol, binance_trade_id)] = [trade_id, quantity, price]
        return existing

    def _import_trades_to_db(self, trades: List[Dict], user_id: int, db: Session) -> Dict[str, Any]:
        """Import processed trades to database.

        Set-based: one lookup of the rows already stored, one multi-row insert
        of the new ones, and updates only for stored rows whose quantity or
        price differs. What ends up stored and the counts returned are those of
        handling the trades one at a time, in order.
        """
        wrote = False
        try:
            imported_count = 0
            updated_count = 0
            skipped_count = 0

            existing = self._existing_trades(db, user_id, trades) if trades else {}
            new_rows: Dict[Tuple[str, str], Dict[str, Any]] = {}
            changed: Dict[int, Dict[str, Any]] = {}

            for trade_data in trades:
                key = (trade_data['symbol'], trade_data['binance_trade_id'])
                fields = {
                    'quantity': trade_data['quantity'],
                    'price': trade_data['price'],
                    'quote_quantity': trade_data['quote_quantity'],
                    'commission': trade_data['commission'],
                    'commission_asset': trade_data['commission_asset'],
                    'is_maker': trade_data.get('is_maker'),
                }
                stored = existing.get(key)
                if stored is not None:
                    if stored[1] != fields['quantity'] or stored[2] != fields['price']:
                        stored[1], stored[2] = fields['quantity'], fields['price']
                        changed[stored[0]] = fields
                        updated_count += 1
                    else:
                        skipped_count += 1
                elif key in new_rows:
                    # The same trade twice in one batch: the second is compared
                    # with the first, like a row that is already stored.
                    row = new_rows[key]
                    if row['quantity'] != fields['quantity'] or row['price'] != fields['price']:
                        row.update(fields)
                        updated_count += 1
                    else:
                        skipped_count += 1
                else:
                    new_rows[key] = {
                        'user_id': user_id,
                        'binance_order_id': trade_data['binance_order_id'],
                        'binance_trade_id': trade_data['binance_trade_id'],
                        'symbol': trade_data['symbol'],
                        'base_symbol': trade_data['base_symbol'],
                        'quote_symbol': trade_data['quote_symbol'],
                        'side': trade_data['side'],
                        'order_type': UNKNOWN_ORDER_TYPE,
                        'executed_at': trade_data['executed_at'],
                        'status': 'FILLED',
                        'import_source': 'binance_api',
                        **fields,
                    }

            if new_rows:
                # Resolve the base/quote assets (required FKs on Trade) once,
                # creating missing ones in the order the trades name them.
                asset_symbols: List[str] = []
                for row in new_rows.values():
                    for asset_symbol in (row['base_symbol'], row['quote_symbol']):
                        if asset_symbol not in asset_symbols:
                            asset_symbols.append(asset_symbol)
                asset_ids = dict(
                    db.query(Asset.symbol, Asset.id).filter(Asset.symbol.in_(asset_symbols)).all()
                )
                for asset_symbol in asset_symbols:
                    if asset_symbol not in asset_ids:
                        asset_ids[asset_symbol] = get_or_create_asset(db, asset_symbol).id

                insert_rows = []
                for row in new_rows.values():
                    row = dict(row)
                    row['base_asset_id'] = asset_ids[row.pop('base_symbol')]
                    row['quote_asset_id'] = asset_ids[row.pop('quote_symbol')]
                    insert_rows.append(row)

                # ON CONFLICT DO NOTHING on the dedup constraint: the lookup
                # above has a race window (two concurrent imports can both see
                # no row) and the unique constraint is what catches it. A row
                # another import got in first is skipped, not an error.
                table = Trade.__table__
                statement = (
                    pg_insert(table)
                    .on_conflict_do_nothing(constraint="uq_trades_user_symbol_binance_trade_id")
                    .returning(table.c.id)
                )
                inserted = 0
                for chunk in _chunks(insert_rows, _BULK_CHUNK):
                    inserted += len(db.execute(statement, chunk).all())
                imported_count += inserted
                skipped_count += len(insert_rows) - inserted

            if changed:
                for stored_trade in db.query(Trade).filter(Trade.id.in_(list(changed))).all():
                    for name, value in changed[stored_trade.id].items():
                        setattr(stored_trade, name, value)

            db.commit()
            wrote = bool(imported_count or updated_count)

            if imported_count or updated_count:
                recompute_realized_pnl(db, user_id)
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
        finally:
            if wrote:
                bump_user_version(user_id)

# Global trade importer instance (stateless: the client is resolved per call)
trade_importer = TradeHistoryImporter()

@router.post("/trades/import", response_model=Dict[str, Any])
async def import_trade_history(
    symbol: Optional[str] = Query(None, description="Specific symbol to import (e.g., BTCUSDT)", max_length=20, pattern="^[A-Za-z0-9]+$"),
    limit: int = Query(1000, ge=1, le=1000, description="Page size per Binance request (not a cap on trades imported)"),
    days_back: int = Query(30, ge=1, le=365, description="Days of history to import"),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db)
):
    """
    Import trade history from the caller's own Binance account
    """
    username = current_user.username
    user_id = current_user.id
    try:
        result = await trade_importer.import_trade_history(
            current_user, db, symbol, limit, days_back
        )
    except Exception as e:
        message = e.message if isinstance(e, APIError) else type(e).__name__

        def record_failure():
            db.rollback()
            log_audit_event(db, user_id, "trade_import", f"Trade import failed for '{username}'",
                            entity_type="user", entity_id=user_id, success=False, error_message=message)

        await run_in_threadpool(record_failure)
        raise

    await run_in_threadpool(
        log_audit_event, db, user_id, "trade_import",
        f"Trade import for '{username}': {result.get('message', '')}",
        entity_type="user", entity_id=user_id, success=True,
    )
    return result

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
def get_trade_analysis(
    symbol: Optional[str] = Query(None, description="Filter by symbol"),
    days: int = Query(30, ge=1, le=365, description="Analysis period in days"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get comprehensive trade analysis and statistics
    """
    try:
        start_date = datetime.utcnow() - timedelta(days=days)
        query = db.query(Trade).filter(
            Trade.user_id == current_user.id,
            Trade.executed_at >= start_date,
        )

        # A base asset (BTC: every BTC pair) or one trading pair (BTCUSDT), the
        # same way the other trade and P&L endpoints read a symbol.
        if symbol:
            resolved = resolve_symbol(db, symbol)
            if resolved.pair:
                query = query.filter(Trade.symbol == resolved.pair)
            elif resolved.asset is None:
                query = query.filter(Trade.symbol == resolved.requested)
            else:
                query = query.filter(Trade.base_asset_id == resolved.asset.id)

        trades = query.all()

        if not trades:
            return {
                "success": True,
                "message": "No trades found for analysis",
                "analysis": {},
                "trades_count": 0
            }

        # Every volume figure is in USD: a trade quoted in BTC, ETH or BNB is
        # converted at the quote asset's price when it executed. A trade whose
        # quote value cannot be priced is counted as a trade but left out of the
        # volume figures and reported in `non_usd_trades_excluded`.
        converter = QuoteConverter(db).preload(trades)
        usd_by_trade = {t.id: converter.quote_usd(t) for t in trades}
        volumes = [usd for usd in usd_by_trade.values() if usd is not None]
        volume = usd_volume(trades, converter)
        fees = fee_breakdown(trades, _commission_prices(db, trades))

        analysis = {
            "total_trades": len(trades),
            "total_volume": volume.total_usd,
            "non_usd_trades_excluded": volume.non_usd_trades_excluded,
            "total_commission": fees["total_usd"],
            "buy_trades": len([t for t in trades if t.side == "BUY"]),
            "sell_trades": len([t for t in trades if t.side == "SELL"]),
            "symbols_traded": len(set(trade.symbol for trade in trades)),
            "average_trade_size": volume.average_usd,
            "largest_trade": max(volumes) if volumes else Decimal('0'),
            "smallest_trade": min(volumes) if volumes else None,
            "trading_frequency": {},
            "symbol_breakdown": {},
            "daily_volume": {}
        }

        symbol_stats: Dict[str, Dict[str, Any]] = {}
        daily_volumes: Dict[str, Decimal] = {}
        for trade in trades:
            usd = usd_by_trade[trade.id]
            stats = symbol_stats.setdefault(trade.symbol, {
                "trades": 0,
                "volume": Decimal('0'),
                "buy_trades": 0,
                "sell_trades": 0
            })
            stats["trades"] += 1
            stats["volume"] += usd or Decimal('0')
            if trade.side == "BUY":
                stats["buy_trades"] += 1
            else:
                stats["sell_trades"] += 1

            date_key = trade.executed_at.strftime('%Y-%m-%d')
            daily_volumes[date_key] = daily_volumes.get(date_key, Decimal('0')) + (usd or Decimal('0'))

        analysis["symbol_breakdown"] = symbol_stats
        analysis["daily_volume"] = daily_volumes

        # The three questions this endpoint exists to answer, all over the same
        # filtered trade set: how long you hold, how often you're right, and what
        # it costs you.
        analysis["holding_time"] = average_holding_times(trades)
        analysis["win_rate"] = win_rate(trades)
        analysis["fees"] = fees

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

    except APIError:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")


@router.get("/trades/fees", response_model=Dict[str, Any])
def get_fee_breakdown(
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
def get_import_status(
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