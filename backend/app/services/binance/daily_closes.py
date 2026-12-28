"""
Historic daily closes, fetched from Binance's public daily candles.

`historic_daily_closes` is what lets a years-old trade be valued at that day's
price (the rule is `services/analytics/historic_prices.py`). This module fills
it, for exactly the assets and days one user's history needs:

* the quote asset of every trade that is not quoted in a USD stablecoin
  (ETH/BTC needs the price of BTC);
* every asset a fee was charged in;
* the asset of every completed transfer stored without a USD value;

each from the day before the user's earliest such need up to yesterday (UTC),
and only the days that are not stored yet;

* and yesterday's close of every fiat currency the user holds, because the
  newest close is that holding's CURRENT price (see "Held fiat" below).

Best effort, always. Candles are public market data: no API key is sent and no
account can be reached. Binance being unreachable, a coin Binance never
listed, the emergency switch or the call cap never fail the write or import
that asked; the report says what could not be priced, and the affected trades
simply stay "unknown" until a later attempt (every write and import tries
again; `POST /api/trades/historic-prices/refresh` does it on demand).

Nothing here holds a database connection while it waits on the network: the
plan is read and the session closed, the candles are fetched, and a second
short session stores them.

A fiat currency (TRY, BRL, ...) has no XXXUSDT market; where Binance quotes the
dollar IN it (USDTTRY) the close is read from that market and stored inverted
(1 / close), with a `source` that says so ("binance:1/USDTTRY"). The column is
NUMERIC(38, 18) and the inverse is rounded to 18 places, so a currency worth
0.00006 USD (IDRT, BIDR) keeps 14 significant digits. Inverted closes stored
before that (revision d7e8f9a0b1c2) were rounded to 8 places; the migration
marked their `source` with "@8dp", they go on pricing as before, and a forced
refresh (the refresh route) fetches them again and replaces them.

Held fiat. A fiat balance has no market the price stream could subscribe to,
so its current price is the newest stored close, if that is at most 48 hours
old (`services/analytics/fiat_prices.py`). Keeping yesterday's close stored is
therefore a standing need of every account that holds such a currency: it is
part of `user_needs`, and `refresh_held_fiat_closes` covers every holder from
the worker, outside any request, at one candle request per currency per day.

Closes are stored per asset, so a fetch made for one user also prices other
users' history. Analytics read them at once; what is RECORDED per user
(`Trade.realized_pnl_usd`, ledger holdings) is derived again by
`reprice_pending`, which runs after the response (a background task) and from
the worker, never inside the request that fetched. See "Other accounts" below.
"""
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from binance.exceptions import BinanceAPIException
from sqlalchemy import exists, func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from core.errors import RateLimitError
from core.redis_client import redis_client
from database.connection import SessionLocal
from database.models import Asset, HistoricDailyClose, Holding, Trade, Transfer, User
from services.analytics.historic_prices import PRICE_MAX_GAP
from services.analytics.symbols import USD_QUOTE_ASSETS

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


# Operator switch for the outbound calls. Off: nothing is fetched and old
# non-dollar trades stay unpriced unless the closes are loaded another way.
FETCH_ENABLED = (os.getenv("HISTORIC_PRICE_FETCH_ENABLED") or "true").strip().lower() not in ("false", "0", "no", "off")
# Candle requests one run may make. One request covers 1000 days of one asset,
# so this is far more than a normal account needs; what does not fit is
# reported and picked up by the next run.
MAX_CALLS = _env_int("HISTORIC_PRICE_MAX_CALLS", 40, 1)
# A stretch of days Binance had nothing for (before the listing, a coin it
# never listed) is not asked for again for this long.
RECHECK_SECONDS = _env_int("HISTORIC_PRICE_RECHECK_HOURS", 24, 1) * 3600
# After a failed request an asset is left alone for this long, so a string of
# writes during an outage does not become a string of timeouts.
FAILURE_COOLDOWN_SECONDS = _env_int("HISTORIC_PRICE_FAILURE_COOLDOWN_SECONDS", 300, 1)

KLINE_INTERVAL = "1d"
KLINE_LIMIT = 1000
# Binance spot REST: request weight of GET /api/v3/klines.
KLINE_WEIGHT = 2
# The USD market an asset's price is read from, in order of preference.
PRICE_QUOTES = ("USDT", "BUSD", "USDC")

