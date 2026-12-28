"""
Real-time Price Updates Service
WebSocket-based real-time price streaming, backed by the Phase 6 pipeline:
Binance WS (`data_pipeline/live_stream.py`) -> Redis Stream `price_ticks` ->
this router's reader -> connected WebSocket clients. Also written into
`price_history`/`CurrentPrice` by `data_pipeline/stream_writer.py`.

Ticks arrive from Redis, which is shared: each worker reads the whole stream
itself (plain XREAD, no consumer group, so no worker takes ticks away from
another) and fans them out to its own local WebSocket connections. The
connection registry is per-process (a WebSocket is inherently tied to the
worker that accepted it); the connection *counts* that the caps are enforced
on live in Redis, so they hold across workers.

A socket is not a one-off check at connect time:

* it needs a slot per client address and per user before it is served;
* it is closed when its token expires, and its token is re-checked for
  revocation (logout, logout-all, an ended session, password change,
  deactivated account) every WS_RECHECK_SECONDS, in one batch per worker;
* what a client may send is bounded in size, subscriptions and rate.

Client messages (JSON objects, text frames) once the socket is authenticated,
and what each is answered with:

* `{"type": "subscribe", "symbols": ["BTCUSDT", ...]}` ADDS the symbols to
  this socket's set (it does not replace the set), up to
  MAX_SUBSCRIPTIONS_PER_CONNECTION ->
  `{"type": "subscription_confirmed", "symbols": [...]}`: the requested
  symbols the socket is subscribed to as a result.
* `{"type": "unsubscribe", "symbols": ["BTCUSDT", ...]}` removes the symbols
  from this socket's set ->
  `{"type": "unsubscription_confirmed", "symbols": [...]}`: the requested
  symbols the socket is not subscribed to as a result (one it never had is
  confirmed too, it is not an error). No `price_update` for a confirmed
  symbol follows the confirmation.
* `{"type": "ping"}` -> `{"type": "pong"}`.
* `{"type": "auth", ...}` again -> an `error` message; the socket keeps its user.
* Anything that is not a JSON object -> `{"type": "error", "message":
  "Invalid message"}`. An object of an unknown type is ignored.

Symbols are trimmed and upper-cased; malformed ones, and a `symbols` that is
not a list, are left out without an error (the same rule for both messages).
Every message, whatever its type, counts against the message rate.

The portfolio's symbols are subscribed for the socket when it connects. They
are ordinary subscriptions from then on: they count against the cap and
`unsubscribe` drops them like any other, for this socket only. They come back
when the client subscribes again, reconnects, or calls
`POST /api/prices/portfolio-watch` (which re-adds the portfolio to every
socket the user has open on the worker that answers).

Subscriptions belong to one socket: nothing a socket sends changes what
another socket of the same user receives.
"""
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from typing import Dict, Any, Iterable, List, Optional, Set, Tuple
import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone

from core.auth import ACCESS_SESSION_CLAIM, auth_manager
from core.dependencies import get_db, get_current_active_user, resolve_user_from_token
from core.errors import AuthenticationError, ServiceUnavailableError
from core.redis_client import redis_client
from core.redis_streams import redis_streams, to_pair_symbol
from core.validators import get_client_ip, network_of
from database.connection import SessionLocal
from database.models import User, UserSession, Holding, Asset, CurrentPrice

router = APIRouter()
logger = logging.getLogger(__name__)


