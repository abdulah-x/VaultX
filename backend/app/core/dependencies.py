#!/usr/bin/env python3
"""
Request dependencies for FastAPI endpoints: the database session (admitted by
request slot), authentication, and rate limiting.
"""

import asyncio
import collections
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Callable, Deque, Dict, Optional, Tuple, Union

import anyio
from anyio import CapacityLimiter
from fastapi import Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import and_, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import HTTPConnection

from database.connection import REQUEST_SLOTS, SLOT_TIMEOUT, engine
from database.models import User, UserSession
from core.auth import ACCESS_SESSION_CLAIM, auth_manager
from core.config import settings
from core.errors import (
    AuthenticationError, AuthorizationError, RateLimitError, ServiceUnavailableError,
    DB_BUSY_RETRY_AFTER_SECONDS,
)
from core.guest import GUEST_CLAIM, GUEST_READONLY_MESSAGE, SAFE_METHODS, bearer_token, is_guest_user
from core.jwt_codec import TokenError, decode_token
from core.redis_client import redis_client
from core.validators import get_client_ip, network_of

logger = logging.getLogger(__name__)

# Security scheme
security = HTTPBearer(auto_error=False)

# One wording and one status (403) wherever a disabled account is refused,
# whether at login or when presenting a token.
ACCOUNT_DISABLED_MESSAGE = "Account is disabled"


# ---------------------------------------------------------------------------
# Database session, admitted by request slot
# ---------------------------------------------------------------------------
#
# A request used to take its pooled connection in the auth dependency (one
# worker thread) and keep it while it queued for the next thread (the handler).
# With more requests in flight than connections, every connection ended up
# held by a request waiting for a thread while every thread sat in the auth
# dependency waiting for a connection: nothing moved until DB_POOL_TIMEOUT,
# then the waiting requests failed with 503.
#
# Two changes remove that:
#
# 1. A request takes a SLOT before it gets a session, on the event loop, where
#    waiting costs no thread and no connection. There are fewer slots than
#    pooled connections (database/connection.py), so a request that holds one
#    finds a connection whenever it reaches a thread, whatever the handler does
#    between its thread hops.
# 2. The auth dependency gives its connection back as soon as the user is
#    loaded (`release_connection`), so the connection is not held while the
#    request waits for its handler thread, nor by a handler that never touches
#    the database.

