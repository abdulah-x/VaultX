"""
The scheduling rules of auto-sync, as plain functions: who is eligible, when a
user is due, how long to wait after a failure, how far back an import looks,
and what kind of failure an error is.

No I/O and no scheduler state, so the API (`api/auto_sync.py`) can use the same
rules to say when the next run will be.
"""
import hashlib
import math
import random
from datetime import datetime, timedelta, timezone
from typing import Optional

from core.config import settings
from core.errors import APIError
from services.binance.client import CREDENTIAL_ERROR_CODES
from services.scheduler import config
from services.scheduler.state import AutoSyncState

# Error codes that say "Binance access is switched off or cannot be used right
# now" rather than anything about this user.
_PAUSE_ERROR_CODES = {
    "BINANCE_EMERGENCY_DISABLED",
    "BINANCE_MAINTENANCE",
    "CONTROL_STORE_UNAVAILABLE",
    "CREDENTIAL_STORE_UNAVAILABLE",
}
# Error codes that mean the stored key itself is no longer usable.
_AUTH_ERROR_CODES = {
    "BINANCE_CREDENTIALS_REJECTED",
    "BINANCE_KEY_CAN_WITHDRAW",
    "BINANCE_KEY_CANNOT_READ",
    "BINANCE_NOT_CONNECTED",
}
_RATE_LIMIT_BINANCE_CODES = {-1003, -1015}



def demo_email() -> str:
    return (settings.demo_user_email or "").strip().lower()


def is_eligible(user) -> bool:
    """Whether auto-sync may run for this user at all."""
    return bool(
        user.is_active
        and user.is_verified
        and user.auto_sync_enabled is True
        and user.encrypted_api_key
        and user.encrypted_api_secret
        and (user.email or "").strip().lower() != demo_email()
    )


def jitter_seconds(user_id: int, last_sync_at: Optional[datetime], interval_minutes: int) -> float:
    """A stable per-run offset (up to 10% of the interval, 5 minutes at most)
    so users on the same interval do not all come due in the same tick. It is
    derived from the user and the previous run, so every scheduler instance
    computes the same value."""
    span = min(interval_minutes * 60 * 0.10, 300.0)
    seed = f"{user_id}:{last_sync_at.isoformat() if last_sync_at else ''}".encode()
    return int.from_bytes(hashlib.sha256(seed).digest()[:4], "big") / 2 ** 32 * span


def due_at(user_id: int, last_sync_at: Optional[datetime], stored_interval) -> Optional[datetime]:
    """When the user's next run is scheduled (naive UTC); None = never synced,
    due straight away."""
    if last_sync_at is None:
        return None
    interval = config.effective_interval_minutes(stored_interval)
    return last_sync_at + timedelta(minutes=interval, seconds=jitter_seconds(user_id, last_sync_at, interval))


def is_due(user_id: int, last_sync_at: Optional[datetime], stored_interval,
           user_state: AutoSyncState, now: datetime, now_ts: float) -> bool:
    scheduled = due_at(user_id, last_sync_at, stored_interval)
    if scheduled is not None and scheduled > now:
        return False
    if user_state.next_attempt_at is not None and user_state.next_attempt_at > now_ts:
        return False
    return True


def next_run_at(user_id: int, last_sync_at: Optional[datetime], stored_interval,
                user_state: AutoSyncState) -> Optional[datetime]:
    """Earliest time the scheduler will next pick this user up (naive UTC), or
    None when that is "at its next tick". May lie in the past when the
    scheduler is behind or not running."""
    scheduled = due_at(user_id, last_sync_at, stored_interval)
    if user_state.next_attempt_at is not None:
        backoff_until = datetime.fromtimestamp(user_state.next_attempt_at, tz=timezone.utc).replace(tzinfo=None)
        if scheduled is None or backoff_until > scheduled:
            scheduled = backoff_until
    return scheduled


def backoff_seconds(consecutive_failures: int, rng: Optional[random.Random] = None) -> float:
    """Delay before the next attempt after this many failures in a row:
    BASE, 2xBASE, 4xBASE ... capped at MAX, spread by +-15%."""
    rng = rng or random
    exponent = min(max(1, int(consecutive_failures)) - 1, 30)
    delay = min(config.BACKOFF_BASE_MINUTES * (2 ** exponent), config.BACKOFF_MAX_MINUTES) * 60
    return delay * rng.uniform(0.85, 1.15)


def import_days_back(last_import_ok_at: Optional[float], now_ts: float) -> int:
    """How far back the trade import looks: from the last gap-free import plus
    a day of overlap (re-imported trades are skipped as duplicates), the full
    window when nothing is known."""
    if not last_import_ok_at:
        return config.IMPORT_MAX_DAYS_BACK
    days = math.ceil(max(0.0, now_ts - last_import_ok_at) / 86400) + 1
    return max(1, min(config.IMPORT_MAX_DAYS_BACK, days))


def classify_error(exc: BaseException) -> str:
    """"busy", "paused", "rate_limited", "auth" or "transient"."""
    if isinstance(exc, APIError):
        code = exc.error_code
        if code == "SYNC_IN_PROGRESS":
            return "busy"
        if code in _PAUSE_ERROR_CODES:
            return "paused"
        details = exc.details or {}
        binance_code = details.get("binance_code")
        if binance_code in _RATE_LIMIT_BINANCE_CODES or _import_was_rate_limited(details):
            return "rate_limited"
        if code in _AUTH_ERROR_CODES or binance_code in CREDENTIAL_ERROR_CODES:
            return "auth"
    return "transient"


def _import_was_rate_limited(result: dict) -> bool:
    """Whether a trade-import result (or the details of its "every symbol
    failed" error) says Binance rate-limited it."""
    failed = result.get("failed_symbols") or []
    skipped = result.get("skipped_symbols") or []
    return any(
        isinstance(item, dict) and item.get("binance_code") in _RATE_LIMIT_BINANCE_CODES for item in failed
    ) or any(isinstance(item, dict) and item.get("reason") == "rate_limited" for item in skipped)


def import_gaps(result) -> tuple:
    """(number of failed symbols, rate limited?) for a trade-import result."""
    result = result if isinstance(result, dict) else {}
    return len(result.get("failed_symbols") or []), _import_was_rate_limited(result)


def error_text(exc: BaseException) -> str:
    if isinstance(exc, APIError):
        return str(exc.message)
    # Exception text from deeper layers can carry SQL or paths; the type is
    # enough for the user, the log has the rest.
    return f"Unexpected error ({type(exc).__name__})"
