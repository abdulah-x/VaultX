"""
Trade History Import Service
Import and process trade history from Binance
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from typing import Dict, Any, Callable, Iterable, List, Optional, Tuple
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from operator import attrgetter
import logging
import os

from binance.exceptions import BinanceAPIException

from core.dependencies import enforce_rate_limit, get_db, get_current_active_user, rate_limited, require_not_guest
from core.errors import APIError, DatabaseError, ExternalAPIError, ValidationError, safe_binance_text
from core.audit import log_audit_event
from core.decimal_utils import stringify_decimals
from services.analytics.trade_stats import average_holding_times, fee_breakdown, win_rate
from services.analytics.historic_prices import PRICE_MAX_GAP, HistoricPrices
from services.analytics.symbols import resolve_symbol
from services.analytics.valuation import (
    EVENT_RANK_TRADE, TRANSFER_DEPOSIT, TRANSFER_WITHDRAWAL, QuoteConverter, event_order,
    load_transfer_events, transfer_quantity, transfer_rank, usd_volume,
)
from database.models import User, Trade, Asset, CurrentPrice, Holding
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
from services.binance import daily_closes
from services.binance.account import get_balances
from services.binance.trading import fetch_my_trades, format_trade
from services.ledger.import_runs import KIND_TRADES, last_import_run, record_import_run
from services.scheduler.locks import UserSyncBusyError, user_sync_guard
from api.portfolio import CACHED_DAY_WINDOWS, json_response, user_payload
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
# trades.realized_pnl_usd is DECIMAL(20, 8); PostgreSQL rounds half away from zero.
_PNL_QUANTUM = Decimal('0.00000001')
_TRADE_FIELDS_UPDATED_ON_REIMPORT = (
    'quantity', 'price', 'quote_quantity', 'commission', 'commission_asset', 'is_maker',
)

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
    nothing is covered or the proceeds have no USD value.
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
                        usd_rate: Callable[[str, datetime], Optional[Decimal]],
                        positions: Optional[Dict[str, List[Any]]] = None,
                        fees_in_other_coins: bool = True,
                        stablecoin_cash: bool = True) -> Dict[Any, Optional[Decimal]]:
    """Chronological moving-average replay of one user's trades and transfers.

    `trades` are dicts with key, side, base, quote, quantity, quote_quantity,
    commission, commission_asset, executed_at, already in chronological order.
    Positions are tracked per asset across every pair, in USD. Returns
    {key: realized_pnl_usd or None}; BUYs are always None.

    A row whose side is DEPOSIT or WITHDRAWAL is a transfer (see
    `transfer_replay_row`): asset, quantity, usd_value, executed_at. A deposit
    acquires `quantity` at `usd_value`, or, when that is None, at the asset's
    `usd_rate` at that time; with no rate either it is quantity without a
    known cost, like a buy on an unpriced quote. A withdrawal removes
    `quantity` at the position's average cost and realizes nothing; more than
    the position holds leaves it at zero, as an oversized sale does. Transfers
    get no entry in the result.

    Dollar stablecoins (USD_QUOTE_ASSETS) are cash, and cash is a position
    whose quantity is tracked and whose cost is fixed at 1 USD a unit:

    * every movement counts: the quote leg of a dollar pair (a BUY of BTCUSDT
      takes USDT out, a SELL puts it in), a fee charged in a stablecoin on any
      pair, a completed deposit (in) or withdrawal (`amount + fee`, out), and
      the base leg when the stablecoin itself is traded (USDTTRY, USDCUSDT);
    * nothing about the other asset changes: its cost and realized P&L are
      what they were when cash was not tracked;
    * cash that arrives costs 1 USD a unit, whatever a deposit's stored USD
      value or the fiat paid for it says, and cash that leaves realizes
      nothing;
    * the one place a stablecoin realizes anything is a SELL with it as the
      BASE (USDTTRY, USDCUSDT): proceeds in USD minus 1 USD for each unit
      sold, on the whole quantity, whether or not the tracked balance covers
      it, because the cost is 1 USD by definition and not by history. It is
      None only when the proceeds have no USD value;
    * the tracked balance never goes below zero. Most histories are incomplete
      (the deposit that funded the first buy was never imported), so cash that
      is spent without having been seen is simply not there to take: no error,
      and never an unknown figure on the trade that spent it.

    `stablecoin_cash=False` is this replay as it was before cash was tracked
    (stablecoin legs, fees and transfers move nothing, and a stablecoin bought
    on a fiat pair is a position at its fiat cost). Only
    `services/ledger/holdings.py` asks for that, to recognise holdings it
    rebuilt under the older rule.

    Only quantity with a known USD cost is tracked. A buy whose quote has no USD
    rate adds nothing, so a later sale of it is uncovered (None) rather than
    booked against a zero cost. The quote leg of a non-USD pair moves that
    asset's position too (selling ETH for BTC acquires BTC at its USD value;
    buying ETH with BTC disposes of BTC at its average cost) so later sales of
    the quote asset see the right quantity; no P&L is booked on a trade row for
    that leg.

    Fees. A fee never changes the realized figure of the trade it was charged
    on (the proceeds are the trade's gross quote amount); it only changes what
    is held afterwards:

    * in a USD stablecoin: that much cash leaves (see above);
    * in the base asset: a BUY acquires `quantity - fee` at the full cost, a
      SELL takes the fee out after the sale at average cost;
    * in the quote coin of a pair not quoted in dollars: that many fewer quote
      coins are left, on the same pattern. A BUY takes `quote_quantity + fee`
      out of the quote coin at its average cost, a SELL acquires
      `quote_quantity - fee` at the full USD value of the sale;
    * in a third coin (BNB on BTCUSDT): the fee leaves that coin's position at
      its average cost with nothing realized, as a withdrawal's fee does; more
      than is held leaves the position at zero.

    `fees_in_other_coins=False` leaves the last two out, as this replay did
    before it knew them. Only `services/ledger/holdings.py` asks for that, to
    recognise holdings it rebuilt under the older rule.

    `positions`, when given, receives the end state per asset as
    [quantity with a known cost, its USD cost, quantity acquired without a
    known cost, first acquired at, last moved at] (see POSITION_* below). The
    last three are bookkeeping for services/ledger/holdings.py and never
    affect a realized figure: a sale draws on costed quantity first and only
    its uncovered remainder reduces the uncosted quantity.
    """
    if positions is None:
        positions = {}
    results: Dict[Any, Optional[Decimal]] = {}
    zero = Decimal('0')
    when = None

    def position(asset):
        return positions.setdefault(asset, [Decimal('0'), Decimal('0'), Decimal('0'), None, None])

    def acquire(asset, qty, cost_usd):
        if qty <= 0:
            return
        pos = position(asset)
        if pos[0] <= 0 and pos[2] <= 0:
            pos[3] = when
        if cost_usd is not None:
            pos[0] += qty
            pos[1] += cost_usd
        else:
            pos[2] += qty
        pos[4] = when

    def dispose(asset, qty, proceeds_usd):
        pos = position(asset)
        realized, covered, cost_removed = realize_sell(pos[0], pos[1], qty, proceeds_usd)
        pos[0] -= covered
        pos[1] -= cost_removed
        if pos[0] <= 0:
            pos[0], pos[1] = Decimal('0'), Decimal('0')
        if qty > 0:
            uncovered = qty - covered
            if uncovered > 0 and pos[2] > 0:
                pos[2] = max(pos[2] - uncovered, zero)
            pos[4] = when
        return realized

    one = Decimal('1')

    def is_cash(asset):
        return stablecoin_cash and asset in USD_QUOTE_ASSETS

    def cash_in(asset, qty):
        if qty <= 0:
            return
        pos = position(asset)
        if pos[0] <= 0 and pos[2] <= 0:
            pos[3] = when
        pos[0] += qty
        pos[1] += qty * one
        pos[4] = when

    def cash_out(asset, qty):
        """Take cash out, as far as there is any (cash never seen arriving has
        no position and gets none). In a pure replay the cost is the quantity;
        a caller that starts it from positions of its own keeps their
        average instead."""
        if qty <= 0 or asset not in positions:
            return
        pos = positions[asset]
        costed = min(qty, pos[0]) if pos[0] > 0 else zero
        if costed > 0:
            pos[1] -= pos[1] * costed / pos[0]
            pos[0] -= costed
            if pos[0] <= 0:
                pos[0], pos[1] = Decimal('0'), Decimal('0')
        rest = qty - costed
        if rest > 0 and pos[2] > 0:
            pos[2] = max(pos[2] - rest, zero)
        pos[4] = when

    for trade in trades:
        when = trade['executed_at']
        side = trade['side']
        if side in TRANSFER_SIDES:
            asset = trade['asset']
            qty = trade['quantity'] or Decimal('0')
            if qty <= 0:
                continue
            if asset in USD_QUOTE_ASSETS:
                if stablecoin_cash:
                    if side == SIDE_DEPOSIT:
                        cash_in(asset, qty)
                    else:
                        cash_out(asset, qty)
                continue
            if side == SIDE_DEPOSIT:
                cost_usd = trade.get('usd_value')
                if cost_usd is None:
                    rate = usd_rate(asset, when)
                    cost_usd = (qty * rate) if rate is not None else None
                acquire(asset, qty, cost_usd)
            else:
                dispose(asset, qty, None)
            continue
        base, quote = trade['base'], trade['quote']
        qty = trade['quantity'] or Decimal('0')
        quote_qty = trade['quote_quantity'] or Decimal('0')
        commission = trade.get('commission') or Decimal('0')
        fee_asset = trade.get('commission_asset')
        base_fee = commission if fee_asset == base else Decimal('0')
        quote_fee = third_fee = cash_fee = zero
        if commission > 0 and fee_asset and fee_asset != base:
            if fee_asset in USD_QUOTE_ASSETS:
                # Cash, on whatever pair it was charged (the quote of a dollar
                # pair, or a stablecoin fee on a pair quoted in something else).
                if stablecoin_cash:
                    cash_fee = commission
            elif fees_in_other_coins:
                if fee_asset == quote:
                    quote_fee = commission
                else:
                    third_fee = commission
        quote_is_usd = quote in USD_QUOTE_ASSETS
        base_is_cash = is_cash(base)
        rate = Decimal('1') if quote_is_usd else usd_rate(quote, trade['executed_at'])
        quote_usd = (quote_qty * rate) if rate is not None else None

        if trade['side'] == 'BUY':
            if base_is_cash:
                cash_in(base, qty - base_fee)
            else:
                acquire(base, qty - base_fee, quote_usd)
            if not quote_is_usd:
                dispose(quote, quote_qty + quote_fee, quote_usd)
            elif stablecoin_cash:
                cash_out(quote, quote_qty)
            results[trade['key']] = None
        else:
            if base_is_cash:
                # Cost is 1 USD a unit by definition, so the whole sale has a
                # known cost whether or not the tracked balance covers it.
                results[trade['key']] = (
                    quote_usd - qty * one if quote_usd is not None and qty > 0 else None
                )
                cash_out(base, qty + base_fee)
            else:
                results[trade['key']] = dispose(base, qty, quote_usd)
                if base_fee > 0:
                    dispose(base, base_fee, None)
            if not quote_is_usd:
                acquire(quote, quote_qty - quote_fee, quote_usd)
            elif stablecoin_cash:
                cash_in(quote, quote_qty)
        # A coin that was never held has no position to take the fee from.
        if third_fee > 0 and fee_asset in positions:
            dispose(fee_asset, third_fee, None)
        if cash_fee > 0:
            cash_out(fee_asset, cash_fee)
    return results


# Indexes into a `positions` entry of replay_realized_pnl.
POSITION_QTY, POSITION_COST, POSITION_UNCOSTED_QTY, POSITION_FIRST_AT, POSITION_LAST_AT = range(5)

# `side` of a transfer row in the replay.
SIDE_DEPOSIT, SIDE_WITHDRAWAL = 'DEPOSIT', 'WITHDRAWAL'
TRANSFER_SIDES = (SIDE_DEPOSIT, SIDE_WITHDRAWAL)


def transfer_replay_row(transfer, symbol: Optional[str]) -> Dict[str, Any]:
    """A stored transfer (`valuation.load_transfer_events` row) as replay input.

    `quantity` is what moved in or out of the account (`transfer_quantity`: a
    withdrawal's fee is on top of its amount); `usd_value` is the stored USD
    value of a deposit's amount, its cost when known.
    """
    deposit = transfer.direction == TRANSFER_DEPOSIT
    return {
        'key': ('transfer', transfer.id),
        'side': SIDE_DEPOSIT if deposit else SIDE_WITHDRAWAL,
        'asset': symbol,
        'quantity': transfer_quantity(transfer.direction, transfer.amount, transfer.fee),
        'usd_value': transfer.usd_value if deposit else None,
        'executed_at': transfer.occurred_at,
    }


def _replay_order(row: Dict[str, Any]):
    """Replay position of a row: time, then deposits, trades, withdrawals
    (`valuation.event_order`), then id."""
    key = row['key']
    if row['side'] in TRANSFER_SIDES:
        direction = TRANSFER_DEPOSIT if row['side'] == SIDE_DEPOSIT else TRANSFER_WITHDRAWAL
        return event_order(row['executed_at'], transfer_rank(direction), key[1])
    return event_order(row['executed_at'], EVENT_RANK_TRADE, key)


def history_usd_rate(db: Session, max_gap: timedelta = PRICE_MAX_GAP) -> Callable[[str, datetime], Optional[Decimal]]:
    """USD price of an asset (by symbol) at a past moment.

    The rule is `services/analytics/historic_prices.py`, the same one the
    analytics read through `QuoteConverter`: a stored tick within `max_gap` of
    the moment, else that day's stored close, else the current price when the
    moment itself is within `max_gap` of now, else None, so a trade is left
    without a USD value rather than converted at an unrelated rate.

    The returned function has a `preload` attribute that answers many lookups
    up front in a fixed number of statements.
    """
    prices = HistoricPrices(db, max_gap)
    asset_ids: Dict[str, Optional[int]] = {}

    def resolve(symbols: Iterable[str]) -> None:
        unknown = sorted({symbol for symbol in symbols if symbol and symbol not in asset_ids})
        if unknown:
            found = dict(db.query(Asset.symbol, Asset.id).filter(Asset.symbol.in_(unknown)).all())
            for symbol in unknown:
                asset_ids[symbol] = found.get(symbol)

    def lookup(symbol: str, when: datetime) -> Optional[Decimal]:
        if symbol in USD_QUOTE_ASSETS:
            return Decimal('1')
        if symbol is None or when is None:
            return None
        if symbol not in asset_ids:
            resolve([symbol])
        asset_id = asset_ids[symbol]
        if asset_id is None:
            return None
        return prices.price_at(asset_id, when)[0]

    def preload(requests: Iterable[Tuple[str, datetime]]) -> None:
        """Answer many lookups up front. `requests` are (symbol, when)."""
        wanted = [
            (symbol, when) for symbol, when in requests
            if symbol is not None and when is not None and symbol not in USD_QUOTE_ASSETS
        ]
        resolve(symbol for symbol, _when in wanted)
        prices.preload((asset_ids[symbol], when) for symbol, when in wanted)

    lookup.preload = preload
    return lookup


def _merge_transfers(rows: List[Dict[str, Any]], transfers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Trade rows (already in time order) and transfer rows as one stream in
    `_replay_order`. Each transfer goes to its place among the trades' times,
    a deposit before the trades of the same instant and a withdrawal after
    them, so the many trades need no sort key of their own."""
    moments = [row['executed_at'] for row in rows]
    merged: List[Dict[str, Any]] = []
    done = 0
    for transfer in sorted(transfers, key=_replay_order):
        place = bisect_left if transfer['side'] == SIDE_DEPOSIT else bisect_right
        at = place(moments, transfer['executed_at'])
        merged.extend(rows[done:at])
        merged.append(transfer)
        done = at
    merged.extend(rows[done:])
    return merged


# What `load_replay_rows` takes from a trade row, in the order it unpacks them.
_REPLAY_TRADE_FIELDS = (
    'id', 'side', 'base_asset_id', 'quote_asset_id', 'quantity', 'quote_quantity',
    'commission', 'commission_asset', 'executed_at',
)


def load_replay_rows(db: Session, user_id: int,
                     loaded: Optional[Tuple[list, list, Dict[int, str]]] = None) -> Tuple[list, List[Dict[str, Any]]]:
    """(trade rows, replay_realized_pnl input), both in replay order.

    The replay input is the trades plus the user's completed transfers, merged
    into one time-ordered stream; without transfers it is the trades alone.

    `loaded` is (`valuation.load_trades` rows, `load_transfer_events` rows,
    {asset id: symbol} covering both) when the caller has already read the
    user's whole history: nothing is queried then.
    """
    if loaded is not None:
        trades, transfers, symbol_by_id = loaded
    else:
        trades = (
            db.query(*(getattr(Trade, name) for name in _REPLAY_TRADE_FIELDS), Trade.realized_pnl_usd)
            .filter(Trade.user_id == user_id)
            .order_by(Trade.executed_at.asc(), Trade.id.asc())
            .all()
        )
        transfers = load_transfer_events(db, user_id)
    if not trades and not transfers:
        return [], []
    if loaded is None:
        fields = [trade[:-1] for trade in trades]
        asset_ids = {row[2] for row in fields} | {row[3] for row in fields} | {x.asset_id for x in transfers}
        symbol_by_id = dict(db.query(Asset.id, Asset.symbol).filter(Asset.id.in_(asset_ids)).all())
    else:
        fields = map(attrgetter(*_REPLAY_TRADE_FIELDS), trades)

    symbol_of = symbol_by_id.get
    # Unpacked rather than read by name: this runs once per trade of the whole
    # history on every ledger write.
    rows = [
        {
            'key': trade_id,
            'side': side,
            'base': symbol_of(base_id),
            'quote': symbol_of(quote_id),
            'quantity': quantity,
            'quote_quantity': quote_quantity,
            'commission': commission,
            'commission_asset': commission_asset,
            'executed_at': executed_at,
        }
        for (trade_id, side, base_id, quote_id, quantity, quote_quantity,
             commission, commission_asset, executed_at) in fields
    ]
    if transfers:
        rows = _merge_transfers(rows, [transfer_replay_row(x, symbol_of(x.asset_id)) for x in transfers])
    return trades, rows


def recompute_realized_pnl(db: Session, user_id: int, symbols: Optional[set] = None,
                           usd_rate: Optional[Callable[[str, datetime], Optional[Decimal]]] = None,
                           positions: Optional[Dict[str, List[Any]]] = None) -> bool:
    """Set Trade.realized_pnl_usd on the user's trades by replaying all of them,
    together with the user's completed deposits and withdrawals.

    Moving-average cost, per base asset across every pair the user traded (see
    replay_realized_pnl), each sale measured by realize_sell. The whole history
    is replayed whatever `symbols` says, because a trade on one pair changes the position that a sale on another pair is
    measured against. A sale (or the part of one) that exceeds the tracked
    position has no known cost: it is left out, and realized_pnl_usd is NULL
    when nothing is covered or the trade has no USD value.

    Does not touch the Holding table. `positions`, when given, receives the
    replay's end positions (see replay_realized_pnl); it is left empty when the
    user has neither trades nor transfers. Returns whether any trade row was
    written: only those whose stored value differs are.

    First moves an opening balance VaultX dated itself back before the oldest
    record: every change to the history ends here, so it always comes first.
    """
    from services.ledger.transfers import settle_opening_dates

    settle_opening_dates(db, user_id)
    trades, rows = load_replay_rows(db, user_id)
    if not rows:
        return False
    if usd_rate is None:
        usd_rate = history_usd_rate(db)
        # The replay asks for the quote asset's rate once per non-USD trade,
        # and for the asset's rate once per deposit stored without a USD value.
        usd_rate.preload(
            (row['asset'], row['executed_at']) if row['side'] in TRANSFER_SIDES else (row['quote'], row['executed_at'])
            for row in rows
            if row['side'] not in TRANSFER_SIDES or (row['side'] == SIDE_DEPOSIT and row['usd_value'] is None)
        )
    results = replay_realized_pnl(rows, usd_rate, positions)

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
    return bool(ids)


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
        connection = await get_user_connection(user, patient=True)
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
                failed_symbols.append({"symbol": trading_symbol, "error": safe_binance_text(e.message), "binance_code": e.code})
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

        # Trades on pairs that are not quoted in dollars, and fees charged in
        # another coin, are valued at that coin's price on the day. Those daily
        # closes are fetched (public candles, best effort) BEFORE the trades are
        # stored, so the realized P&L recorded below is computed with them.
        price_report = await daily_closes.ensure_user_closes_async(
            user_id, daily_closes.trade_row_needs(all_trades), client
        )

        import_results = await run_in_threadpool(self._import_trades_to_db, all_trades, user_id, db)
        if price_report.get("stored_days") and not (
            import_results["imported_new"] or import_results["updated_existing"]
        ):
            # Nothing new to import, but prices that were missing have arrived:
            # the trades already stored are valued again with them.
            await run_in_threadpool(daily_closes.reprice_user, user_id)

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
            # What could not be priced is listed under `unavailable`.
            "historic_prices": price_report,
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
        from services.ledger.holdings import LedgerReplay, apply_history_cost_basis, publish_change

        wrote = False
        replay = LedgerReplay()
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
                # An account that imports from an exchange follows its
                # balances in quantity; its cost basis follows the history.
                replay.begin(user_id)
                positions: Dict[str, List[Any]] = {}
                recompute_realized_pnl(db, user_id, positions=positions)
                apply_history_cost_basis(db, user_id, positions)
                db.commit()
                replay.positions = positions  # only once they are what is stored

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
                publish_change(user_id, replay)

# Global trade importer instance (stateless: the client is resolved per call)
trade_importer = TradeHistoryImporter()

@router.post("/trades/import", response_model=Dict[str, Any])
async def import_trade_history(
    background_tasks: BackgroundTasks,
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
    started_at = utcnow_naive()
    # After the response (and outside this user's sync lock): closes this
    # import stored also price other accounts' history.
    background_tasks.add_task(daily_closes.reprice_pending)
    try:
        # Same lock the auto-sync scheduler takes, so the two never overlap.
        async with user_sync_guard(user_id):
            result = await trade_importer.import_trade_history(
                current_user, db, symbol, limit, days_back
            )
    except UserSyncBusyError:
        raise  # nothing ran, so there is no failed import to record
    except Exception as e:
        message = e.message if isinstance(e, APIError) else type(e).__name__

        def record_failure():
            db.rollback()
            log_audit_event(db, user_id, "trade_import", f"Trade import failed for '{username}'",
                            entity_type="user", entity_id=user_id, success=False, error_message=message)
            record_import_run(db, user_id, KIND_TRADES, "binance_api", "failed", started_at, error=message)

        await run_in_threadpool(record_failure)
        raise

    def record_success():
        log_audit_event(
            db, user_id, "trade_import",
            f"Trade import for '{username}': {result.get('message', '')}",
            entity_type="user", entity_id=user_id, success=True,
        )
        counts = result.get("import_results") or {}
        record_import_run(
            db, user_id, KIND_TRADES, "binance_api", result.get("status", "success"), started_at,
            imported=counts.get("imported_new", 0), updated=counts.get("updated_existing", 0),
            skipped=counts.get("skipped_duplicates", 0),
        )

    await run_in_threadpool(record_success)
    return result

# One refresh makes up to HISTORIC_PRICE_MAX_CALLS public requests to Binance.
HISTORIC_PRICE_REFRESHES_PER_MINUTE = int(os.getenv('HISTORIC_PRICE_REFRESHES_PER_MINUTE', '4'))


@router.post(
    "/trades/historic-prices/refresh",
    response_model=Dict[str, Any],
    dependencies=[Depends(rate_limited("heavy"))],
)
async def refresh_historic_prices(
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Fetch the daily closing prices the caller's history still lacks, and
    value the history again with whatever is stored now.

    Trades on pairs that are not quoted in dollars, fees charged in another
    coin and deposits recorded without a USD value are valued at the coin's
    price on the day. Those prices are fetched whenever trades or transfers
    arrive; this route is the retry for when that could not be done (Binance
    unreachable at the time) and asks again even for days that were found empty
    recently. `historic_prices.unavailable` lists what still cannot be priced
    and why; such trades keep an unknown USD value, never a guessed one.

    Prices stored here are shared: other accounts whose history they price are
    valued again after this response has been sent, never as part of it.
    """
    user_id = current_user.id
    release_db(db)  # no pooled connection is held while Binance is called
    await run_in_threadpool(
        enforce_rate_limit, "historic_price_refresh", user_id, HISTORIC_PRICE_REFRESHES_PER_MINUTE, 60
    )
    report = await run_sync(daily_closes.ensure_user_closes, user_id, (), None, True)
    # Always: closes another account's refresh stored count for this one too.
    await run_in_threadpool(
        daily_closes.reprice_user, user_id, new_closes=bool(report.get("stored_days"))
    )
    background_tasks.add_task(daily_closes.reprice_pending)
    return {"success": True, "historic_prices": report, "recomputed": True}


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


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def trading_frequency(trades, period_days: int) -> Dict[str, Any]:
    """How often and when the user trades, over the analysed set of trades.

    Every figure counts trades (fills as stored), in UTC:

    - `trades_per_day` / `trades_per_week`: trades divided by the length of the
      requested period (`period_days`), so quiet days pull the rate down;
    - `active_days`: distinct UTC dates with at least one trade, and
      `trades_per_active_day`: trades divided by that;
    - `by_weekday` and `by_hour_utc`: trades per weekday and per hour of day,
      with `busiest_weekday` / `busiest_hour_utc` the largest of each (the
      earliest one on a tie);
    - `average_gap_hours` / `longest_gap_hours`: time between consecutive
      trades, null with fewer than two trades.

    Rates and durations are plain floats (they are not money).
    """
    moments = sorted(t.executed_at for t in trades if t.executed_at is not None)
    total = len(moments)
    by_weekday = {name: 0 for name in _WEEKDAYS}
    by_hour = {str(hour): 0 for hour in range(24)}
    for moment in moments:
        by_weekday[_WEEKDAYS[moment.weekday()]] += 1
        by_hour[str(moment.hour)] += 1
    active_days = len({moment.date() for moment in moments})
    gaps = [(later - earlier).total_seconds() / 3600.0 for earlier, later in zip(moments, moments[1:])]

    busiest_weekday = max(_WEEKDAYS, key=lambda name: by_weekday[name]) if total else None
    busiest_hour = max(range(24), key=lambda hour: by_hour[str(hour)]) if total else None
    period_days = max(int(period_days), 1)
    return {
        "timezone": "UTC",
        "period_days": period_days,
        "active_days": active_days,
        "trades_per_day": round(total / period_days, 4),
        "trades_per_week": round(total * 7 / period_days, 4),
        "trades_per_active_day": round(total / active_days, 4) if active_days else None,
        "busiest_weekday": (
            {"weekday": busiest_weekday, "trades": by_weekday[busiest_weekday]} if total else None
        ),
        "busiest_hour_utc": (
            {"hour": busiest_hour, "trades": by_hour[str(busiest_hour)]} if total else None
        ),
        "by_weekday": by_weekday,
        "by_hour_utc": by_hour,
        "first_trade_at": moments[0].isoformat() if total else None,
        "last_trade_at": moments[-1].isoformat() if total else None,
        "average_gap_hours": round(sum(gaps) / len(gaps), 4) if gaps else None,
        "longest_gap_hours": round(max(gaps), 4) if gaps else None,
    }


# What the two reports below read of a trade, as plain rows: they can cover
# thousands of trades and never need them as ORM entities.
_ANALYSIS_COLUMNS = (
    Trade.id, Trade.symbol, Trade.side, Trade.base_asset_id, Trade.quote_asset_id,
    Trade.quantity, Trade.quote_quantity, Trade.commission, Trade.commission_asset,
    Trade.is_maker, Trade.executed_at, Trade.realized_pnl_usd,
)
_FEE_COLUMNS = (Trade.commission, Trade.commission_asset, Trade.is_maker)
# No figure depends on it; the order in which symbols, days and fee assets are
# listed does, and must not vary with the plan the database picks.
_REPORT_ORDER = (Trade.executed_at.asc(), Trade.id.asc())


def _trade_analysis(db: Session, user_id: int, symbol: Optional[str], days: int) -> Dict[str, Any]:
    """The /trades/analysis body."""
    try:
        start_date = datetime.utcnow() - timedelta(days=days)
        query = db.query(*_ANALYSIS_COLUMNS).filter(
            Trade.user_id == user_id,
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

        trades = query.order_by(*_REPORT_ORDER).all()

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
            "trading_frequency": trading_frequency(trades, days),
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
    user_id = current_user.id
    # Cached for the unfiltered report over a common window only: `symbol` is
    # free text and `days` runs to 365, a key per combination would be unbounded.
    return json_response(user_payload(
        db, user_id, "trade_analysis", (days,), lambda: _trade_analysis(db, user_id, symbol, days),
        cacheable=not symbol and days in CACHED_DAY_WINDOWS,
    ))


def _fee_report(db: Session, user_id: int, days: int) -> Dict[str, Any]:
    """The /trades/fees body."""
    try:
        start_date = datetime.utcnow() - timedelta(days=days)
        trades = (
            db.query(*_FEE_COLUMNS)
            .filter(Trade.user_id == user_id, Trade.executed_at >= start_date)
            .order_by(*_REPORT_ORDER)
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
    user_id = current_user.id
    return json_response(user_payload(
        db, user_id, "trade_fees", (days,), lambda: _fee_report(db, user_id, days),
        cacheable=days in CACHED_DAY_WINDOWS,
    ))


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
                # The most recent trade import (Binance or CSV) and how it
                # ended; null until the first one.
                "last_import": last_import_run(db, current_user.id, KIND_TRADES)
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Status check failed: {str(e)}")