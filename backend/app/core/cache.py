"""Small fail-open JSON cache on top of the shared Redis client.

Every function swallows Redis failures: a cache that is down behaves like a
cache miss, never like an error. Values must be JSON-serializable; Decimals
are stored as strings, so cache only payloads that are already in their
response shape (after ``stringify_decimals``) or plain floats/ints/strings.

Keys are namespaced under ``vaultx:cache:``. Per-user data is cached under a
key that includes the user's *data version*, so a write that changes the
user's trades or holdings only has to call ``bump_user_version`` to make every
cached result for that user unreachable (they then expire on their own).

The cache shares its Redis with token revocation, OTP codes, rate limits and
the price stream, and that Redis refuses writes when it is full (noeviction).
Three rules keep the cache from ever being what fills it:

* nothing is stored while Redis is above CACHE_MAX_MEMORY_FRACTION of its
  maxmemory (looked up at most every CACHE_MEMORY_CHECK_SECONDS per process);
* a single value larger than CACHE_MAX_VALUE_BYTES is not stored;
* every key is written with an expiry, at most CACHE_MAX_TTL_SECONDS.
"""

import hashlib
import itertools
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Callable, Dict, Optional, Union

from core.config import settings
from core.redis_client import redis_client, _RedisUnavailable

logger = logging.getLogger(__name__)

PREFIX = "vaultx:cache:"
_VERSION_TTL_SECONDS = 30 * 24 * 3600

# Keys are built from request parameters. Callers hash free text already; this
# is the backstop that keeps one key from being arbitrarily long.
_MAX_KEY_LENGTH = 512

# Per-user keys have the form u:<user id>:v<data version>:<name>... (built by
# `user_key`, or by a caller from `user_version`). A NEGATIVE version marks a
# bypass key, which is never read from or written to Redis: `user_version`
# hands one out while a user's bump could not be recorded (see
# `bump_user_version`), turning every cache call for that user into a miss.
_BYPASS_KEY_RE = re.compile(r"^u:\d+:v-\d+(?::|$)")

_SCAN_BATCH = 500


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"not cacheable: {type(value).__name__}")


def _redis_key(key: str) -> str:
    if len(key) > _MAX_KEY_LENGTH:
        digest = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()
        key = f"{key[:96]}:h:{digest}"
    return PREFIX + key


def _is_bypass(key: str) -> bool:
    return _BYPASS_KEY_RE.match(key) is not None


# ---------------------------------------------------------------------------
# Memory guard
# ---------------------------------------------------------------------------

_guard_lock = threading.Lock()
_guard: Dict[str, Any] = {"checked": float("-inf"), "writable": True, "fraction": None}


def cache_writable() -> bool:
    """False while Redis is too full for the cache to add to it.

    The verdict is refreshed at most every CACHE_MEMORY_CHECK_SECONDS; in
    between (and while another thread is refreshing it) the last one is used.
    A Redis that does not answer keeps the previous verdict: its writes fail
    anyway. A server with no maxmemory has nothing to protect and is always
    writable.
    """
    interval = max(0.5, float(settings.cache_memory_check_seconds))
    if time.monotonic() - _guard["checked"] < interval:
        return _guard["writable"]
    if not _guard_lock.acquire(blocking=False):
        return _guard["writable"]
    try:
        if time.monotonic() - _guard["checked"] < interval:
            return _guard["writable"]
        usage = redis_client.memory_usage()
        if usage is not None:
            used, maximum = usage
            fraction = (used / maximum) if maximum > 0 else None
            writable = fraction is None or fraction < float(settings.cache_max_memory_fraction)
            if writable != _guard["writable"]:
                if writable:
                    logger.info("Cache writes resumed: Redis memory back under the limit")
                else:
                    logger.warning(
                        "Cache writes paused: Redis is at %.0f%% of maxmemory (limit %.0f%%)",
                        fraction * 100, float(settings.cache_max_memory_fraction) * 100,
                    )
            _guard["writable"] = writable
            _guard["fraction"] = fraction
        _guard["checked"] = time.monotonic()
        return _guard["writable"]
    finally:
        _guard_lock.release()


# ---------------------------------------------------------------------------
# Get / set
# ---------------------------------------------------------------------------

def cache_get_text(key: str) -> Optional[str]:
    """The cached value as the JSON text it was stored as, not decoded; None on
    a miss or when Redis is unavailable."""
    if _is_bypass(key):
        return None
    try:
        return redis_client._run(lambda r: r.get(_redis_key(key)))
    except _RedisUnavailable:
        return None


