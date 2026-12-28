"""
Auto-sync scheduler: keeps connected users' portfolios and trade history up to
date without anyone pressing "sync".

Runs in the `worker` compose service (worker.py) next to the price pipeline,
or on its own with `python -m services.scheduler.auto_sync`, never inside the API:

    PYTHONPATH=/app/app python -m services.scheduler.auto_sync

Every tick it finds the users who are due and, for each, runs the same portfolio
sync and trade import the manual routes run (`api/portfolio_sync.py`,
`api/trade_import.py`), with that user's own Binance client.

Who is due
    Active, verified users with stored Binance credentials and
    `auto_sync_enabled`, whose `last_sync_at` is older than their interval
    (`sync_interval_minutes`, never less than AUTO_SYNC_MIN_INTERVAL_MINUTES)
    and who are not waiting out a failure backoff. The demo account that guest
    sessions share is never selected.

Safety
    * One Redis lock per user (`services/scheduler/locks.py`), held for the
      whole run and renewed while it lasts. Under the lock the user is read
      again and skipped if no longer due, so two scheduler instances never sync
      the same user twice, and a manual sync and the scheduler never overlap.
    * A global request-weight budget per minute (`throttle.py`), shared by all
      instances. A 429/418 from Binance pauses every instance.
    * The emergency and maintenance switches are checked before every tick,
      before every user and during a run.
    * A failed run is recorded on the user (`last_sync_status`,
      `sync_error_message`) and the next attempt is delayed, doubling with each
      consecutive failure. After AUTO_SYNC_MAX_AUTH_FAILURES runs refused for a
      rejected key, auto-sync is switched off for that user and audited.
    * SIGTERM/SIGINT: no new user is started and running users stop before
      their next Binance call. Database writes are single transactions, so a
      run is either applied or not. Whatever has not finished after
      AUTO_SYNC_SHUTDOWN_GRACE_SECONDS is abandoned and the process exits.

Liveness is the `vaultx:heartbeat:auto-sync` key (120 s TTL), refreshed only
while the loop or a run is making progress.
"""
import asyncio
import dataclasses
import logging
import os
import random
import signal
import socket
import sys
import threading
import time
from collections import Counter, deque
from datetime import timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_

from core.audit import log_audit_event
from core.cache import bump_user_version
from core.errors import APIError
from core.redis_streams import HEARTBEAT_TTL_SECONDS
from database.connection import SessionLocal
from database.models import User
from services.binance import client as binance_client
from services.binance.client import (
    get_user_connection,
    invalidate_user_clients,
    read_control_flags,
    run_sync,
    utcnow_naive,
)
from services.scheduler import config, locks, state
from services.scheduler.rules import (
    backoff_seconds,
    classify_error,
    demo_email,
    error_text,
    import_days_back,
    import_gaps,
    is_due,
    is_eligible,
)
from services.scheduler.throttle import (
    CONNECT_WEIGHT,
    JobAborted,
    JobContext,
    MeteredClient,
    WeightBudget,
)

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 15.0
# No heartbeat is written once nothing has made progress for this long, so a
# hung process loses the key and its container turns unhealthy.
STALL_SECONDS = 180.0
_SLEEP_SLICE_SECONDS = 5.0
_SYNC_ERROR_MAX_LENGTH = 500

_STAGE_LABELS = {
    "connect": "connecting to Binance",
    "portfolio_sync": "portfolio sync",
    "trade_import": "trade import",
}


# ---------------------------------------------------------------------------
# The scheduler
# ---------------------------------------------------------------------------