class SlotGate:
    """A counting gate that is awaited on the event loop and released from anywhere.

    `acquire` is for the event loop, `try_acquire` and `release` are safe from
    any thread. Waiters are served in arrival order.
    """

    def __init__(self, capacity: int):
        self.capacity = max(1, int(capacity))
        self._free = self.capacity
        self._lock = threading.Lock()
        self._waiters: Deque[asyncio.Future] = collections.deque()

    def try_acquire(self) -> bool:
        with self._lock:
            if self._free > 0:
                self._free -= 1
                return True
            return False

    async def acquire(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds for a slot. False if none came free."""
        with self._lock:
            if self._free > 0:
                self._free -= 1
                return True
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
        try:
            await asyncio.wait_for(waiter, timeout)
            return True
        except asyncio.TimeoutError:
            # The waiter is now cancelled; `release` skips it (or `_grant`
            # passes the slot on if it had already been picked).
            return False

    def release(self) -> None:
        with self._lock:
            while self._waiters:
                waiter = self._waiters.popleft()
                if waiter.done():
                    continue
                waiter.get_loop().call_soon_threadsafe(self._grant, waiter)
                return
            self._free = min(self.capacity, self._free + 1)

    def _grant(self, waiter: asyncio.Future) -> None:
        if waiter.done():  # gave up between release() and this callback
            self.release()
        else:
            waiter.set_result(True)

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "capacity": self.capacity,
                "in_use": self.capacity - self._free,
                "waiting": sum(1 for w in self._waiters if not w.done()),
            }


_db_gate = SlotGate(REQUEST_SLOTS)
_SLOT_FLAG = "vaultx_request_slot"

DB_BUSY_MESSAGE = "Service temporarily unavailable. Please try again shortly."


class RequestSession(Session):
    """The session `get_db` hands to a request. It owns the request's slot.

    Closing it (`release_db(db)` before a slow external call, or the end of
    the request) returns the slot together with the connection. A session that
    is used again after that takes a slot back if one is free and otherwise
    runs on the pool's reserve; it never waits, because it is on a worker
    thread by then.
    """

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self.info.pop(_SLOT_FLAG, False):
                _db_gate.release()


RequestSessionLocal = sessionmaker(
    class_=RequestSession, autocommit=False, autoflush=False, bind=engine
)


@event.listens_for(RequestSessionLocal, "after_begin")
def _retake_slot(session, transaction, connection) -> None:
    if not session.info.get(_SLOT_FLAG) and _db_gate.try_acquire():
        session.info[_SLOT_FLAG] = True


def db_slot_stats() -> Dict[str, int]:
    """Request slots of this process: capacity, in use, requests waiting."""
    return _db_gate.stats()


async def get_db():
    """Database dependency: a session for this request, behind a request slot.

    Waits (on the event loop) for a slot for at most DB_SLOT_TIMEOUT seconds;
    after that the request is refused with 503 and Retry-After.
    """
    if not await _db_gate.acquire(SLOT_TIMEOUT):
        logger.error(
            "No database slot within %.0fs (%s); refusing request", SLOT_TIMEOUT, _db_gate.stats()
        )
        raise ServiceUnavailableError(DB_BUSY_MESSAGE, retry_after=DB_BUSY_RETRY_AFTER_SECONDS)
    try:
        db = RequestSessionLocal()
        db.info[_SLOT_FLAG] = True
    except BaseException:
        _db_gate.release()
        raise
    try:
        yield db
    finally:
        if db.in_transaction():
            # Rolls back and returns the connection: network I/O, so not on
            # the event loop. A limiter of its own, as FastAPI does for sync
            # dependencies, so the close never queues behind busy handlers.
            await anyio.to_thread.run_sync(db.close, limiter=CapacityLimiter(1))
        else:
            db.close()


def release_connection(db: Session) -> None:
    """End the session's transaction and give its connection back to the pool.

    Unlike `db.close()` (services.binance.client.release_db) the objects
    already loaded stay attached to the session AND keep their loaded values:
    they can be read without a query, and a later change to one of them is
    still flushed by `db.commit()`. The session takes a connection again on
    its next statement. Pending changes, if any, are committed.
    """
    keep = db.expire_on_commit
    db.expire_on_commit = False
    try:
        db.commit()
    finally:
        db.expire_on_commit = keep


def _rollback_quietly(db: Session) -> None:
    try:
        db.rollback()
    except Exception:
        pass


# Sent as Retry-After when a token could not be checked because Redis or the
# database did not answer.
AUTH_BACKEND_RETRY_AFTER_SECONDS = 2
AUTH_BACKEND_UNAVAILABLE_MESSAGE = "Service temporarily unavailable. Please try again shortly."


def _auth_backend_unavailable(what: str, exc: Optional[BaseException] = None) -> ServiceUnavailableError:
    """503 for a token that could not be CHECKED, as opposed to one that failed.

    The request is refused either way, so revocation still fails closed. The
    difference is what the client is told: a 401 means "this session is over"
    and the frontend signs the user out, which is the wrong reaction to an
    exhausted connection pool or a Redis blip that clears in a second.
    """
    if exc is not None:
        logger.error("Token check could not complete (%s): %s: %s", what, type(exc).__name__, exc)
    else:
        logger.error("Token check could not complete (%s)", what)
    return ServiceUnavailableError(
        AUTH_BACKEND_UNAVAILABLE_MESSAGE, retry_after=AUTH_BACKEND_RETRY_AFTER_SECONDS
    )


def resolve_user_from_token(token: str, db: Session) -> User:
    """Resolve a raw access token to its user, or raise AuthenticationError.

    The single implementation of token acceptance, shared by the HTTP
    dependency below and the WebSocket endpoint: signature and expiry, token
    type, blacklist, the per-user revocation epoch, and that the user still
    exists. It does not check is_active / is_verified — callers decide that.

    Blocking (one Redis round trip, one DB query): call it from a worker
    thread, never directly on the event loop. Raises ServiceUnavailableError
    (503) instead when Redis or the database could not be asked.

    The session is left inside the transaction the lookup opened; the caller
    ends it (`release_connection` here, `db.close()` in the WebSocket path).
    """
    if not token or not isinstance(token, str):
        raise AuthenticationError("Authentication token required")

    try:
        payload = auth_manager.verify_token(token)

        # Reject special-purpose tokens (e.g. password reset) as API credentials.
        # Tokens issued before the `type` claim existed carry none and are access tokens.
        if payload.get("type", "access") != "access":
            raise AuthenticationError("This token cannot be used for authentication")

        try:
            user_id = int(payload.get("sub"))
        except (ValueError, TypeError):
            user_id = None

        # Blacklist and revocation epoch in a single pipelined round trip.
        revocation = redis_client.get_token_revocation(token, user_id)
        if revocation is None:
            raise _auth_backend_unavailable("redis")
        blacklisted, epoch = revocation

        if blacklisted:
            raise AuthenticationError("Token has been invalidated")

        if user_id is None:
            raise AuthenticationError("Invalid user ID in token")

        # Reject tokens issued at or before this user's revocation epoch (set by
        # change_password / password reset / logout-all-devices). Both values
        # are integer microseconds, so a token minted after the revocation is
        # always strictly newer, even within the same second. Tokens from
        # before the `iat_us` claim fall back to the start of their `iat` second.
        if epoch is not None:
            issued_us = payload.get("iat_us")
            if not isinstance(issued_us, int) or isinstance(issued_us, bool):
                issued_us = int(payload["iat"]) * 1_000_000
            if issued_us <= epoch:
                raise AuthenticationError("Token has been invalidated")

        # A single revoked session (sessions list, refresh-token reuse) takes
        # its access token with it instead of leaving it valid until expiry.
        if auth_manager.is_session_revoked(payload):
            raise AuthenticationError("Token has been invalidated")

        # The session's own row is asked as well: Redis forgets revocations when
        # its data is lost, and a sign-in or refresh that was under way during a
        # password change mints a token newer than the epoch above.
        sid = payload.get(ACCESS_SESSION_CLAIM)
        try:
            if sid:
                row = (
                    db.query(User, UserSession.id, UserSession.revoked_at)
                    .outerjoin(UserSession, and_(UserSession.session_token == str(sid), UserSession.user_id == User.id))
                    .filter(User.id == user_id)
                    .first()
                )
                user, session_id, session_revoked_at = row if row is not None else (None, None, None)
            else:
                user = db.query(User).filter(User.id == user_id).first()
        except SQLAlchemyError as e:
            # Pool exhausted, connection refused, statement failed: nothing here
            # says anything about the token.
            raise _auth_backend_unavailable("database", e) from None
        if user is None:
            raise AuthenticationError("User not found")
        if sid and (session_id is None or session_revoked_at is not None):
            raise AuthenticationError("Token has been invalidated")

        # Stamp guest-ness from the token claim, not from the row: the demo
        # account is an ordinary user, and it's the token that is restricted.
        # Transient per-request attribute — the session is request-scoped, so
        # this never leaks onto another request's view of the same row.
        user.is_guest = bool(payload.get(GUEST_CLAIM))

        return user

    except (AuthenticationError, ServiceUnavailableError):
        raise
    except Exception as e:
        # Logged server-side only — the exception text can reveal why a token was
        # rejected, which helps an attacker iterate on a forgery.
        logger.warning("Token verification failed: %s: %s", type(e).__name__, e)
        raise AuthenticationError("Invalid authentication token")

# Token resolution blocks on Redis and the database, so the dependencies that
# do it are plain `def`: FastAPI runs those in its threadpool and the event
# loop stays free. (As `async def` they stalled every other request, /health
# included, for as long as a pooled DB connection took to become available.)
# The checks layered on top only read attributes that are already loaded, so
# they stay `async def` and cost no extra thread hop.
def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    """
    Get the current authenticated user from JWT token.

    The connection used for the lookup is back in the pool when this returns.
    The user object stays attached to the request's session with its columns
    loaded, so handlers read it without a query and can still change it and
    `db.commit()`, `db.refresh()` or `db.delete()` it as before.
    """
    if not credentials:
        raise AuthenticationError("Authentication token required")

    try:
        user = resolve_user_from_token(credentials.credentials, db)
    except BaseException:
        # Nothing that was loaded is needed any more; just free the connection.
        _rollback_quietly(db)
        raise

    try:
        release_connection(db)
    except SQLAlchemyError as e:
        _rollback_quietly(db)
        raise _auth_backend_unavailable("database", e) from None

    if not user.is_active:
        raise AuthorizationError(ACCOUNT_DISABLED_MESSAGE)

    return user

async def get_current_active_user(
    current_user: User = Depends(get_current_user)
) -> User:
    """Authenticated, enabled, and email-verified.

    Email verification is enforced here rather than on each route: this is the
    dependency every feature endpoint already uses, so putting the check in one
    place means a new route can't accidentally skip it.

    The handful of endpoints an unverified user still needs — reading their own
    profile (the frontend's session check), logging out, and requesting a new
    verification code — deliberately depend on `get_current_user` instead, or
    they'd have no way to reach the verification screen at all.
    """
    if not current_user.is_active:
        raise AuthorizationError(ACCOUNT_DISABLED_MESSAGE)
    if not current_user.is_verified:
        raise AuthorizationError(
            "Email address not verified. Check your inbox for the verification code."
        )
    return current_user

# Kept as an explicit alias: some routes read better naming the requirement
# outright, and it documents that verification is part of the active check.
get_current_verified_user = get_current_active_user

async def require_not_guest(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Reject demo-mode sessions.

    The guest middleware in `main.py` already refuses every unsafe HTTP method,
    so this is defence in depth rather than the primary control — use it on
    routes where the restriction is part of the route's own contract (the AI
    advisor) so the rule is visible at the definition instead of only in a
    middleware allowlist.
    """
    if is_guest_user(current_user):
        raise AuthorizationError(GUEST_READONLY_MESSAGE)
    return current_user


def require_admin(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
) -> User:
    """
    Require the current user to be an administrator.

    Admins are defined by the ADMIN_EMAILS setting (comma-separated). The list is
    empty by default, so privileged routes (e.g. database backup/restore) are
    locked down until an operator explicitly opts specific accounts in.

    The address must have been proven. Sign-in checks that too, but an address
    can be added to the list while its holder is signed in.
    """
    admins = settings.admin_email_list
    email = (current_user.email or "").strip().lower()
    if not email or email not in admins or is_guest_user(current_user):
        raise AuthorizationError("Administrator privileges required")
    try:
        unproven = auth_manager.email_is_unproven(db, current_user.id, if_unreadable=True)
        release_connection(db)
    except SQLAlchemyError as e:
        _rollback_quietly(db)
        raise _auth_backend_unavailable("database", e) from None
    if unproven:
        raise AuthorizationError("Administrator privileges required")
    return current_user

def get_optional_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db)
) -> Optional[User]:
    """
    Get the current user if token is provided, otherwise return None
    Useful for endpoints that work for both authenticated and anonymous users
    """
    if not credentials:
        return None

    try:
        return get_current_user(credentials, db)
    except Exception:
        return None