def cache_get(key: str) -> Optional[Any]:
    """Return the cached value, or None on a miss or when Redis is unavailable."""
    raw = cache_get_text(key)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def cache_set(key: str, value: Any, ttl_seconds: int) -> bool:
    """Store a JSON-serializable value for `ttl_seconds`. Errors are ignored.

    Returns True if the value was stored. It is skipped (False) when the key
    is a bypass key, the value is too large, the expiry is not a number, or
    Redis is too full (see the module docstring).
    """
    if _is_bypass(key):
        return False
    try:
        payload = json.dumps(value, default=_default, separators=(",", ":"))
    except (TypeError, ValueError, OverflowError) as e:
        logger.warning("cache_set skipped for %s: %s", key[:120], e)
        return False
    return cache_set_text(key, payload, ttl_seconds)


def cache_set_text(key: str, payload: Union[str, bytes], ttl_seconds: int) -> bool:
    """`cache_set` for a value the caller has already encoded as JSON (text or
    UTF-8 bytes), so that it is encoded once. Same rules, same result."""
    if _is_bypass(key):
        return False
    try:
        ttl = min(max(1, int(ttl_seconds)), max(1, int(settings.cache_max_ttl_seconds)))
    except (TypeError, ValueError, OverflowError) as e:
        logger.warning("cache_set skipped for %s: %s", key[:120], e)
        return False
    if len(payload) > int(settings.cache_max_value_bytes):
        logger.info(
            "cache_set skipped for %s: %d bytes is over CACHE_MAX_VALUE_BYTES", key[:120], len(payload)
        )
        return False
    if not cache_writable():
        return False
    try:
        return bool(redis_client._run(lambda r: r.set(_redis_key(key), payload, ex=ttl)))
    except _RedisUnavailable:
        return False


def cache_delete(*keys: str) -> None:
    names = [_redis_key(k) for k in keys if not _is_bypass(k)]
    if not names:
        return
    try:
        redis_client._run(lambda r: r.delete(*names))
    except _RedisUnavailable:
        pass


def cached(key: str, ttl_seconds: int, compute: Callable[[], Any]) -> Any:
    """Return the cached value for ``key``, computing and storing it on a miss.

    A computed value of None is returned but not stored.
    """
    hit = cache_get(key)
    if hit is not None:
        return hit
    value = compute()
    if value is not None:
        cache_set(key, value, ttl_seconds)
    return value


# ---------------------------------------------------------------------------
# Single flight
# ---------------------------------------------------------------------------

# How long a request waits for an identical computation before doing its own.
SINGLE_FLIGHT_WAIT_SECONDS = 5.0

_flights: Dict[str, threading.Event] = {}
_flights_guard = threading.Lock()


@contextmanager
def single_flight(key: str, wait_seconds: float = SINGLE_FLIGHT_WAIT_SECONDS):
    """Let concurrent computations of one cache entry happen once. Per process.

        value = cache_get(key)
        if value is None:
            with single_flight(key):
                value = cache_get(key)      # somebody else may have stored it
                if value is None:
                    value = compute()
                    cache_set(key, value, ttl)

    The first thread in runs at once; one that arrives while it is inside
    first waits until it has left, or `wait_seconds` at most, and then runs
    too. Results travel through the cache only, never from thread to thread:
    when nothing was stored (Redis down or full, a result that may not be
    cached, a computation that failed) each waiter misses and computes its
    own, so it can never be handed data older than the cache would have given
    it. A bypass key is different on every call and so never waits.

    Yields True to the thread that did not wait. Nothing else is held while
    waiting, and the wait is bounded, so this cannot deadlock. Do not nest it
    for one key in one thread (that thread would wait for itself).
    """
    with _flights_guard:
        done = _flights.get(key)
        first = done is None
        if first:
            done = _flights[key] = threading.Event()
    if not first:
        done.wait(wait_seconds)
        yield False
        return
    try:
        yield True
    finally:
        with _flights_guard:
            _flights.pop(key, None)
        done.set()


def clear_all_caches() -> Optional[int]:
    """Delete every cache entry and every user data version.

    For operations that replace the data underneath all users at once (a
    database restore). Returns the number of keys removed, or None if Redis
    could not complete the sweep. A computation already in flight can still
    store its (short-lived) result afterwards; per-user entries of that kind
    are unreachable unless the user had never been bumped.
    """
    def sweep(r) -> int:
        removed = 0
        batch = []
        for name in r.scan_iter(match=PREFIX + "*", count=_SCAN_BATCH):
            batch.append(name)
            if len(batch) >= _SCAN_BATCH:
                removed += int(r.unlink(*batch))
                batch = []
        if batch:
            removed += int(r.unlink(*batch))
        return removed

    try:
        removed = redis_client._run(sweep)
    except _RedisUnavailable:
        logger.warning("clear_all_caches could not complete: Redis unavailable")
        return None
    logger.info("clear_all_caches removed %d keys", removed)
    return removed


