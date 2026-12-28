"""
The USD price of an asset at a past moment: ONE rule.

Everything that has to turn "0.5 BNB on 3 March 2023" into dollars reads it
here: the recorded realized P&L (`api/trade_import.py::history_usd_rate`), the
analytics (`valuation.py::QuoteConverter`) and the USD value stored with a
transfer. They used to have a rule each (a stored price within 48 hours or
nothing; a stored price up to a week old or else TODAY's price), which is why
the recorded and the replayed realized P&L of an old BNB- or BTC-quoted trade
could differ by thousands.

The rule, in order:

1. A stored tick (`price_history`) within `PRICE_MAX_GAP` of the moment: the
   last one at or before it, unless that one is more than an hour old and a
   later tick is nearer, in which case the nearer one.
2. Else the stored daily close (`historic_daily_closes`) whose closing time
   (00:00 UTC at the end of its day) is nearest to the moment and within
   `PRICE_MAX_GAP` of it. A trade at 15:00 is valued at that day's close, one
   at 03:00 at the close of the day before.
3. Else the current price, but ONLY when the moment itself is within
   `PRICE_MAX_GAP` of now: a trade entered a minute ago has no tick yet and
   today's price is the right one for it. `price_at` says when it did this,
   because such a value moves with the market and must not be cached as fact.
4. Else unknown (None). A years-old trade is never valued at today's price.
   Callers treat unknown as unknown: no realized figure, left out of USD
   totals and counted, never a profit against a zero cost.

USD stablecoins are not handled here; callers answer 1 for them before asking.

Precision. `historic_daily_closes.close_usd` is NUMERIC(38, 18) (revision
d7e8f9a0b1c2), so the inverted close of a currency worth 0.00006 USD (IDRT,
BIDR) keeps 14 significant digits instead of 4. Nothing here rounds: a close
reaches the multiplication with the trade's quote amount with every stored
digit, and the product is rounded only where it is stored or serialized as
money (8 places). A close that fits in 8 places is handed out at 8 places
(`trim_close`), so amounts priced from ordinary markets look as they always did.

`latest_closes` is the same window applied to NOW: the newest stored close
that is at most `PRICE_MAX_GAP` old. It is what gives a fiat holding a current
price (`services/analytics/fiat_prices.py`); older than the window is unknown.
"""
from bisect import bisect_right
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import ARRAY, DateTime, Integer, Interval, bindparam, text
from sqlalchemy.orm import Session

from database.models import CurrentPrice, HistoricDailyClose, PriceHistory

# How far a stored price may be from the moment it is used to value, on either
# side, and how old a moment may be for the current price to stand in for it.
PRICE_MAX_GAP = timedelta(hours=48)

# A tick at or before the moment that is at most this old is used as it is; an
# older one competes with the first tick after the moment.
_TICK_FRESH = timedelta(hours=1)

Key = Tuple[int, datetime]

# Nearest-tick candidates for many (asset, moment) pairs in one statement: the
# last tick at or before the moment, and the first one after it when the
# former is missing or stale. Both bounded by the gap.
_TICKS_AT_MOMENTS_SQL = text(
    """
    SELECT q.ord, b.price_usd, b.ts, a.price_usd, a.ts
    FROM unnest(:asset_ids, :moments) WITH ORDINALITY AS q(asset_id, moment, ord)
    LEFT JOIN LATERAL (
        SELECT ph.price_usd, ph."timestamp" AS ts
        FROM price_history ph
        WHERE ph.asset_id = q.asset_id
          AND ph."timestamp" <= q.moment
          AND ph."timestamp" >= q.moment - :gap
        ORDER BY ph."timestamp" DESC
        LIMIT 1
    ) b ON TRUE
    LEFT JOIN LATERAL (
        SELECT ph.price_usd, ph."timestamp" AS ts
        FROM price_history ph
        WHERE ph.asset_id = q.asset_id
          AND ph."timestamp" > q.moment
          AND ph."timestamp" <= q.moment + :gap
          AND (b.ts IS NULL OR q.moment - b.ts > :fresh)
        ORDER BY ph."timestamp" ASC
        LIMIT 1
    ) a ON TRUE
    """
).bindparams(
    bindparam("asset_ids", type_=ARRAY(Integer)),
    bindparam("moments", type_=ARRAY(DateTime(timezone=True))),
    bindparam("gap", type_=Interval),
    bindparam("fresh", type_=Interval),
)
_PROBE_BATCH = 5000

# An asset with at least this many moments to price is first tried as ONE range
# read of its stored ticks (resolved in memory), which is far cheaper than a
# probe per moment when the history is daily closes. The read is capped; an
# asset with dense tick history exceeds the cap and uses the probes instead.
_RANGE_READ_MIN_PAIRS = 32
_RANGE_READ_ROWS_PER_PAIR = 4
_RANGE_READ_EXTRA_ROWS = 500
_RANGE_READ_MAX_ROWS = 20000


