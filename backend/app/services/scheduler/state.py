"""
Per-user auto-sync run state, kept in Redis.

The users table says whether auto-sync is on, how often, and what the last
sync's outcome was (`last_sync_at`, `last_sync_status`, `sync_error_message`).
What it has no columns for lives here: how many runs in a row have failed, when
the next attempt is allowed (backoff), how far trade history has been imported,
and why auto-sync was switched off automatically.

Losing this state (a Redis flush) is harmless: counters start again from zero
and the next import looks back over the full default window.

Every function is blocking (Redis I/O): call it from a worker thread.
"""
import logging
import time
from dataclasses import dataclass
from typing import Dict, Iterable, Optional

from core.redis_streams import HEARTBEAT_KEY_PREFIX
from services.binance.client import raw_redis
from services.scheduler.config import HEARTBEAT_NAME

logger = logging.getLogger(__name__)

STATE_KEY_PREFIX = "vaultx:autosync:state:"
PAUSE_KEY = "vaultx:autosync:pause_until"
HEARTBEAT_KEY = f"{HEARTBEAT_KEY_PREFIX}{HEARTBEAT_NAME}"
STATE_TTL_SECONDS = 90 * 24 * 3600
_MAX_ERROR_LENGTH = 500

DISABLED_AUTH_FAILURES = "auth_failures"


class StateStoreUnavailable(Exception):
    """Redis could not be asked or written."""


@dataclass
class AutoSyncState:
    consecutive_failures: int = 0
    auth_failures: int = 0
    next_attempt_at: Optional[float] = None      # epoch seconds; None = no backoff
    last_attempt_at: Optional[float] = None
    last_success_at: Optional[float] = None
    last_import_ok_at: Optional[float] = None    # end of the last gap-free trade import
    last_result: Optional[str] = None            # "success" | "partial" | "failed"
    last_stage: Optional[str] = None             # where the last failure happened
    last_error: Optional[str] = None
    last_error_code: Optional[str] = None
    last_note: Optional[str] = None
    disabled_reason: Optional[str] = None        # set when auto-sync was switched off automatically
    disabled_at: Optional[float] = None


_INT_FIELDS = ("consecutive_failures", "auth_failures")
_FLOAT_FIELDS = ("next_attempt_at", "last_attempt_at", "last_success_at", "last_import_ok_at", "disabled_at")
_TEXT_FIELDS = ("last_result", "last_stage", "last_error", "last_error_code", "last_note", "disabled_reason")


def state_key(user_id: int) -> str:
    return f"{STATE_KEY_PREFIX}{int(user_id)}"


def _connection():
    conn = raw_redis()
    if conn is None:
        raise StateStoreUnavailable()
    return conn


def _parse(raw: Optional[Dict[str, str]]) -> AutoSyncState:
    state = AutoSyncState()
    for name, value in (raw or {}).items():
        try:
            if name in _INT_FIELDS:
                setattr(state, name, max(0, int(value)))
            elif name in _FLOAT_FIELDS:
                setattr(state, name, float(value))
            elif name in _TEXT_FIELDS:
                setattr(state, name, str(value))
        except (TypeError, ValueError):
            continue
    return state


def read_state(user_id: int) -> AutoSyncState:
    """Current state; a blank one when nothing is stored or Redis is down."""
    try:
        return _parse(_connection().hgetall(state_key(user_id)))
    except StateStoreUnavailable:
        return AutoSyncState()
    except Exception as e:
        logger.warning("Auto-sync state unreadable for user %s: %s", user_id, type(e).__name__)
        return AutoSyncState()


def read_states(user_ids: Iterable[int]) -> Dict[int, AutoSyncState]:
    """States for many users in one round trip. Raises StateStoreUnavailable."""
    ids = [int(u) for u in user_ids]
    if not ids:
        return {}
    conn = _connection()
    try:
        pipe = conn.pipeline(transaction=False)
        for user_id in ids:
            pipe.hgetall(state_key(user_id))
        rows = pipe.execute()
    except Exception as e:
        raise StateStoreUnavailable() from e
    return {user_id: _parse(raw) for user_id, raw in zip(ids, rows)}


def _write(user_id: int, mapping: Dict[str, object], remove: Iterable[str] = (),
           increments: Iterable[str] = ()) -> AutoSyncState:
    conn = _connection()
    key = state_key(user_id)
    try:
        pipe = conn.pipeline(transaction=True)
        remove = list(remove)
        if remove:
            pipe.hdel(key, *remove)
        clean = {k: str(v) for k, v in mapping.items() if v is not None}
        if clean:
            pipe.hset(key, mapping=clean)
        for name in increments:
            pipe.hincrby(key, name, 1)
        pipe.expire(key, STATE_TTL_SECONDS)
        pipe.hgetall(key)
        return _parse(pipe.execute()[-1])
    except Exception as e:
        raise StateStoreUnavailable() from e


