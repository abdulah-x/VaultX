"""
Shared valuation rules for holdings and trades.

Every portfolio / P&L endpoint (and the advisor context) values a holding and
totals trade history through this module, so two endpoints cannot disagree
about the same data.

Holdings
    Price precedence: the live `current_prices` row, then the snapshot stored on
    the holding, then $1 for a USD stablecoin, then (a fiat balance only) the
    newest stored daily close no more than 48 hours old, which the position
    reports as `price_source` "daily_close"; otherwise the holding is
    *unpriced*. An unpriced holding has no value and no unrealized P&L (null),
    and is excluded from total value, from the cost basis behind unrealized P&L
    and its percentage, and from best/worst performer. Totals name the unpriced
    symbols and their cost basis instead of reporting them as a 100% loss.

    Cost basis: a ledger-mode holding is the end position of the shared replay
    (`api/trade_import.replay_realized_pnl`); an exchange-mode holding keeps
    the synced quantity and takes its cost basis from that same replay
    (`services/ledger/holdings.apply_history_cost_basis`). A holding whose
    quantity the replay does not explain at a known cost (unrecorded deposits,
    a partial import, a buy on a pair with no USD rate) carries an estimated
    basis for that part. It stays in the totals, and the totals name it in
    `cost_basis_estimated_assets` (`estimated_basis_symbols`).

Trades
    `Trade.quote_quantity` and `Trade.price` are denominated in the pair's QUOTE
    asset. They are USD only for USD-stablecoin quotes; `QuoteConverter` turns
    the rest into USD at the quote asset's price at the trade time, or reports
    the value as unknown. "The price at the time" is one rule for the whole
    application, `services/analytics/historic_prices.py`: a stored tick near
    the moment, else that day's stored close, else (only for a moment in the
    last two days) the current price, else unknown. A years-old trade is never
    valued at today's price. Unknown values are excluded from USD totals and
    counted, never summed as if they were dollars.

    All-time realized P&L is the sum of `Trade.realized_pnl_usd` over ALL of the
    user's trades, whether or not the asset is still held. NULL on a SELL means
    "unknown", not zero.

Transfers (deposits and withdrawals, the `transfers` table)
    One rule, applied by the recorded-P&L replay (`api/trade_import.py`), the
    replayed P&L section (`api/advanced_pnl.py`), the ledger holdings
    (`services/ledger/holdings.py`) and the growth rate (`irr.py`):

    * only `completed` transfers count, at `occurred_at`, in ONE time-ordered
      stream with the trades (`merged_events`). At the same instant deposits
      come first, then trades, then withdrawals, so a coin can be sold in the
      second it arrives and a withdrawal only takes what the trades left;
    * a deposit is an acquisition of `amount` at its USD value at that time
      (the stored `usd_value`, else the asset's price around then). A deposit
      whose value is unknown is quantity without a cost, exactly like a BUY on
      a pair whose quote has no USD rate: never a zero cost;
    * a withdrawal removes `amount + fee` (the fee is charged on top of what
      was sent on) at the position's average cost. Nothing is realized, on the
      amount or on the fee;
    * USD stablecoins are cash: a position tracked in quantity whose cost is
      fixed at 1 USD a unit. The stablecoin leg of a trade, a stablecoin fee
      and a stablecoin deposit or withdrawal all move it; none of them
      realizes anything or changes another asset's figures; the balance never
      goes below zero (histories are incomplete); selling a stablecoin as the
      BASE of a pair (USDTTRY) realizes proceeds minus 1 USD a unit. The full
      rule is in `replay_realized_pnl`'s docstring.

Cash in the totals (no money is counted twice)
    * Value: a stablecoin balance is a holding worth its price (live, else
      1 USD), in ledger mode from the replay and in exchange mode from the
      sync. The coin it was spent on is no longer cash, so nothing overlaps.
    * Invested, for the ACCOUNT, is the money the user put in: P2P purchases,
      deposits, opening balances, and money that must have come in although no
      record shows it. Trades move that money around inside the account and
      add nothing to it, however often it is spent again. The rule, the
      account's boundary (fiat included), money taken out and the profit
      between them are in `services/analytics/money_flow.py`
      (`AccountPnL.invested_capital`).
    * What was SPENT ON COINS is another figure: the USD cost of every BUY of
      a non-stablecoin plus the USD value of every non-stablecoin deposit
      (`invested_capital`, `AccountPnL.spent_on_coins`). It counts reinvested
      proceeds again at every BUY. Per coin it is the only meaningful base and
      is that coin's invested figure (`AccountPnL.asset_invested`). Cash is
      outside it on every side: a stablecoin deposit, or a stablecoin bought
      with fiat (USDTTRY), is counted when a BUY spends it, not before.
    * The growth rate (`irr.py`) keeps cash outside its boundary: money goes
      in when a stablecoin is spent on a coin and comes out when a coin is
      sold for one, stablecoin transfers are not flows, and stablecoin
      balances are not in its terminal value. It is the return on money while
      it is in coins, not on idle cash.

Percentages
    Unrealized % is unrealized P&L over the remaining (priced) cost basis.
    Total return % is (realized + unrealized) over what was invested: for the
    account the money put in, for one coin what was spent on that coin.
    Neither shrinks when a position is sold down or withdrawn. When holdings
    are unpriced their P&L is left out while the money behind them stays in
    the account's base, because nothing tells which part of it that was.
"""
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from core.cache import cache_get, cache_set, single_flight, user_key
from core.decimal_utils import ZERO, percent
from database.models import Asset, CurrentPrice, Holding, PriceHistory, Trade, Transfer
from services.analytics.fiat_prices import fill_fiat_prices
from services.analytics.historic_prices import PRICE_MAX_GAP, HistoricPrices
from services.analytics.symbols import USD_QUOTE_ASSETS

logger = logging.getLogger(__name__)

# How far a stored price may be from the trade it is used to value (the rule
# itself is in historic_prices.py; the old name is kept for importers).
QUOTE_PRICE_MAX_AGE = PRICE_MAX_GAP

# Trade-derived totals (realized P&L, spent on coins, recorded money in and
# out) are cached per user for this long. They hold no current price, and the
# key carries the user's data version, so `core.cache.bump_user_version` drops
# them at once after a write.
TRADE_TOTALS_TTL_SECONDS = 300