class AutoSyncScheduler:
    def __init__(self, budget: Optional[WeightBudget] = None):
        self.instance = f"{socket.gethostname()}:{os.getpid()}"
        self.budget = budget or WeightBudget()
        self._stop: Optional[asyncio.Event] = None
        self._thread_stop = threading.Event()
        self._jobs: Dict[int, JobContext] = {}
        self._held_locks: Dict[int, str] = {}
        self._last_progress = time.monotonic()
        self._tick_abort: Optional[str] = None
        self._last_idle_reason: Optional[str] = None
        self.forced_exit = False

    # ---- liveness ----

    def _mark_progress(self) -> None:
        self._last_progress = time.monotonic()

    async def _heartbeat_loop(self) -> None:
        while True:
            if time.monotonic() - self._last_progress < STALL_SECONDS:
                await asyncio.to_thread(state.write_heartbeat, HEARTBEAT_TTL_SECONDS)
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    # ---- stopping ----

    def request_stop(self) -> None:
        if not self._thread_stop.is_set():
            logger.info("Stop requested: no new users will be started")
        self._thread_stop.set()
        if self._stop is not None:
            self._stop.set()

    def _stopping(self) -> bool:
        return self._thread_stop.is_set()

    async def _sleep(self, seconds: float) -> None:
        """Sleep, waking at once on a stop request and marking progress."""
        deadline = time.monotonic() + seconds
        while not self._stopping():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._mark_progress()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=min(_SLEEP_SLICE_SECONDS, remaining))
            except asyncio.TimeoutError:
                pass

    # ---- Binance client hook ----

    def _wrap_connection(self, user_id, connection):
        job = self._jobs.get(user_id) or JobContext(user_id, self._thread_stop, self._mark_progress)
        return dataclasses.replace(connection, client=MeteredClient(connection.client, self.budget, job))

    # ---- database (blocking; called through asyncio.to_thread) ----

    @staticmethod
    def _load_user(user_id: int) -> Optional[User]:
        """A freshly read, detached User with its columns loaded."""
        db = SessionLocal()
        try:
            return db.get(User, user_id)
        finally:
            db.close()

    def _load_user_if_due(self, user_id: int) -> Optional[User]:
        """Read the user again under the lock; None unless still eligible and due."""
        user = self._load_user(user_id)
        if user is None or not is_eligible(user):
            return None
        user_state = state.read_states([user_id])[user_id]
        if not is_due(user.id, user.last_sync_at, user.sync_interval_minutes,
                      user_state, utcnow_naive(), time.time()):
            return None
        return user

    @staticmethod
    def select_due_users(limit: Optional[int] = None) -> List[int]:
        """Ids of the users due for a run now, most overdue first."""
        now, now_ts = utcnow_naive(), time.time()
        floor = now - timedelta(minutes=config.MIN_INTERVAL_MINUTES)
        db = SessionLocal()
        try:
            rows = (
                db.query(User.id, User.last_sync_at, User.sync_interval_minutes)
                .filter(
                    User.is_active.is_(True),
                    User.is_verified.is_(True),
                    User.auto_sync_enabled.is_(True),
                    User.encrypted_api_key.isnot(None), User.encrypted_api_key != "",
                    User.encrypted_api_secret.isnot(None), User.encrypted_api_secret != "",
                    func.lower(User.email) != demo_email(),
                    # No interval is shorter than the floor, so nobody synced
                    # more recently than that can be due.
                    or_(User.last_sync_at.is_(None), User.last_sync_at <= floor),
                )
                .order_by(User.last_sync_at.asc().nullsfirst(), User.id.asc())
                .limit(config.SELECT_LIMIT)
                .all()
            )
        finally:
            db.close()
        if not rows:
            return []
        states = state.read_states([row.id for row in rows])
        due = [
            row.id for row in rows
            if is_due(row.id, row.last_sync_at, row.sync_interval_minutes, states[row.id], now, now_ts)
        ]
        return due[: (limit or config.MAX_USERS_PER_TICK)]

    @staticmethod
    def _write_failure(user_id: int, text: str, *, disable: bool, audit: bool,
                       stage: str, error_code: Optional[str]) -> None:
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.id == user_id).with_for_update().first()
            if user is None:
                return
            user.last_sync_status = "failed"
            user.sync_error_message = text[:_SYNC_ERROR_MAX_LENGTH]
            if disable:
                user.auto_sync_enabled = False
            db.commit()
            if disable:
                try:
                    state.record_disabled(user_id, state.DISABLED_AUTH_FAILURES)
                except state.StateStoreUnavailable:
                    pass
                bump_user_version(user_id)
                log_audit_event(
                    db, user_id, "auto_sync_disabled",
                    f"Automatic sync switched off after {config.MAX_AUTH_FAILURES} runs "
                    "in a row were refused for the stored Binance key",
                    entity_type="user", entity_id=user_id, success=False, error_message=error_code,
                )
            elif audit:
                log_audit_event(
                    db, user_id, "auto_sync",
                    f"Automatic sync failed ({_STAGE_LABELS.get(stage, stage)})",
                    entity_type="user", entity_id=user_id, success=False,
                    error_message=text[:_SYNC_ERROR_MAX_LENGTH],
                )
        except Exception as e:
            db.rollback()
            logger.error("Could not record the failed auto-sync of user %s: %s", user_id, type(e).__name__)
        finally:
            db.close()

    # ---- one user ----

    async def _renew_lock(self, user_id: int, token: str, job: JobContext) -> None:
        interval = max(1.0, config.LOCK_TTL_SECONDS / 3)
        while True:
            await asyncio.sleep(interval)
            if not await asyncio.to_thread(locks.renew_user_sync_lock, user_id, token, config.LOCK_TTL_SECONDS):
                logger.warning("Lost the sync lock for user %s; stopping its run", user_id)
                job.abort("lock_lost")
                return

    async def process_user(self, user_id: int) -> str:
        """Run one user if still due. Returns what happened: "synced",
        "partial", "failed", "disabled", "not_due", "locked", "deferred" or
        "abandoned"."""
        try:
            token = await asyncio.to_thread(
                locks.acquire_user_sync_lock, user_id, "scheduler", config.LOCK_TTL_SECONDS
            )
        except locks.LockStoreUnavailable:
            self._tick_abort = "store_unavailable"
            return "deferred"
        if token is None:
            return "locked"

        self._held_locks[user_id] = token
        job = JobContext(user_id, self._thread_stop, self._mark_progress)
        self._jobs[user_id] = job
        renewal = asyncio.create_task(self._renew_lock(user_id, token, job))
        release = True
        try:
            try:
                user = await asyncio.to_thread(self._load_user_if_due, user_id)
            except state.StateStoreUnavailable:
                self._tick_abort = "store_unavailable"
                return "deferred"
            if user is None:
                return "not_due"
            try:
                return await asyncio.wait_for(self._run(user, job), timeout=config.USER_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                # A worker thread may still be inside its last call. It makes no
                # further one (the job is aborted), and the lock is left to
                # expire rather than released under it.
                job.abort("timeout")
                release = False
                logger.error("Auto-sync of user %s timed out in %s", user_id, job.stage)
                return await self._failed(
                    user_id, job.stage, kind="transient",
                    message=f"Timed out after {int(config.USER_TIMEOUT_SECONDS)} seconds",
                    error_code="AUTO_SYNC_TIMEOUT",
                )
        finally:
            renewal.cancel()
            self._jobs.pop(user_id, None)
            invalidate_user_clients(user_id)
            if release:
                await asyncio.to_thread(locks.release_user_sync_lock, user_id, token)
            self._held_locks.pop(user_id, None)

    async def _in_session(self, call):
        db = SessionLocal()
        try:
            return await call(db)
        finally:
            await asyncio.to_thread(db.close)

    async def _import_trades(self, trade_importer, user: User, days_back: int):
        """The trade import, with the same import-run record the manual route
        writes, so `/trades/import/status` also shows automatic imports."""
        started_at = utcnow_naive()
        try:
            result = await self._in_session(
                lambda db: trade_importer.import_trade_history(user, db, None, 1000, days_back)
            )
        except Exception as e:
            await asyncio.to_thread(self._record_import_run, user.id, started_at, "failed", None, error_text(e))
            raise
        status = result.get("status", "success") if isinstance(result, dict) else "success"
        counts = (result.get("import_results") or {}) if isinstance(result, dict) else {}
        await asyncio.to_thread(self._record_import_run, user.id, started_at, status, counts, None)
        return result

    @staticmethod
    def _record_import_run(user_id: int, started_at, status: str, counts, error) -> None:
        try:
            from services.ledger.import_runs import KIND_TRADES, record_import_run
        except Exception:
            return
        counts = counts if isinstance(counts, dict) else {}
        db = SessionLocal()
        try:
            record_import_run(
                db, user_id, KIND_TRADES, "binance_api", str(status)[:20], started_at,
                imported=counts.get("imported_new", 0), updated=counts.get("updated_existing", 0),
                skipped=counts.get("skipped_duplicates", 0), error=error,
            )
        except Exception as e:
            logger.warning("Could not record the import run of user %s: %s", user_id, type(e).__name__)
        finally:
            db.close()

    async def _run(self, user: User, job: JobContext) -> str:
        # Imported here, not at module level: these are request-layer modules
        # and a problem importing them should fail one run, not the process.
        from api.portfolio_sync import portfolio_sync_service
        from api.trade_import import trade_importer

        user_id = user.id
        previous = await asyncio.to_thread(state.read_state, user_id)
        job.stage = "connect"
        try:
            # Validates the stored key (and that it still cannot withdraw).
            # Every later call goes through the metered client this caches.
            await run_sync(self.budget.acquire, CONNECT_WEIGHT, job)
            await get_user_connection(user, force_refresh=True)

            job.stage = "portfolio_sync"
            self._mark_progress()
            await self._in_session(lambda db: portfolio_sync_service.sync_user_portfolio(user, db))

            job.stage = "trade_import"
            self._mark_progress()
            # The sync committed through `user`, which leaves it expired.
            user = await asyncio.to_thread(self._load_user, user_id)
            if user is None:
                return "not_due"
            days_back = import_days_back(previous.last_import_ok_at, time.time())
            result = await self._import_trades(trade_importer, user, days_back)
        except JobAborted as e:
            return self._aborted(user_id, job, e.reason)
        except Exception as e:
            kind = "rate_limited" if job.rate_limited else classify_error(e)
            if kind == "transient" and not isinstance(e, APIError):
                logger.exception("Auto-sync of user %s failed in %s", user_id, job.stage)
            return await self._failed(
                user_id, job.stage, kind=kind, message=error_text(e),
                error_code=getattr(e, "error_code", None) or type(e).__name__,
                previous=previous, pause_set=job.rate_limited,
            )

        failed_symbols, rate_limited = import_gaps(result)
        rate_limited = rate_limited or job.rate_limited
        incomplete = bool(failed_symbols) or rate_limited
        note = None
        if incomplete:
            note = f"Trade import left gaps: {failed_symbols} symbol(s) failed"
            if rate_limited:
                note += ", the rest were skipped because Binance rate-limited the import"
        try:
            await asyncio.to_thread(
                state.record_success, user_id, import_complete=not incomplete, partial=incomplete, note=note
            )
        except state.StateStoreUnavailable:
            self._tick_abort = "store_unavailable"
        if rate_limited:
            if not job.rate_limited:  # otherwise already paused for Binance's own Retry-After
                await asyncio.to_thread(state.pause_all, config.RATE_LIMIT_PAUSE_SECONDS, "rate_limited")
            self._tick_abort = "rate_limited"
        logger.info(
            "Auto-sync of user %s %s (%d Binance calls, weight %d)",
            user_id, "finished with gaps" if incomplete else "finished", job.calls, job.weight,
        )
        return "partial" if incomplete else "synced"

    def _aborted(self, user_id: int, job: JobContext, reason: str) -> str:
        if reason == "stopping":
            logger.info("Auto-sync of user %s abandoned in %s: shutting down", user_id, job.stage)
            return "abandoned"
        if reason in ("paused", "rate_limited", "store_unavailable"):
            self._tick_abort = reason
        logger.warning("Auto-sync of user %s stopped in %s: %s", user_id, job.stage, reason)
        return "deferred"

    async def _failed(self, user_id: int, stage: str, *, kind: str, message: str,
                      error_code: Optional[str],
                      previous: Optional[state.AutoSyncState] = None,
                      pause_set: bool = False) -> str:
        if kind == "busy":
            return "locked"
        if kind == "paused":
            self._tick_abort = "paused"
            return "deferred"
        if kind == "rate_limited":
            # Binance's doing, not the user's: nothing is counted against them.
            if not pause_set:
                await asyncio.to_thread(state.pause_all, config.RATE_LIMIT_PAUSE_SECONDS, "rate_limited")
            self._tick_abort = "rate_limited"
            logger.warning("Auto-sync of user %s deferred in %s: Binance rate limit", user_id, stage)
            return "deferred"

        if previous is None:
            previous = await asyncio.to_thread(state.read_state, user_id)
        failures = previous.consecutive_failures + 1
        auth = kind == "auth"
        try:
            new_state = await asyncio.to_thread(
                state.record_failure, user_id, error=message, error_code=error_code, stage=stage,
                auth=auth, retry_in_seconds=backoff_seconds(failures),
            )
            failures, auth_failures = new_state.consecutive_failures, new_state.auth_failures
        except state.StateStoreUnavailable:
            self._tick_abort = "store_unavailable"
            auth_failures = previous.auth_failures + (1 if auth else 0)

        disable = auth and auth_failures >= config.MAX_AUTH_FAILURES
        label = _STAGE_LABELS.get(stage, stage)
        if disable:
            text = (
                f"Automatic sync was turned off after the stored Binance API key was refused "
                f"{auth_failures} times in a row. Reconnect your Binance account, or turn "
                f"automatic sync back on once the key works again. Last error: {message}"
            )
        else:
            text = f"Automatic sync failed ({label}): {message}"
        await asyncio.to_thread(
            self._write_failure, user_id, text, disable=disable, audit=failures == 1,
            stage=stage, error_code=error_code,
        )
        logger.warning(
            "Auto-sync of user %s failed in %s (%s, %s; %d in a row)%s",
            user_id, stage, kind, error_code, failures,
            "; auto-sync switched off for this user" if disable else "",
        )
        return "disabled" if disable else "failed"

    # ---- one tick ----

    def _idle(self, reason: str) -> Dict[str, Any]:
        if reason != self._last_idle_reason:
            logger.info("Auto-sync idle: %s", reason)
            self._last_idle_reason = reason
        return {"idle": reason}

    async def _idle_reason(self) -> Optional[str]:
        """Why no Binance call may be made right now, or None."""
        flags = await asyncio.to_thread(read_control_flags)
        if flags["emergency_disabled"]:
            return "Binance access is disabled (emergency switch)"
        if flags["maintenance_mode"]:
            return "maintenance mode"
        if not flags["known"]:
            return "Redis is unavailable"
        try:
            if await asyncio.to_thread(state.pause_remaining) > 0:
                return "paused after a Binance rate-limit response"
        except state.StateStoreUnavailable:
            return "Redis is unavailable"
        return None

    async def tick(self) -> Dict[str, Any]:
        """Find the users due now and run them, a few at a time."""
        self._tick_abort = None
        if not config.ENABLED:
            return self._idle("AUTO_SYNC_ENABLED is false")
        reason = await self._idle_reason()
        if reason:
            return self._idle(reason)
        try:
            due = await asyncio.to_thread(self.select_due_users)
        except state.StateStoreUnavailable:
            return self._idle("Redis is unavailable")
        self._last_idle_reason = None
        if not due:
            return {"due": 0}

        queue = deque(due)
        outcomes: Counter = Counter()

        async def worker() -> None:
            while queue and not self._stopping() and self._tick_abort is None:
                user_id = queue.popleft()
                # A short random gap so the workers do not start in step.
                await self._sleep(random.uniform(0.05, 0.75))
                if self._stopping() or self._tick_abort is not None:
                    return
                if await self._idle_reason():
                    self._tick_abort = "paused"
                    return
                try:
                    outcome = await self.process_user(user_id)
                except JobAborted as e:
                    outcome = "abandoned" if e.reason == "stopping" else "deferred"
                except Exception:
                    logger.exception("Auto-sync of user %s raised", user_id)
                    outcome = "error"
                outcomes[outcome] += 1
                self._mark_progress()

        await asyncio.gather(*(worker() for _ in range(min(config.CONCURRENCY, len(due)))))
        summary = {"due": len(due), "not_started": len(queue), **outcomes}
        logger.info("Auto-sync tick: %s", summary)
        return summary

    # ---- the process ----

    def prepare(self) -> None:
        """Bind to the running event loop and route this process's Binance
        clients through the weight budget. `run_forever` calls it; anything
        driving `tick()` directly must call it first."""
        if self._stop is None:
            self._stop = asyncio.Event()
            if self._thread_stop.is_set():
                self._stop.set()
        binance_client.set_connection_wrapper(self._wrap_connection)

    def _install_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows event loops, or not the main thread.
                try:
                    signal.signal(sig, lambda *_: loop.call_soon_threadsafe(self.request_stop))
                except (ValueError, OSError):
                    pass

    # ---- scheduled backups ----

    _backup_task: Optional["asyncio.Task"] = None
    _backup_checked_at: float = 0.0

    def _maybe_start_backup(self) -> None:
        """Ask the backup service for its scheduled backup, at most every
        BACKUP_CHECK_SECONDS. It runs in a thread beside the sync loop, never
        blocks a tick, and skips by itself while the newest one is recent."""
        if not config.BACKUP_SCHEDULE_ENABLED or self._stopping():
            return
        if self._backup_task is not None and not self._backup_task.done():
            return
        now = time.monotonic()
        if self._backup_checked_at and now - self._backup_checked_at < config.BACKUP_CHECK_SECONDS:
            return
        self._backup_checked_at = now

        def run() -> None:
            try:
                from services.backup_service import run_scheduled_backup
                result = run_scheduled_backup()
                if not result.get("skipped"):
                    logger.info("Scheduled backup finished: %s",
                                (result.get("backup") or {}).get("backup_file", "ok"))
            except Exception as e:  # a failed backup must never stop the sync loop
                logger.error("Scheduled backup failed: %s", type(e).__name__)

        self._backup_task = asyncio.create_task(asyncio.to_thread(run))

    async def _reprice_pending(self) -> None:
        """Value again the accounts whose history is priced by daily closes
        another account's sync, import or write stored
        (services/binance/daily_closes.py). Database work only, no Binance
        call, so it runs whatever the tick decided; bounded per pass."""
        if self._stopping():
            return
        try:
            from services.binance import daily_closes

            summary = await asyncio.to_thread(daily_closes.reprice_pending)
            if summary.get("repriced") or summary.get("failed"):
                logger.info("Historic prices: other accounts repriced: %s", summary)
        except Exception as e:
            logger.warning("Historic prices: repricing pass failed (%s)", type(e).__name__)

    async def _refresh_fiat_closes(self) -> None:
        """Keep yesterday's close of every held fiat currency stored: it is
        that holding's current price (services/analytics/fiat_prices.py).
        Public candles, at most a request or two per currency per day, charged
        to the same weight budget as everything else here; skipped while the
        emergency or maintenance switch is on or Binance asked for a pause.
        Runs whether or not anyone has auto-sync switched on."""
        if self._stopping():
            return
        try:
            if await self._idle_reason():
                return
            from services.binance import daily_closes

            job = JobContext(0, self._thread_stop, self._mark_progress)
            report = await asyncio.to_thread(
                daily_closes.refresh_held_fiat_closes, lambda weight: self.budget.acquire(weight, job)
            )
            if report and report.get("stored_days"):
                logger.info("Historic prices: stored closes for held fiat: %s", report.get("assets"))
        except Exception as e:
            logger.warning("Historic prices: held-fiat refresh failed (%s)", type(e).__name__)

    async def run_forever(self, install_signals: bool = True) -> bool:
        """Tick until asked to stop. Returns True when runs had to be abandoned
        mid-flight, in which case the caller must not wait for their threads.

        `install_signals=False` is for a host process that runs other jobs on
        the same loop (worker.py): it owns SIGTERM/SIGINT and calls
        `request_stop()` itself."""
        self.prepare()
        if install_signals:
            self._install_signal_handlers(asyncio.get_running_loop())
        heartbeat = asyncio.create_task(self._heartbeat_loop())
        logger.info(
            "Auto-sync scheduler started (%s): tick %.0fs, %d at a time, weight budget %d/min, "
            "interval floor %d min",
            self.instance, config.TICK_SECONDS, config.CONCURRENCY,
            self.budget.per_minute, config.MIN_INTERVAL_MINUTES,
        )
        try:
            while not self._stopping():
                self._mark_progress()
                tick = asyncio.create_task(self.tick())
                stop_wait = asyncio.create_task(self._stop.wait())
                await asyncio.wait({tick, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
                stop_wait.cancel()
                if not tick.done():
                    # Stopping mid-tick: running users stop at their next
                    # Binance call; give them a moment to get there.
                    await asyncio.wait({tick}, timeout=config.SHUTDOWN_GRACE_SECONDS)
                    if not tick.done():
                        logger.warning(
                            "Runs still in flight %.0fs after the stop request are abandoned",
                            config.SHUTDOWN_GRACE_SECONDS,
                        )
                        self.forced_exit = True
                        tick.cancel()
                        await asyncio.wait({tick}, timeout=1.0)
                        break
                if tick.done() and not tick.cancelled() and tick.exception() is not None:
                    logger.error("Auto-sync tick failed: %r", tick.exception())
                self._maybe_start_backup()
                await self._refresh_fiat_closes()
                await self._reprice_pending()
                await self._sleep(config.TICK_SECONDS * random.uniform(0.85, 1.15))
        finally:
            heartbeat.cancel()
            binance_client.set_connection_wrapper(None)
            for user_id, token in list(self._held_locks.items()):
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(locks.release_user_sync_lock, user_id, token), timeout=1.0
                    )
                except Exception:
                    pass
        logger.info("Auto-sync scheduler stopped%s", " (runs abandoned)" if self.forced_exit else "")
        return self.forced_exit


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    scheduler = AutoSyncScheduler()
    asyncio.run(scheduler.run_forever())
    # Leave at once instead of through interpreter shutdown. After abandoned
    # runs a worker thread can still be blocked in a call that a normal exit
    # would wait for, and even a clean shutdown spends a second or more
    # unloading modules, inside the few seconds a stopping container is given.
    # Nothing is left to save: sessions are closed, locks released, and a
    # transaction still open on an abandoned thread is rolled back by the
    # database when the connection drops.
    logging.shutdown()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