def as_utc(moment: datetime) -> datetime:
    """Naive datetimes in this codebase are UTC."""
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def close_time(day: date) -> datetime:
    """When a UTC day's closing price was the price: the end of that day."""
    return datetime.combine(day, time.min, tzinfo=timezone.utc) + timedelta(days=1)


def _valid(price: Optional[Decimal]) -> Optional[Decimal]:
    return Decimal(price) if price is not None and price > 0 else None


_EIGHT_PLACES = Decimal("0.00000001")


def trim_close(close: Optional[Decimal]) -> Optional[Decimal]:
    """A stored close without the zeros NUMERIC(38, 18) pads it with.

    The column hands every value back with 18 decimals. One that is exact at 8
    (every close read from a direct market) is returned at 8, the scale the
    rest of the money columns have; one that needs more (an inverted close)
    keeps exactly the digits it needs. The value never changes.
    """
    if close is None:
        return None
    close = Decimal(close)
    eight = close.quantize(_EIGHT_PLACES)
    return eight if eight == close else close.normalize()


def latest_closes(
    db: Session,
    asset_ids: Iterable[int],
    now: Optional[datetime] = None,
    max_gap: timedelta = PRICE_MAX_GAP,
) -> Dict[int, Tuple[Decimal, date]]:
    """{asset id: (close, its day)}: each asset's newest stored daily close
    whose closing time is at or before `now` and at most `max_gap` before it.
    An asset whose newest close is older has no entry: unknown, never stale.
    One statement."""
    ids = sorted({asset_id for asset_id in asset_ids if asset_id is not None})
    if not ids:
        return {}
    now = as_utc(now) if now is not None else datetime.now(timezone.utc)
    # close_time(day) is 00:00 of day + 1, so the days to read are one earlier.
    first_day = (now - max_gap).date() - timedelta(days=1)
    last_day = now.date() - timedelta(days=1)
    rows = (
        db.query(HistoricDailyClose.asset_id, HistoricDailyClose.day, HistoricDailyClose.close_usd)
        .filter(
            HistoricDailyClose.asset_id.in_(ids),
            HistoricDailyClose.day >= first_day,
            HistoricDailyClose.day <= last_day,
            HistoricDailyClose.close_usd > 0,
        )
        .distinct(HistoricDailyClose.asset_id)
        .order_by(HistoricDailyClose.asset_id, HistoricDailyClose.day.desc())
        .all()
    )
    return {
        asset_id: (trim_close(close), day)
        for asset_id, day, close in rows
        if now - max_gap <= close_time(day) <= now
    }


def _nearest(moment: datetime, before, after) -> Optional[Decimal]:
    """The nearer of two (price, time) candidates; the earlier one on a tie."""
    candidates = [c for c in (before, after) if c is not None]
    if not candidates:
        return None
    return _valid(min(candidates, key=lambda c: abs(as_utc(c[1]) - moment))[0])