# The same for a result that used an UNSETTLED price (`QuoteConverter`): one
# that can still change although the account's data does not, so nothing bumps
# the version when it does. That is
#   * the price of a moment in the last 48 hours: the rule takes the nearest
#     stored price within 48 hours on EITHER side, and ticks keep arriving on
#     the later side until 48 hours after the moment;
#   * no price at all: a daily close stored for another account's history fills
#     it, and this account is only repriced (and bumped) a while later.
# A price found for an older moment is settled: every tick still to come is
# outside its window, and a daily close stored later for a day in the past is
# followed by a repricing, which bumps the version. (Two maintenance jobs do
# rewrite old ticks without a bump: the 365-day retention and a manual
# `backfill_price_history.py` run. Their effect shows when the entry expires.)
# Dollar-quoted amounts use no stored price, and a value taken from the CURRENT
# price is not cached at all.
UNSETTLED_TTL_SECONDS = 30


# Stands in for the entry name in a key template (see `trade_key_template`).
_KEY_NAME = "{name}"


def trade_key_template(user_id: int, asset_id: Optional[int]) -> str:
    """A `core.cache.user_key` with the entry name left open, bound to the
    user's data version as it is NOW.

    Anything derived from trade rows must be stored under the version that was
    current BEFORE those rows were read. `user_key` reads the version at the
    moment it is called; if a write lands between the read of the rows and that
    call, the old rows' result is stored under the new version and served as
    current until it expires. So: take the template first, load the rows, and
    key everything derived from them with `named_key(template, ...)`.
    """
    return user_key(user_id, _KEY_NAME, asset_id if asset_id is not None else "all")


def named_key(template: str, name: str) -> str:
    return template.replace(_KEY_NAME, name)


# ── Holdings ────────────────────────────────────────────────────────────────

@dataclass
class Position:
    holding: Holding
    asset_id: int
    symbol: str
    name: str
    quantity: Decimal
    average_cost: Decimal
    cost_basis: Decimal
    price: Optional[Decimal]
    price_source: Optional[str]  # "live" | "snapshot" | "stablecoin" | "daily_close" | None
    # The recorded trades and transfers do not explain the whole quantity at
    # a known cost, so (part of) the cost basis is an estimate.
    basis_estimated: bool = False

    @property
    def price_available(self) -> bool:
        return self.price is not None

    @property
    def value(self) -> Optional[Decimal]:
        if self.quantity == 0:
            return ZERO
        return self.quantity * self.price if self.price is not None else None

    @property
    def unrealized(self) -> Optional[Decimal]:
        value = self.value
        return value - self.cost_basis if value is not None else None

    @property
    def unrealized_pct(self) -> Optional[Decimal]:
        unrealized = self.unrealized
        return percent(unrealized, self.cost_basis) if unrealized is not None else None

    @property
    def is_open(self) -> bool:
        return self.quantity > 0

    @property
    def is_priced(self) -> bool:
        return self.value is not None


def resolve_price(
    symbol: str, live_price: Optional[Decimal], snapshot_price: Optional[Decimal]
) -> Tuple[Optional[Decimal], Optional[str]]:
    """Apply the price precedence; a zero or negative price is not a price."""
    if live_price is not None and live_price > 0:
        return Decimal(str(live_price)), "live"
    if snapshot_price is not None and snapshot_price > 0:
        return Decimal(str(snapshot_price)), "snapshot"
    if symbol in USD_QUOTE_ASSETS:
        return Decimal("1"), "stablecoin"
    return None, None


def load_positions(
    db: Session,
    user_id: int,
    include_zero: bool = False,
    asset_id: Optional[int] = None,
) -> List[Position]:
    return _load_positions(db, user_id, include_zero, asset_id)[0]


def _load_positions(
    db: Session, user_id: int, include_zero: bool, asset_id: Optional[int],
    history: Optional["AccountHistory"] = None,
) -> Tuple[List[Position], Dict[int, Optional[Decimal]]]:
    """Positions plus each listed asset's live price (None when it has none).

    `history` is the account's history when the caller reads it too: the
    replay behind the estimated-basis flag then uses the same rows, and its
    converter learns the symbols and live prices read here."""
    query = (
        db.query(Holding, Asset, CurrentPrice.price_usd)
        .join(Asset, Holding.asset_id == Asset.id)
        .outerjoin(CurrentPrice, Asset.id == CurrentPrice.asset_id)
        .filter(Holding.user_id == user_id)
    )
    if not include_zero:
        query = query.filter(Holding.total_quantity > 0)
    if asset_id is not None:
        query = query.filter(Holding.asset_id == asset_id)

    positions = []
    live: Dict[int, Optional[Decimal]] = {}
    # Stated, or the list order follows whatever plan the database picks and
    # changes from one request to the next.
    rows = query.order_by(Holding.id).all()
    for _holding, asset, live_price in rows:
        live[asset.id] = live_price if live_price is not None and live_price > 0 else None
    if history is not None:
        history.converter.seed({asset.id: asset.symbol for _holding, asset, _price in rows}, live)
    estimated = estimated_basis_symbols(
        db, user_id, {asset.symbol: holding.total_quantity or ZERO for holding, asset, _price in rows}, history
    )
    for holding, asset, live_price in rows:
        quantity = holding.total_quantity or ZERO
        average_cost = holding.average_cost_usd or ZERO
        cost_basis = (
            holding.total_cost_usd if holding.total_cost_usd is not None else quantity * average_cost
        )
        price, source = resolve_price(asset.symbol, live_price, holding.current_price_usd)
        positions.append(Position(
            holding=holding,
            asset_id=asset.id,
            symbol=asset.symbol,
            name=asset.name,
            quantity=quantity,
            average_cost=average_cost,
            cost_basis=cost_basis,
            price=price,
            price_source=source,
            basis_estimated=asset.symbol in estimated,
        ))
    # Last step of the precedence, fiat balances only: the newest stored daily
    # close within the 48 h window (services/analytics/fiat_prices.py).
    fill_fiat_prices(db, positions)
    return positions, live


# Quantity each asset's replay ends with at a known cost, and that cost, cached
# per user and data version (they depend on the history alone, not on current
# prices).
_COSTED_QUANTITIES = "costed_quantities2"
COSTED_QUANTITIES_TTL_SECONDS = 300


def _dump_costed(positions: Dict[str, List[Any]]) -> List[List[str]]:
    from api.trade_import import POSITION_COST, POSITION_QTY

    return [
        [symbol, str(position[POSITION_QTY]), str(position[POSITION_COST])]
        for symbol, position in positions.items()
        if symbol and position[POSITION_QTY] > 0
    ]