# ---------------------------------------------------------------------------
# Per-user data versions
# ---------------------------------------------------------------------------
#
# A bump that Redis could not record would leave the user's cached results
# reachable after their data changed. Two things then happen in THIS process:
# the user is remembered as pending, which makes `user_version` return a
# fresh negative number on every call (so no cached result is served or stored
# for them, in Redis or in any in-process cache keyed by the version), and the
# bump is retried, at most once a second, whenever a version is next read. The
# marker goes when a retry succeeds, or after CACHE_MAX_TTL_SECONDS, by when
# nothing cached before the write can still exist.
#
# Limit: the marker is per process. Another worker keeps serving that user's
# cached results until the retried bump lands or they expire (10 to 300 s for
# the entries cached today). When Redis is simply down that is moot, because
# every worker's cache reads miss as well.

_PENDING_LIMIT = 10_000
_PENDING_RETRY_INTERVAL_SECONDS = 1.0
_PENDING_RETRY_BATCH = 50

_pending_lock = threading.Lock()
_pending_bumps: Dict[int, float] = {}  # user id -> monotonic time the marker lapses
_pending_state = {"next_retry": 0.0}
_bypass_versions = itertools.count(1)


def _bump_once(user_id: int) -> bool:
    def _bump(r):
        pipe = r.pipeline()
        pipe.incr(f"{PREFIX}uver:{user_id}")
        pipe.expire(f"{PREFIX}uver:{user_id}", _VERSION_TTL_SECONDS)
        pipe.execute()

    try:
        redis_client._run(_bump)
        return True
    except _RedisUnavailable:
        return False


def _is_pending(user_id: int) -> bool:
    if not _pending_bumps:
        return False
    with _pending_lock:
        lapses = _pending_bumps.get(user_id)
        if lapses is None:
            return False
        if lapses <= time.monotonic():
            del _pending_bumps[user_id]
            return False
        return True


def _retry_pending_bumps() -> None:
    """Retry remembered bumps; cheap no-op when there are none or it is too soon."""
    if not _pending_bumps:
        return
    now = time.monotonic()
    with _pending_lock:
        if now < _pending_state["next_retry"]:
            return
        _pending_state["next_retry"] = now + _PENDING_RETRY_INTERVAL_SECONDS
        for user_id in [u for u, lapses in _pending_bumps.items() if lapses <= now]:
            del _pending_bumps[user_id]
        candidates = list(_pending_bumps)[:_PENDING_RETRY_BATCH]
    for user_id in candidates:
        if not _bump_once(user_id):
            return  # Redis still cannot take it; try again on a later call
        with _pending_lock:
            _pending_bumps.pop(user_id, None)
        logger.info("Deferred cache invalidation for user %s recorded", user_id)


def pending_bump_count() -> int:
    """How many users this process is bypassing the cache for (diagnostics)."""
    return len(_pending_bumps)


def user_version(user_id: int) -> int:
    """Current data version of a user (0 if never bumped or Redis is down).

    Negative, and different on every call, while the user's cache is being
    bypassed: a key or in-process cache entry built from it can never match.
    """
    user_id = int(user_id)
    _retry_pending_bumps()
    if _is_pending(user_id):
        return -next(_bypass_versions)
    try:
        raw = redis_client._run(lambda r: r.get(f"{PREFIX}uver:{user_id}"))
    except _RedisUnavailable:
        return 0
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def bump_user_version(user_id: int) -> bool:
    """Invalidate every per-user cached result. Call after any write that
    changes the user's trades, holdings, or account connection.

    Tried twice. Returns True once Redis has recorded it. On False the user's
    cache is bypassed in this process until a retry succeeds (see above), so
    callers do not need to act on the result.
    """
    user_id = int(user_id)
    if _bump_once(user_id) or _bump_once(user_id):
        if _pending_bumps:
            with _pending_lock:
                _pending_bumps.pop(user_id, None)
        return True

    with _pending_lock:
        if len(_pending_bumps) >= _PENDING_LIMIT and user_id not in _pending_bumps:
            # Never expected; drop the marker closest to lapsing rather than grow.
            del _pending_bumps[min(_pending_bumps, key=_pending_bumps.get)]
        _pending_bumps[user_id] = time.monotonic() + max(1, int(settings.cache_max_ttl_seconds))
    logger.warning(
        "Cache invalidation for user %s could not be recorded; bypassing their cache "
        "in this process until it can", user_id,
    )
    return False


def user_key(user_id: int, name: str, *parts: Any) -> str:
    """Cache key for per-user data, bound to the user's current data version."""
    suffix = ":".join(str(p) for p in parts)
    base = f"u:{int(user_id)}:v{user_version(user_id)}:{name}"
    return f"{base}:{suffix}" if suffix else base