# Assets Binance prices the dollar IN (USDTTRY) instead of quoting them in
# dollars: fiat currencies and fiat-pegged tokens. Only for these is the
# inverse market tried, after the direct ones (EUR has EURUSDT and never gets
# that far), so a coin Binance never listed costs three requests, not six.
_DEFAULT_INVERSE_ASSETS = (
    "EUR,TRY,BRL,GBP,AUD,RUB,UAH,NGN,ZAR,PLN,RON,ARS,JPY,MXN,CZK,COP,BIDR,IDRT,EURI,AEUR"
)
INVERSE_ASSETS = frozenset(
    part.strip().upper()
    for part in (os.getenv("HISTORIC_PRICE_INVERSE_ASSETS") or _DEFAULT_INVERSE_ASSETS).split(",")
    if part.strip()
)
# historic_daily_closes.close_usd is NUMERIC(38, 18): an inverted close is
# rounded to that here, half up, so what is stored does not depend on the
# database's rounding. 18 places keep 14 significant digits of a currency worth
# 0.00006 USD and 12 of one worth 0.000001 USD; 8 places kept 4 and 2. (The
# division itself carries 28 significant digits, Decimal's default context.)
_CLOSE_QUANTUM = Decimal("0.000000000000000001")
# Appended to the `source` of an inverted close that was stored when the column
# still had 8 places (set by revision d7e8f9a0b1c2, nowhere else). Such a row
# is used as it is and replaced by a forced refresh (`low_precision_runs`).
LOW_PRECISION_MARK = "@8dp"

# The worker looks for held fiat currencies whose newest close is missing at
# most this often (`refresh_held_fiat_closes`); a look is two short reads.
HELD_FIAT_REFRESH_SECONDS = _env_int("HISTORIC_PRICE_HELD_FIAT_REFRESH_SECONDS", 300, 30)
_HELD_FIAT_KEY = "histclose:heldfiat"
# "Asked by" of closes the worker fetched for no account in particular.
_NO_USER = 0

# Other accounts repriced by one `reprice_pending` run; the rest stay queued.
REPRICE_USERS_PER_RUN = _env_int("HISTORIC_PRICE_REPRICE_USERS_PER_RUN", 20, 1)
# Stored stretches one run turns into affected accounts (three reads each).
_FANOUT_PER_RUN = 50
_FANOUT_KEY = "histclose:fanout"            # list of "asset_id:first_day:last_day:user_id"
_PENDING_KEY = "histclose:reprice:pending"  # set of user ids
# Queued work nobody collected is dropped after this long; the account is then
# repriced the old way, by its own next write, import or refresh.
_QUEUE_TTL_SECONDS = 7 * 24 * 3600

_INVALID_SYMBOL = -1121
_RATE_LIMIT_CODES = {-1003, -1015}
_MAX_REPORTED = 50
_STORE_CHUNK = 1000

Need = Tuple[str, datetime]


@dataclass(frozen=True)
class Run:
    """A stretch of consecutive days with no stored close for one asset, or
    (`refetch`) with closes that are stored at the old precision: those are
    fetched to be replaced, and are never reported as missing."""
    symbol: str
    asset_id: Optional[int]
    start: date
    end: date
    refetch: bool = False

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def key(self) -> str:
        return f"histclose:{self.symbol}:{self.start.isoformat()}:{self.end.isoformat()}"


def _utc_day(moment: datetime) -> date:
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.date()


def yesterday(now: Optional[datetime] = None) -> date:
    """The last UTC day whose candle is complete."""
    return _utc_day(now or datetime.now(timezone.utc)) - timedelta(days=1)


# ── What a user's history needs ─────────────────────────────────────────────

def trade_row_needs(rows: Iterable[Dict[str, Any]]) -> List[Need]:
    """`(asset, moment)` for trades about to be imported (rows in the shape
    the Binance import builds: quote_symbol, commission, commission_asset,
    executed_at), so their closes can be fetched before they are stored."""
    needs: List[Need] = []
    for row in rows:
        moment = row.get("executed_at")
        if moment is None:
            continue
        needs.append((row.get("quote_symbol"), moment))
        if row.get("commission_asset") and (row.get("commission") or 0) > 0:
            needs.append((row["commission_asset"], moment))
    return needs


def held_fiat_needs(db: Session, user_id: Optional[int] = None, now: Optional[datetime] = None) -> Dict[str, date]:
    """{fiat symbol: yesterday} for every fiat currency (`INVERSE_ASSETS`) that
    this user, or with no user anybody, holds. Blocking.

    Yesterday's close is the newest one there is, and it is the current price
    of the holding for the next 48 hours; older days are not needed for that."""
    if not INVERSE_ASSETS:
        return {}
    query = (
        db.query(Asset.symbol)
        .join(Holding, Holding.asset_id == Asset.id)
        .filter(Holding.total_quantity > 0, Asset.symbol.in_(sorted(INVERSE_ASSETS)))
    )
    if user_id is not None:
        query = query.filter(Holding.user_id == user_id)
    day = yesterday(now)
    return {symbol: day for (symbol,) in query.distinct().all() if symbol not in USD_QUOTE_ASSETS}


