#!/usr/bin/env python3
"""
Portfolio API Endpoints
Summary of holdings and portfolio overview

Holdings are valued through `services/analytics/valuation.py`: a holding with
no price has null value/P&L, is flagged `price_available: false`, and is left
out of every total (the totals list it under `unpriced_assets`).
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from typing import List, Dict, Any, Callable, Optional
from contextlib import contextmanager
from decimal import Decimal
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import sys
import threading
import time
from pathlib import Path

# Add database to path
sys.path.append(str(Path(__file__).parent.parent))

from database import User
from core.cache import cache_get_text, cache_set_text, user_key
from core.dependencies import get_db, get_current_active_user
from core.decimal_utils import ZERO, percent, stringify_decimals
from core.errors import APIError, RateLimitError
from services.analytics.irr import portfolio_growth
from services.analytics.valuation import (
    load_account_pnl,
    load_positions,
    load_prices_at,
    summarize_positions,
    unpriced_fields,
)
from pydantic import BaseModel

router = APIRouter()

# "Today's change" compares against the last price at least 24h old; anything
# older than this before that point is not "yesterday" any more.
PRIOR_PRICE_MAX_AGE = timedelta(days=2)


# ── Short-lived response cache ──────────────────────────────────────────────
#
# Shared by the portfolio, P&L, trades and analytics routers. Every handler
# that uses it is a plain `def` (FastAPI runs it in the threadpool), because
# both the cache and the computation block.
#
# A dashboard load fires several of these endpoints at once, each of which
# replays the user's whole trade history; and every guest session reads the
# same demo user. Caching the finished payload for a few seconds collapses
# those bursts into one computation. Prices tick, so the TTL stays short.
# Keys carry the user id and the user's data version (`core.cache.user_key`),
# so one user's entry is never served to another and a write that bumps the
# version makes the old entries unreachable. Errors are never cached: a
# computation that raises stores nothing.
RESPONSE_TTL_SECONDS = 10

# Python-side aggregation is CPU-bound and serialized by the GIL, so running
# many at once only makes each of them slower while every one holds a database
# connection. Per process.
COMPUTE_SLOTS = 4

# A request that cannot compute at once (every slot taken, or an identical
# request already computing) waits this long at most, then gets a 429.
COMPUTE_WAIT_SECONDS = 5.0


class ConcurrencyGate:
    """Bounded admission to a blocking, CPU-heavy section. Per process.

    Handlers that use it run in FastAPI's threadpool, which every request
    shares (the auth dependency included). A plain semaphore parks one worker
    thread per queued request for as long as the queue is, so one account
    sending a burst used to stall everybody else's requests. Here:

    * `slots` callers run at once, at most `owner_slots` of them for one owner,
      so a single account never holds every slot;
    * an owner with `owner_in_flight` requests inside (running or waiting) has
      further ones refused at once;
    * a caller that has to wait does so until its deadline at most, and only
      while fewer than `max_waiting` threads are parked here already.

    Every refusal is a 429 `RATE_LIMITED` with `Retry-After`. `owner` is a user
    id, or None for work that belongs to no single user (no per-owner limits).
    """

    def __init__(
        self, what: str, slots: int, owner_slots: int, owner_in_flight: int,
        max_waiting: int, retry_after: int = 1,
    ):
        self.what = what
        self.slots = slots
        self.owner_slots = owner_slots
        self.owner_in_flight = owner_in_flight
        self.max_waiting = max_waiting
        self.retry_after = retry_after
        self._changed = threading.Condition()
        self._running = 0
        self._waiting = 0
        self._running_by_owner: Dict[Any, int] = {}
        self._in_flight_by_owner: Dict[Any, int] = {}

    def busy(self) -> RateLimitError:
        return RateLimitError(
            f"Too many concurrent {self.what} requests. Please retry shortly.",
            retry_after=self.retry_after,
        )

    @staticmethod
    def _add(counts: Dict[Any, int], owner: Any, delta: int) -> None:
        value = counts.get(owner, 0) + delta
        if value > 0:
            counts[owner] = value
        else:
            counts.pop(owner, None)

    def snapshot(self) -> Dict[str, int]:
        """Current load, for tests and diagnostics."""
        with self._changed:
            return {
                "running": self._running,
                "waiting": self._waiting,
                "in_flight": sum(self._in_flight_by_owner.values()),
            }

    @contextmanager
    def admitted(self, owner: Any):
        """Count one request of `owner` as in flight for the duration, or refuse it."""
        if owner is None:
            yield
            return
        with self._changed:
            if self._in_flight_by_owner.get(owner, 0) >= self.owner_in_flight:
                raise self.busy()
            self._add(self._in_flight_by_owner, owner, 1)
        try:
            yield
        finally:
            with self._changed:
                self._add(self._in_flight_by_owner, owner, -1)

    @contextmanager
    def parked(self):
        """Count the calling thread as waiting (on anything, for a bounded
        time), or refuse it when too many already are."""
        with self._changed:
            if self._waiting >= self.max_waiting:
                raise self.busy()
            self._waiting += 1
        try:
            yield
        finally:
            with self._changed:
                self._waiting -= 1

    def _free(self, owner: Any) -> bool:
        if self._running >= self.slots:
            return False
        return owner is None or self._running_by_owner.get(owner, 0) < self.owner_slots

    @contextmanager
    def slot(self, owner: Any, deadline: float):
        """Hold one of the slots, waiting for it until `deadline`
        (`time.monotonic()` based) at most."""
        with self._changed:
            if not self._free(owner):
                if self._waiting >= self.max_waiting:
                    raise self.busy()
                self._waiting += 1
                try:
                    while not self._free(owner):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise self.busy()
                        self._changed.wait(remaining)
                finally:
                    self._waiting -= 1
            self._running += 1
            if owner is not None:
                self._add(self._running_by_owner, owner, 1)
        try:
            yield
        finally:
            with self._changed:
                self._running -= 1
                if owner is not None:
                    self._add(self._running_by_owner, owner, -1)
                self._changed.notify_all()


# One user may run half of the slots (the work is serialized by the GIL, so
# more would not finish their dashboard sooner, only slow everyone else's
# requests in the process) and have a page's worth of distinct computations in
# flight: twice what the app's busiest page asks for at once. At most 4 + 24
# of the process's 40 threadpool threads can ever be inside the gate, so the
# rest stay free for requests that compute nothing (the auth dependency, the
# profile).
_COMPUTE_GATE = ConcurrencyGate(
    "analytics", slots=COMPUTE_SLOTS, owner_slots=COMPUTE_SLOTS // 2,
    owner_in_flight=8, max_waiting=24, retry_after=1,
)

# One computation per key at a time: concurrent identical requests wait for the
# first and are then answered from the cache. key -> [lock, interested threads].
_in_flight: Dict[str, list] = {}
_in_flight_guard = threading.Lock()

# Requests that may wait on one key (the one computing included). They cost a
# parked thread each and nothing else, and every guest shares one account, so
# they are not counted against their owner; this keeps a single key from
# filling the whole waiting room.
MAX_REQUESTS_PER_KEY = 16

_PLAIN_KEY_PART = re.compile(r"^[A-Za-z0-9_.\-]{0,40}$")

# Cache keys must stay low-cardinality: the cache lives in the Redis that also
# holds sessions and rate limits, and every distinct parameter value would be
# one more entry. Only these windows are cached; any other value is computed
# for the request and not stored.
CACHED_DAY_WINDOWS = frozenset({0, 7, 30, 90, 365})       # `days` (0 = all history)
CACHED_LOOKBACK_DAYS = frozenset({30, 90, 180, 365})      # `lookback_days`


def key_part(value: Any) -> str:
    """A request parameter as a cache-key segment; free text is hashed."""
    text = str(value)
    if _PLAIN_KEY_PART.match(text):
        return text
    return "h" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


class JsonPayload:
    """A response body that is encoded to JSON once: the same bytes are cached
    and sent.

    `json_response` sends `body` as it is, so a cache hit that is answered
    whole is neither decoded nor encoded again. A handler that needs only part
    of the payload reads `data`, which decodes a cached body on first use.
    """

    __slots__ = ("body", "_data")
    _NOT_DECODED = object()

    def __init__(self, body: bytes, data: Any = _NOT_DECODED):
        self.body = body
        self._data = data

    @classmethod
    def encode(cls, data: Any) -> "JsonPayload":
        """Encode a finished payload, exactly as `JSONResponse` would.

        Strict: `data` must already be JSON (what `stringify_decimals` returns
        for dicts, lists, strings and numbers). A Decimal, datetime or any
        other object left in it raises TypeError, and NaN or infinity
        ValueError, instead of being converted on a guess: a Decimal that
        reached the response as a float would have lost digits silently.
        """
        body = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        return cls(body, data)

    @property
    def data(self) -> Any:
        if self._data is self._NOT_DECODED:
            self._data = json.loads(self.body)
        return self._data


def _cached_body(key: str) -> Optional[JsonPayload]:
    text = cache_get_text(key)
    return JsonPayload(text.encode("utf-8")) if text is not None else None


def _compute(db, owner: Any, deadline: float, compute: Callable[[], Any]) -> JsonPayload:
    with _COMPUTE_GATE.slot(owner, deadline):
        try:
            return JsonPayload.encode(compute())
        finally:
            db.close()


def cached_payload(
    db, key: str, ttl_seconds: int, compute: Callable[[], Any],
    owner: Any = None, cacheable: bool = True,
) -> JsonPayload:
    """The JSON payload cached under `key`, computed (and stored) on a miss.

    `compute` returns the response body, already in its JSON shape: see
    `JsonPayload.encode`, which refuses anything else. Pass the result to
    `json_response`, or read its `data`. Blocking: call from a threadpool
    handler only.

    `owner` is the user the work is done for (see `ConcurrencyGate`): each
    computation counts against that user's limits, a request that only waits
    for an identical one does not. With `cacheable=False` the payload is
    computed under the same admission rules but neither looked up nor stored:
    for parameter values outside the cached set.

    Never queues without bound. Raises `RateLimitError` (429 with Retry-After)
    when the owner already has too many computations in flight, when too many
    threads are waiting, or when the wait (for a slot, or for the identical
    request that is computing) exceeds COMPUTE_WAIT_SECONDS.
    """
    if cacheable:
        hit = _cached_body(key)
        if hit is not None:
            return hit

    # The auth dependency has already used this session. Give its connection
    # back while this request queues; `compute` checks one out again.
    db.close()
    deadline = time.monotonic() + COMPUTE_WAIT_SECONDS

    if not cacheable:
        with _COMPUTE_GATE.admitted(owner):
            return _compute(db, owner, deadline, compute)

    with _in_flight_guard:
        flight = _in_flight.get(key)
        if flight is None:
            flight = _in_flight[key] = [threading.Lock(), 0]
        elif flight[1] >= MAX_REQUESTS_PER_KEY:
            raise _COMPUTE_GATE.busy()
        flight[1] += 1
    try:
        waited = not flight[0].acquire(blocking=False)
        if waited:
            # An identical request is computing: wait for its result, but not
            # forever and not as one more of too many parked threads.
            with _COMPUTE_GATE.parked():
                if not flight[0].acquire(timeout=max(deadline - time.monotonic(), 0.001)):
                    raise _COMPUTE_GATE.busy()
        try:
            if waited:
                hit = _cached_body(key)
                if hit is not None:
                    return hit
            with _COMPUTE_GATE.admitted(owner):
                payload = _compute(db, owner, deadline, compute)
            cache_set_text(key, payload.body, ttl_seconds)
            return payload
        finally:
            flight[0].release()
    finally:
        with _in_flight_guard:
            flight[1] -= 1
            if flight[1] == 0:
                _in_flight.pop(key, None)


def user_payload(
    db, user_id: int, name: str, parts: tuple, compute: Callable[[], Any],
    ttl_seconds: int = RESPONSE_TTL_SECONDS, cacheable: bool = True,
) -> JsonPayload:
    """`cached_payload` under a per-user, per-data-version key."""
    key = user_key(user_id, name, *[key_part(p) for p in parts]) if cacheable else ""
    return cached_payload(db, key, ttl_seconds, compute, owner=user_id, cacheable=cacheable)


def json_response(payload: Any) -> Response:
    """Send a payload without FastAPI's own encoding pass: a `JsonPayload` as
    the bytes it already is, anything else (already JSON) encoded here."""
    if isinstance(payload, JsonPayload):
        return Response(content=payload.body, media_type="application/json")
    return JSONResponse(content=payload)


def reject_static_route_name(request: Request) -> None:
    """For a `/{symbol}` catch-all: refuse a path that is another route's own.

    `GET /api/trades/import` has no GET handler (the import is a POST), so the
    request fell through to `/trades/{symbol}` and was answered as if IMPORT
    were an asset. When the requested path is exactly a static route that is
    registered for other methods, this raises the 405 (with `Allow`) the router
    would have sent had the catch-all not matched first.
    """
    path = request.scope.get("path", "")
    allowed = set()
    for route in request.app.router.routes:
        route_path = getattr(route, "path", None)
        if route_path == path and "{" not in route_path:
            allowed.update(getattr(route, "methods", None) or ())
    if allowed:
        raise APIError(
            "Method Not Allowed",
            status_code=405,
            error_code="METHOD_NOT_ALLOWED",
            headers={"Allow": ", ".join(sorted(allowed))},
        )


# Pydantic models for responses
class AssetHolding(BaseModel):
    asset_symbol: str
    asset_name: str
    total_quantity: Decimal
    available_quantity: Decimal
    locked_quantity: Decimal
    average_cost_usd: Decimal
    current_price_usd: Optional[Decimal]
    current_value_usd: Optional[Decimal]
    unrealized_pnl_usd: Optional[Decimal]
    unrealized_pnl_percentage: Optional[Decimal]
    portfolio_percentage: Optional[Decimal]

class PortfolioSummary(BaseModel):
    user_id: int
    total_portfolio_value_usd: Decimal
    total_cost_usd: Decimal
    total_unrealized_pnl_usd: Decimal
    total_unrealized_pnl_percentage: Decimal
    asset_count: int
    last_updated: datetime
    holdings: List[AssetHolding]


def _build_portfolio(db, user_id: int) -> Dict[str, Any]:
    """The /portfolio payload with Decimals intact, for the endpoints derived from it."""
    positions = load_positions(db, user_id)
    totals = summarize_positions(positions)

    holdings_list = []
    for p in positions:
        holdings_list.append({
            "asset_symbol": p.symbol,
            "asset_name": p.name,
            "total_quantity": p.quantity,
            "available_quantity": p.holding.available_quantity,
            "locked_quantity": p.holding.locked_quantity,
            "average_cost_usd": p.average_cost,
            "cost_basis_usd": p.cost_basis,
            "current_price_usd": p.price,
            "price_available": p.price_available,
            "price_source": p.price_source,
            "cost_basis_estimated": p.basis_estimated,
            "current_value_usd": p.value,
            "unrealized_pnl_usd": p.unrealized,
            "unrealized_pnl_percentage": p.unrealized_pct,
            "portfolio_percentage": percent(p.value, totals.total_value) if p.is_priced else None,
        })

    now = datetime.utcnow().isoformat()
    return {
        "success": True,
        "user_id": user_id,
        "timestamp": now,
        "message": None if positions else "No holdings found for user",
        "portfolio_summary": {
            "total_portfolio_value_usd": totals.total_value,
            "total_cost_usd": totals.cost_basis,
            "total_unrealized_pnl_usd": totals.unrealized,
            "total_unrealized_pnl_percentage": totals.unrealized_pct,
            "asset_count": totals.asset_count,
            **unpriced_fields(totals),
            "last_updated": now,
            "holdings": holdings_list
        }
    }


def _portfolio_payload(db, user_id: int) -> JsonPayload:
    """The cached /portfolio/summary body (shared with /portfolio and /portfolio/holdings)."""
    return user_payload(
        db, user_id, "portfolio", (), lambda: stringify_decimals(_build_portfolio(db, user_id))
    )


@router.get("/portfolio/summary", response_model=Dict[str, Any])
def get_portfolio_summary(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get portfolio summary with all holdings

    Returns:
    - Total portfolio value
    - Individual asset holdings
    - P&L calculations
    - Portfolio allocation percentages

    Totals cover priced holdings only: `total_cost_usd` is their cost basis, and
    the cost of holdings without a price is reported as `unpriced_cost_basis`.
    """
    return json_response(_portfolio_payload(db, current_user.id))