def _env_number(name: str, default, minimum, cast=int):
    try:
        return max(minimum, cast((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


MAX_SUBSCRIPTIONS_PER_CONNECTION = 100
MAX_CLIENT_MESSAGE_CHARS = 16_384
# A client that stops reading must not stall the fan-out to everyone else:
# each connection is written to by its own task, and one whose send blocks for
# this long is dropped.
SEND_TIMEOUT_SECONDS = 5
# Entries taken from the stream per read, and the most that are drained into
# one fan-out pass when a backlog has built up.
LISTENER_READ_COUNT = 500
LISTENER_MAX_BATCH = 5000
_PAIR_SYMBOL_RE = re.compile(r"[A-Z0-9]{2,24}")

# ---- Connection caps (0 turns a cap off) -----------------------------------
# Open sockets one signed-in user may hold, over all workers.
WS_MAX_CONNECTIONS_PER_USER = _env_number("WS_MAX_CONNECTIONS_PER_USER", 5, 0)
# Open sockets from one client address, whoever they belong to. This one is
# taken before the token is even looked at, so it also bounds sockets that
# are still waiting to authenticate. Depends on FORWARDED_ALLOW_IPS when the
# API sits behind a proxy (see CLAUDE.md, per-IP limits).
WS_MAX_CONNECTIONS_PER_IP = _env_number("WS_MAX_CONNECTIONS_PER_IP", 20, 0)
# Every guest is the same demo user, so guests are capped per address instead.
WS_MAX_GUEST_CONNECTIONS_PER_IP = _env_number("WS_MAX_GUEST_CONNECTIONS_PER_IP", 5, 0)
# All price-stream sockets, over all workers.
WS_MAX_CONNECTIONS_TOTAL = _env_number("WS_MAX_CONNECTIONS_TOTAL", 1000, 0)

# ---- Session lifetime ------------------------------------------------------
# How long a socket that connected without a token has to send its
# {"type": "auth", "token": "..."} message.
WS_AUTH_TIMEOUT_SECONDS = _env_number("WS_AUTH_TIMEOUT_SECONDS", 5.0, 0.5, float)
# How often every open socket's token is checked again for revocation and its
# user for deactivation; also how often its connection slot is renewed.
WS_RECHECK_SECONDS = _env_number("WS_RECHECK_SECONDS", 30.0, 1.0, float)
# A slot that is not renewed lapses after this long: the time a worker that
# was killed keeps counting against the caps.
WS_SLOT_TTL_SECONDS = int(max(90, WS_RECHECK_SECONDS * 3))
# Consecutive re-checks that could not be completed (Redis or the database
# not answering) before a socket is closed rather than left unverified.
WS_MAX_FAILED_RECHECKS = 3

# ---- Client message rate (token bucket per connection) ---------------------
WS_MESSAGE_RATE_PER_SECOND = _env_number("WS_MESSAGE_RATE_PER_SECOND", 5.0, 0.1, float)
WS_MESSAGE_BURST = _env_number("WS_MESSAGE_BURST", 20, 1)

# Close codes (RFC 6455).
WS_CLOSE_UNSUPPORTED = 1003
WS_CLOSE_POLICY = 1008
WS_CLOSE_TOO_BIG = 1009
WS_CLOSE_ERROR = 1011
WS_CLOSE_TRY_LATER = 1013

# Offered as `new WebSocket(url, ["vaultx.bearer", token])`: the token rides
# in the Sec-WebSocket-Protocol header instead of the URL.
WS_BEARER_SUBPROTOCOL = "vaultx.bearer"

SLOT_ALL = "conns:all"


# ---------------------------------------------------------------------------
# Tokens out of the server log
# ---------------------------------------------------------------------------

class TokenRedactingLogFilter(logging.Filter):
    """Blank out `token=` query values in uvicorn's request lines.

    uvicorn logs every WebSocket handshake with its full query string
    (`"WebSocket /api/prices/stream?token=eyJ..." [accepted]`, on the
    `uvicorn.error` logger; rejected ones and plain HTTP requests likewise on
    `uvicorn.error` / `uvicorn.access`), which put a working credential into
    the container log. The line is kept, the value is not.
    """

    _TOKEN_RE = re.compile(r"([?&](?:access_)?token=)[^&\s\"']+", re.IGNORECASE)

    def _scrub(self, value):
        if isinstance(value, str) and "token=" in value.lower():
            return self._TOKEN_RE.sub(r"\1[redacted]", value)
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = self._scrub(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(self._scrub(arg) for arg in record.args)
        except Exception:
            pass  # never lose a log line over this
        return True


_LOG_FILTER_TARGETS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def install_token_log_filter() -> None:
    """Attach the redacting filter to uvicorn's loggers. Idempotent.

    Called when this module is imported, which in every uvicorn process
    happens after uvicorn has configured its logging.
    """
    for name in _LOG_FILTER_TARGETS:
        target = logging.getLogger(name)
        if not any(isinstance(f, TokenRedactingLogFilter) for f in target.filters):
            target.addFilter(TokenRedactingLogFilter())


install_token_log_filter()


def normalize_symbols(raw: Any) -> List[str]:
    """Client-supplied symbols -> unique, uppercased, well-formed pair symbols."""
    if not isinstance(raw, (list, tuple, set)):
        return []
    symbols = []
    for item in raw:
        if not isinstance(item, str):
            continue
        symbol = item.strip().upper()
        if _PAIR_SYMBOL_RE.fullmatch(symbol) and symbol not in symbols:
            symbols.append(symbol)
    return symbols


def _query_portfolio_symbols(user_id: int, db: Session) -> List[str]:
    holdings = (
        db.query(Asset.symbol)
        .join(Holding, Holding.asset_id == Asset.id)
        .filter(
            Holding.user_id == user_id,
            Holding.total_quantity > 0,
        )
        .all()
    )
    return sorted({pair for (asset_symbol,) in holdings if (pair := to_pair_symbol(asset_symbol))})


class _StreamAuth:
    """Who a socket belongs to, and until when its token is good."""
    __slots__ = ("user_id", "is_guest", "expires_at", "issued_us", "symbols", "session_id")

    def __init__(self, user_id: int, is_guest: bool, expires_at: float, issued_us: int, symbols: List[str],
                 session_id: Optional[str] = None):
        self.user_id = user_id
        self.is_guest = is_guest
        self.expires_at = expires_at
        self.issued_us = issued_us
        self.symbols = symbols
        # The login session the token belongs to (None for guest tokens and
        # tokens minted without one): ending that session ends the socket.
        self.session_id = session_id


def _authenticate_stream_user(token: str) -> _StreamAuth:
    """Validate a WebSocket token and load that user's portfolio symbols.

    Synchronous and self-contained so it can run in the threadpool with a
    session that is returned to the pool before the socket's long-lived loop
    starts; a socket must not hold a pooled DB connection for its lifetime.
    """
    db = SessionLocal()
    try:
        user = resolve_user_from_token(token, db)
        is_guest = bool(getattr(user, "is_guest", False))
        if not user.is_active:
            raise AuthenticationError("User account is disabled")
        if not user.is_verified and not is_guest:
            raise AuthenticationError("Email address not verified")
        # Already verified above; decoded again only for the claims the
        # socket keeps: when the token stops being valid, when it was issued
        # (compared against the user's revocation epoch on re-checks), and
        # which session it belongs to (a session can be ended on its own).
        payload = auth_manager.verify_token(token)
        issued_us = payload.get("iat_us")
        if not isinstance(issued_us, int) or isinstance(issued_us, bool):
            issued_us = int(payload["iat"]) * 1_000_000
        session_id = payload.get(ACCESS_SESSION_CLAIM)
        return _StreamAuth(
            user.id, is_guest, float(payload["exp"]), issued_us, _query_portfolio_symbols(user.id, db),
            session_id if isinstance(session_id, str) and session_id else None,
        )
    finally:
        db.close()


# Verdicts of a re-check.
_RECHECK_OK = None
_RECHECK_UNAVAILABLE = "unavailable"


def _recheck_sessions_blocking(
    sessions: List[Tuple[str, str, int, int, Optional[str]]]
) -> Dict[str, Optional[str]]:
    """Re-validate open sockets: (connection id, token, user id, issued_us,
    session id) -> None if still good, a reason to close it, or
    _RECHECK_UNAVAILABLE.

    Runs in a worker thread, once per interval for all of this worker's
    sockets: two short database queries (users, sessions), then one Redis
    round trip per distinct token and one per distinct session. No connection
    is held between runs.
    """
    user_ids = {user_id for _cid, _token, user_id, _issued, _sid in sessions}
    active: Optional[Dict[int, bool]] = None
    open_sessions: Set[str] = set()
    db = None
    try:
        db = SessionLocal()
        rows = db.query(User.id, User.is_active).filter(User.id.in_(user_ids)).all()
        session_ids = {sid for *_rest, sid in sessions if sid}
        open_sessions = {
            sid for (sid,) in db.query(UserSession.session_token).filter(
                UserSession.session_token.in_(session_ids), UserSession.revoked_at.is_(None)
            )
        } if session_ids else set()
        active = {user_id: bool(is_active) for user_id, is_active in rows}
    except SQLAlchemyError as e:
        logger.warning("Price-stream re-check could not read users: %s", type(e).__name__)
    finally:
        if db is not None:
            db.close()

    revocations: Dict[Tuple[str, int], Any] = {}
    ended_sessions: Dict[str, bool] = {}
    verdicts: Dict[str, Optional[str]] = {}
    for connection_id, token, user_id, issued_us, session_id in sessions:
        key = (token, user_id)
        if key not in revocations:
            revocations[key] = redis_client.get_token_revocation(token, user_id)
        revocation = revocations[key]
        if revocation is None or active is None:
            verdicts[connection_id] = _RECHECK_UNAVAILABLE
            continue
        blacklisted, epoch = revocation
        # A session that was ended (logout with a later token of it, the
        # sessions list, a replayed refresh token) takes every access token it
        # issued with it: the same check resolve_user_from_token makes.
        if session_id and session_id not in ended_sessions:
            ended_sessions[session_id] = (
                session_id not in open_sessions
                or auth_manager.is_session_revoked({ACCESS_SESSION_CLAIM: session_id})
            )
        if blacklisted or (epoch is not None and issued_us <= epoch) or ended_sessions.get(session_id, False):
            verdicts[connection_id] = "Token has been invalidated"
        elif user_id not in active:
            verdicts[connection_id] = "User not found"
        elif not active[user_id]:
            verdicts[connection_id] = "User account is disabled"
        else:
            verdicts[connection_id] = _RECHECK_OK
    return verdicts


class _Outbox:
    """What one connection still has to be sent: the latest update per symbol.

    A newer price for a symbol replaces the one still waiting, so a slow
    client is sent current prices rather than a growing queue of old ones, and
    the memory held per connection is bounded by its subscription count.
    """
    __slots__ = ("pending", "wakeup", "task")

    def __init__(self):
        self.pending: Dict[str, str] = {}
        self.wakeup = asyncio.Event()
        self.task: Optional[asyncio.Task] = None


class _Connection:
    """One authenticated socket on this worker."""
    __slots__ = (
        "id", "websocket", "ip", "user_id", "is_guest", "token", "expires_at", "issued_us", "session_id",
        "slot_keys", "failed_rechecks", "message_tokens", "message_clock",
    )

    def __init__(self, connection_id: str, websocket: WebSocket, ip: str, token: str,
                 auth: _StreamAuth, slot_keys: List[str]):
        self.id = connection_id
        self.websocket = websocket
        self.ip = ip
        self.user_id = auth.user_id
        self.is_guest = auth.is_guest
        self.token = token
        self.expires_at = auth.expires_at
        self.issued_us = auth.issued_us
        self.session_id = auth.session_id
        self.slot_keys = slot_keys
        self.failed_rechecks = 0
        self.message_tokens = float(WS_MESSAGE_BURST)
        self.message_clock = time.monotonic()

    def allow_message(self) -> bool:
        """Token bucket: WS_MESSAGE_RATE_PER_SECOND sustained, WS_MESSAGE_BURST at once."""
        now = time.monotonic()
        self.message_tokens = min(
            float(WS_MESSAGE_BURST),
            self.message_tokens + (now - self.message_clock) * WS_MESSAGE_RATE_PER_SECOND,
        )
        self.message_clock = now
        if self.message_tokens < 1.0:
            return False
        self.message_tokens -= 1.0
        return True


class RealTimePriceManager:
    """Manage real-time price updates and WebSocket connections for this worker.

    Everything is keyed by a per-socket connection id: one user can hold many
    sockets at once (several tabs, and every demo session shares the one guest
    user), each with its own subscriptions.
    """

    def __init__(self):
        self.connections: Dict[str, _Connection] = {}
        self.active_connections: Dict[str, WebSocket] = {}
        self.connection_users: Dict[str, int] = {}
        self.connection_subscriptions: Dict[str, Set[str]] = {}
        # symbol -> ids of the connections subscribed to it, so a tick goes
        # straight to its subscribers instead of scanning every connection.
        self.symbol_connections: Dict[str, Set[str]] = {}
        self.outboxes: Dict[str, _Outbox] = {}
        self.price_cache: Dict[str, Dict] = {}
        self.redis_listener_task: Optional[asyncio.Task] = None
        self.janitor_task: Optional[asyncio.Task] = None
        self._janitor_wakeup: Optional[asyncio.Event] = None
        self._closing: Set[asyncio.Task] = set()
        # Slot key -> connection ids holding it on this worker. Authoritative
        # only while Redis cannot be asked (then the caps are per worker).
        self._local_slots: Dict[str, Set[str]] = {}
        self._slot_warning_at = 0.0

    # ---- Connection slots --------------------------------------------------

    def _slots_degraded(self, error: Exception) -> None:
        now = time.monotonic()
        if now - self._slot_warning_at > 60:
            self._slot_warning_at = now
            logger.warning(
                "Price-stream connection caps are per worker until Redis answers again (%s)",
                type(error).__name__,
            )

    async def acquire_slots(
        self, connection_id: str, held: List[str], wanted: List[Tuple[str, int]]
    ) -> Optional[str]:
        """Take a slot in each (key, limit), or none of them. Returns the key
        that was full, or None on success (the keys are appended to `held`)."""
        try:
            full = await redis_streams.acquire_slots(connection_id, wanted, WS_SLOT_TTL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._slots_degraded(e)
            full = next(
                (key for key, limit in wanted
                 if limit > 0 and len(self._local_slots.get(key, ())) >= limit),
                None,
            )
        if full is not None:
            return full
        for key, _limit in wanted:
            self._local_slots.setdefault(key, set()).add(connection_id)
            held.append(key)
        return None

    async def release_slots(self, connection_id: str, held: List[str]) -> None:
        """Give back every slot in `held` (and empty it). Safe to repeat."""
        if not held:
            return
        keys = list(held)
        held.clear()
        for key in keys:
            holders = self._local_slots.get(key)
            if holders is not None:
                holders.discard(connection_id)
                if not holders:
                    del self._local_slots[key]
        try:
            await redis_streams.release_slots(connection_id, keys)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # The slot lapses by itself once it is no longer renewed.
            self._slots_degraded(e)

    # ---- Registry ----------------------------------------------------------

    def register(self, connection: _Connection) -> None:
        """Start serving an accepted, authenticated socket."""
        connection_id = connection.id
        self.connections[connection_id] = connection
        self.active_connections[connection_id] = connection.websocket
        self.connection_users[connection_id] = connection.user_id
        self.connection_subscriptions[connection_id] = set()
        outbox = self.outboxes[connection_id] = _Outbox()
        outbox.task = asyncio.create_task(self._sender_loop(connection_id, connection.websocket, outbox))
        if self._janitor_wakeup is not None:
            self._janitor_wakeup.set()  # its expiry may be the next one due
        logger.info(f"✅ User {connection.user_id} connected for real-time prices")

    def _unregister(self, connection_id: str) -> Optional[_Connection]:
        """Forget one connection (in memory only). Safe to call more than once."""
        for symbol in self.connection_subscriptions.pop(connection_id, ()):
            subscribers = self.symbol_connections.get(symbol)
            if subscribers is not None:
                subscribers.discard(connection_id)
                if not subscribers:
                    del self.symbol_connections[symbol]
        outbox = self.outboxes.pop(connection_id, None)
        if outbox is not None and outbox.task is not None and outbox.task is not asyncio.current_task():
            outbox.task.cancel()
        user_id = self.connection_users.pop(connection_id, None)
        if self.active_connections.pop(connection_id, None) is not None:
            logger.info(f"❌ User {user_id} disconnected from real-time prices")
        return self.connections.pop(connection_id, None)

    async def disconnect_user(self, connection_id: str) -> None:
        """Forget one connection and give its slots back. Safe to call more than once."""
        connection = self._unregister(connection_id)
        if connection is not None:
            await self.release_slots(connection_id, connection.slot_keys)

    def close_connection(self, connection_id: str, code: int, reason: str) -> None:
        """Stop serving a connection now and close its socket in the background.

        The endpoint task waiting in receive() sees the disconnect and ends.
        """
        connection = self._unregister(connection_id)
        if connection is None:
            return
        logger.info(f"🔒 Closing price-stream socket of user {connection.user_id}: {reason}")

        async def _close() -> None:
            await self.release_slots(connection_id, connection.slot_keys)
            try:
                await asyncio.wait_for(
                    connection.websocket.close(code=code, reason=reason), timeout=SEND_TIMEOUT_SECONDS
                )
            except Exception:
                pass  # already closed, or the peer is gone

        task = asyncio.create_task(_close())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def subscribe(self, connection_id: str, symbols: Any) -> List[str]:
        """Add symbols to one connection, up to the per-connection cap. `symbols`
        may be raw client input; anything malformed is ignored.

        Returns the symbols the connection is subscribed to as a result of this
        call (already-subscribed ones included, over-the-cap ones left out).
        """
        subscriptions = self.connection_subscriptions.get(connection_id)
        if subscriptions is None:
            return []
        accepted = []
        for symbol in normalize_symbols(symbols):
            if symbol not in subscriptions:
                if len(subscriptions) >= MAX_SUBSCRIPTIONS_PER_CONNECTION:
                    continue
                subscriptions.add(symbol)
                self.symbol_connections.setdefault(symbol, set()).add(connection_id)
            accepted.append(symbol)
        return accepted

    def unsubscribe(self, connection_id: str, symbols: Any) -> List[str]:
        """Remove symbols from one connection. `symbols` may be raw client
        input, normalised exactly as `subscribe` does; anything malformed is
        ignored.

        The counterpart of `subscribe`, which adds to the connection's set
        (neither replaces it). Symbols the portfolio put there at connect time
        are removed like any other: nothing marks them as special.

        Returns the well-formed symbols the connection is not subscribed to as
        a result of this call (ones it was not subscribed to included). A
        price still waiting to be sent for a removed symbol is discarded.
        """
        subscriptions = self.connection_subscriptions.get(connection_id)
        if subscriptions is None:
            return []
        outbox = self.outboxes.get(connection_id)
        removed = normalize_symbols(symbols)
        for symbol in removed:
            if symbol not in subscriptions:
                continue
            subscriptions.discard(symbol)
            subscribers = self.symbol_connections.get(symbol)
            if subscribers is not None:
                subscribers.discard(connection_id)
                if not subscribers:
                    del self.symbol_connections[symbol]
            if outbox is not None:
                outbox.pending.pop(symbol, None)
        return removed

    def subscribe_user(self, user_id: int, symbols: Iterable[str]) -> int:
        """Add symbols to every connection this user has on this worker."""
        symbols = list(symbols)
        connection_ids = [cid for cid, uid in self.connection_users.items() if uid == user_id]
        for connection_id in connection_ids:
            self.subscribe(connection_id, symbols)
        return len(connection_ids)

    def user_symbols(self, user_id: int) -> Set[str]:
        """Union of the symbols subscribed across this user's local connections."""
        symbols: Set[str] = set()
        for connection_id, uid in self.connection_users.items():
            if uid == user_id:
                symbols |= self.connection_subscriptions.get(connection_id, set())
        return symbols

    async def get_portfolio_symbols(self, user_id: int, db: Session) -> List[str]:
        """Get symbols from user's portfolio for automatic subscription"""
        return _query_portfolio_symbols(user_id, db)

    # ---- Background tasks --------------------------------------------------

    def start_redis_listener(self):
        """Start this worker's Redis Streams reader and its session janitor, once."""
        if self.redis_listener_task is None or self.redis_listener_task.done():
            self.redis_listener_task = asyncio.create_task(self._redis_listener_loop())
        if self.janitor_task is None or self.janitor_task.done():
            self._janitor_wakeup = asyncio.Event()
            self.janitor_task = asyncio.create_task(self._janitor_loop())

    async def _janitor_loop(self):
        """Close sockets whose token has expired, and every WS_RECHECK_SECONDS
        renew the connection slots and re-check every token for revocation."""
        wakeup = self._janitor_wakeup
        next_recheck = time.monotonic() + WS_RECHECK_SECONDS
        while True:
            try:
                now = time.time()
                for connection in [c for c in self.connections.values() if c.expires_at <= now]:
                    self.close_connection(connection.id, WS_CLOSE_POLICY, "Token expired")

                if time.monotonic() >= next_recheck:
                    next_recheck = time.monotonic() + WS_RECHECK_SECONDS
                    await self._renew_slots()
                    await self._recheck_sessions()

                # Until the next re-check or the next expiry, whichever is
                # first; a new connection wakes this up to be taken into account.
                delay = next_recheck - time.monotonic()
                if self.connections:
                    delay = min(delay, min(c.expires_at for c in self.connections.values()) - time.time())
                wakeup.clear()
                try:
                    await asyncio.wait_for(wakeup.wait(), timeout=max(0.05, delay))
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"❌ Price-stream janitor error: {type(e).__name__}: {e}")
                await asyncio.sleep(1)

    async def _renew_slots(self) -> None:
        members = {c.id: list(c.slot_keys) for c in self.connections.values() if c.slot_keys}
        if not members:
            return
        try:
            await redis_streams.refresh_slots(members, WS_SLOT_TTL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._slots_degraded(e)

    async def _recheck_sessions(self) -> None:
        sessions = [(c.id, c.token, c.user_id, c.issued_us, c.session_id) for c in self.connections.values()]
        if not sessions:
            return
        verdicts = await asyncio.to_thread(_recheck_sessions_blocking, sessions)
        for connection_id, verdict in verdicts.items():
            connection = self.connections.get(connection_id)
            if connection is None:
                continue
            if verdict is _RECHECK_OK:
                connection.failed_rechecks = 0
            elif verdict == _RECHECK_UNAVAILABLE:
                # Could not be checked, which says nothing about the token: a
                # blip is tolerated, a socket nobody can vouch for is not.
                connection.failed_rechecks += 1
                if connection.failed_rechecks >= WS_MAX_FAILED_RECHECKS:
                    self.close_connection(connection_id, WS_CLOSE_TRY_LATER, "Session could not be verified")
            else:
                self.close_connection(connection_id, WS_CLOSE_POLICY, verdict)

    async def _redis_listener_loop(self):
        """Read price_ticks and fan matching updates out to local WebSocket clients."""
        logger.info("🔌 Started Redis tick listener")
        # Only ticks published from now on are "live": the stream also holds
        # hours of backlog for the DB writer, which must not be replayed to
        # clients as current prices.
        last_id = None

        while True:
            try:
                if last_id is None:
                    last_id = await redis_streams.latest_id()
                entries, last_id = await redis_streams.read_new(
                    last_id, count=LISTENER_READ_COUNT, block_ms=2000
                )
                # A full read means more is waiting: take it now, so a backlog
                # is fanned out as one pass of latest prices.
                fetched = len(entries)
                while fetched >= LISTENER_READ_COUNT and len(entries) < LISTENER_MAX_BATCH:
                    more, last_id = await redis_streams.read_new(
                        last_id, count=LISTENER_READ_COUNT, block_ms=None
                    )
                    fetched = len(more)
                    entries.extend(more)

                # Latest price per symbol in this pass, in order of arrival.
                latest: Dict[str, Dict] = {}
                for _message_id, payload in entries:
                    try:
                        symbol = payload["symbol"]
                        price = float(payload["price"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not symbol or not isinstance(symbol, str):
                        continue

                    latest.pop(symbol, None)
                    latest[symbol] = {
                        "symbol": symbol,
                        "price": price,
                        "timestamp": payload.get("timestamp") or datetime.utcnow().isoformat(),
                    }

                for symbol, price_data in latest.items():
                    self.price_cache[symbol] = price_data
                    self._queue_price_update(symbol, price_data)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"❌ Redis tick listener error: {e}")
                await asyncio.sleep(2)

    def _queue_price_update(self, symbol: str, price_data: Dict) -> None:
        """Hand one price update to every connection subscribed to the symbol.

        Never waits on a client: the update is left in each connection's
        outbox and that connection's own task writes it to the socket.
        """
        subscribers = self.symbol_connections.get(symbol)
        if not subscribers:
            return
        text = json.dumps({
            "type": "price_update",
            "data": price_data
        })
        for connection_id in subscribers:
            outbox = self.outboxes.get(connection_id)
            if outbox is None:
                continue
            outbox.pending.pop(symbol, None)  # re-queued at the end: newest last
            outbox.pending[symbol] = text
            outbox.wakeup.set()

    async def _broadcast_price_update(self, symbol: str, price_data: Dict):
        """Broadcast price update to this worker's subscribed connections"""
        self._queue_price_update(symbol, price_data)

    async def _sender_loop(self, connection_id: str, websocket: WebSocket, outbox: _Outbox) -> None:
        """Write one connection's queued updates to its socket.

        All connections are served concurrently, each by its own copy of this
        task, so a client that has stopped reading only ever blocks itself. A
        send that does not complete within SEND_TIMEOUT_SECONDS (or fails)
        drops the connection.
        """
        try:
            while True:
                await outbox.wakeup.wait()
                outbox.wakeup.clear()
                while outbox.pending:
                    batch, outbox.pending = outbox.pending, {}
                    for symbol, text in batch.items():
                        # Unsubscribed while this batch was being written:
                        # nothing for it may follow the confirmation.
                        if symbol not in self.connection_subscriptions.get(connection_id, ()):
                            continue
                        await asyncio.wait_for(websocket.send_text(text), timeout=SEND_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if isinstance(e, asyncio.TimeoutError):
                logger.warning(
                    f"⚠️ Dropping price-stream connection {connection_id}: "
                    f"client did not read for {SEND_TIMEOUT_SECONDS}s ({e!r})"
                )
            else:
                # The usual case: the client went away while a price was on its way.
                logger.info(f"Price-stream connection {connection_id} closed during a send ({type(e).__name__})")
            await self.disconnect_user(connection_id)
            try:
                await websocket.close(code=WS_CLOSE_ERROR)
            except Exception:
                pass  # already closed

    def current_prices(self, symbols: List[str], db: Session) -> Dict[str, Dict]:
        """Blocking form of `get_current_prices` (it queries the database)."""
        return self._current_prices(symbols, db)

    async def get_current_prices(self, symbols: List[str], db: Session) -> Dict[str, Dict]:
        """Get current prices for symbols — from the in-memory tick cache first,
        falling back to the DB's CurrentPrice (kept live by the stream writer)."""
        return self._current_prices(symbols, db)

    def _current_prices(self, symbols: List[str], db: Session) -> Dict[str, Dict]:
        result = {}
        base_symbols = {s: s[:-4] if s.endswith("USDT") else s for s in symbols}
        missing = []

        for symbol in symbols:
            if symbol in self.price_cache:
                result[symbol] = self.price_cache[symbol]
            else:
                missing.append(symbol)

        if missing:
            missing_bases = {base_symbols[s] for s in missing}
            rows = (
                db.query(Asset.symbol, CurrentPrice.price_usd, CurrentPrice.last_updated)
                .join(CurrentPrice, CurrentPrice.asset_id == Asset.id)
                .filter(Asset.symbol.in_(missing_bases))
                .all()
            )
            price_by_base = {symbol: (price, updated) for symbol, price, updated in rows}
            for symbol in missing:
                base = base_symbols[symbol]
                if base in price_by_base:
                    price, updated = price_by_base[base]
                    result[symbol] = {
                        "symbol": symbol,
                        "price": float(price),
                        "timestamp": updated.isoformat() if updated else datetime.utcnow().isoformat(),
                    }

        return result


# Global price manager instance (per-worker)
price_manager = RealTimePriceManager()


def _handshake_token(websocket: WebSocket) -> Tuple[Optional[str], Optional[str]]:
    """(token, subprotocol to answer with) from the handshake, if it carries one.

    Two forms: `?token=...` (the original one; it ends up in URLs, hence in
    proxy and browser logs) and the Sec-WebSocket-Protocol pair
    `vaultx.bearer, <token>`.
    """
    token = websocket.query_params.get("token")
    if token is not None:
        return token, None
    offered = websocket.scope.get("subprotocols") or []
    if WS_BEARER_SUBPROTOCOL in offered:
        for value in offered:
            if value != WS_BEARER_SUBPROTOCOL:
                return value, WS_BEARER_SUBPROTOCOL
        return "", WS_BEARER_SUBPROTOCOL
    return None, None


async def _receive_auth_token(websocket: WebSocket) -> Optional[str]:
    """Wait for the first message of a socket that connected without a token.

    It must be `{"type": "auth", "token": "..."}` and arrive within
    WS_AUTH_TIMEOUT_SECONDS. Anything else returns None.
    """
    try:
        message = await asyncio.wait_for(websocket.receive(), timeout=WS_AUTH_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return None
    text = message.get("text") if message.get("type") == "websocket.receive" else None
    if not text or len(text) > MAX_CLIENT_MESSAGE_CHARS:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("type") != "auth":
        return None
    token = payload.get("token")
    return token if isinstance(token, str) and token else None


async def _close_quietly(websocket: WebSocket, code: int, reason: str = "") -> None:
    try:
        await asyncio.wait_for(websocket.close(code=code, reason=reason), timeout=SEND_TIMEOUT_SECONDS)
    except Exception:
        pass  # the peer is already gone


@router.websocket("/prices/stream")
async def websocket_price_stream(websocket: WebSocket):
    """
    WebSocket endpoint for real-time price streaming.

    Three ways to present the access token (it gets the same checks as an HTTP
    bearer token, and browsers cannot set an Authorization header here):

    1. First message, preferred: connect to `/api/prices/stream` and send
       `{"type": "auth", "token": "<JWT>"}` within a few seconds.
    2. Subprotocol: `new WebSocket(url, ["vaultx.bearer", "<JWT>"])`.
    3. Query string, kept for compatibility: `/api/prices/stream?token=<JWT>`.
       The token is then part of the URL and shows up wherever URLs are logged.

    The socket is closed with code 1008 when a connection cap is exceeded,
    when the token expires or is revoked, and when the client sends messages
    too fast.

    Once authenticated the client may send `subscribe` (adds symbols to the
    socket's set), `unsubscribe` (removes symbols from it, portfolio symbols
    included) and `ping`; the module docstring has the messages and replies.
    """
    connection_id = uuid.uuid4().hex
    client_ip = get_client_ip(websocket)
    held_slots: List[str] = []
    accepted = False

    try:
        # 1. A slot for this address before anything is done for it: this is
        #    what bounds both open sockets and sockets waiting to authenticate.
        full = await price_manager.acquire_slots(connection_id, held_slots, [
            (f"conns:ip:{network_of(client_ip)}", WS_MAX_CONNECTIONS_PER_IP),
            (SLOT_ALL, WS_MAX_CONNECTIONS_TOTAL),
        ])
        if full is not None:
            logger.warning(f"⚠️ Price-stream connection limit reached ({full})")
            # Accepted first so the client receives the close code and reason
            # (a refusal before the handshake is a bare HTTP 403).
            await websocket.accept()
            accepted = True
            await _close_quietly(websocket, WS_CLOSE_POLICY, "Too many connections")
            return

        # 2. Who is it?
        token, subprotocol = _handshake_token(websocket)
        if token is None:
            await websocket.accept()
            accepted = True
            token = await _receive_auth_token(websocket)
            if token is None:
                await _close_quietly(websocket, WS_CLOSE_POLICY, "Authentication required")
                return
        try:
            auth = await run_in_threadpool(_authenticate_stream_user, token)
        except AuthenticationError as e:
            logger.warning(f"⚠️ Rejected price-stream WebSocket: {e.message}")
            await _close_quietly(websocket, WS_CLOSE_POLICY, "Authentication failed")
            return
        except ServiceUnavailableError:
            await _close_quietly(websocket, WS_CLOSE_TRY_LATER, "Try again shortly")
            return
        except Exception as e:
            logger.error(f"❌ Price-stream WebSocket authentication failed: {type(e).__name__}: {e}")
            await _close_quietly(websocket, WS_CLOSE_ERROR)
            return
        if not accepted:
            await websocket.accept(subprotocol=subprotocol)
            accepted = True

        # 3. A slot for the user. Guests all share the demo user, so theirs is
        #    counted per address instead.
        if auth.is_guest:
            user_slot = (f"conns:guest-ip:{client_ip}", WS_MAX_GUEST_CONNECTIONS_PER_IP)
        else:
            user_slot = (f"conns:user:{auth.user_id}", WS_MAX_CONNECTIONS_PER_USER)
        full = await price_manager.acquire_slots(connection_id, held_slots, [user_slot])
        if full is not None:
            logger.warning(f"⚠️ Price-stream connection limit reached ({full})")
            await _close_quietly(websocket, WS_CLOSE_POLICY, "Too many connections")
            return

        # 4. Serve it.
        price_manager.start_redis_listener()
        connection = _Connection(connection_id, websocket, client_ip, token, auth, held_slots)
        price_manager.register(connection)
        subscribed = price_manager.subscribe(connection_id, auth.symbols)

        await websocket.send_text(json.dumps({
            "type": "connection_established",
            "message": "Connected to real-time price stream",
            "subscribed_symbols": subscribed,
            "token_expires_at": datetime.fromtimestamp(auth.expires_at, tz=timezone.utc).isoformat(),
        }))

        # Keep connection alive and handle client messages
        while True:
            message = await websocket.receive()
            if message.get("type") != "websocket.receive":
                break  # disconnect, including a close issued by the janitor
            data = message.get("text")
            refusal = None
            if data is None:
                refusal = (WS_CLOSE_UNSUPPORTED, "Text messages only")
            elif not connection.allow_message():
                logger.warning(f"⚠️ Price-stream socket of user {auth.user_id} exceeded the message rate")
                refusal = (WS_CLOSE_POLICY, "Message rate exceeded")
            elif len(data) > MAX_CLIENT_MESSAGE_CHARS:
                refusal = (WS_CLOSE_TOO_BIG, "Message too big")
            if refusal is not None:
                # Stop the price sender first: nothing may be written to the
                # socket once the close frame is on its way.
                await price_manager.disconnect_user(connection_id)
                await _close_quietly(websocket, *refusal)
                break
            try:
                payload = json.loads(data)
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                await websocket.send_text(json.dumps({"type": "error", "message": "Invalid message"}))
                continue

            message_type = payload.get("type")
            if message_type == "subscribe":
                symbols = price_manager.subscribe(connection_id, payload.get("symbols"))
                await websocket.send_text(json.dumps({
                    "type": "subscription_confirmed",
                    "symbols": symbols
                }))

            elif message_type == "unsubscribe":
                symbols = price_manager.unsubscribe(connection_id, payload.get("symbols"))
                await websocket.send_text(json.dumps({
                    "type": "unsubscription_confirmed",
                    "symbols": symbols
                }))

            elif message_type == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))

            elif message_type == "auth":
                await websocket.send_text(json.dumps({"type": "error", "message": "Already authenticated"}))

    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error(f"❌ WebSocket connection error: {type(e).__name__}: {e}")

    finally:
        await price_manager.disconnect_user(connection_id)
        # Covers a socket that never got as far as being registered.
        await price_manager.release_slots(connection_id, held_slots)

@router.get("/prices/current", response_model=Dict[str, Any])
def get_current_prices(
    symbols: str = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get current prices for specified symbols or user's portfolio
    """
    try:
        if symbols:
            symbol_list = normalize_symbols(symbols.split(','))[:MAX_SUBSCRIPTIONS_PER_CONNECTION]
        else:
            # Get from user's portfolio
            symbol_list = _query_portfolio_symbols(current_user.id, db)

        if not symbol_list:
            return {
                "success": True,
                "message": "No symbols to get prices for",
                "prices": {}
            }

        prices = price_manager.current_prices(symbol_list, db)

        return {
            "success": True,
            "prices": prices,
            "symbols_requested": symbol_list,
            "symbols_found": len(prices),
            "timestamp": datetime.utcnow().isoformat()
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get prices: {str(e)}")

# The status endpoint must answer even when Redis does not.
PIPELINE_STATUS_TIMEOUT_SECONDS = 2.0


@router.get("/prices/stream/status", response_model=Dict[str, Any])
async def get_stream_status(
    current_user: User = Depends(get_current_active_user)
):
    """
    Get real-time streaming status.

    `streaming_active` is the state of the pipeline, the same from whichever
    worker answers: the price-ingest process has reported in recently and the
    newest tick on the stream is fresh. The connection counts next to it are
    this worker's own (a socket lives on the worker that accepted it);
    `total_connections` is the count over all workers. `user_subscriptions`
    is the number of distinct symbols the caller's sockets on this worker are
    subscribed to right now: it goes down when a socket unsubscribes from a
    symbol no other socket of the caller still has.
    """
    listener_running = price_manager.redis_listener_task is not None and not price_manager.redis_listener_task.done()
    pipeline = None
    total_connections = None
    try:
        pipeline, total_connections = await asyncio.wait_for(
            asyncio.gather(redis_streams.pipeline_status(), redis_streams.count_slots(SLOT_ALL)),
            timeout=PIPELINE_STATUS_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.warning(f"⚠️ Pipeline status unavailable: {type(e).__name__}: {e}")

    ingest_active = bool(pipeline and pipeline["price_ingest"]["active"])
    writer_active = bool(pipeline and pipeline["stream_writer"]["active"])
    return {
        "success": True,
        "status": {
            "streaming_active": bool(ingest_active and pipeline["stream"]["fresh"]),
            "active_connections": len(price_manager.active_connections),
            "subscribed_users": len(set(price_manager.connection_users.values())),
            "cached_prices": len(price_manager.price_cache),
            "user_subscriptions": len(price_manager.user_symbols(current_user.id)),
            # Everything below was added to the original five fields.
            "persisting_active": writer_active,
            "pipeline_status_available": pipeline is not None,
            "pipeline": pipeline,
            "total_connections": total_connections,
            "worker": {
                "pid": os.getpid(),
                "listener_running": listener_running,
                "active_connections": len(price_manager.active_connections),
            },
        }
    }

@router.post("/prices/portfolio-watch", response_model=Dict[str, Any])
async def start_portfolio_price_watch(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Start price watching for user's entire portfolio
    """
    try:
        # Get user's portfolio symbols
        portfolio_symbols = await run_in_threadpool(_query_portfolio_symbols, current_user.id, db)

        if not portfolio_symbols:
            return {
                "success": False,
                "message": "No portfolio assets found to watch",
                "symbols": []
            }

        # Subscriptions belong to sockets, so this refreshes the ones this
        # user already has open on this worker; a socket opened later picks
        # up the portfolio by itself when it connects.
        price_manager.start_redis_listener()
        price_manager.subscribe_user(current_user.id, portfolio_symbols)

        return {
            "success": True,
            "message": f"Started price watching for {len(portfolio_symbols)} symbols",
            "symbols": portfolio_symbols,
            "websocket_url": "/api/prices/stream"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to start price watch: {str(e)}")
