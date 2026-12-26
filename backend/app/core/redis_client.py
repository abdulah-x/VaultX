"""
Redis client for token revocation, OTP storage, rate limiting and caches.

Behaviour when Redis is unreachable (decided once, applied everywhere here):

* Revocation reads (`is_token_blacklisted`, `get_token_epoch`) fail CLOSED:
  a token whose revocation state cannot be confirmed is treated as revoked.
* Writes (`blacklist_token`, `invalidate_tokens_before_now`, `store_otp`,
  `acquire_cooldown`) return False so the caller can refuse the operation
  instead of reporting a revocation or a code that was never recorded.
* Rate limits fall back to per-process counters. With several workers the
  effective limit is multiplied by the worker count for the length of the
  outage, but it never silently disappears.

The connection is re-tried on use (at most once per RECONNECT_INTERVAL_SECONDS),
so a worker that started while Redis was down picks it up again by itself.
"""
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import redis
from dotenv import load_dotenv

from core.config import settings

# Puts backend/.env into the process environment for the modules that read
# plain environment variables (REDIS_MAX_CONNECTIONS below, and others).
load_dotenv()

logger = logging.getLogger(__name__)

RECONNECT_INTERVAL_SECONDS = 5
SOCKET_TIMEOUT_SECONDS = 2

# The client is shared by every thread of the process: FastAPI's threadpool (40
# threads by default), asyncio's default executor and the event loop itself.
# The pool is bounded so a runaway caller cannot open sockets without limit,
# and it BLOCKS (briefly) when empty instead of raising: redis-py's plain pool
# raises ConnectionError at the cap, which would be mistaken for an outage and
# switch every token check to fail-closed.
MAX_CONNECTIONS = int(os.getenv("REDIS_MAX_CONNECTIONS", "100"))
POOL_WAIT_SECONDS = SOCKET_TIMEOUT_SECONDS
# An idle pooled connection is PINGed before reuse once it is older than this,
# so a socket silently dropped by a proxy/NAT is replaced instead of costing
# the first command after a quiet period a full socket timeout.
HEALTH_CHECK_INTERVAL_SECONDS = 30

# Longest user-derived key suffix stored verbatim; anything longer (or holding
# characters that don't belong in a key) is replaced by its SHA-256.
_MAX_KEY_PART_LENGTH = 96
_SAFE_KEY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:._@+-"
)

# Raw-token blacklist keys were written before keys were hashed; they are only
# still consulted for tokens short enough to have been one of ours.
_LEGACY_BLACKLIST_MAX_TOKEN_LENGTH = 2048

_MEMORY_COUNTER_LIMIT = 10_000


class _RedisUnavailable(Exception):
    """Redis could not serve this command."""


def now_us() -> int:
    """Current UTC time in integer microseconds since the Unix epoch."""
    return time.time_ns() // 1000


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def bounded_key_part(value: Any) -> str:
    """A key suffix of bounded size built from caller-supplied text."""
    text = str(value)
    if len(text) <= _MAX_KEY_PART_LENGTH and all(ch in _SAFE_KEY_CHARS for ch in text):
        return text
    return f"h:{_sha256(text)}"