def user_needs(db: Session, user_id: int, extra: Iterable[Need] = (),
               now: Optional[datetime] = None) -> Dict[str, date]:
    """{asset symbol: first day a close is needed from} for one user. Blocking."""
    first: Dict[str, date] = {}

    def want(symbol: Optional[str], moment: Optional[datetime]) -> None:
        if not symbol or moment is None or symbol in USD_QUOTE_ASSETS:
            return
        # A moment early in a day is valued at the close of the day before.
        day = _utc_day(moment) - timedelta(days=1)
        if symbol not in first or day < first[symbol]:
            first[symbol] = day

    quotes = (
        db.query(Asset.symbol, func.min(Trade.executed_at))
        .join(Asset, Asset.id == Trade.quote_asset_id)
        .filter(Trade.user_id == user_id)
        .group_by(Asset.symbol)
        .all()
    )
    fees = (
        db.query(Trade.commission_asset, func.min(Trade.executed_at))
        .filter(Trade.user_id == user_id, Trade.commission > 0, Trade.commission_asset.isnot(None))
        .group_by(Trade.commission_asset)
        .all()
    )
    transfers = (
        db.query(Asset.symbol, func.min(Transfer.occurred_at))
        .join(Asset, Asset.id == Transfer.asset_id)
        .filter(Transfer.user_id == user_id, Transfer.status == "completed", Transfer.usd_value.is_(None))
        .group_by(Asset.symbol)
        .all()
    )
    for symbol, moment in list(quotes) + list(fees) + list(transfers) + list(extra):
        want(symbol, moment)
    # A fiat balance is priced NOW from the newest close.
    for symbol, day in held_fiat_needs(db, user_id, now).items():
        if symbol not in first or day < first[symbol]:
            first[symbol] = day
    return first


def missing_runs(db: Session, needs: Dict[str, date], last_day: date) -> List[Run]:
    """The stretches of days in [first needed, last_day] with no stored close,
    per asset. Blocking."""
    needs = {symbol: day for symbol, day in needs.items() if day <= last_day}
    if not needs:
        return []
    asset_ids = dict(db.query(Asset.symbol, Asset.id).filter(Asset.symbol.in_(sorted(needs))).all())
    stored: Dict[int, set] = {}
    known_ids = sorted(asset_ids.values())
    if known_ids:
        rows = (
            db.query(HistoricDailyClose.asset_id, HistoricDailyClose.day)
            .filter(
                HistoricDailyClose.asset_id.in_(known_ids),
                HistoricDailyClose.day >= min(needs.values()),
                HistoricDailyClose.day <= last_day,
            )
            .all()
        )
        for asset_id, day in rows:
            stored.setdefault(asset_id, set()).add(day)

    runs: List[Run] = []
    for symbol in sorted(needs):
        asset_id = asset_ids.get(symbol)
        have = stored.get(asset_id, set())
        run_start = None
        day = needs[symbol]
        while day <= last_day:
            if day in have:
                if run_start is not None:
                    runs.append(Run(symbol, asset_id, run_start, day - timedelta(days=1)))
                    run_start = None
            elif run_start is None:
                run_start = day
            day += timedelta(days=1)
        if run_start is not None:
            runs.append(Run(symbol, asset_id, run_start, last_day))
    return runs


def low_precision_runs(db: Session, needs: Dict[str, date], last_day: date) -> List[Run]:
    """The stretches of days in [first needed, last_day] whose stored close is
    an inverted one from before the column was widened (`LOW_PRECISION_MARK`),
    per asset, as `refetch` runs. Blocking."""
    needs = {symbol: day for symbol, day in needs.items() if day <= last_day}
    if not needs:
        return []
    asset_ids = dict(db.query(Asset.symbol, Asset.id).filter(Asset.symbol.in_(sorted(needs))).all())
    if not asset_ids:
        return []
    symbols = {asset_id: symbol for symbol, asset_id in asset_ids.items()}
    rows = (
        db.query(HistoricDailyClose.asset_id, HistoricDailyClose.day)
        .filter(
            HistoricDailyClose.asset_id.in_(sorted(symbols)),
            HistoricDailyClose.source.like(f"binance:%{LOW_PRECISION_MARK}"),
            HistoricDailyClose.day >= min(needs.values()),
            HistoricDailyClose.day <= last_day,
        )
        .order_by(HistoricDailyClose.asset_id, HistoricDailyClose.day)
        .all()
    )
    runs: List[Run] = []
    current: Optional[Tuple[int, date, date]] = None

    def close_current() -> None:
        if current is not None:
            runs.append(Run(symbols[current[0]], current[0], current[1], current[2], refetch=True))

    for asset_id, day in rows:
        if day < needs[symbols[asset_id]]:
            continue
        if current is not None and current[0] == asset_id and day == current[2] + timedelta(days=1):
            current = (asset_id, current[1], day)
            continue
        close_current()
        current = (asset_id, day, day)
    close_current()
    return runs


# ── Fetch ───────────────────────────────────────────────────────────────────

def _ms(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=timezone.utc).timestamp() * 1000)


class _Stop(Exception):
    """Stop the whole run: Binance told us to back off."""