def _restore_costed(cached: Any) -> Optional[Dict[str, Tuple[Decimal, Decimal]]]:
    """The cached {symbol: (quantity, cost)}, or None when missing or malformed."""
    if not isinstance(cached, list):
        return None
    try:
        return {str(symbol): (Decimal(quantity), Decimal(cost)) for symbol, quantity, cost in cached}
    except (TypeError, ValueError, ArithmeticError) as e:
        logger.warning("ignoring malformed cached costed quantities: %s", e)
        return None


def replayed_costed(
    db: Session, user_id: int, history: Optional["AccountHistory"] = None
) -> Dict[str, Tuple[Decimal, Decimal]]:
    """{asset symbol: (quantity the user's trades and completed transfers leave
    at a known cost, that cost in USD)} (the shared replay's end positions;
    positive only).

    `history` lets a request that reads the account's history anyway replay
    the rows and prices it already has; the result is the same."""
    # The key is taken before the rows are read (see `trade_key_template`).
    template = history.full_template if history is not None else trade_key_template(user_id, None)
    key = named_key(template, _COSTED_QUANTITIES)
    costed = _restore_costed(cache_get(key))
    if costed is not None:
        return costed
    # Imported here: services.ledger imports this module.
    from services.ledger.holdings import replay_positions

    with single_flight(key):
        costed = _restore_costed(cache_get(key))
        if costed is not None:
            return costed
        positions = history.replay() if history is not None else replay_positions(db, user_id)
        dumped = _dump_costed(positions)
        cache_set(key, dumped, COSTED_QUANTITIES_TTL_SECONDS)
        return _restore_costed(dumped)


def seed_costed_quantities(user_id: int, version: int, positions: Dict[str, List[Any]]) -> bool:
    """Store what `replayed_costed` would compute, from the end
    `positions` of a replay a write has just made, under the data version that
    write's `bump_user_version` produced. Call it after that bump. `version`
    is `user_version` as it was BEFORE the write read the history.

    Stored only when exactly one bump has happened since then, the write's
    own. Any other change to the user's data that the replay may have missed
    either was bumped in between (then the count is off and nothing is stored)
    or will be bumped later (then what is stored here becomes unreachable, as
    every cached result does)."""
    key = named_key(trade_key_template(user_id, None), _COSTED_QUANTITIES)
    if version < 0 or not key.startswith(f"u:{int(user_id)}:v{version + 1}:"):
        return False
    return cache_set(key, _dump_costed(positions), COSTED_QUANTITIES_TTL_SECONDS)


def estimated_basis_symbols(
    db: Session, user_id: int, held: Dict[str, Decimal], history: Optional["AccountHistory"] = None
) -> set:
    """Symbols among `held` ({symbol: quantity}) whose cost basis is partly or
    wholly an estimate: the history does not explain the held quantity at a
    known cost (`services/ledger/holdings.history_covers`). USD stablecoins
    never are: their cost is 1 USD a unit by definition."""
    open_symbols = {
        symbol: quantity for symbol, quantity in held.items()
        if quantity is not None and quantity > 0 and symbol not in USD_QUOTE_ASSETS
    }
    if not open_symbols:
        return set()
    from services.ledger.holdings import history_covers

    costed = replayed_costed(db, user_id, history)
    return {
        symbol for symbol, quantity in open_symbols.items()
        if not history_covers(quantity, costed.get(symbol, (ZERO, ZERO))[0])
    }


@dataclass
class PortfolioTotals:
    total_value: Decimal = ZERO          # priced holdings only
    cost_basis: Decimal = ZERO           # remaining cost basis of priced holdings
    unrealized: Decimal = ZERO
    unpriced_assets: List[str] = field(default_factory=list)
    unpriced_cost_basis: Decimal = ZERO
    # Open holdings whose cost basis is (partly) an estimate; they ARE in the totals.
    cost_basis_estimated_assets: List[str] = field(default_factory=list)
    asset_count: int = 0                 # open positions, priced or not
    profitable: int = 0
    losing: int = 0

    @property
    def unrealized_pct(self) -> Decimal:
        return percent(self.unrealized, self.cost_basis)


def summarize_positions(positions: Iterable[Position]) -> PortfolioTotals:
    totals = PortfolioTotals()
    for p in positions:
        if not p.is_open:
            continue
        totals.asset_count += 1
        if p.basis_estimated:
            totals.cost_basis_estimated_assets.append(p.symbol)
        if not p.is_priced:
            totals.unpriced_assets.append(p.symbol)
            totals.unpriced_cost_basis += p.cost_basis
            continue
        totals.total_value += p.value
        totals.cost_basis += p.cost_basis
        totals.unrealized += p.unrealized
        if p.unrealized > 0:
            totals.profitable += 1
        elif p.unrealized < 0:
            totals.losing += 1
    totals.unpriced_assets.sort()
    totals.cost_basis_estimated_assets.sort()
    return totals


def unpriced_fields(totals: PortfolioTotals) -> Dict:
    """The fields every totals object carries so a UI can explain exclusions."""
    return {
        "unpriced_assets": totals.unpriced_assets,
        "unpriced_cost_basis": totals.unpriced_cost_basis,
        "cost_basis_estimated_assets": totals.cost_basis_estimated_assets,
    }


def performer_brief(position: Position, key: str = "symbol") -> Dict:
    return {
        key: position.symbol,
        "unrealized_pnl": position.unrealized,
        "unrealized_pnl_percentage": position.unrealized_pct,
    }


def best_and_worst(positions: Iterable[Position]) -> Tuple[Optional[Position], Optional[Position]]:
    """Best/worst open, priced positions by unrealized %; None when not a gain/loss."""
    ranked = sorted(
        (p for p in positions if p.is_open and p.is_priced and p.cost_basis > 0),
        key=lambda p: p.unrealized_pct,
        reverse=True,
    )
    if not ranked:
        return None, None
    best = ranked[0] if ranked[0].unrealized_pct > 0 else None
    worst = ranked[-1] if ranked[-1].unrealized_pct < 0 else None
    return best, worst


# One indexed probe per asset for its last stored price inside a bounded window;
# an unbounded "latest row before X" would walk the whole tick history.
_PRICES_AT_SQL = text(
    """
    SELECT a.id AS asset_id, p.price_usd AS price
    FROM assets a
    JOIN LATERAL (
        SELECT ph.price_usd
        FROM price_history ph
        WHERE ph.asset_id = a.id
          AND ph.timestamp <= :moment
          AND ph.timestamp >= :floor
        ORDER BY ph.timestamp DESC
        LIMIT 1
    ) p ON TRUE
    WHERE a.id IN :asset_ids
    """
).bindparams(bindparam("asset_ids", expanding=True))