def require_user_access(resource_user_id: int):
    """
    Dependency factory to ensure user can only access their own resources
    """
    async def check_user_access(
        current_user: User = Depends(get_current_active_user)
    ) -> User:
        if current_user.id != resource_user_id:
            raise AuthorizationError("Access denied: Cannot access other user's resources")
        return current_user

    return check_user_access


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

def enforce_rate_limit(
    scope: str,
    identifier,
    limit: int,
    window_seconds: int,
    message: str = "Too many requests. Please try again later.",
) -> None:
    """Count one request against a per-key limit; raise RateLimitError (429) once over it.

    `scope` names the limit ("advisor", "login", ...), `identifier` is whatever
    it is counted per (a user id, a validated client IP). At most `limit` calls
    are allowed per `window_seconds` for each (scope, identifier) pair; the
    window is fixed from the first call. The error carries Retry-After.

    Blocking (one Redis round trip): call it from a worker thread.
    """
    retry_after = redis_client.hit_rate_limit(f"{scope}:{identifier}", limit, window_seconds)
    if retry_after:
        raise RateLimitError(message, retry_after=retry_after)


class ConcurrencyLimiter:
    """How many things one caller may have in progress at once. Never holds a thread.

    A non-blocking replacement for a semaphore around expensive work: when the
    caller's slots are all taken the request is refused (429 RATE_LIMITED with
    Retry-After) instead of parking a worker thread until one frees up.

        pdf_renders = ConcurrencyLimiter("pdf", 2)

        with pdf_renders.slot(user_id):      # raises RateLimitError when full
            ...

        if pdf_renders.try_acquire(user_id): # or by hand
            try: ...
            finally: pdf_renders.release(user_id)

    `limit` is an int or a zero-argument callable returning one (read on every
    acquire, so it can follow a setting). `key` is whatever the limit is
    counted per; leave it out for one shared pool. Counts are per process:
    with several uvicorn workers a caller can hold up to limit x workers.
    Safe from the event loop and from worker threads.
    """

    def __init__(
        self,
        name: str,
        limit: Union[int, Callable[[], int]],
        message: str = "Too many requests in progress. Please wait for them to finish.",
        retry_after: int = 1,
    ):
        self.name = name
        self._limit = limit
        self.message = message
        self.retry_after = retry_after
        self._lock = threading.Lock()
        self._in_use: Dict[Any, int] = {}
        self._waiting: Dict[Any, int] = {}

    _POLL_SECONDS = 0.05

    @property
    def limit(self) -> int:
        return int(self._limit() if callable(self._limit) else self._limit)

    def try_acquire(self, key: Any = "") -> bool:
        """Take a slot for `key`. False (nothing taken) if they are all in use."""
        limit = self.limit
        with self._lock:
            current = self._in_use.get(key, 0)
            if current >= limit:
                return False
            self._in_use[key] = current + 1
            return True

    def release(self, key: Any = "") -> None:
        with self._lock:
            current = self._in_use.get(key, 0)
            if current <= 1:
                self._in_use.pop(key, None)
            else:
                self._in_use[key] = current - 1

    def in_use(self, key: Any = "") -> int:
        with self._lock:
            return self._in_use.get(key, 0)

    def acquire_or_429(self, key: Any = "") -> None:
        """Take a slot or raise RateLimitError (429). Pair with `release`."""
        if not self.try_acquire(key):
            raise RateLimitError(self.message, retry_after=self.retry_after)

    async def wait_or_429(
        self, key: Any = "", timeout: float = 0.0, max_waiting: Optional[int] = None
    ) -> None:
        """Take a slot, waiting up to `timeout` seconds on the event loop for one.

        For a page that fires several expensive calls at once: they run
        `limit` at a time instead of the extras being refused. No thread is
        held while waiting. At most `max_waiting` calls per key wait (default
        4 x limit); beyond that, or when the wait runs out, RateLimitError
        (429). Pair with `release`.
        """
        if self.try_acquire(key):
            return
        if timeout <= 0:
            raise RateLimitError(self.message, retry_after=self.retry_after)
        allowed = self.limit * 4 if max_waiting is None else max_waiting
        with self._lock:
            if self._waiting.get(key, 0) >= allowed:
                raise RateLimitError(self.message, retry_after=self.retry_after)
            self._waiting[key] = self._waiting.get(key, 0) + 1
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                await asyncio.sleep(self._POLL_SECONDS)
                if self.try_acquire(key):
                    return
        finally:
            with self._lock:
                left = self._waiting.get(key, 0) - 1
                if left > 0:
                    self._waiting[key] = left
                else:
                    self._waiting.pop(key, None)
        raise RateLimitError(self.message, retry_after=self.retry_after)

    def waiting(self, key: Any = "") -> int:
        with self._lock:
            return self._waiting.get(key, 0)

    @contextmanager
    def slot(self, key: Any = ""):
        """Context manager around `acquire_or_429` / `release`."""
        self.acquire_or_429(key)
        try:
            yield
        finally:
            self.release(key)