# A market an asset's USD price is read from: (Binance pair, inverted). Inverted
# means the pair quotes the dollar in the asset (USDTTRY), so the asset's price
# is 1 / close.
Market = Tuple[str, bool]

_SOURCE_RE = re.compile(r"^binance:(1/)?([A-Z0-9]+)(?:" + re.escape(LOW_PRECISION_MARK) + r")?$")


def markets_for(symbol: str) -> List[Market]:
    """The markets to try for an asset, in order: the direct ones, then, for a
    fiat currency, the inverse ones."""
    markets: List[Market] = [(symbol + quote, False) for quote in PRICE_QUOTES]
    if symbol in INVERSE_ASSETS:
        markets.extend((quote + symbol, True) for quote in PRICE_QUOTES)
    return markets


def market_source(market: Market) -> str:
    """`historic_daily_closes.source` of a close read from `market`."""
    pair, inverted = market
    return f"binance:{'1/' if inverted else ''}{pair}"


def _market_of_source(source: Optional[str]) -> Optional[Market]:
    match = _SOURCE_RE.match(source or "")
    return (match.group(2), bool(match.group(1))) if match else None


def _stored_markets(db: Session, asset_ids: Iterable[int]) -> Dict[int, Market]:
    """{asset id: the market its newest stored close came from}, so the search
    starts with the market that answered before. Blocking."""
    ids = sorted({asset_id for asset_id in asset_ids if asset_id is not None})
    if not ids:
        return {}
    rows = (
        db.query(HistoricDailyClose.asset_id, HistoricDailyClose.source)
        .filter(HistoricDailyClose.asset_id.in_(ids), HistoricDailyClose.source.like("binance:%"))
        .distinct(HistoricDailyClose.asset_id)
        .order_by(HistoricDailyClose.asset_id, HistoricDailyClose.day.desc())
        .all()
    )
    found = {}
    for asset_id, source in rows:
        market = _market_of_source(source)
        if market is not None:
            found[asset_id] = market
    return found


def _usd_close(raw: Decimal, inverted: bool) -> Optional[Decimal]:
    """The asset's USD close from a candle's close; None when it is not a price."""
    if raw <= 0:
        return None
    if not inverted:
        return raw
    close = (Decimal(1) / raw).quantize(_CLOSE_QUANTUM, rounding=ROUND_HALF_UP)
    return close if close > 0 else None


def _fetch_run(client, run: Run, pairs: Dict[str, Optional[Market]], budget: Dict[str, int],
               charge: Optional[Callable[[int], None]],
               hints: Optional[Dict[str, Market]] = None,
               ) -> Tuple[Dict[date, Decimal], Optional[Market], Optional[str]]:
    """Candles for one run. Returns ({day: USD close}, market used, reason it
    stopped early or None). Raises `_Stop` on a rate limit.

    `pairs` remembers, for this refresh, the market that answered for an asset
    (None: it has none). `hints` are markets that answered on an earlier day;
    one is tried first, and the usual search follows if it no longer exists."""
    closes: Dict[date, Decimal] = {}
    start = run.start
    end_ms = _ms(run.end + timedelta(days=1)) - 1
    if run.symbol in pairs and pairs[run.symbol] is None:
        return closes, None, "not_listed_on_binance"
    if pairs.get(run.symbol):
        candidates = [pairs[run.symbol]]
    else:
        candidates = markets_for(run.symbol)
        hint = (hints or {}).get(run.symbol)
        if hint in candidates:
            candidates.remove(hint)
            candidates.insert(0, hint)

    market: Optional[Market] = None
    while start <= run.end:
        klines = None
        for candidate in ([market] if market else candidates):
            if budget["calls"] >= MAX_CALLS:
                return closes, market, "call_limit_reached"
            budget["calls"] += 1
            if charge is not None:
                charge(KLINE_WEIGHT)
            try:
                klines = client.get_klines(
                    symbol=candidate[0], interval=KLINE_INTERVAL, startTime=_ms(start), endTime=end_ms,
                    limit=KLINE_LIMIT,
                )
            except BinanceAPIException as e:
                if e.code == _INVALID_SYMBOL:
                    continue
                if e.code in _RATE_LIMIT_CODES or getattr(e, "status_code", None) in (418, 429):
                    raise _Stop()
                raise
            market = candidate
            break
        if market is None:
            pairs[run.symbol] = None
            return closes, None, "not_listed_on_binance"
        pairs[run.symbol] = market

        last_day = None
        for kline in klines or []:
            try:
                day = datetime.fromtimestamp(int(kline[0]) / 1000, tz=timezone.utc).date()
                close = _usd_close(Decimal(str(kline[4])), market[1])
            except (IndexError, TypeError, ValueError, InvalidOperation, ArithmeticError):
                continue
            if day < run.start or day > run.end:
                continue
            last_day = day if last_day is None or day > last_day else last_day
            if close is not None:
                closes[day] = close
        if last_day is None or len(klines) < KLINE_LIMIT:
            break  # Binance has nothing more in this stretch
        start = last_day + timedelta(days=1)
    return closes, market, None