def load_prices_at(
    db: Session, asset_ids: List[int], moment: datetime, max_age: timedelta
) -> Dict[int, Decimal]:
    """Each asset's last stored price at or before `moment`, no older than `max_age`."""
    if not asset_ids:
        return {}
    rows = db.execute(
        _PRICES_AT_SQL,
        {"moment": moment, "floor": moment - max_age, "asset_ids": list(asset_ids)},
    ).all()
    return {asset_id: price for asset_id, price in rows if price is not None and price > 0}


# ── Trades ──────────────────────────────────────────────────────────────────

# Every Trade column a P&L / portfolio / advisor caller reads. Loading these as
# plain rows skips building an ORM entity per trade for the whole history.
_TRADE_COLUMNS = (
    Trade.id,
    Trade.user_id,
    Trade.binance_order_id,
    Trade.binance_trade_id,
    Trade.symbol,
    Trade.base_asset_id,
    Trade.quote_asset_id,
    Trade.side,
    Trade.order_type,
    Trade.quantity,
    Trade.price,
    Trade.quote_quantity,
    Trade.commission,
    Trade.commission_asset,
    Trade.is_maker,
    Trade.status,
    Trade.executed_at,
    Trade.realized_pnl_usd,
    Trade.realized_pnl_percentage,
)


def load_trades(db: Session, user_id: int, asset_id: Optional[int] = None) -> List[Trade]:
    """The user's full trade history in execution order.

    Read-only rows carrying the columns in `_TRADE_COLUMNS` under the same
    attribute names as `Trade` (no `notes`, `created_at`, `import_source` or
    relationships).
    """
    query = db.query(*_TRADE_COLUMNS).filter(Trade.user_id == user_id)
    if asset_id is not None:
        query = query.filter(Trade.base_asset_id == asset_id)
    return query.order_by(Trade.executed_at.asc(), Trade.id.asc()).all()


# ── Transfers as ledger events (the rule is in the module docstring) ────────

TRANSFER_DEPOSIT = "deposit"
TRANSFER_WITHDRAWAL = "withdrawal"
# The only status that moved a balance.
COUNTED_TRANSFER_STATUS = "completed"

# Order of events that share an instant.
EVENT_RANK_DEPOSIT, EVENT_RANK_TRADE, EVENT_RANK_WITHDRAWAL = 0, 1, 2

_TRANSFER_COLUMNS = (
    Transfer.id,
    Transfer.asset_id,
    Transfer.direction,
    Transfer.amount,
    Transfer.fee,
    Transfer.occurred_at,
    Transfer.usd_value,
    Transfer.kind,
    Transfer.fiat_currency,
    Transfer.fiat_amount,
)


def load_transfer_events(db: Session, user_id: int, asset_id: Optional[int] = None) -> list:
    """The user's completed transfers, oldest first, in one statement.

    Read-only rows: id, asset_id, direction, amount, fee, occurred_at (naive
    UTC), usd_value (USD value of `amount` at `occurred_at`, or None), kind,
    and fiat_currency and fiat_amount of a P2P order (or None).
    """
    query = db.query(*_TRANSFER_COLUMNS).filter(
        Transfer.user_id == user_id, Transfer.status == COUNTED_TRANSFER_STATUS
    )
    if asset_id is not None:
        query = query.filter(Transfer.asset_id == asset_id)
    return query.order_by(Transfer.occurred_at.asc(), Transfer.id.asc()).all()


def transfer_quantity(direction: str, amount: Optional[Decimal], fee: Optional[Decimal]) -> Decimal:
    """How much of the asset a transfer moved in or out of the account.

    A deposit credits `amount` (a fee recorded on a deposit was paid before it
    arrived and is informational). A withdrawal takes `amount + fee`: `amount`
    is what was sent on and the fee is charged on top of it, which is how
    Binance reports a withdrawal (`amount`, `transactionFee`).
    """
    amount = amount or ZERO
    if direction == TRANSFER_WITHDRAWAL:
        return amount + (fee or ZERO)
    return amount


def transfer_rank(direction: str) -> int:
    return EVENT_RANK_DEPOSIT if direction == TRANSFER_DEPOSIT else EVENT_RANK_WITHDRAWAL


def event_order(moment: Optional[datetime], rank: int, row_id: Any) -> Tuple[datetime, int, Any]:
    """Sort key of one event in the merged stream: time, then deposits before
    trades before withdrawals, then id. An event without a time goes last."""
    if moment is None:
        moment = datetime.max
    elif moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment, rank, row_id if row_id is not None else 0


def merged_events(trades: Iterable[Trade], transfers: Optional[Iterable[Any]]) -> Iterable[Tuple[bool, Any]]:
    """`(is_transfer, row)` for every trade and transfer, in replay order.

    Without transfers the trades are passed through untouched, in the order
    they were given.
    """
    transfers = list(transfers) if transfers else []
    if not transfers:
        return ((False, trade) for trade in trades)
    events = [
        (event_order(t.executed_at, EVENT_RANK_TRADE, t.id), False, t) for t in trades
    ] + [
        (event_order(x.occurred_at, transfer_rank(x.direction), x.id), True, x) for x in transfers
    ]
    events.sort(key=lambda event: event[0])
    return ((is_transfer, row) for _key, is_transfer, row in events)


class TradeHistory(Sequence):
    """A trade list that is read from the database on first use.

    `AccountPnL.trades` is one of these, so an endpoint that only reports the
    cached totals never loads the history. It behaves as a read-only list.
    `cache_scope` is `(user_id, asset_id)` for a history that is exactly what
    `load_trades(db, user_id, asset_id)` returns, which lets `irr.py` cache what
    it derives from it. `key_template` (`trade_key_template`) must have been
    taken before the rows were, or will be, loaded: it carries the only data
    version a result derived from these rows may be stored under. Without one,
    `cache_key` is None and nothing derived from the history is cached.
    """

    def __init__(
        self,
        loader: Callable[[], List[Trade]],
        cache_scope: Optional[Tuple[int, Optional[int]]] = None,
        key_template: Optional[str] = None,
    ):
        self._loader = loader
        self._rows: Optional[List[Trade]] = None
        self.cache_scope = cache_scope
        self._key_template = key_template if cache_scope is not None else None

    def cache_key(self, name: str) -> Optional[str]:
        """Cache key for `name`, something derived from exactly these rows, at
        the data version they were read under; None when that is not known."""
        return named_key(self._key_template, name) if self._key_template else None

    @property
    def loaded(self) -> bool:
        return self._rows is not None

    def rows(self) -> List[Trade]:
        if self._rows is None:
            self._rows = self._loader()
        return self._rows

    def __len__(self) -> int:
        return len(self.rows())

    def __getitem__(self, index):
        return self.rows()[index]

    def __iter__(self):
        return iter(self.rows())

    def __eq__(self, other):
        if isinstance(other, TradeHistory):
            other = other.rows()
        return self.rows() == other

    __hash__ = None

    def __repr__(self) -> str:
        return f"TradeHistory({self._rows!r})" if self.loaded else "TradeHistory(<not loaded>)"


