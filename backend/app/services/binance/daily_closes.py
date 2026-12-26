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
and only the days that are not stored yet.

Best effort, always. Candles are public market data: no API key is sent and no
account can be reached. Binance being unreachable, a coin Binance never
listed, the emergency switch or the call cap never fail the write or import
that asked; the report says what could not be priced, and the affected trades
simply stay "unknown" until a later attempt (every write and import tries
again; `POST /api/trades/historic-prices/refresh` does it on demand).

Nothing here holds a database connection while it waits on the network: the
plan is read and the session closed, the candles are fetched, and a second
short session stores them.
"""
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from binance.exceptions import BinanceAPIException
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from core.redis_client import redis_client
from database.connection import SessionLocal
from database.models import Asset, HistoricDailyClose, Trade, Transfer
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

_INVALID_SYMBOL = -1121
_RATE_LIMIT_CODES = {-1003, -1015}
_MAX_REPORTED = 50
_STORE_CHUNK = 1000

Need = Tuple[str, datetime]


@dataclass(frozen=True)
class Run:
    """A stretch of consecutive days with no stored close for one asset."""
    symbol: str
    asset_id: Optional[int]
    start: date
    end: date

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


def user_needs(db: Session, user_id: int, extra: Iterable[Need] = ()) -> Dict[str, date]:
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


# ── Fetch ───────────────────────────────────────────────────────────────────

def _ms(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=timezone.utc).timestamp() * 1000)


class _Stop(Exception):
    """Stop the whole run: Binance told us to back off."""


def _fetch_run(client, run: Run, pairs: Dict[str, Optional[str]], budget: Dict[str, int],
               charge: Optional[Callable[[int], None]]) -> Tuple[Dict[date, Decimal], Optional[str], Optional[str]]:
    """Candles for one run. Returns ({day: close}, pair used, reason it stopped
    early or None). Raises `_Stop` on a rate limit."""
    closes: Dict[date, Decimal] = {}
    start = run.start
    end_ms = _ms(run.end + timedelta(days=1)) - 1
    candidates = [pairs[run.symbol]] if pairs.get(run.symbol) else [run.symbol + quote for quote in PRICE_QUOTES]
    if run.symbol in pairs and pairs[run.symbol] is None:
        return closes, None, "not_listed_on_binance"

    pair = None
    while start <= run.end:
        if budget["calls"] >= MAX_CALLS:
            return closes, pair, "call_limit_reached"
        klines = None
        for candidate in ([pair] if pair else candidates):
            budget["calls"] += 1
            if charge is not None:
                charge(KLINE_WEIGHT)
            try:
                klines = client.get_klines(
                    symbol=candidate, interval=KLINE_INTERVAL, startTime=_ms(start), endTime=end_ms,
                    limit=KLINE_LIMIT,
                )
            except BinanceAPIException as e:
                if e.code == _INVALID_SYMBOL:
                    continue
                if e.code in _RATE_LIMIT_CODES or getattr(e, "status_code", None) in (418, 429):
                    raise _Stop()
                raise
            pair = candidate
            break
        if pair is None:
            pairs[run.symbol] = None
            return closes, None, "not_listed_on_binance"
        pairs[run.symbol] = pair

        last_day = None
        for kline in klines or []:
            try:
                day = datetime.fromtimestamp(int(kline[0]) / 1000, tz=timezone.utc).date()
                close = Decimal(str(kline[4]))
            except (IndexError, TypeError, ValueError, InvalidOperation):
                continue
            if day < run.start or day > run.end:
                continue
            last_day = day if last_day is None or day > last_day else last_day
            if close > 0:
                closes[day] = close
        if last_day is None or len(klines) < KLINE_LIMIT:
            break  # Binance has nothing more in this stretch
        start = last_day + timedelta(days=1)
    return closes, pair, None


def _store(db: Session, fetched: List[Tuple[Run, str, Dict[date, Decimal]]]) -> int:
    """Insert fetched closes; rows already there are left alone. Commits."""
    from api.portfolio_sync import get_or_create_asset

    stored = 0
    asset_ids: Dict[str, int] = {}
    rows = []
    for run, pair, closes in fetched:
        if not closes:
            continue
        if run.symbol not in asset_ids:
            asset_ids[run.symbol] = run.asset_id or get_or_create_asset(db, run.symbol).id
        rows.extend(
            {"asset_id": asset_ids[run.symbol], "day": day, "close_usd": close, "source": f"binance:{pair}"}
            for day, close in closes.items()
        )
    table = HistoricDailyClose.__table__
    statement = (
        pg_insert(table)
        .on_conflict_do_nothing(index_elements=["asset_id", "day"])
        .returning(table.c.asset_id)
    )
    for start in range(0, len(rows), _STORE_CHUNK):
        stored += len(db.execute(statement, rows[start:start + _STORE_CHUNK]).all())
    db.commit()
    return stored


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
                parts.append(Run(run.symbol, run.asset_id, start, day - timedelta(days=1)))
                start = None
        elif start is None:
            start = day
        day += timedelta(days=1)
    if start is not None:
        parts.append(Run(run.symbol, run.asset_id, start, run.end))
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

    Never raises for a Binance or storage problem. The report:
    `status` ("complete": nothing is missing; "partial": something could not be
    priced; "disabled"; "failed"), `stored_days`, `requests`, `assets`
    (fetched), and `unavailable`: what is still missing and why.
    """
    report: Dict[str, Any] = {
        "status": "complete", "stored_days": 0, "requests": 0, "assets": [],
        "unavailable": [], "unavailable_truncated": False,
    }
    unavailable: List[Dict[str, Any]] = []
    try:
        db = SessionLocal()
        try:
            runs = missing_runs(db, user_needs(db, user_id, extra), yesterday(now))
        finally:
            db.close()
        if not runs:
            return report

        todo: List[Run] = []
        for run in runs:
            if not FETCH_ENABLED:
                unavailable.append(_unavailable(run, "fetch_disabled"))
            elif force:
                todo.append(run)
            elif redis_client.cooldown_remaining(f"histclose:fail:{run.symbol}") > 0:
                unavailable.append(_unavailable(run, "binance_unavailable"))
            elif redis_client.cooldown_remaining(run.key) > 0:
                unavailable.append(_unavailable(run, "no_data_on_binance"))
            else:
                todo.append(run)

        fetched: List[Tuple[Run, str, Dict[date, Decimal]]] = []
        if todo:
            client = None
            try:
                from services.binance.client import public_client_blocking

                # Mainnet whatever BINANCE_TESTNET says: testnet prices are not
                # market prices (see data_pipeline/live_stream.py).
                client = public_client_blocking(False)
            except Exception as e:
                logger.warning("Historic prices: Binance is not reachable (%s)", type(e).__name__)
                for symbol in sorted({run.symbol for run in todo}):
                    redis_client.acquire_cooldown(f"histclose:fail:{symbol}", FAILURE_COOLDOWN_SECONDS)
                unavailable.extend(_unavailable(run, "binance_unavailable") for run in todo)

            if client is not None:
                pairs: Dict[str, Optional[str]] = {}
                budget = {"calls": 0}
                failed: set = set()
                stopped = False
                for run in todo:
                    if stopped:
                        unavailable.append(_unavailable(run, "rate_limited"))
                        continue
                    if run.symbol in failed:
                        unavailable.append(_unavailable(run, "binance_unavailable"))
                        continue
                    try:
                        closes, pair, reason = _fetch_run(client, run, pairs, budget, charge)
                    except _Stop:
                        stopped = True
                        unavailable.append(_unavailable(run, "rate_limited"))
                        continue
                    except Exception as e:
                        logger.warning("Historic prices: %s candles failed (%s)", run.symbol, type(e).__name__)
                        failed.add(run.symbol)
                        redis_client.acquire_cooldown(f"histclose:fail:{run.symbol}", FAILURE_COOLDOWN_SECONDS)
                        unavailable.append(_unavailable(run, "binance_unavailable"))
                        continue
                    if closes:
                        fetched.append((run, pair, closes))
                    for part in _remaining(run, closes):
                        if reason == "call_limit_reached":
                            unavailable.append(_unavailable(part, reason))
                            continue
                        # Asked and answered: Binance has no candle for these days.
                        redis_client.acquire_cooldown(part.key, RECHECK_SECONDS)
                        unavailable.append(_unavailable(part, reason or "no_data_on_binance"))
                report["requests"] = budget["calls"]

        if fetched:
            db = SessionLocal()
            try:
                report["stored_days"] = _store(db, fetched)
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
            report["assets"] = sorted({run.symbol for run, _pair, _closes in fetched})
    except Exception as e:
        logger.warning("Historic prices: refresh for user %s failed (%s)", user_id, type(e).__name__)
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

def reprice_user(user_id: int) -> None:
    """Replay one user's ledger with the prices now stored: realized P&L is
    rewritten and, for a ledger-mode account, the holdings rebuilt. Blocking;
    uses its own session and takes the ledger lock."""
    from core.cache import bump_user_version
    from services.ledger.holdings import apply_trade_list_change, holdings_mode, take_ledger_lock

    db = SessionLocal()
    try:
        take_ledger_lock(db, user_id)
        apply_trade_list_change(db, user_id, holdings_mode(db, user_id))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    bump_user_version(user_id)


def refresh_after_write(user_id: int) -> None:
    """Background task for the ledger write routes (manual trades, CSV import,
    manual transfers): runs after the response has been sent, so the write
    never waits on Binance. When closes were stored, the user's realized P&L
    (and ledger holdings) are derived again with them. Never raises."""
    try:
        report = ensure_user_closes(user_id)
        if report.get("stored_days"):
            reprice_user(user_id)
    except Exception as e:
        logger.warning("Historic prices: refresh after a write failed for user %s (%s)", user_id, type(e).__name__)