def _store(db: Session, fetched: List[Tuple[Run, Market, Dict[date, Decimal]]]) -> Dict[int, List[date]]:
    """Insert fetched closes. A row already there is left alone, unless it is
    an inverted close stored at the old precision (`LOW_PRECISION_MARK`), which
    is replaced. Commits. Returns {asset id: the days that were actually
    inserted or replaced}."""
    from api.portfolio_sync import get_or_create_asset

    asset_ids: Dict[str, int] = {}
    rows = []
    for run, market, closes in fetched:
        if not closes:
            continue
        if run.symbol not in asset_ids:
            asset_ids[run.symbol] = run.asset_id or get_or_create_asset(db, run.symbol).id
        source = market_source(market)
        rows.extend(
            {"asset_id": asset_ids[run.symbol], "day": day, "close_usd": close, "source": source}
            for day, close in closes.items()
        )
    table = HistoricDailyClose.__table__
    statement = pg_insert(table)
    # A conflicting row that the WHERE does not match is neither changed nor
    # returned: for every other row this is ON CONFLICT DO NOTHING.
    statement = statement.on_conflict_do_update(
        index_elements=["asset_id", "day"],
        set_={"close_usd": statement.excluded.close_usd, "source": statement.excluded.source},
        where=table.c.source.like(f"binance:%{LOW_PRECISION_MARK}"),
    ).returning(table.c.asset_id, table.c.day)
    inserted: Dict[int, List[date]] = {}
    for start in range(0, len(rows), _STORE_CHUNK):
        for asset_id, day in db.execute(statement, rows[start:start + _STORE_CHUNK]).all():
            inserted.setdefault(asset_id, []).append(day)
    db.commit()
    return inserted


def _unavailable(run: Run, reason: str) -> Dict[str, Any]:
    return {
        "asset": run.symbol, "from": run.start.isoformat(), "to": run.end.isoformat(),
        "days": run.days, "reason": reason,
    }


def _remaining(run: Run, closes: Dict[date, Decimal]) -> List[Run]:
    """The parts of `run` that `closes` did not fill."""
    parts: List[Run] = []
    start = None
    day = run.start
    while day <= run.end:
        if day in closes:
            if start is not None:
                parts.append(Run(run.symbol, run.asset_id, start, day - timedelta(days=1), run.refetch))
                start = None
        elif start is None:
            start = day
        day += timedelta(days=1)
    if start is not None:
        parts.append(Run(run.symbol, run.asset_id, start, run.end, run.refetch))
    return parts


