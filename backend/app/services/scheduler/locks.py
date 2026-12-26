"""
The per-user exchange-sync lock.

One Redis key per user says "a sync or import is running for this account".
The auto-sync scheduler holds it for a user's whole run (portfolio sync, then
trade import), which is what stops two scheduler instances, or the scheduler
and a manual request, from working on the same account at the same moment.

Manual routes take the same lock through `user_sync_guard`:

    async with user_sync_guard(user_id):
        result = await portfolio_sync_service.sync_user_portfolio(user, db)

The lock value is "<owner>:<random>", so it is released and renewed only by
whoever took it, and the owner ("scheduler" or "manual") can be shown.
"""
import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Optional

from core.errors import APIError
from services.binance.client import raw_redis
from services.scheduler.config import LOCK_TTL_SECONDS

logger = logging.getLogger(__name__)

LOCK_KEY_PREFIX = "vaultx:autosync:lock:"

_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)
_RENEW_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)


class LockStoreUnavailable(Exception):
    """Redis could not be asked, so nothing is known about the lock."""


class UserSyncBusyError(APIError):
    """A sync or import is already running for this account."""
    def __init__(self, owner: Optional[str] = None):
        super().__init__(
            message=(
                "An automatic sync is running for this account. Try again in a moment."
                if owner == "scheduler"
                else "A sync or import is already in progress for this account."
            ),
            status_code=409,
            error_code="SYNC_IN_PROGRESS",
            details={"held_by": owner} if owner else None,
        )


def lock_key(user_id: int) -> str:
    return f"{LOCK_KEY_PREFIX}{int(user_id)}"


def _connection():
    conn = raw_redis()
    if conn is None:
        raise LockStoreUnavailable()
    return conn


def acquire_user_sync_lock(user_id: int, owner: str = "manual",
                           ttl_seconds: int = LOCK_TTL_SECONDS) -> Optional[str]:
    """Take the lock. Returns the token to release it with, or None when
    someone else holds it. Raises LockStoreUnavailable when Redis cannot be
    reached. Blocking (Redis): call from a worker thread."""
    token = f"{owner}:{uuid.uuid4().hex}"
    conn = _connection()
    try:
        acquired = conn.set(lock_key(user_id), token, nx=True, ex=int(ttl_seconds))
    except Exception as e:
        raise LockStoreUnavailable() from e
    return token if acquired else None


def renew_user_sync_lock(user_id: int, token: str, ttl_seconds: int = LOCK_TTL_SECONDS) -> bool:
    """Push the expiry out. False when the lock is no longer ours. Blocking."""
    try:
        return bool(_connection().eval(_RENEW_SCRIPT, 1, lock_key(user_id), token, int(ttl_seconds)))
    except LockStoreUnavailable:
        return False
    except Exception as e:
        logger.warning("Could not renew sync lock for user %s: %s", user_id, type(e).__name__)
        return False


def release_user_sync_lock(user_id: int, token: str) -> None:
    """Release the lock if this token still owns it. Never raises. Blocking."""
    try:
        _connection().eval(_RELEASE_SCRIPT, 1, lock_key(user_id), token)
    except LockStoreUnavailable:
        pass
    except Exception as e:
        logger.warning(
            "Could not release sync lock for user %s (it expires on its own): %s",
            user_id, type(e).__name__,
        )


def user_sync_lock_owner(user_id: int) -> Optional[str]:
    """"scheduler", "manual", ... while the lock is held, otherwise None.
    Also None when Redis cannot be asked. Blocking."""
    try:
        value = _connection().get(lock_key(user_id))
    except Exception:
        return None
    if not value:
        return None
    return str(value).split(":", 1)[0]


@asynccontextmanager
async def user_sync_guard(user_id: int, owner: str = "manual", ttl_seconds: int = LOCK_TTL_SECONDS):
    """Hold the user's sync lock around a manual sync or import.

    Raises UserSyncBusyError (409 SYNC_IN_PROGRESS) when the lock is held. The
    lock is renewed while the block runs and released on the way out. When
    Redis is unreachable the block runs unlocked: the scheduler does nothing
    without Redis, so there is no automatic run to collide with.
    """
    try:
        token = await asyncio.to_thread(acquire_user_sync_lock, user_id, owner, ttl_seconds)
    except LockStoreUnavailable:
        yield
        return
    if token is None:
        raise UserSyncBusyError(await asyncio.to_thread(user_sync_lock_owner, user_id))

    async def keep_alive():
        while True:
            await asyncio.sleep(max(1.0, ttl_seconds / 3))
            await asyncio.to_thread(renew_user_sync_lock, user_id, token, ttl_seconds)

    renewal = asyncio.create_task(keep_alive())
    try:
        yield
    finally:
        renewal.cancel()
        await asyncio.to_thread(release_user_sync_lock, user_id, token)
