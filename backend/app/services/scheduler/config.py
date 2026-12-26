"""
Auto-sync settings.

Each value is read from the environment (backend/.env is loaded the same way
core/crypto.py and core/redis_client.py load it), then from an attribute of the
same lower-case name on `core.config.settings` if one exists, then the default
below. Nothing has to be added to Settings for these to work.
"""
import os
from typing import Callable, TypeVar

from dotenv import load_dotenv

load_dotenv()

T = TypeVar("T")


def _setting(name: str, default: T, cast: Callable[[str], T]) -> T:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        try:
            from core.config import settings
            value = getattr(settings, name.lower(), None)
        except Exception:
            value = None
        if value is None or value == "":
            return default
        raw = str(value)
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return default


def _bool(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


HEARTBEAT_NAME = "auto-sync"

# Scheduled database backups ride on this process (it is the only scheduler
# there is). Off by default: a dump of a database full of price ticks is large,
# so it is something to switch on knowingly. The backup itself decides whether
# one is due (BACKUP_INTERVAL_HOURS) and prunes old ones (BACKUP_KEEP_*).
BACKUP_SCHEDULE_ENABLED = _setting("BACKUP_SCHEDULE_ENABLED", False, _bool)
BACKUP_CHECK_SECONDS = max(60.0, _setting("BACKUP_CHECK_SECONDS", 900.0, float))

# Master switch for the scheduler process. Off: it idles (heartbeat only).
ENABLED = _setting("AUTO_SYNC_ENABLED", True, _bool)

# Interval bounds, minutes. The floor applies whatever is stored on the user.
MIN_INTERVAL_MINUTES = max(1, _setting("AUTO_SYNC_MIN_INTERVAL_MINUTES", 15, int))
MAX_INTERVAL_MINUTES = max(MIN_INTERVAL_MINUTES, _setting("AUTO_SYNC_MAX_INTERVAL_MINUTES", 1440, int))
DEFAULT_INTERVAL_MINUTES = min(
    MAX_INTERVAL_MINUTES, max(MIN_INTERVAL_MINUTES, _setting("AUTO_SYNC_DEFAULT_INTERVAL_MINUTES", 60, int))
)

# How often the scheduler looks for due users, and how it works through them.
TICK_SECONDS = max(5.0, _setting("AUTO_SYNC_TICK_SECONDS", 60.0, float))
CONCURRENCY = max(1, min(8, _setting("AUTO_SYNC_CONCURRENCY", 2, int)))
MAX_USERS_PER_TICK = max(1, _setting("AUTO_SYNC_MAX_USERS_PER_TICK", 100, int))
SELECT_LIMIT = max(MAX_USERS_PER_TICK, _setting("AUTO_SYNC_SELECT_LIMIT", 2000, int))
# One user's whole run (connect, sync, import) is abandoned after this long.
USER_TIMEOUT_SECONDS = max(30.0, _setting("AUTO_SYNC_USER_TIMEOUT_SECONDS", 900.0, float))

# Binance request weight the scheduler may spend per minute, all users and all
# scheduler instances together. Binance allows 6000 per minute per IP, which the
# API's interactive calls share.
WEIGHT_PER_MINUTE = max(20, _setting("AUTO_SYNC_WEIGHT_PER_MINUTE", 2000, int))
# Pause when Binance itself reports this much weight used in the current minute
# (its X-MBX-USED-WEIGHT-1M header counts every caller on this IP).
EXCHANGE_WEIGHT_CEILING = max(100, _setting("AUTO_SYNC_EXCHANGE_WEIGHT_CEILING", 4500, int))
# Pause after a 429/418 from Binance when it sends no Retry-After.
RATE_LIMIT_PAUSE_SECONDS = max(10, _setting("AUTO_SYNC_RATE_LIMIT_PAUSE_SECONDS", 120, int))

# Failure handling. The delay before the next attempt doubles with every
# consecutive failure, from BASE up to MAX.
BACKOFF_BASE_MINUTES = max(1.0, _setting("AUTO_SYNC_BACKOFF_BASE_MINUTES", 5.0, float))
BACKOFF_MAX_MINUTES = max(BACKOFF_BASE_MINUTES, _setting("AUTO_SYNC_BACKOFF_MAX_MINUTES", 360.0, float))
# Auto-sync is switched off for a user after this many rejected-key failures
# with no successful run in between.
MAX_AUTH_FAILURES = max(1, _setting("AUTO_SYNC_MAX_AUTH_FAILURES", 3, int))

# Days of trade history requested when nothing is known about earlier imports,
# and the most ever requested by one automatic run.
IMPORT_MAX_DAYS_BACK = max(1, min(365, _setting("AUTO_SYNC_IMPORT_MAX_DAYS_BACK", 30, int)))

# Per-user lock. Renewed while a run is in progress, so the TTL only matters
# when the holder dies without releasing it.
LOCK_TTL_SECONDS = max(30, _setting("AUTO_SYNC_LOCK_TTL_SECONDS", 300, int))

# After SIGTERM/SIGINT, how long running users get to finish before they are
# abandoned. Running users stop at their next Binance call, normally well
# inside a second; this only matters when a call hangs. Keep it a few seconds
# under the container's stop grace period (10 s under compose by default), or
# the process is killed before it can release its locks and exit cleanly.
SHUTDOWN_GRACE_SECONDS = max(0.5, _setting("AUTO_SYNC_SHUTDOWN_GRACE_SECONDS", 5.0, float))


def effective_interval_minutes(stored) -> int:
    """The interval actually applied for a stored `sync_interval_minutes`."""
    try:
        value = int(stored) if stored is not None else DEFAULT_INTERVAL_MINUTES
    except (TypeError, ValueError):
        value = DEFAULT_INTERVAL_MINUTES
    if value <= 0:
        value = DEFAULT_INTERVAL_MINUTES
    return max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, value))