class HistoricPrices:
    """Answers the rule above for (asset_id, moment) pairs, and remembers every
    answer for its lifetime (one request, one replay).

    `preload` resolves many pairs in a fixed number of statements; a pair that
    was not preloaded is looked up on demand.
    """

    def __init__(self, db: Session, max_gap: timedelta = PRICE_MAX_GAP, now: Optional[datetime] = None):
        self.db = db
        self.max_gap = max_gap
        self.now = as_utc(now) if now is not None else datetime.now(timezone.utc)
        self._stored: Dict[Key, Optional[Decimal]] = {}
        self._current: Dict[int, Optional[Decimal]] = {}

    # ── Stored prices: ticks, then daily closes ─────────────────────────────

    def preload(self, pairs: Iterable[Tuple[Optional[int], Optional[datetime]]]) -> "HistoricPrices":
        """Resolve the stored price of every (asset_id, moment) pair."""
        wanted: List[Key] = []
        seen = set()
        for asset_id, at in pairs:
            if asset_id is None or at is None:
                continue
            key = (asset_id, as_utc(at))
            if key in self._stored or key in seen:
                continue
            seen.add(key)
            wanted.append(key)
        if not wanted:
            return self

        by_asset: Dict[int, List[Key]] = {}
        for key in wanted:
            by_asset.setdefault(key[0], []).append(key)
        probes: List[Key] = []
        for asset_id, keys in by_asset.items():
            if len(keys) < _RANGE_READ_MIN_PAIRS or not self._ticks_from_range(asset_id, keys):
                probes.extend(keys)
        self._ticks_from_probes(probes)
        self._closes([key for key in wanted if self._stored.get(key) is None])
        return self

    def _ticks_from_range(self, asset_id: int, keys: List[Key]) -> bool:
        """Resolve one asset's moments from a single capped read of its ticks.
        False (nothing filled) when the range holds more rows than the cap."""
        moments = [moment for _, moment in keys]
        limit = min(len(keys) * _RANGE_READ_ROWS_PER_PAIR + _RANGE_READ_EXTRA_ROWS, _RANGE_READ_MAX_ROWS)
        rows = (
            self.db.query(PriceHistory.timestamp, PriceHistory.price_usd)
            .filter(
                PriceHistory.asset_id == asset_id,
                PriceHistory.timestamp >= min(moments) - self.max_gap,
                PriceHistory.timestamp <= max(moments) + self.max_gap,
            )
            .limit(limit + 1)
            .all()
        )
        if len(rows) > limit:
            return False
        # (asset_id, timestamp) is unique, so the neighbours of a moment are
        # unambiguous: the rows the per-moment probes would return.
        rows.sort(key=lambda row: row[0])
        stamps = [as_utc(row[0]) for row in rows]
        for key in keys:
            moment = key[1]
            index = bisect_right(stamps, moment) - 1
            before = after = None
            if index >= 0 and stamps[index] >= moment - self.max_gap:
                before = (rows[index][1], stamps[index])
            if before is None or moment - before[1] > _TICK_FRESH:
                if index + 1 < len(stamps) and stamps[index + 1] <= moment + self.max_gap:
                    after = (rows[index + 1][1], stamps[index + 1])
            self._stored[key] = _nearest(moment, before, after)
        return True

    def _ticks_from_probes(self, keys: List[Key]) -> None:
        for start in range(0, len(keys), _PROBE_BATCH):
            batch = keys[start:start + _PROBE_BATCH]
            rows = self.db.execute(
                _TICKS_AT_MOMENTS_SQL,
                {
                    "asset_ids": [asset_id for asset_id, _ in batch],
                    "moments": [moment for _, moment in batch],
                    "gap": self.max_gap,
                    "fresh": _TICK_FRESH,
                },
            ).all()
            for ordinal, before_price, before_ts, after_price, after_ts in rows:
                key = batch[ordinal - 1]
                before = (before_price, before_ts) if before_ts is not None else None
                after = (after_price, after_ts) if after_ts is not None else None
                self._stored[key] = _nearest(key[1], before, after)

    def _closes(self, keys: List[Key]) -> None:
        """Daily closes for the moments no tick answered, in one statement."""
        if not keys:
            return
        moments = [moment for _, moment in keys]
        # A close counts when its closing time (the start of the NEXT day) is
        # within the gap, so the days to read reach one further back.
        first_day = (min(moments) - self.max_gap).date() - timedelta(days=1)
        last_day = (max(moments) + self.max_gap).date()
        rows = (
            self.db.query(HistoricDailyClose.asset_id, HistoricDailyClose.day, HistoricDailyClose.close_usd)
            .filter(
                HistoricDailyClose.asset_id.in_(sorted({asset_id for asset_id, _ in keys})),
                HistoricDailyClose.day >= first_day,
                HistoricDailyClose.day <= last_day,
            )
            .all()
        )
        by_asset: Dict[int, List[Tuple[datetime, Decimal]]] = {}
        for asset_id, day, close in rows:
            by_asset.setdefault(asset_id, []).append((close_time(day), trim_close(close)))
        stamps_by_asset: Dict[int, List[datetime]] = {}
        for asset_id, closes in by_asset.items():
            closes.sort(key=lambda row: row[0])
            stamps_by_asset[asset_id] = [row[0] for row in closes]

        for key in keys:
            asset_id, moment = key
            closes = by_asset.get(asset_id)
            if not closes:
                continue
            stamps = stamps_by_asset[asset_id]
            index = bisect_right(stamps, moment) - 1
            before = after = None
            if index >= 0 and stamps[index] >= moment - self.max_gap:
                before = (closes[index][1], stamps[index])
            if index + 1 < len(stamps) and stamps[index + 1] <= moment + self.max_gap:
                after = (closes[index + 1][1], stamps[index + 1])
            self._stored[key] = _nearest(moment, before, after)

    def stored_price(self, asset_id: int, at: datetime) -> Optional[Decimal]:
        """Steps 1 and 2 of the rule: a stored tick, else a stored daily close."""
        key = (asset_id, as_utc(at))
        if key not in self._stored:
            self.preload([key])
        return self._stored.get(key)

    # ── The whole rule ──────────────────────────────────────────────────────

    def is_recent(self, at: datetime) -> bool:
        """Whether the current price may stand in for the price at `at`."""
        return abs(self.now - as_utc(at)) <= self.max_gap

    def current_price(self, asset_id: int) -> Optional[Decimal]:
        if asset_id not in self._current:
            row = self.db.query(CurrentPrice.price_usd).filter(CurrentPrice.asset_id == asset_id).first()
            self._current[asset_id] = _valid(row[0]) if row else None
        return self._current[asset_id]

    def price_at(
        self,
        asset_id: int,
        at: datetime,
        current_price: Optional[Callable[[int], Optional[Decimal]]] = None,
    ) -> Tuple[Optional[Decimal], bool]:
        """`(price, from_current)`: the asset's USD price at `at` by the rule,
        and whether it is the current price standing in for a recent moment.

        `current_price` supplies the current price when the caller already
        holds it (the analytics do); otherwise it is read from `current_prices`.
        """
        price = self.stored_price(asset_id, at)
        if price is not None:
            return price, False
        if not self.is_recent(at):
            return None, False
        # True even when there is no current price yet: the answer for a
        # recent moment is not settled either way.
        return (current_price or self.current_price)(asset_id), True
