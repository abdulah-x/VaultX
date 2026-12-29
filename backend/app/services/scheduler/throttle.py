"""
Request-weight budget for the auto-sync scheduler.

Binance limits request weight per IP address, so every user the scheduler
syncs, and every interactive request the API makes, draws on the same
allowance. The scheduler therefore spends at most AUTO_SYNC_WEIGHT_PER_MINUTE,
counted in Redis so several scheduler instances share one budget.

The sync and import code the scheduler calls knows nothing about this: the
scheduler hands it a `MeteredClient`, a stand-in for the user's Binance client
that charges each call before letting it through. The same stand-in is where a
run is stopped: once its job is aborted (shutdown, timeout, emergency switch,
Binance asking for a pause) the next call raises `JobAborted` instead of
reaching Binance.

Everything here is blocking and runs on the Binance worker threads.
"""
import logging
import random
import threading
import time
from typing import Any, Callable, Dict, Optional

from binance.exceptions import BinanceAPIException

from services.binance.client import raw_redis, read_control_flags
from services.scheduler import state
from services.scheduler.config import (
    EXCHANGE_WEIGHT_CEILING,
    RATE_LIMIT_PAUSE_SECONDS,
    WEIGHT_PER_MINUTE,
)

logger = logging.getLogger(__name__)

WEIGHT_KEY_PREFIX = "vaultx:autosync:weight:"

# Request weight per python-binance method (Binance spot REST API). A method
# that is not listed is charged DEFAULT_WEIGHT, deliberately on the high side.
METHOD_WEIGHTS: Dict[str, int] = {
    "ping": 1,
    "get_server_time": 1,
    "get_account": 20,
    "get_account_api_permissions": 1,
    "get_my_trades": 20,
    "get_exchange_info": 20,
    "get_all_tickers": 4,
    "get_symbol_ticker": 4,
    "get_open_orders": 80,
    "get_all_orders": 20,
    # Wallet (sapi) endpoints are limited separately from the spot API; they
    # are still counted here so a transfer import cannot run unmetered.
    "get_deposit_history": 10,
    "get_withdraw_history": 10,
    "funding_wallet": 1,
    "get_c2c_trade_history": 1,
}
DEFAULT_WEIGHT = 20
# Opening a client: a ping, the account read and the key-permission check.
CONNECT_WEIGHT = 25

_FLAG_CHECK_INTERVAL_SECONDS = 5.0
_BINANCE_RATE_LIMIT_CODES = {-1003, -1015}


class JobAborted(BaseException):
    """A run must stop now.

    Deliberately not an `Exception`: the import loop treats any Exception from
    one symbol as that symbol failing and carries on with the next, and the
    sync records any Exception as the user's sync having failed. Neither is
    right for a run that is being stopped, so this passes through both and is
    handled by the scheduler alone.

    reason: "stopping" (process shutdown), "timeout", "paused" (emergency or
    maintenance switch), "rate_limited" (Binance asked for a pause) or
    "store_unavailable" (Redis cannot be reached).
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class JobContext:
    """One user's run, as seen from the worker threads."""

    def __init__(self, user_id: int, stop_event: threading.Event,
                 on_progress: Optional[Callable[[], None]] = None):
        self.user_id = user_id
        self.stop_event = stop_event
        self.on_progress = on_progress
        self.abort_reason: Optional[str] = None
        self.stage = "connect"
        # Binance answered one of this run's calls with 429/418 (the global
        # pause is already set from its Retry-After).
        self.rate_limited = False
        self.calls = 0
        self.weight = 0
        self._flags_checked_at = 0.0

    def abort(self, reason: str) -> None:
        if self.abort_reason is None:
            self.abort_reason = reason

    def progress(self) -> None:
        if self.on_progress is not None:
            self.on_progress()

    def check(self) -> None:
        """Raise JobAborted if this run should not make another call."""
        if self.abort_reason is not None:
            raise JobAborted(self.abort_reason)
        if self.stop_event.is_set():
            raise JobAborted("stopping")
        now = time.monotonic()
        if now - self._flags_checked_at >= _FLAG_CHECK_INTERVAL_SECONDS:
            self._flags_checked_at = now
            flags = read_control_flags()
            if flags["emergency_disabled"] or flags["maintenance_mode"]:
                self.abort("paused")
                raise JobAborted("paused")