# The same handler under its older path: one implementation, one cache entry.
router.get(
    "/portfolio",
    response_model=Dict[str, Any],
    deprecated=True,
    summary="Get Portfolio Summary (deprecated alias)",
    description="Deprecated alias of `GET /api/portfolio/summary`: same handler, same response. "
                "Use `/api/portfolio/summary`.",
)(get_portfolio_summary)


@router.get("/overview", response_model=Dict[str, Any])
def get_portfolio_overview(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get condensed portfolio overview (just totals, no individual holdings)

    `total_pnl_usd` is the unrealized P&L of current holdings.
    """
    user_id = current_user.id

    def compute():
        totals = summarize_positions(load_positions(db, user_id))
        return stringify_decimals({
            "success": True,
            "user_id": user_id,
            "timestamp": datetime.utcnow().isoformat(),
            "summary": {
                "total_value_usd": totals.total_value,
                "total_cost_usd": totals.cost_basis,
                "total_pnl_usd": totals.unrealized,
                "total_pnl_percentage": totals.unrealized_pct,
                "asset_count": totals.asset_count,
                **unpriced_fields(totals),
            }
        })

    return json_response(user_payload(db, user_id, "overview", (), compute))

@router.get("/portfolio/holdings", response_model=Dict[str, Any])
def get_portfolio_holdings(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get just the holdings data from portfolio
    """
    # Derived from the cached /portfolio body, whose values are already serialized.
    portfolio = _portfolio_payload(db, current_user.id).data
    holdings = portfolio["portfolio_summary"]["holdings"]

    return json_response({
        "success": True,
        "user_id": current_user.id,
        "timestamp": portfolio["timestamp"],
        "holdings": holdings,
        "total_holdings": len(holdings)
    })

@router.get("/portfolio/performance", response_model=Dict[str, Any])
def get_portfolio_performance(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Get portfolio performance metrics
    """
    user_id = current_user.id

    def compute():
        portfolio = _build_portfolio(db, user_id)
        summary = portfolio["portfolio_summary"]
        unrealized_pnl = summary["total_unrealized_pnl_usd"]

        if unrealized_pnl > 0:
            grade = "Positive"
        elif unrealized_pnl < 0:
            grade = "Negative"
        else:
            # Break-even, or nothing that can be valued.
            grade = "Neutral"

        return stringify_decimals({
            "success": True,
            "user_id": user_id,
            "timestamp": portfolio["timestamp"],
            "performance": {
                "total_portfolio_value_usd": summary["total_portfolio_value_usd"],
                "total_cost_usd": summary["total_cost_usd"],
                "total_unrealized_pnl_usd": unrealized_pnl,
                "total_unrealized_pnl_percentage": summary["total_unrealized_pnl_percentage"],
                "asset_count": summary["asset_count"],
                "unpriced_assets": summary["unpriced_assets"],
                "unpriced_cost_basis": summary["unpriced_cost_basis"],
                "cost_basis_estimated_assets": summary["cost_basis_estimated_assets"],
                "performance_summary": {
                    "is_profitable": unrealized_pnl > 0,
                    "performance_grade": grade,
                    "last_updated": summary["last_updated"]
                }
            }
        })

    return json_response(user_payload(db, user_id, "portfolio_performance", (), compute))

@router.get("/portfolio/kpis", response_model=Dict[str, Any])
def get_portfolio_kpis(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Header KPI strip for the portfolio dashboard — one call the frontend binds
    the whole top-of-page card row to.

    Returns:
    - portfolio_value_usd: current market value of priced positions (qty x price)
    - invested_usd: remaining cost basis of those positions
    - invested_capital_usd: the money the user put in (the base for total %);
      the same figure as `money.invested_usd`
    - spent_on_coins_usd: USD cost of every BUY of a coin plus the USD value of
      every coin deposit, all-time; reinvested money counts at every BUY
    - money: money in, money out and the profit between them, as returned by
      `GET /portfolio/money`
    - capital_gain: total gain (realized + unrealized) in USD and %, the
      unrealized/realized split, and the 24h ("today") change in USD and %.
    - growth_rate: money-weighted annualized return, or null with a `note`.

    Definitions:
    - unrealized = current value - cost basis of priced holdings; its percent
      is over that cost basis
    - realized   = sum of Trade.realized_pnl_usd across ALL of the user's trades
    - total gain = unrealized + realized; its percent is over the money put in.
      `money.profit_usd` can differ from it: `services/analytics/money_flow.py`
      lists the cases (fees, coins sold on P2P or withdrawn at a gain)
    - today's change compares current value to the value of the SAME current
      holdings priced at their close ~24h ago (from price_history), i.e. a pure
      price move on today's positions.
    - growth rate: see `services/analytics/irr.py` for the cash-flow model.
    """
    user_id = current_user.id

    def compute():
        account = load_account_pnl(db, user_id)
        totals = account.totals
        priced = [p for p in account.positions if p.is_priced]

        holdings_list = [
            {
                "asset_symbol": p.symbol,
                "asset_name": p.name,
                "quantity": p.quantity,
                "average_cost_usd": p.average_cost,
                "current_price_usd": p.price,
                "price_available": p.price_available,
                "price_source": p.price_source,
                "cost_basis_estimated": p.basis_estimated,
                "cost_basis_usd": p.cost_basis,
                "current_value_usd": p.value,
                "unrealized_pnl_usd": p.unrealized,
                "unrealized_pnl_percent": p.unrealized_pct,
                # Each position's share of current portfolio value.
                "allocation_percent": percent(p.value, totals.total_value) if p.is_priced else None,
            }
            for p in account.positions
        ]
        # Biggest-first so the frontend holdings table renders in a sane order;
        # unpriced positions have no value to rank by and go last.
        holdings_list.sort(
            key=lambda h: h["current_value_usd"] if h["current_value_usd"] is not None else Decimal("-1"),
            reverse=True,
        )

        # Today's change: value of the SAME holdings priced ~24h ago.
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        prior_price = load_prices_at(db, [p.asset_id for p in priced], cutoff, PRIOR_PRICE_MAX_AGE)
        # No 24h-ago history for an asset -> fall back to its current price so it
        # contributes 0 to the change rather than skewing it.
        value_24h_ago = sum(
            (p.quantity * prior_price.get(p.asset_id, p.price) for p in priced), ZERO
        )
        today_usd = (totals.total_value - value_24h_ago) if value_24h_ago > 0 else ZERO

        return stringify_decimals({
            "success": True,
            "user_id": user_id,
            "timestamp": datetime.utcnow().isoformat(),
            "kpis": {
                "portfolio_value_usd": totals.total_value,
                "invested_usd": totals.cost_basis,
                "invested_capital_usd": account.invested_capital,
                "spent_on_coins_usd": account.spent_on_coins,
                "money": account.money.payload(),
                "asset_count": totals.asset_count,
                "capital_gain": {
                    "total_usd": account.total_pnl,
                    "total_percent": account.total_pnl_pct,
                    "unrealized_usd": totals.unrealized,
                    "unrealized_percent": totals.unrealized_pct,
                    "realized_usd": account.realized.total,
                    "today_usd": today_usd,
                    "today_percent": percent(today_usd, value_24h_ago),
                },
                "growth_rate": portfolio_growth(
                    account.trades, account.positions, account.converter, transfers=account.transfers
                ),
                "unknown_realized_trades": account.realized.unknown_realized_trades,
                "non_usd_trades_excluded": account.capital.non_usd_trades_excluded,
                "deposits_without_usd_value": account.capital.deposits_without_usd_value,
                **unpriced_fields(totals),
            },
            "holdings": holdings_list,
        })

    return json_response(user_payload(db, user_id, "portfolio_kpis", (), compute))


@router.get("/portfolio/money", response_model=Dict[str, Any])
def get_portfolio_money(
    current_user: User = Depends(get_current_active_user),
    db = Depends(get_db)
):
    """
    Money put in, money taken out and the profit between them

    Returns (`money`):
    - invested_usd: the money the user put in, and invested_parts: P2P
      purchases, deposits from other wallets, opening balances, fiat used on
      the exchange, and estimated (money that must have come in although no
      record shows it)
    - taken_out_usd and taken_out_parts. Money taken out never makes
      invested_usd smaller
    - portfolio_value_usd: current value, cash included
    - profit_usd = portfolio value + taken out - invested, and profit_percent
      over invested. Null, with a `note`, when nothing was invested or a value
      the figure needs is unknown
    - p2p: per fiat currency and asset, what was paid and received and the
      average rates, in that fiat (never converted)
    - history_incomplete with plain `reasons`, and missing_cash: per
      stablecoin, the smallest opening balance that explains the history

    The rules are in `services/analytics/money_flow.py`.
    """
    user_id = current_user.id

    def compute():
        return stringify_decimals({
            "success": True,
            "user_id": user_id,
            "timestamp": datetime.utcnow().isoformat(),
            "money": load_account_pnl(db, user_id).money.payload(),
        })

    return json_response(user_payload(db, user_id, "portfolio_money", (), compute))