class TransferHistory(TradeHistory):
    """`load_transfer_events` rows, read on first use (`AccountPnL.transfers`)."""


_ONE = Decimal("1")


class QuoteConverter:
    """USD value of amounts denominated in a trade's quote asset.

    Identity for USD stablecoins. Otherwise the quote asset's price at the
    trade time by the rule in `historic_prices.py`: a stored tick near the
    moment, else that day's stored close, else the current price when the
    moment is in the last two days, else None (unknown). The recorded realized
    P&L (`api/trade_import.py::history_usd_rate`) reads the same rule, so the
    two cannot value one trade differently.

    `preload` / `preload_prices` resolve everything a batch of trades needs in a
    fixed number of statements; anything not preloaded is looked up on demand.
    Every answer is remembered for the converter's lifetime (one request), so a
    trade valued by several sections of one response is resolved once.
    """

    def __init__(self, db: Session):
        self.db = db
        self._symbols: Dict[int, str] = {}
        self._ids: Dict[str, Optional[int]] = {}
        self._usd_ids: set = set()  # the ids among `_symbols` that are USD stablecoins
        self._current: Dict[int, Optional[Decimal]] = {}
        self._prices = HistoricPrices(db)
        # (asset id, moment) -> (price, from the current price?, unsettled?)
        self._answers: Dict[Tuple[int, datetime], Tuple[Optional[Decimal], bool, bool]] = {}
        # Times `asset_usd_price` had no stored price for a recent moment and
        # answered with the current one: a result that used it is not purely
        # historical (it moves with the market) and must not be cached.
        self.current_price_fallbacks = 0
        # Times it answered with a price that may still change, or with none:
        # a result that used it is cached briefly (`UNSETTLED_TTL_SECONDS`).
        self.unsettled_prices = 0

    def _register(self, asset_id: int, symbol: str) -> None:
        self._symbols[asset_id] = symbol
        self._ids[symbol] = asset_id
        if symbol in USD_QUOTE_ASSETS:
            self._usd_ids.add(asset_id)

    def seed(
        self,
        symbols: Optional[Dict[int, str]] = None,
        current: Optional[Dict[int, Optional[Decimal]]] = None,
    ) -> "QuoteConverter":
        """Register already-known asset symbols / current prices (no query)."""
        for asset_id, symbol in (symbols or {}).items():
            if asset_id not in self._symbols:
                self._register(asset_id, symbol)
        for asset_id, price in (current or {}).items():
            self._current.setdefault(asset_id, price)
        return self

    def preload(self, trades: Iterable[Trade]) -> "QuoteConverter":
        """Symbols and current prices of the trades' assets, and the historic
        rate of every non-USD-quoted trade, in at most two statements."""
        trades = trades if isinstance(trades, (list, tuple)) else list(trades)
        ids = set()
        for t in trades:
            ids.add(t.base_asset_id)
            ids.add(t.quote_asset_id)
        self._load_assets(ids)
        usd_ids = self._usd_ids
        self.preload_prices(
            (t.quote_asset_id, t.executed_at)
            for t in trades
            if t.executed_at is not None
            and t.quote_asset_id is not None
            and t.quote_asset_id not in usd_ids
        )
        return self

    def _load_assets(self, ids: Iterable[Optional[int]]) -> None:
        """Symbols and current prices of the assets not known yet (one statement)."""
        missing = [
            i for i in set(ids) if i is not None and (i not in self._symbols or i not in self._current)
        ]
        if not missing:
            return
        rows = (
            self.db.query(Asset.id, Asset.symbol, CurrentPrice.price_usd)
            .outerjoin(CurrentPrice, Asset.id == CurrentPrice.asset_id)
            .filter(Asset.id.in_(missing))
            .all()
        )
        for asset_id, symbol, price in rows:
            if asset_id not in self._symbols:
                self._register(asset_id, symbol)
            self._current.setdefault(asset_id, price if price is not None and price > 0 else None)

    def preload_transfers(self, transfers: Iterable[Any]) -> "QuoteConverter":
        """What `transfer_usd` needs for these transfers: their assets, and the
        historic price of every one stored without a USD value."""
        transfers = transfers if isinstance(transfers, (list, tuple)) else list(transfers)
        if not transfers:
            return self
        self._load_assets(x.asset_id for x in transfers)
        self.preload_prices(
            (x.asset_id, x.occurred_at)
            for x in transfers
            if x.usd_value is None and x.occurred_at is not None
        )
        return self

    def transfer_usd(self, transfer: Any) -> Optional[Decimal]:
        """USD value of a transfer's `amount` when it happened: the value
        stored with it, else `amount` at the asset's price around that time,
        else None (unknown)."""
        if transfer.usd_value is not None:
            return transfer.usd_value
        if transfer.amount is None or transfer.occurred_at is None:
            return None
        price = self.asset_usd_price(transfer.asset_id, transfer.occurred_at)
        return transfer.amount * price if price is not None else None

    def preload_prices(self, pairs: Iterable[Tuple[int, datetime]]) -> "QuoteConverter":
        """Resolve `asset_usd_price`'s stored price for every (asset_id, moment)
        pair in a fixed number of statements."""
        self._prices.preload(
            (asset_id, at)
            for asset_id, at in pairs
            if asset_id is not None and at is not None and self._symbols.get(asset_id) not in USD_QUOTE_ASSETS
        )
        return self

    def known_symbols(self) -> Dict[int, str]:
        """{asset id: symbol} of every asset looked up so far."""
        return self._symbols

    def history_rate(self, symbol: str, at: datetime) -> Optional[Decimal]:
        """`trade_import.history_usd_rate`'s answer from the prices already
        loaded here, for a replay of the same rows. Not counted in
        `current_price_fallbacks` / `unsettled_prices`: what the replay looks
        up says nothing about the totals computed next to it."""
        if symbol in USD_QUOTE_ASSETS:
            return _ONE
        if symbol is None or at is None:
            return None
        asset_id = self.asset_id(symbol)
        return self._prices.price_at(asset_id, at, self.current_price)[0] if asset_id is not None else None

    def symbol(self, asset_id: int) -> str:
        if asset_id not in self._symbols:
            row = self.db.query(Asset.symbol).filter(Asset.id == asset_id).first()
            if row:
                self._register(asset_id, row[0])
            else:
                self._symbols[asset_id] = ""
        return self._symbols[asset_id]

    def asset_id(self, symbol: str) -> Optional[int]:
        if symbol not in self._ids:
            row = self.db.query(Asset.id).filter(Asset.symbol == symbol).first()
            if row:
                self._register(row[0], symbol)
            else:
                self._ids[symbol] = None
        return self._ids[symbol]

    def current_price(self, asset_id: int) -> Optional[Decimal]:
        if asset_id not in self._current:
            row = self.db.query(CurrentPrice.price_usd).filter(CurrentPrice.asset_id == asset_id).first()
            price = row[0] if row else None
            self._current[asset_id] = price if price is not None and price > 0 else None
        return self._current[asset_id]

    def asset_usd_price(self, asset_id: int, at: datetime) -> Optional[Decimal]:
        """USD price of an asset at `at` (see class docstring), None when unknown."""
        answer = self._answers.get((asset_id, at))
        if answer is None:
            if self.symbol(asset_id) in USD_QUOTE_ASSETS:
                return _ONE
            price, from_current = self._prices.price_at(asset_id, at, self.current_price)
            answer = price, from_current, price is None or self._prices.is_recent(at)
            self._answers[(asset_id, at)] = answer
        # Counted on every use, remembered or not: a caller compares the
        # counters before and after its own work.
        price, from_current, unsettled = answer
        if from_current:
            self.current_price_fallbacks += 1
        if unsettled:
            self.unsettled_prices += 1
        return price

    def is_usd_quoted(self, trade: Trade) -> bool:
        return self.symbol(trade.quote_asset_id) in USD_QUOTE_ASSETS

    def rate(self, trade: Trade) -> Optional[Decimal]:
        """USD per unit of this trade's quote asset, or None when unknown."""
        if trade.quote_asset_id in self._usd_ids:
            return _ONE  # callers still multiply by it, so exponents do not change
        if trade.executed_at is None:
            return _ONE if self.is_usd_quoted(trade) else None
        return self.asset_usd_price(trade.quote_asset_id, trade.executed_at)

    def quote_usd(self, trade: Trade) -> Optional[Decimal]:
        """USD value of the trade's quote amount, or None when unknown."""
        if trade.quote_quantity is None:
            return None
        rate = self.rate(trade)
        return trade.quote_quantity * rate if rate is not None else None

    def price_usd(self, trade: Trade) -> Optional[Decimal]:
        """The trade's execution price in USD, or None when unknown."""
        if trade.price is None:
            return None
        rate = self.rate(trade)
        return trade.price * rate if rate is not None else None