class WeightBudget:
    """Fixed-window request-weight counter shared through Redis."""

    def __init__(self, per_minute: int = WEIGHT_PER_MINUTE):
        self.per_minute = max(1, int(per_minute))

    def acquire(self, weight: int, job: JobContext) -> None:
        """Charge `weight` to the current minute, waiting for the next one when
        the budget is spent. Raises JobAborted instead of waiting through a
        shutdown or a Binance-imposed pause."""
        weight = max(1, min(int(weight), self.per_minute))
        while True:
            job.check()
            conn = raw_redis()
            if conn is None:
                raise JobAborted("store_unavailable")
            try:
                if state.pause_remaining() > 0:
                    job.abort("rate_limited")
                    raise JobAborted("rate_limited")
                key = f"{WEIGHT_KEY_PREFIX}{int(time.time() // 60)}"
                pipe = conn.pipeline(transaction=True)
                pipe.incrby(key, weight)
                pipe.expire(key, 120)
                used = int(pipe.execute()[0])
                if used <= self.per_minute:
                    job.calls += 1
                    job.weight += weight
                    job.progress()
                    return
                conn.decrby(key, weight)
            except JobAborted:
                raise
            except Exception as e:
                logger.warning("Auto-sync weight budget unavailable: %s", type(e).__name__)
                raise JobAborted("store_unavailable") from None

            # Budget spent: wait for the next minute, in short slices so a
            # shutdown is noticed, with a little spread so waiting workers do
            # not all wake in the same instant.
            deadline = time.time() + (60 - time.time() % 60) + random.uniform(0.05, 0.75)
            while time.time() < deadline:
                job.progress()
                if job.stop_event.wait(min(2.0, max(0.05, deadline - time.time()))):
                    break
                if job.abort_reason is not None:
                    break


def _retry_after_seconds(exc: BinanceAPIException) -> float:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        value = float(headers.get("Retry-After", ""))
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    # 418 is an IP ban, which starts at two minutes and grows.
    return RATE_LIMIT_PAUSE_SECONDS * (3 if getattr(exc, "status_code", None) == 418 else 1)


class MeteredClient:
    """Stand-in for a python-binance client that charges every call.

    Attribute access is passed through; callables are wrapped so that each call
    first checks the job and takes its weight from the budget.
    """

    def __init__(self, client: Any, budget: WeightBudget, job: JobContext):
        self._client = client
        self._budget = budget
        self._job = job

    @property
    def wrapped(self) -> Any:
        return self._client

    def charge_weight(self, weight: int) -> None:
        """Take `weight` from the budget for a request this job makes through
        another client (the public candles of services/binance/daily_closes.py):
        the limit is per IP address, whichever client sends the request."""
        self._budget.acquire(weight, self._job)

    def __getattr__(self, name: str) -> Any:
        if name in ("_client", "_budget", "_job"):
            # Only reached before __init__ has run (copying, unpickling).
            raise AttributeError(name)
        target = getattr(self._client, name)
        if name.startswith("_") or not callable(target):
            return target
        weight = METHOD_WEIGHTS.get(name, DEFAULT_WEIGHT)

        def call(*args, **kwargs):
            self._budget.acquire(weight, self._job)
            try:
                result = target(*args, **kwargs)
            except BinanceAPIException as e:
                if e.code in _BINANCE_RATE_LIMIT_CODES or getattr(e, "status_code", None) in (418, 429):
                    pause = _retry_after_seconds(e)
                    logger.warning("Binance asked the scheduler to back off; pausing auto-sync for %.0fs", pause)
                    state.pause_all(pause, "rate_limited")
                    self._job.rate_limited = True
                raise
            self._after_call()
            return result

        call.__name__ = name
        return call

    def _after_call(self) -> None:
        """Binance reports the weight used on this IP in the current minute by
        every caller. Close to the limit, pause until the minute rolls over."""
        response = getattr(self._client, "response", None)
        headers = getattr(response, "headers", None)
        if not headers:
            return
        try:
            used = int(headers.get("x-mbx-used-weight-1m") or 0)
        except (TypeError, ValueError):
            return
        if used >= EXCHANGE_WEIGHT_CEILING:
            pause = (60 - time.time() % 60) + 1
            logger.warning(
                "Binance reports %s request weight used this minute; pausing auto-sync for %.0fs", used, pause
            )
            state.pause_all(pause, "exchange_weight")
