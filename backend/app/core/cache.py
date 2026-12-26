"""Small fail-open JSON cache on top of the shared Redis client.

Every function swallows Redis failures: a cache that is down behaves like a
cache miss, never like an error. Values must be JSON-serializable; Decimals
are stored as strings, so cache only payloads that are already in their
response shape (after ``stringify_decimals``) or plain floats/ints/strings.

Keys are namespaced under ``vaultx:cache:``. Per-user data is cached under a
key that includes the user's *data version*, so a write that changes the
user's trades or holdings only has to call ``bump_user_version`` to make every
cached result for that user unreachable (they then expire on their own).
"""

import json
import logging
from decimal import Decimal
from typing import Any, Callable, Optional

from core.redis_client import redis_client, _RedisUnavailable

logger = logging.getLogger(__name__)

PREFIX = "vaultx:cache:"
_VERSION_TTL_SECONDS = 30 * 24 * 3600


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"not cacheable: {type(value).__name__}")


def cache_get(key: str) -> Optional[Any]:
    """Return the cached value, or None on a miss or when Redis is unavailable."""
    try:
        raw = redis_client._run(lambda r: r.get(PREFIX + key))
    except _RedisUnavailable:
        return None
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def cache_set(key: str, value: Any, ttl_seconds: int) -> None:
    """Store a JSON-serializable value. Errors are ignored."""
    try:
        payload = json.dumps(value, default=_default, separators=(",", ":"))
        redis_client._run(lambda r: r.set(PREFIX + key, payload, ex=max(1, int(ttl_seconds))))
    except _RedisUnavailable:
        pass
    except (TypeError, ValueError) as e:
        logger.warning("cache_set skipped for %s: %s", key, e)


def cache_delete(*keys: str) -> None:
    if not keys:
        return
    try:
        redis_client._run(lambda r: r.delete(*[PREFIX + k for k in keys]))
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


def user_version(user_id: int) -> int:
    """Current data version of a user (0 if never bumped or Redis is down)."""
    try:
        raw = redis_client._run(lambda r: r.get(f"{PREFIX}uver:{int(user_id)}"))
    except _RedisUnavailable:
        return 0
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def bump_user_version(user_id: int) -> None:
    """Invalidate every per-user cached result. Call after any write that
    changes the user's trades, holdings, or account connection."""

    def _bump(r):
        pipe = r.pipeline()
        pipe.incr(f"{PREFIX}uver:{int(user_id)}")
        pipe.expire(f"{PREFIX}uver:{int(user_id)}", _VERSION_TTL_SECONDS)
        pipe.execute()

    try:
        redis_client._run(_bump)
    except _RedisUnavailable:
        pass


def user_key(user_id: int, name: str, *parts: Any) -> str:
    """Cache key for per-user data, bound to the user's current data version."""
    suffix = ":".join(str(p) for p in parts)
    base = f"u:{int(user_id)}:v{user_version(user_id)}:{name}"
    return f"{base}:{suffix}" if suffix else base