class AccountHistory:
    """One request's read of an account's trades and completed transfers, with
    the one `QuoteConverter` (and so the one `HistoricPrices`) that values them.

    The estimated-basis replay, the trade totals, the growth rate and the
    trade-based P&L section all need the same rows and the same rates. They
    take them from here, so a request that finds nothing cached reads the
    trades once and resolves each rate once. Everything is read on first use.

    `asset_id` narrows `trades()` and `transfers()` to one asset; the replay
    always covers the whole account. Both cache key templates are taken in the
    constructor, before any row is read (see `trade_key_template`).
    """

    def __init__(self, db: Session, user_id: int, asset_id: Optional[int] = None):
        self.db = db
        self.user_id = user_id
        self.asset_id = asset_id
        self.template = trade_key_template(user_id, asset_id)
        self.full_template = self.template if asset_id is None else trade_key_template(user_id, None)
        self.converter = QuoteConverter(db)
        self._full: Optional[Tuple[List[Trade], list]] = None
        self._trades: Optional[List[Trade]] = None
        self._transfers: Optional[list] = None

    def trades(self) -> List[Trade]:
        """`load_trades(db, user_id, asset_id)`, with its rates preloaded."""
        if self._trades is None:
            if self._full is not None:
                self._trades = [t for t in self._full[0] if t.base_asset_id == self.asset_id]
            else:
                self._trades = load_trades(self.db, self.user_id, asset_id=self.asset_id)
                self.converter.preload(self._trades)
        return self._trades

    def transfers(self) -> list:
        """`load_transfer_events(db, user_id, asset_id)`, with its prices preloaded."""
        if self._transfers is None:
            if self._full is not None:
                self._transfers = [x for x in self._full[1] if x.asset_id == self.asset_id]
            else:
                self._transfers = load_transfer_events(self.db, self.user_id, asset_id=self.asset_id)
                self.converter.preload_transfers(self._transfers)
        return self._transfers

    def replay(self) -> Dict[str, List[Any]]:
        """What `services.ledger.holdings.replay_positions` returns, from the
        rows and prices held here: the same replay over the same input."""
        from api.trade_import import load_replay_rows, replay_realized_pnl

        if self.asset_id is None:
            trades, transfers = self.trades(), self.transfers()
        else:
            trades, transfers = load_trades(self.db, self.user_id), load_transfer_events(self.db, self.user_id)
            self.converter.preload(trades).preload_transfers(transfers)
            self._full = trades, transfers
        _trades, rows = load_replay_rows(
            self.db, self.user_id, loaded=(trades, transfers, self.converter.known_symbols())
        )
        positions: Dict[str, List[Any]] = {}
        replay_realized_pnl(rows, self.converter.history_rate, positions)
        return positions


@dataclass
class VolumeTotals:
    total_usd: Decimal = ZERO
    counted: int = 0
    non_usd_trades_excluded: int = 0

    @property
    def average_usd(self) -> Decimal:
        return self.total_usd / self.counted if self.counted else ZERO


def usd_volume(trades: Iterable[Trade], converter: QuoteConverter) -> VolumeTotals:
    totals = VolumeTotals()
    for t in trades:
        usd = converter.quote_usd(t)
        if usd is None:
            totals.non_usd_trades_excluded += 1
            continue
        totals.total_usd += usd
        totals.counted += 1
    return totals


