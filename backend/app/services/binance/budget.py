"""
The API's share of the request weight Binance allows this server.

Binance counts request weight per IP address, so everybody using this server
draws on one allowance (6000 a minute). Going over it is answered with 429, and
carrying on after that with a ban of the address (418) that starts at minutes
and grows to days: sync, import and market data would be gone for every user
because of one. So the calls the API makes for somebody are

* charged, before they are sent, to that caller's share and to the share of
  the API as a whole (the auto-sync scheduler has a budget of its own,
  services/scheduler/throttle.py; together they stay under the point where the
  scheduler pauses);
* held back entirely while a pause is on, and a pause is declared as soon as
  Binance asks for one, whosever call it was. It is the scheduler's own pause,
  so either side stops both.

`guarded(client, caller)` is a stand-in for a python-binance client that does
this for every call. Everything here is blocking (Redis, and the wait of a
patient caller): run it on a worker thread, as every Binance call is.
"""
import logging
import os
import time
from typing import Any, Dict, Optional

from binance.exceptions import BinanceAPIException

from core.errors import RateLimitError
from core.guest import is_guest_user
from services.binance.client import BinanceUnavailableError, raw_redis
from services.scheduler import state
from services.scheduler.config import EXCHANGE_WEIGHT_CEILING
from services.scheduler.throttle import (
    _BINANCE_RATE_LIMIT_CODES,
    CONNECT_WEIGHT,  # noqa: F401  (used through this module)
    DEFAULT_WEIGHT,
    METHOD_WEIGHTS,
    _retry_after_seconds,
)

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


# Weight per minute for everything the API does, for one user, and for all
# guests together (they share one account, and need no sign-up).
API_WEIGHT_PER_MINUTE = _env_int("BINANCE_API_WEIGHT_PER_MINUTE", 2500, 100)
USER_WEIGHT_PER_MINUTE = _env_int("BINANCE_USER_WEIGHT_PER_MINUTE", 1200, 100)
GUEST_WEIGHT_PER_MINUTE = _env_int("BINANCE_GUEST_WEIGHT_PER_MINUTE", 600, 100)

WEIGHT_KEY_PREFIX = "vaultx:binance:weight:"
GUESTS = "guests"

# A patient caller (a sync or an import: many calls, one after another, one run
# per user) waits for the next minute instead of failing half-way.
PATIENCE_SECONDS = 130.0

BUSY_MESSAGE = "Too many Binance requests in the last minute. Please try again shortly."
PAUSED_MESSAGE = "Binance asked this server to slow down. Please try again shortly."

# Public market data, on top of the account methods the scheduler lists.
_MARKET_WEIGHTS: Dict[str, int] = {
    "get_recent_trades": 25,
    "get_klines": 2,
    "get_ticker": 2,
    "get_symbol_ticker": 2,
}


def caller_of(user: Any) -> str:
    return GUESTS if is_guest_user(user) else str(user.id)


def weight_of(method: str, kwargs: Dict[str, Any]) -> int:
    if method == "get_order_book":
        limit = int(kwargs.get("limit") or 100)
        return 5 if limit <= 100 else 25 if limit <= 500 else 50 if limit <= 1000 else 250
    if method == "get_open_orders" and kwargs.get("symbol"):
        return 6
    return _MARKET_WEIGHTS.get(method) or METHOD_WEIGHTS.get(method, DEFAULT_WEIGHT)


def _check_pause() -> None:
    try:
        remaining = state.pause_remaining()
    except state.StateStoreUnavailable:
        return
    if remaining > 0:
        retry_after = max(1, int(remaining) + 1)
        error = BinanceUnavailableError(PAUSED_MESSAGE, "BINANCE_BUSY", {"retry_after": retry_after})
        error.headers = {"Retry-After": str(retry_after)}
        raise error


def charge(caller: str, weight: int, patient: bool = False) -> None:
    """Take `weight` from this minute's shares, or raise RateLimitError (429).
    Raises BinanceUnavailableError during a pause.

    Without Redis nothing is counted: signing in needs Redis too, so there is
    nobody to count.
    """
    share = GUEST_WEIGHT_PER_MINUTE if caller == GUESTS else USER_WEIGHT_PER_MINUTE
    give_up_at = time.monotonic() + PATIENCE_SECONDS
    while True:
        _check_pause()
        conn = raw_redis()
        if conn is None:
            return
        minute = int(time.time() // 60)
        keys = (f"{WEIGHT_KEY_PREFIX}{minute}", f"{WEIGHT_KEY_PREFIX}{minute}:{caller}")
        try:
            pipe = conn.pipeline(transaction=True)
            for key in keys:
                pipe.incrby(key, weight)
                pipe.expire(key, 120)
            total, _, own, _ = pipe.execute()
            if int(total) <= API_WEIGHT_PER_MINUTE and int(own) <= share:
                return
            pipe = conn.pipeline(transaction=True)
            for key in keys:
                pipe.decrby(key, weight)
            pipe.execute()
        except Exception as e:
            logger.warning("Binance weight budget unavailable: %s", type(e).__name__)
            return

        next_minute = 60 - time.time() % 60
        if not patient or time.monotonic() + next_minute > give_up_at:
            raise RateLimitError(BUSY_MESSAGE, retry_after=int(next_minute) + 1)
        time.sleep(next_minute + 0.05)


def note_refusal(error: BinanceAPIException) -> None:
    """Declare a pause if Binance answered that this server calls too often."""
    if error.code in _BINANCE_RATE_LIMIT_CODES or getattr(error, "status_code", None) in (418, 429):
        pause = _retry_after_seconds(error)
        logger.warning("Binance asked this server to back off; no Binance calls for %.0fs", pause)
        state.pause_all(pause, "rate_limited")


def _note_used_weight(client: Any) -> None:
    """Binance reports what the whole address used this minute; stop short of the limit."""
    headers = getattr(getattr(client, "response", None), "headers", None)
    try:
        used = int((headers or {}).get("x-mbx-used-weight-1m") or 0)
    except (TypeError, ValueError, AttributeError):
        return
    if used >= EXCHANGE_WEIGHT_CEILING:
        logger.warning("Binance reports %s request weight used this minute; waiting for the next", used)
        state.pause_all(60 - time.time() % 60 + 1, "exchange_weight")


class GuardedClient:
    """A python-binance client whose every call is charged to `caller` first."""

    def __init__(self, client: Any, caller: str, patient: bool = False):
        self._client = client
        self._caller = caller
        self._patient = patient

    def __getattr__(self, name: str) -> Any:
        if name in ("_client", "_caller", "_patient"):
            # Only reached before __init__ has run (copying, unpickling).
            raise AttributeError(name)
        target = getattr(self._client, name)
        if name.startswith("_") or not callable(target):
            return target

        def call(*args, **kwargs):
            charge(self._caller, weight_of(name, kwargs), self._patient)
            try:
                result = target(*args, **kwargs)
            except BinanceAPIException as e:
                note_refusal(e)
                raise
            _note_used_weight(self._client)
            return result

        call.__name__ = name
        return call


def guarded(client: Any, caller: Optional[str], patient: bool = False) -> GuardedClient:
    return GuardedClient(client, str(caller), patient)