# The request budgets. Each policy names the setting that holds its budget per
# minute for a signed-in user; guests and anonymous callers are counted per
# client IP at RATE_LIMIT_GUEST_PERCENT of it.
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_POLICIES: Dict[str, str] = {
    "default": "rate_limit_default_per_minute",
    "analytics": "rate_limit_analytics_per_minute",
    "heavy": "rate_limit_heavy_per_minute",
    "ledger": "rate_limit_default_per_minute",
}

RATE_LIMITED_MESSAGE = "Too many requests. Please slow down and try again shortly."
TOO_MANY_IN_FLIGHT_MESSAGE = "Too many requests in progress. Please wait for them to finish."

# Requests in flight per caller: across every limited route (refused at once
# when full), and within each expensive policy (CPU-bound work: a handful of
# them per caller is all a worker can run before every other request slows
# down, so the extras wait their turn for RATE_LIMIT_QUEUE_SECONDS).
_in_flight = ConcurrencyLimiter(
    "api", lambda: settings.rate_limit_max_concurrent, TOO_MANY_IN_FLIGHT_MESSAGE
)
_policy_in_flight: Dict[str, ConcurrencyLimiter] = {
    "analytics": ConcurrencyLimiter(
        "api-analytics",
        lambda: settings.rate_limit_analytics_max_concurrent,
        TOO_MANY_IN_FLIGHT_MESSAGE,
    ),
    "heavy": ConcurrencyLimiter(
        "api-heavy", lambda: settings.rate_limit_heavy_max_concurrent, TOO_MANY_IN_FLIGHT_MESSAGE
    ),
    # Writes to one ledger exclude each other in the database anyway
    # (services/ledger/holdings.take_ledger_lock). Waiting there holds a thread
    # and a database slot each, enough of which stop everybody; waiting here
    # holds nothing. Reads on these routes do not queue.
    "ledger": ConcurrencyLimiter("api-ledger", 1, TOO_MANY_IN_FLIGHT_MESSAGE),
}