@dataclass
class RealizedTotals:
    total: Decimal = ZERO
    by_asset: Dict[int, Decimal] = field(default_factory=dict)
    known_trades: int = 0
    unknown_realized_trades: int = 0


def realized_totals(trades: Iterable[Trade]) -> RealizedTotals:
    """Sum recorded realized P&L; a SELL without one is unknown, not zero."""
    totals = RealizedTotals()
    for t in trades:
        if t.realized_pnl_usd is None:
            if t.side == "SELL":
                totals.unknown_realized_trades += 1
            continue
        totals.total += t.realized_pnl_usd
        totals.known_trades += 1
        totals.by_asset[t.base_asset_id] = totals.by_asset.get(t.base_asset_id, ZERO) + t.realized_pnl_usd
    return totals


@dataclass
class InvestedCapital:
    total: Decimal = ZERO
    by_asset: Dict[int, Decimal] = field(default_factory=dict)
    non_usd_trades_excluded: int = 0
    # Deposits whose USD value is unknown: left out of the total, and counted.
    deposits_without_usd_value: int = 0


def invested_capital(
    trades: Iterable[Trade], converter: QuoteConverter, transfers: Optional[Iterable[Any]] = None
) -> InvestedCapital:
    """What was spent on coins: the USD cost of every BUY of a non-stablecoin
    plus the USD value of every non-stablecoin deposit, all-time.

    Per coin (`by_asset`) this is the coin's invested figure. The total is NOT
    what the user invested: money that comes back from a sale and is spent
    again counts at every BUY. That figure is `money_flow.py`'s.

    A deposit is an acquisition at its USD value (module docstring). USD
    stablecoins are cash and stay out: a stablecoin deposit, or a stablecoin
    bought with fiat, is counted when a BUY spends it, and counting it here
    too would put the same dollars in twice ("Cash in the totals" in the
    module docstring). Withdrawals, like sells, do not reduce it.
    """
    capital = InvestedCapital()
    for t in trades:
        if t.side != "BUY":
            continue
        if converter.symbol(t.base_asset_id) in USD_QUOTE_ASSETS:
            continue  # fiat turned into cash: the BUY that spends the cash counts
        usd = converter.quote_usd(t)
        if usd is None:
            capital.non_usd_trades_excluded += 1
            continue
        capital.total += usd
        capital.by_asset[t.base_asset_id] = capital.by_asset.get(t.base_asset_id, ZERO) + usd
    for x in transfers or ():
        if x.direction != TRANSFER_DEPOSIT or converter.symbol(x.asset_id) in USD_QUOTE_ASSETS:
            continue
        usd = converter.transfer_usd(x)
        if usd is None:
            capital.deposits_without_usd_value += 1
            continue
        capital.total += usd
        capital.by_asset[x.asset_id] = capital.by_asset.get(x.asset_id, ZERO) + usd
    return capital


def return_base(invested: Decimal, remaining_cost_basis: Decimal) -> Decimal:
    """Base for ONE COIN's total-return percentage.

    What was spent on it in BUY trades and deposits, but never less than the
    cost basis still held: holdings that arrived without a recorded BUY or
    deposit (a balance sync) carry a cost basis that the history does not show.
    The account has no such floor: there those holdings enter as estimated
    money in (`money_flow.py`).
    """
    return max(invested, remaining_cost_basis)


@dataclass
class AccountPnL:
    """Everything the summary endpoints report, computed once."""
    positions: List[Position]
    totals: PortfolioTotals
    trades: Sequence  # TradeHistory: a read-only list of trade rows, loaded on first use
    realized: RealizedTotals
    capital: InvestedCapital
    converter: QuoteConverter
    # TransferHistory: completed transfers (`load_transfer_events`), loaded on first use
    transfers: Sequence = ()
    # money_flow.MoneySummary; None when the figures are narrowed to one asset
    money: Any = None

    @property
    def total_pnl(self) -> Decimal:
        return self.totals.unrealized + self.realized.total

    @property
    def invested_capital(self) -> Decimal:
        """The base of the total return: the money put into the account, or,
        narrowed to one asset, what was spent on that coin."""
        if self.money is not None:
            return self.money.invested
        if self.positions:
            return self.asset_invested(self.positions[0])
        return self.capital.total

    @property
    def spent_on_coins(self) -> Decimal:
        """Every BUY of a coin and every coin deposit, reinvested money included."""
        return self.capital.total

    @property
    def total_pnl_pct(self) -> Decimal:
        return percent(self.total_pnl, self.invested_capital)

    def asset_invested(self, position: Position) -> Decimal:
        # For a cash position this is simply the cash held (1 USD a unit).
        return return_base(self.capital.by_asset.get(position.asset_id, ZERO), position.cost_basis)

    def summary_fields(self) -> Dict:
        """Totals shared verbatim by /pnl, /pnl/summary and /pnl/details."""
        totals = self.totals
        return {
            "total_portfolio_value": totals.total_value,
            "total_invested": totals.cost_basis,
            "total_invested_capital": self.invested_capital,
            "total_spent_on_coins": self.spent_on_coins,
            "total_unrealized_pnl": totals.unrealized,
            "total_unrealized_pnl_percentage": totals.unrealized_pct,
            "total_realized_pnl": self.realized.total,
            "total_pnl": self.total_pnl,
            "total_pnl_percentage": self.total_pnl_pct,
            "asset_count": totals.asset_count,
            "profitable_assets": totals.profitable,
            "losing_assets": totals.losing,
            "unknown_realized_trades": self.realized.unknown_realized_trades,
            "non_usd_trades_excluded": self.capital.non_usd_trades_excluded,
            "deposits_without_usd_value": self.capital.deposits_without_usd_value,
            **unpriced_fields(totals),
        }


# ── Cached trade totals ─────────────────────────────────────────────────────
# Decimals travel as `str(Decimal)` and come back through `Decimal(str)`, which
# restores the exact value and exponent; dicts travel as ordered pair lists so
# integer keys and insertion order survive JSON.

def _pairs_out(mapping: Dict[int, Decimal]) -> List[List[Any]]:
    return [[key, str(value)] for key, value in mapping.items()]


def _pairs_in(pairs: List[List[Any]]) -> Dict[int, Decimal]:
    return {int(key): Decimal(value) for key, value in pairs}


_TRADE_TOTALS = "trade_totals4"


def _trade_totals_key(user_id: int, asset_id: Optional[int]) -> str:
    return named_key(trade_key_template(user_id, asset_id), _TRADE_TOTALS)