def record_success(user_id: int, *, import_complete: bool, partial: bool = False,
                   note: Optional[str] = None, now: Optional[float] = None) -> AutoSyncState:
    """A run finished. `import_complete` moves the trade-import marker forward;
    it is False when the import left gaps that the next run must cover again."""
    now = time.time() if now is None else now
    mapping = {
        "consecutive_failures": 0,
        "auth_failures": 0,
        "last_attempt_at": now,
        "last_success_at": now,
        "last_result": "partial" if partial else "success",
        "last_note": (note or "")[:_MAX_ERROR_LENGTH] or None,
    }
    if import_complete:
        mapping["last_import_ok_at"] = now
    remove = ["next_attempt_at", "last_stage", "last_error", "last_error_code", "disabled_reason", "disabled_at"]
    if not mapping["last_note"]:
        remove.append("last_note")
    return _write(user_id, mapping, remove=remove)


def record_failure(user_id: int, *, error: str, error_code: Optional[str], stage: str,
                   auth: bool, retry_in_seconds: float, now: Optional[float] = None) -> AutoSyncState:
    """A run failed. Counts it (and, with `auth`, counts it as a rejected-key
    failure) and sets the earliest time of the next attempt."""
    now = time.time() if now is None else now
    mapping = {
        "last_attempt_at": now,
        "last_result": "failed",
        "last_stage": stage,
        "last_error": (error or "")[:_MAX_ERROR_LENGTH],
        "last_error_code": error_code,
        "next_attempt_at": now + max(0.0, retry_in_seconds),
    }
    increments = ["consecutive_failures"] + (["auth_failures"] if auth else [])
    return _write(user_id, mapping, remove=["last_note"], increments=increments)


def set_next_attempt(user_id: int, when: float) -> AutoSyncState:
    return _write(user_id, {"next_attempt_at": when})


def record_disabled(user_id: int, reason: str, now: Optional[float] = None) -> AutoSyncState:
    """Auto-sync was switched off for this user by the scheduler."""
    now = time.time() if now is None else now
    return _write(user_id, {"disabled_reason": reason, "disabled_at": now}, remove=["next_attempt_at"])


def reset_failures(user_id: int) -> None:
    """Forget failures, backoff and an automatic switch-off (the user turned
    auto-sync on again). Keeps the trade-import marker. Never raises."""
    try:
        _connection().hdel(
            state_key(user_id),
            "consecutive_failures", "auth_failures", "next_attempt_at",
            "last_stage", "last_error", "last_error_code", "disabled_reason", "disabled_at",
        )
    except Exception as e:
        logger.warning("Could not reset auto-sync state for user %s: %s", user_id, type(e).__name__)


def clear_state(user_id: int) -> None:
    """Forget everything (the Binance account was connected, replaced or
    removed, so nothing recorded about the old key applies). Never raises."""
    try:
        _connection().delete(state_key(user_id))
    except Exception as e:
        logger.warning("Could not clear auto-sync state for user %s: %s", user_id, type(e).__name__)


# ---------------------------------------------------------------------------
# Process-wide signals
# ---------------------------------------------------------------------------

def pause_all(seconds: float, reason: str = "rate_limited") -> None:
    """Stop every scheduler instance from calling Binance for `seconds`
    (Binance told one of them to back off). Only ever extends a pause."""
    seconds = max(1.0, float(seconds))
    until = time.time() + seconds
    try:
        conn = _connection()
        current = conn.get(PAUSE_KEY)
        if current:
            try:
                if float(str(current).split("|", 1)[0]) >= until:
                    return
            except ValueError:
                pass
        conn.set(PAUSE_KEY, f"{until}|{reason}", ex=int(seconds) + 1)
    except Exception as e:
        logger.warning("Could not record the auto-sync pause: %s", type(e).__name__)


def pause_remaining() -> float:
    """Seconds left on the global pause, 0 when none. Raises StateStoreUnavailable."""
    conn = _connection()
    try:
        value = conn.get(PAUSE_KEY)
    except Exception as e:
        raise StateStoreUnavailable() from e
    if not value:
        return 0.0
    try:
        return max(0.0, float(str(value).split("|", 1)[0]) - time.time())
    except ValueError:
        return 0.0


def write_heartbeat(ttl_seconds: int) -> bool:
    try:
        _connection().set(HEARTBEAT_KEY, int(time.time()), ex=int(ttl_seconds))
        return True
    except Exception:
        return False


def scheduler_alive() -> Optional[bool]:
    """Whether a scheduler process refreshed its heartbeat recently; None when
    Redis cannot be asked."""
    try:
        return bool(_connection().exists(HEARTBEAT_KEY))
    except Exception:
        return None