# The counters live in Redis (shared by all workers); the round trip runs on
# this small pool of its own, so throttling keeps answering while the request
# threadpool is busy with the very requests being throttled.
_rate_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ratelimit")

# token -> (kind, identity or None, expiry). Verifying a JWT costs about 0.1 ms;
# a dashboard presents the same token on every call.
_CALLER_CACHE_LIMIT = 4096
_caller_cache: Dict[str, Tuple[str, Optional[str], float]] = {}


def identify_caller(conn: HTTPConnection) -> Tuple[str, str]:
    """Who a request is counted as: ("user", id), ("guest", ip) or ("ip", ip).

    Only a token with a valid signature and expiry names a user; anything else
    is counted by client IP, so a forged `sub` cannot spend someone else's
    budget. Guests all share the demo user and are therefore counted per IP.
    (Revocation is not checked here: the auth dependency refuses a revoked
    token a moment later, and until it expires its requests still count
    against the account it was issued for.)
    """
    token = bearer_token(conn)
    if token:
        now = time.time()
        cached = _caller_cache.get(token)
        if cached is None or cached[2] <= now:
            try:
                claims = decode_token(token, settings.secret_key, settings.algorithm)
            except TokenError:
                claims = None
            kind, identity, expires = "ip", None, now + 30
            if claims and claims.get("type", "access") == "access":
                subject = str(claims.get("sub") or "")
                if claims.get(GUEST_CLAIM):
                    kind = "guest"
                elif subject.isdigit():
                    kind, identity = "user", subject
                try:
                    expires = float(claims.get("exp") or expires)
                except (TypeError, ValueError):
                    pass
            if len(_caller_cache) >= _CALLER_CACHE_LIMIT:
                _caller_cache.clear()
            cached = _caller_cache[token] = (kind, identity, expires)
        if cached[0] == "user" and cached[1]:
            return "user", cached[1]
        if cached[0] == "guest":
            return "guest", network_of(get_client_ip(conn))
    return "ip", network_of(get_client_ip(conn))