class RedisClient:
    """Redis-backed token revocation, OTP storage and rate limiting"""

    def __init__(self):
        self._url = settings.redis_url
        self.redis_client: Optional[redis.Redis] = None
        self.connected = False
        self._next_retry = 0.0
        self._lock = threading.Lock()
        self._memory_counters: Dict[str, List[float]] = {}
        self._connect(startup=True)

    # ---- Connection handling ----

    def _connect(self, startup: bool = False) -> bool:
        try:
            pool = redis.BlockingConnectionPool.from_url(
                self._url,
                max_connections=MAX_CONNECTIONS,
                timeout=POOL_WAIT_SECONDS,
                decode_responses=True,
                socket_timeout=SOCKET_TIMEOUT_SECONDS,
                socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
                health_check_interval=HEALTH_CHECK_INTERVAL_SECONDS,
            )
            client = redis.Redis(connection_pool=pool)
            client.ping()
        except redis.AuthenticationError:
            message = (
                "Redis rejected the credentials in REDIS_URL. Check that the password "
                "matches the one Redis was started with (REDIS_PASSWORD)."
            )
            if startup:
                # `from None`: the chained traceback adds nothing an operator
                # needs and walks through frames holding the connection URL.
                raise RuntimeError(message) from None
            logger.error(message)
            self._mark_down()
            return False
        except (redis.RedisError, OSError, ValueError) as e:
            if startup and isinstance(e, ValueError):
                raise RuntimeError("REDIS_URL is not a valid Redis URL.") from None
            logger.warning(
                "Redis unavailable (%s); token checks fail closed and rate limits are "
                "per-process until it returns", type(e).__name__
            )
            self._mark_down()
            return False
        self.redis_client = client
        self.connected = True
        logger.info("Redis connected")
        return True

    def _mark_down(self) -> None:
        self.connected = False
        self._next_retry = time.monotonic() + RECONNECT_INTERVAL_SECONDS

    def _client(self) -> redis.Redis:
        if self.connected and self.redis_client is not None:
            return self.redis_client
        if time.monotonic() >= self._next_retry:
            with self._lock:
                if self.connected and self.redis_client is not None:
                    return self.redis_client
                if time.monotonic() >= self._next_retry and self._connect():
                    return self.redis_client
        raise _RedisUnavailable()

    def _run(self, fn: Callable[[redis.Redis], Any]) -> Any:
        """Run one Redis operation, raising _RedisUnavailable if it cannot complete."""
        client = self._client()
        try:
            return fn(client)
        except (redis.ConnectionError, redis.TimeoutError, OSError) as e:
            logger.warning("Redis connection lost (%s)", type(e).__name__)
            self._mark_down()
            raise _RedisUnavailable() from e
        except redis.RedisError as e:
            logger.error("Redis command failed: %s", type(e).__name__)
            raise _RedisUnavailable() from e

    # ---- Token blacklist ----

    @staticmethod
    def _blacklist_key(token: str) -> str:
        return f"blacklist:{_sha256(token)}"

    def blacklist_token(self, token: str, expires_in_seconds: int) -> bool:
        """Blacklist a token for its remaining lifetime. False if it could not be recorded."""
        if expires_in_seconds <= 0:
            return False
        try:
            return bool(self._run(
                lambda r: r.setex(self._blacklist_key(token), int(expires_in_seconds), "blacklisted")
            ))
        except _RedisUnavailable:
            return False

    def is_token_blacklisted(self, token: str) -> bool:
        """True if the token is blacklisted, or if that cannot be ruled out."""
        keys = [self._blacklist_key(token)]
        if len(token) <= _LEGACY_BLACKLIST_MAX_TOKEN_LENGTH:
            keys.append(f"blacklist:{token}")
        try:
            return self._run(lambda r: r.exists(*keys)) > 0
        except _RedisUnavailable:
            return True

    # ---- Per-user token revocation epoch ----
    #
    # change_password / password reset / logout-all-devices revoke every
    # outstanding token for a user by recording the instant it happened;
    # resolve_user_from_token (core/dependencies.py) rejects any token issued
    # at or before it. Both sides use integer microseconds (`iat_us` claim) so
    # a login in the same second as the revocation is still ordered correctly.

    def invalidate_tokens_before_now(self, user_id: int, ttl_seconds: int = 30 * 24 * 3600) -> bool:
        """Mark every token issued up to this instant as revoked for this user."""
        try:
            return bool(self._run(
                lambda r: r.setex(f"token_epoch:{int(user_id)}", ttl_seconds, now_us())
            ))
        except _RedisUnavailable:
            logger.warning("Could not set token revocation epoch for user %s", user_id)
            return False

    @staticmethod
    def _parse_epoch(value: Any) -> Optional[int]:
        if value is None:
            return None
        try:
            epoch = float(value)
        except ValueError:
            return now_us()
        # Epochs written before the microsecond format are float seconds.
        if epoch < 1e12:
            epoch *= 1_000_000
        return int(epoch)

    def get_token_epoch(self, user_id: int) -> Optional[int]:
        """The user's revocation cutoff in microseconds, or None if never revoked."""
        try:
            value = self._run(lambda r: r.get(f"token_epoch:{int(user_id)}"))
        except _RedisUnavailable:
            return now_us()
        return self._parse_epoch(value)

    def get_token_revocation(
        self, token: str, user_id: Optional[int] = None
    ) -> Optional[Tuple[bool, Optional[int]]]:
        """Blacklist state and revocation epoch in ONE round trip.

        Returns ``(blacklisted, epoch_us)`` -- the same answers as
        `is_token_blacklisted` and `get_token_epoch` -- or None when Redis could
        not answer. The caller must still refuse the request in that case (the
        fail-closed rule above); None only lets it say "try again" instead of
        "your session is gone". With ``user_id`` None only the blacklist is
        read and the epoch is reported as None.
        """
        keys = [self._blacklist_key(token)]
        if len(token) <= _LEGACY_BLACKLIST_MAX_TOKEN_LENGTH:
            keys.append(f"blacklist:{token}")

        def op(r: redis.Redis):
            if user_id is None:
                return r.exists(*keys), None
            pipe = r.pipeline(transaction=False)
            pipe.exists(*keys)
            pipe.get(f"token_epoch:{int(user_id)}")
            return pipe.execute()

        try:
            exists, raw_epoch = self._run(op)
        except _RedisUnavailable:
            return None
        return exists > 0, self._parse_epoch(raw_epoch)

    # ---- OTP storage (email verification codes) ----

    def store_otp(self, email: str, otp: str, expires_in_seconds: int = 600, max_attempts: int = 3) -> bool:
        """Store an OTP for an email with an expiry; resets its attempt counter.

        The attempt counter lives in its own key (see verify_otp) so it can be
        incremented atomically via INCR.
        """
        part = bounded_key_part(email)
        payload = json.dumps({"otp": otp, "max_attempts": max_attempts})

        def op(r: redis.Redis) -> bool:
            pipe = r.pipeline(transaction=True)
            pipe.delete(f"otp_attempts:{part}")
            pipe.setex(f"otp:{part}", expires_in_seconds, payload)
            return bool(pipe.execute()[1])

        try:
            return self._run(op)
        except _RedisUnavailable:
            return False

    def verify_otp(self, email: str, otp: str) -> Tuple[bool, str]:
        """Verify an OTP, enforcing expiry and a max-attempts limit."""
        part = bounded_key_part(email)
        key = f"otp:{part}"
        attempts_key = f"otp_attempts:{part}"

        def op(r: redis.Redis) -> Tuple[bool, str]:
            raw = r.get(key)
            if not raw:
                return False, "No OTP found or it has expired"
            data = json.loads(raw)
            max_attempts = data["max_attempts"]

            attempts = r.incr(attempts_key)
            if attempts == 1:
                ttl = r.ttl(key)
                r.expire(attempts_key, ttl if ttl and ttl > 0 else 600)
            if attempts > max_attempts:
                r.delete(key, attempts_key)
                return False, "Too many failed attempts"

            if hmac.compare_digest(str(data["otp"]), str(otp)):
                r.delete(key, attempts_key)
                return True, "OTP verified successfully"
            return False, f"Invalid OTP. {max_attempts - attempts} attempts remaining"

        try:
            return self._run(op)
        except _RedisUnavailable:
            return False, "OTP verification error"

    def acquire_cooldown(self, key: str, seconds: int) -> bool:
        """Start a cooldown; False if one is already running (or Redis is down)."""
        try:
            return bool(self._run(
                lambda r: r.set(f"cooldown:{bounded_key_part(key)}", "1", ex=seconds, nx=True)
            ))
        except _RedisUnavailable:
            return False

    def cooldown_remaining(self, key: str) -> int:
        """Seconds left on a cooldown, 0 if none."""
        try:
            ttl = self._run(lambda r: r.ttl(f"cooldown:{bounded_key_part(key)}"))
        except _RedisUnavailable:
            return 0
        return ttl if ttl and ttl > 0 else 0

    # ---- Rate limiting ----

    def _memory_count(self, key: str, window_seconds: int) -> Tuple[int, int]:
        now = time.monotonic()
        with self._lock:
            entry = self._memory_counters.get(key)
            if entry is None or entry[1] <= now:
                if len(self._memory_counters) >= _MEMORY_COUNTER_LIMIT:
                    for stale in [k for k, v in self._memory_counters.items() if v[1] <= now]:
                        del self._memory_counters[stale]
                    if len(self._memory_counters) >= _MEMORY_COUNTER_LIMIT:
                        self._memory_counters.clear()
                entry = self._memory_counters[key] = [0, now + window_seconds]
            entry[0] += 1
            return int(entry[0]), max(1, int(entry[1] - now))

    def _count(self, full_key: str, window_seconds: int) -> Tuple[int, int]:
        """Atomically count one event in a fixed window: (running total, seconds left)."""
        def op(r: redis.Redis) -> Tuple[int, int]:
            # SET NX + INCR in one MULTI: the expiry is attached when the key is
            # created, so the window is fixed from the first event and a crash
            # can never leave a counter without a TTL.
            pipe = r.pipeline(transaction=True)
            pipe.set(full_key, 0, ex=window_seconds, nx=True)
            pipe.incr(full_key)
            pipe.ttl(full_key)
            _, count, ttl = pipe.execute()
            if ttl is None or ttl < 0:
                r.expire(full_key, window_seconds)
                ttl = window_seconds
            return int(count), max(1, int(ttl))

        try:
            return self._run(op)
        except _RedisUnavailable:
            return self._memory_count(full_key, window_seconds)

    def hit_rate_limit(self, key: str, limit: int, window_seconds: int) -> int:
        """Count one event against a fixed-window limit.

        Returns 0 while the caller is within `limit` events per window, otherwise
        the number of seconds until the window resets (use it as Retry-After).
        Check and increment are a single atomic step, so concurrent requests
        cannot all slip under the limit.
        """
        count, ttl = self._count(f"ratelimit:{bounded_key_part(key)}", window_seconds)
        return ttl if count > limit else 0

    def clear_rate_limit(self, key: str) -> None:
        """Forget the events counted for a key (e.g. after a successful login)."""
        full_key = f"ratelimit:{bounded_key_part(key)}"
        with self._lock:
            self._memory_counters.pop(full_key, None)
        try:
            self._run(lambda r: r.delete(full_key))
        except _RedisUnavailable:
            pass

    def incr_rate_counter(self, key: str, window_seconds: int) -> int:
        """Generic fixed-window counter; returns the running total."""
        return self._count(f"ratelimit:{bounded_key_part(key)}", window_seconds)[0]

    def register_failed_login(self, identifier: str, window_seconds: int = 900) -> int:
        """Count one failed login attempt and return the running total."""
        return self._count(f"login_fail:{bounded_key_part(identifier)}", window_seconds)[0]

    def get_failed_login_count(self, identifier: str) -> int:
        """Current failed-login count for an identifier, 0 if unknown."""
        full_key = f"login_fail:{bounded_key_part(identifier)}"
        try:
            value = self._run(lambda r: r.get(full_key))
            return int(value) if value else 0
        except _RedisUnavailable:
            with self._lock:
                entry = self._memory_counters.get(full_key)
                return int(entry[0]) if entry and entry[1] > time.monotonic() else 0

    def clear_failed_logins(self, identifier: str) -> None:
        """Reset the counter after a successful login."""
        full_key = f"login_fail:{bounded_key_part(identifier)}"
        with self._lock:
            self._memory_counters.pop(full_key, None)
        try:
            self._run(lambda r: r.delete(full_key))
        except _RedisUnavailable:
            pass

    # ---- Memory ----

    def memory_usage(self) -> Optional[Tuple[int, int]]:
        """(used_memory, maxmemory) in bytes, or None if Redis did not answer.

        maxmemory is 0 when the server has no cap configured.
        """
        try:
            info = self._run(lambda r: r.info("memory"))
        except _RedisUnavailable:
            return None
        try:
            return int(info.get("used_memory") or 0), int(info.get("maxmemory") or 0)
        except (TypeError, ValueError, AttributeError):
            return None

    def cleanup_expired_tokens(self):
        """Nothing to do: every key written here carries its own expiry."""

    def get_blacklist_stats(self) -> dict:
        """Get statistics about blacklisted tokens"""
        try:
            count = self._run(lambda r: sum(1 for _ in r.scan_iter("blacklist:*", count=500)))
            return {"blacklisted_tokens": count, "storage": "redis", "connected": True}
        except _RedisUnavailable:
            return {"blacklisted_tokens": 0, "storage": "unavailable", "connected": False}

# Global Redis client instance
redis_client = RedisClient()