def ensure_user_closes(
    user_id: int,
    extra: Iterable[Need] = (),
    charge: Optional[Callable[[int], None]] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch and store the daily closes this user's history needs and does not
    have. Blocking (database and network): call it from a worker thread.

    `extra` are `(asset symbol, moment)` needs of rows that are not stored yet.
    `charge(weight)` is called before each request (the scheduler's request
    budget). `force` asks again for stretches that were found empty, or failed,
    a moment ago.

    `force` also fetches again the inverted closes that are still stored at
    the old 8-place precision (`low_precision_runs`) and replaces them; those
    are never reported as unavailable, since a price for them is stored.

    Never raises for a Binance or storage problem. The report:
    `status` ("complete": nothing is missing; "partial": something could not be
    priced; "disabled"; "failed"), `stored_days` (inserted or replaced),
    `requests`, `assets` (fetched), and `unavailable`: what is still missing
    and why.
    """
    return _ensure_closes(
        lambda db: user_needs(db, user_id, extra, now), user_id, f"user {user_id}", charge, force, now
    )


def ensure_held_fiat_closes(
    charge: Optional[Callable[[int], None]] = None, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """Fetch and store yesterday's close of every fiat currency somebody
    holds and that is not stored yet: the newest close is what prices such a
    holding now (`services/analytics/fiat_prices.py`). Blocking (database and
    network); for the worker, never for a request. Same report, same
    cooldowns and the same request cap as `ensure_user_closes`; never raises.

    When something was stored, the cached results of the accounts holding
    those currencies are dropped, and the accounts whose history the new days
    price are queued for `reprice_pending`."""
    report = _ensure_closes(lambda db: held_fiat_needs(db, None, now), _NO_USER, "held fiat", charge, False, now)
    if report.get("stored_days") and report.get("assets"):
        try:
            from core.cache import bump_user_version

            db = SessionLocal()
            try:
                holders = (
                    db.query(Holding.user_id)
                    .join(Asset, Asset.id == Holding.asset_id)
                    .filter(Holding.total_quantity > 0, Asset.symbol.in_(report["assets"]))
                    .distinct()
                    .all()
                )
            finally:
                db.close()
            for (holder_id,) in holders:
                bump_user_version(holder_id)
        except Exception as e:
            logger.warning("Historic prices: could not drop cached results of fiat holders (%s)", type(e).__name__)
    return report


def refresh_held_fiat_closes(charge: Optional[Callable[[int], None]] = None) -> Optional[Dict[str, Any]]:
    """`ensure_held_fiat_closes`, at most once per `HELD_FIAT_REFRESH_SECONDS`
    across every process: what the worker calls on each pass of its loop.
    Returns None when it was not due (or the fetch is switched off, or Redis
    is down). Blocking; never raises."""
    if not FETCH_ENABLED or not redis_client.acquire_cooldown(_HELD_FIAT_KEY, HELD_FIAT_REFRESH_SECONDS):
        return None
    return ensure_held_fiat_closes(charge)


def _ensure_closes(
    needs_of: Callable[[Session], Dict[str, date]],
    asked_by: int,
    label: str,
    charge: Optional[Callable[[int], None]] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch and store the closes `needs_of(db)` asks for and that are not
    stored. The body of `ensure_user_closes` and `ensure_held_fiat_closes`."""
    report: Dict[str, Any] = {
        "status": "complete", "stored_days": 0, "requests": 0, "assets": [],
        "unavailable": [], "unavailable_truncated": False,
    }
    unavailable: List[Dict[str, Any]] = []

    def miss(run: Run, reason: str) -> None:
        # A close being replaced is stored, only less precisely: not missing.
        if not run.refetch:
            unavailable.append(_unavailable(run, reason))

    try:
        db = SessionLocal()
        try:
            last_day = yesterday(now)
            needs = needs_of(db)
            runs = missing_runs(db, needs, last_day)
            if force and FETCH_ENABLED:
                # After the missing days, so they get the request allowance first.
                runs = runs + low_precision_runs(db, needs, last_day)
            by_id = _stored_markets(db, (run.asset_id for run in runs)) if runs and FETCH_ENABLED else {}
            hints = {run.symbol: by_id[run.asset_id] for run in runs if run.asset_id in by_id}
        finally:
            db.close()
        if not runs:
            return report

        todo: List[Run] = []
        for run in runs:
            if not FETCH_ENABLED:
                miss(run, "fetch_disabled")
            elif force and not run.refetch:
                todo.append(run)
            elif redis_client.cooldown_remaining(f"histclose:fail:{run.symbol}") > 0:
                miss(run, "binance_unavailable")
            elif redis_client.cooldown_remaining(run.key) > 0:
                miss(run, "no_data_on_binance")
            else:
                todo.append(run)

        fetched: List[Tuple[Run, Market, Dict[date, Decimal]]] = []
        if todo:
            client = None
            try:
                from services.binance.client import BinanceUnavailableError, public_client_blocking

                # Mainnet whatever BINANCE_TESTNET says: testnet prices are not
                # market prices (see data_pipeline/live_stream.py).
                client = public_client_blocking(False)
                if charge is None:  # the scheduler counts its own
                    from services.binance.budget import guarded

                    client = guarded(client, "daily-closes")
            except Exception as e:
                logger.warning("Historic prices: Binance is not reachable (%s)", type(e).__name__)
                for symbol in sorted({run.symbol for run in todo}):
                    redis_client.acquire_cooldown(f"histclose:fail:{symbol}", FAILURE_COOLDOWN_SECONDS)
                for run in todo:
                    miss(run, "binance_unavailable")

            if client is not None:
                pairs: Dict[str, Optional[Market]] = {}
                budget = {"calls": 0}
                failed: set = set()
                stopped = False
                for run in todo:
                    if stopped:
                        miss(run, "rate_limited")
                        continue
                    if run.symbol in failed:
                        miss(run, "binance_unavailable")
                        continue
                    try:
                        closes, market, reason = _fetch_run(client, run, pairs, budget, charge, hints)
                    except (_Stop, RateLimitError, BinanceUnavailableError):
                        stopped = True
                        miss(run, "rate_limited")
                        continue
                    except Exception as e:
                        logger.warning("Historic prices: %s candles failed (%s)", run.symbol, type(e).__name__)
                        failed.add(run.symbol)
                        redis_client.acquire_cooldown(f"histclose:fail:{run.symbol}", FAILURE_COOLDOWN_SECONDS)
                        miss(run, "binance_unavailable")
                        continue
                    if closes:
                        fetched.append((run, market, closes))
                    for part in _remaining(run, closes):
                        if reason == "call_limit_reached":
                            miss(part, reason)
                            continue
                        # Asked and answered: Binance has no candle for these days.
                        redis_client.acquire_cooldown(part.key, RECHECK_SECONDS)
                        miss(part, reason or "no_data_on_binance")
                report["requests"] = budget["calls"]

        if fetched:
            db = SessionLocal()
            try:
                inserted = _store(db, fetched)
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
            report["stored_days"] = sum(len(days) for days in inserted.values())
            report["assets"] = sorted({run.symbol for run, _market, _closes in fetched})
            # Other accounts whose history these days price are found and
            # repriced later (`reprice_pending`), not here: this may be a request.
            _queue_fanout(inserted, asked_by)
    except Exception as e:
        logger.warning("Historic prices: refresh for %s failed (%s)", label, type(e).__name__)
        report["status"] = "failed"
        report["error"] = type(e).__name__
        return report

    if unavailable:
        report["status"] = "disabled" if not FETCH_ENABLED else "partial"
        report["unavailable"] = unavailable[:_MAX_REPORTED]
        report["unavailable_truncated"] = len(unavailable) > _MAX_REPORTED
    return report


async def ensure_user_closes_async(user_id: int, extra: Iterable[Need] = (), client: Any = None) -> Dict[str, Any]:
    """`ensure_user_closes` on the Binance thread pool, for the async import
    paths. `client` is the importing user's client: when the scheduler wrapped
    it, the candle requests are charged to the scheduler's request budget."""
    from services.binance.client import run_sync

    return await run_sync(ensure_user_closes, user_id, list(extra), getattr(client, "charge_weight", None))


# ── After the closes changed ────────────────────────────────────────────────

def reprice_user(user_id: int, wait: bool = True, new_closes: bool = True) -> bool:
    """Replay one user's ledger with the prices now stored: realized P&L is
    rewritten and, for a ledger-mode account, the holdings rebuilt. Blocking;
    uses its own session and takes the ledger lock.

    `wait=False` does not queue behind a ledger write of that user that is in
    progress: it returns False, having done nothing. True otherwise.

    The user's cached results are dropped when a trade or holding changed.
    With `new_closes` (closes that price this history have just been stored)
    they are dropped in any case: invested capital, fees and the growth rate
    are valued with those closes when they are read, so they can change while
    every stored row stays as it is."""
    from services.ledger.holdings import (
        _LEDGER_LOCK_NAMESPACE, LedgerReplay, apply_trade_list_change, holdings_mode, publish_change,
        take_ledger_lock,
    )

    replay = LedgerReplay()
    db = SessionLocal()
    try:
        if wait:
            take_ledger_lock(db, user_id)
        elif not db.execute(
            text("SELECT pg_try_advisory_xact_lock(:namespace, :user_id)"),
            {"namespace": _LEDGER_LOCK_NAMESPACE, "user_id": int(user_id)},
        ).scalar():
            db.rollback()
            return False
        apply_trade_list_change(db, user_id, holdings_mode(db, user_id), replay)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    if replay.wrote or new_closes:
        publish_change(user_id, replay)
    return True


# ── Other accounts ──────────────────────────────────────────────────────────
#
# Days stored for one user's refresh price everyone's history. What is recorded
# per user is brought up to date in two steps, both outside the request and
# outside every lock of the user whose refresh fetched:
#
# 1. `ensure_user_closes` only notes WHAT was stored (asset, first and last new
#    day, who asked): one Redis push per asset. Nothing is noted when no row was
#    inserted, so repeating a refresh queues nothing.
# 2. `reprice_pending` turns notes into the accounts they concern (accounts
#    with a trade quoted in the asset, a fee charged in it or a deposit stored
#    without a USD value, within the pricing gap of the new days; not the
#    account that asked, which its own path reprices) and replays up to
#    `REPRICE_USERS_PER_RUN` of them, each in its own transaction under its own
#    ledger lock, bumping its cache version. An account busy with a write of
#    its own is put back, not waited for.
#
# It runs as a background task after the responses of the ledger writes, the
# trade and transfer imports and the refresh route, and once per pass of the
# worker's auto-sync loop, which is also what collects whatever a run left
# over. Replaying is idempotent (only changed rows are written), so an account
# queued twice, or repriced by its own write meanwhile, costs one wasted replay.
# The queue lives in Redis and fails open: when it is lost, an account is
# repriced as before, by its own next write, import or refresh.

def _redis(op: Callable[[Any], Any], default: Any = None) -> Any:
    try:
        return redis_client._run(op)
    except Exception:
        return default


def _queue_fanout(inserted: Dict[int, List[date]], user_id: int) -> None:
    """Note the newly stored days of each asset for `reprice_pending`. Never raises."""
    items = [
        f"{asset_id}:{min(days).isoformat()}:{max(days).isoformat()}:{int(user_id)}"
        for asset_id, days in sorted(inserted.items()) if days
    ]
    if not items:
        return

    def push(r):
        r.rpush(_FANOUT_KEY, *items)
        r.expire(_FANOUT_KEY, _QUEUE_TTL_SECONDS)

    _redis(push)


def affected_users(db: Session, asset_id: int, first_day: date, last_day: date,
                   except_user: Optional[int] = None) -> List[int]:
    """The users whose history has an amount in this asset that closes of
    [first_day, last_day] can price: a trade quoted in it, a fee charged in it
    or a completed deposit or withdrawal stored without a USD value, at a
    moment within `PRICE_MAX_GAP` of one of those days' closing times.
    Blocking."""
    # Closing time of a day is 00:00 UTC of the next; the columns are naive UTC.
    start = datetime.combine(first_day, time.min) + timedelta(days=1) - PRICE_MAX_GAP
    end = datetime.combine(last_day, time.min) + timedelta(days=1) + PRICE_MAX_GAP
    symbol = db.query(Asset.symbol).filter(Asset.id == asset_id).scalar()
    # Asked per user (EXISTS), not as DISTINCT user_id over the matching rows:
    # for that the planner walks the (user_id, executed_at) index of every
    # chunk, whatever the window.
    conditions = [
        exists().where(
            Trade.user_id == User.id, Trade.quote_asset_id == asset_id,
            Trade.executed_at >= start, Trade.executed_at <= end),
        exists().where(
            Transfer.user_id == User.id, Transfer.asset_id == asset_id, Transfer.status == "completed",
            Transfer.usd_value.is_(None), Transfer.occurred_at >= start, Transfer.occurred_at <= end),
    ]
    if symbol:
        conditions.append(exists().where(
            Trade.user_id == User.id, Trade.commission_asset == symbol, Trade.commission > 0,
            Trade.executed_at >= start, Trade.executed_at <= end))
    found = set()
    for condition in conditions:
        found.update(user_id for (user_id,) in db.query(User.id).filter(condition).all())
    found.discard(except_user)
    return sorted(found)


def _expand_fanout() -> None:
    """Turn queued notes into queued user ids. A note that cannot be read is
    dropped; one whose lookup fails goes back to the end of the queue."""
    db = None
    try:
        for _ in range(_FANOUT_PER_RUN):
            item = _redis(lambda r: r.lpop(_FANOUT_KEY))
            if item is None:
                return
            try:
                asset_id, first, last, asked_by = str(item).split(":")
                asset_id, asked_by = int(asset_id), int(asked_by)
                first, last = date.fromisoformat(first), date.fromisoformat(last)
            except ValueError:
                continue
            try:
                db = db or SessionLocal()
                users = affected_users(db, asset_id, first, last, asked_by)
                db.rollback()
            except Exception:
                _redis(lambda r: r.rpush(_FANOUT_KEY, item))
                raise
            if users:
                def add(r, users=users):
                    r.sadd(_PENDING_KEY, *users)
                    r.expire(_PENDING_KEY, _QUEUE_TTL_SECONDS)

                _redis(add)
    finally:
        if db is not None:
            db.close()


def reprice_pending(limit: Optional[int] = None) -> Dict[str, int]:
    """Reprice accounts whose history is priced by closes that another
    account's refresh stored (see above). Blocking; never raises.

    At most `limit` (default `REPRICE_USERS_PER_RUN`) accounts per call; the
    rest stay queued for the next call. Returns counts: `repriced`, `busy`
    (put back: a write of theirs was in progress), `failed` (dropped; logged)
    and `remaining` (still queued)."""
    summary = {"repriced": 0, "busy": 0, "failed": 0, "remaining": 0}
    try:
        _expand_fanout()
        busy: List[int] = []
        for _ in range(REPRICE_USERS_PER_RUN if limit is None else max(0, limit)):
            raw = _redis(lambda r: r.spop(_PENDING_KEY))
            if raw is None:
                break
            try:
                user_id = int(raw)
            except (TypeError, ValueError):
                continue
            try:
                if reprice_user(user_id, wait=False):
                    summary["repriced"] += 1
                else:
                    busy.append(user_id)
            except Exception as e:
                summary["failed"] += 1
                logger.warning("Historic prices: repricing user %s failed (%s)", user_id, type(e).__name__)
        if busy:
            summary["busy"] = len(busy)

            def put_back(r):
                r.sadd(_PENDING_KEY, *busy)
                r.expire(_PENDING_KEY, _QUEUE_TTL_SECONDS)

            _redis(put_back)
        summary["remaining"] = int(_redis(lambda r: r.scard(_PENDING_KEY), 0) or 0)
    except Exception as e:
        logger.warning("Historic prices: repricing other accounts failed (%s)", type(e).__name__)
    return summary


def refresh_after_write(user_id: int) -> None:
    """Background task for the ledger write routes (manual trades, CSV import,
    manual transfers): runs after the response has been sent, so the write
    never waits on Binance. When closes were stored, the user's realized P&L
    (and ledger holdings) are derived again with them, and then those of the
    other accounts the same closes price (`reprice_pending`). Never raises."""
    try:
        report = ensure_user_closes(user_id)
        if report.get("stored_days"):
            reprice_user(user_id)
    except Exception as e:
        logger.warning("Historic prices: refresh after a write failed for user %s (%s)", user_id, type(e).__name__)
    reprice_pending()