def _dump_trade_totals(
    realized: RealizedTotals, capital: InvestedCapital, symbols: Dict[int, str], flow: Any
) -> Dict[str, Any]:
    return {
        "realized": {
            "total": str(realized.total),
            "by_asset": _pairs_out(realized.by_asset),
            "known_trades": realized.known_trades,
            "unknown_realized_trades": realized.unknown_realized_trades,
        },
        "capital": {
            "total": str(capital.total),
            "by_asset": _pairs_out(capital.by_asset),
            "non_usd_trades_excluded": capital.non_usd_trades_excluded,
            "deposits_without_usd_value": capital.deposits_without_usd_value,
        },
        "symbols": [[asset_id, symbol] for asset_id, symbol in symbols.items()],
        "money": flow.dump() if flow is not None else None,
    }


def _restore_trade_totals(
    payload: Any,
) -> Optional[Tuple[RealizedTotals, InvestedCapital, Dict[int, str], Any]]:
    """The cached totals, or None when the payload is missing or malformed."""
    if not isinstance(payload, dict):
        return None
    from services.analytics.money_flow import MoneyFlow

    try:
        r, c = payload["realized"], payload["capital"]
        realized = RealizedTotals(
            total=Decimal(r["total"]),
            by_asset=_pairs_in(r["by_asset"]),
            known_trades=int(r["known_trades"]),
            unknown_realized_trades=int(r["unknown_realized_trades"]),
        )
        capital = InvestedCapital(
            total=Decimal(c["total"]),
            by_asset=_pairs_in(c["by_asset"]),
            non_usd_trades_excluded=int(c["non_usd_trades_excluded"]),
            deposits_without_usd_value=int(c["deposits_without_usd_value"]),
        )
        symbols = {int(asset_id): str(symbol) for asset_id, symbol in payload["symbols"]}
        flow = MoneyFlow.restore(payload["money"]) if payload["money"] is not None else None
    except (KeyError, TypeError, ValueError, ArithmeticError) as e:
        logger.warning("ignoring malformed cached trade totals: %s", e)
        return None
    return realized, capital, symbols, flow


def load_account_pnl(
    db: Session,
    user_id: int,
    include_zero: bool = False,
    asset_id: Optional[int] = None,
) -> AccountPnL:
    """Positions are always read fresh (they carry current prices). Realized
    totals, what was spent on coins and the recorded money in and out come from
    the per-user cache when it holds them, in which case `trades` and `transfers` are only read if the caller
    uses them. Concurrent requests that find nothing cached compute the totals
    once (`core.cache.single_flight`)."""
    # Imported here: money_flow builds on this module.
    from services.analytics.money_flow import summarize_money

    # Takes the cache keys, before any trade row is read: everything derived
    # from the rows below (these totals, the costed quantities, and the cash
    # flows `irr.py` caches) is keyed by them.
    history = AccountHistory(db, user_id, asset_id)
    key = named_key(history.template, _TRADE_TOTALS)
    cached = _restore_trade_totals(cache_get(key))
    positions = None
    if cached is None:
        with single_flight(key):
            cached = _restore_trade_totals(cache_get(key))
            if cached is None:
                # The positions are read in here too: the replay behind them
                # and these totals then share one read of the history.
                positions, _live = _load_positions(db, user_id, include_zero, asset_id, history)
                cached = _compute_trade_totals(history, key)
    if positions is None:
        positions, _live = _load_positions(db, user_id, include_zero, asset_id, history)
    realized, capital, symbols, flow = cached
    history.converter.seed(symbols)
    totals = summarize_positions(positions)
    return AccountPnL(
        positions=positions,
        totals=totals,
        trades=TradeHistory(history.trades, cache_scope=(user_id, asset_id), key_template=history.template),
        realized=realized,
        capital=capital,
        converter=history.converter,
        transfers=TransferHistory(history.transfers),
        money=summarize_money(flow, positions, totals, lambda: replayed_costed(db, user_id, history))
        if flow is not None else None,
    )


def _compute_trade_totals(
    history: AccountHistory, key: str
) -> Tuple[RealizedTotals, InvestedCapital, Dict[int, str], Any]:
    """The totals from the rows, stored under `key` for as long as they are good for.

    Money in and out crosses the boundary of the whole account, so it is only
    worked out for the whole account."""
    from services.analytics.money_flow import money_flow

    converter = history.converter
    rows, transfer_rows = history.trades(), history.transfers()
    realized = realized_totals(rows)
    fallbacks, unsettled = converter.current_price_fallbacks, converter.unsettled_prices
    capital = invested_capital(rows, converter, transfer_rows)
    flow = money_flow(rows, transfer_rows, converter) if history.asset_id is None else None
    trade_assets = (
        {t.base_asset_id for t in rows} | {t.quote_asset_id for t in rows}
        | {x.asset_id for x in transfer_rows}
    )
    symbols = {a: converter.symbol(a) for a in sorted(a for a in trade_assets if a is not None)}
    if converter.current_price_fallbacks == fallbacks:
        # A BUY or transfer valued at an asset's *current* price moves with the
        # market, so such totals are recomputed on every request instead.
        settled = converter.unsettled_prices == unsettled
        cache_set(
            key, _dump_trade_totals(realized, capital, symbols, flow),
            TRADE_TOTALS_TTL_SECONDS if settled else UNSETTLED_TTL_SECONDS,
        )
    return realized, capital, symbols, flow


def load_realized_totals(db: Session, user_id: int) -> RealizedTotals:
    """All-time realized totals without loading the full trade rows."""
    cached = _restore_trade_totals(cache_get(_trade_totals_key(user_id, None)))
    if cached is not None:
        return cached[0]
    rows = (
        db.query(Trade.base_asset_id, Trade.side, Trade.realized_pnl_usd)
        .filter(Trade.user_id == user_id)
        .order_by(Trade.executed_at.asc(), Trade.id.asc())
        .all()
    )
    return realized_totals(rows)


def commission_prices(db: Session, trades: Iterable[Trade]) -> Dict[str, Decimal]:
    """USD price of each non-stablecoin asset fees were charged in (for `fee_breakdown`)."""
    assets = {t.commission_asset for t in trades if t.commission_asset} - set(USD_QUOTE_ASSETS)
    if not assets:
        return {}
    rows = (
        db.query(Asset.symbol, CurrentPrice.price_usd)
        .join(CurrentPrice, Asset.id == CurrentPrice.asset_id)
        .filter(Asset.symbol.in_(assets))
        .all()
    )
    return {symbol: price for symbol, price in rows if price is not None and price > 0}