def rate_budget(policy: str, caller_kind: str) -> int:
    """Requests per RATE_LIMIT_WINDOW_SECONDS for this policy and kind of caller."""
    budget = int(getattr(settings, RATE_POLICIES[policy]))
    if caller_kind != "user":
        budget = budget * max(1, min(100, int(settings.rate_limit_guest_percent))) // 100
    return max(1, budget)


_rate_dependencies: Dict[str, Callable] = {}


def rate_limited(policy: str = "default") -> Callable:
    """Dependency that applies one of RATE_POLICIES to a route or a whole router.

        app.include_router(router, prefix="/api", dependencies=[Depends(rate_limited("heavy"))])

    Per signed-in user, per client IP for guests and anonymous callers. Over
    the budget, or with too many requests already in flight, the request is
    refused with 429 RATE_LIMITED and Retry-After before it reaches the auth
    dependency or the database. On the expensive policies a caller's requests
    run a few at a time and the rest wait briefly on the event loop (no thread,
    no database slot) before being refused. WebSocket routes pass through.
    The same object is returned for the same policy, so applying it to a
    router and again to one of its routes counts once.
    """
    if policy not in RATE_POLICIES:
        raise ValueError(f"Unknown rate limit policy: {policy!r}")
    existing = _rate_dependencies.get(policy)
    if existing is not None:
        return existing

    async def rate_limit(conn: HTTPConnection):
        if (
            not settings.rate_limit_enabled
            or conn.scope["type"] != "http"
            or conn.scope.get("method") == "OPTIONS"
        ):
            yield
            return

        kind, identity = identify_caller(conn)
        caller = f"{kind}:{identity}"

        retry_after = await asyncio.get_running_loop().run_in_executor(
            _rate_executor,
            redis_client.hit_rate_limit,
            f"api:{policy}:{caller}",
            rate_budget(policy, kind),
            RATE_LIMIT_WINDOW_SECONDS,
        )
        if retry_after:
            raise RateLimitError(RATE_LIMITED_MESSAGE, retry_after=retry_after)

        held = []
        try:
            group = _policy_in_flight.get(policy)
            if group is not None and not (policy == "ledger" and conn.scope.get("method") in SAFE_METHODS):
                await group.wait_or_429(caller, float(settings.rate_limit_queue_seconds))
                held.append(group)
            _in_flight.acquire_or_429(caller)
            held.append(_in_flight)
            yield
        finally:
            for limiter in held:
                limiter.release(caller)

    rate_limit.__name__ = f"rate_limit_{policy}"
    _rate_dependencies[policy] = rate_limit
    return rate_limit
