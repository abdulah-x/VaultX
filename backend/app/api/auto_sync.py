"""
Automatic sync: the calling user's settings and the state of their runs.

The work itself is done by the scheduler process (`services/scheduler/
auto_sync.py`), not by the API. These routes only read and change what it
acts on: `users.auto_sync_enabled` and `users.sync_interval_minutes`.

    GET /api/sync/auto   settings, last and next run, last error, failure count
    PUT /api/sync/auto   turn it on or off, change the interval

It is off until the user turns it on: connecting a Binance account does not
start background syncing. Turning it on needs a connected Binance account
(409 BINANCE_NOT_CONNECTED otherwise). Guest sessions can read (they see "not connected") and are refused
every write by the guest middleware.
"""
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from core.audit import log_audit_event
from core.cache import bump_user_version
from core.dependencies import get_current_active_user, get_db, require_not_guest
from core.errors import AuthenticationError
from core.guest import is_guest_user
from database.models import User
from services.binance.client import (
    BinanceNotConnectedError,
    CredentialStoreUnavailableError,
    read_control_flags,
    user_connection_state,
    utcnow_naive,
)
from services.scheduler import config, locks, state
from services.scheduler.rules import next_run_at

router = APIRouter()
logger = logging.getLogger(__name__)


class AutoSyncUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Optional[bool] = Field(None, description="Turn automatic sync on or off")
    interval_minutes: Optional[int] = Field(
        None,
        ge=config.MIN_INTERVAL_MINUTES,
        le=config.MAX_INTERVAL_MINUTES,
        description=(
            f"Minutes between runs, {config.MIN_INTERVAL_MINUTES} to {config.MAX_INTERVAL_MINUTES}"
        ),
    )

    @model_validator(mode="after")
    def something_to_change(self):
        if self.enabled is None and self.interval_minutes is None:
            raise ValueError("Provide enabled, interval_minutes, or both")
        return self


def _iso(value: Optional[datetime]) -> Optional[str]:
    """Naive UTC datetime -> ISO 8601 with an explicit Z."""
    return value.isoformat() + "Z" if value is not None else None


def _iso_ts(epoch_seconds: Optional[float]) -> Optional[str]:
    if epoch_seconds is None:
        return None
    return _iso(datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).replace(tzinfo=None, microsecond=0))


def _stored_credentials(user) -> bool:
    """The user's own stored, readable Binance credentials (not the env account
    of single-user mode, which the scheduler does not act on)."""
    connection = user_connection_state(user)
    if connection.get("reason") == "CREDENTIAL_STORE_UNAVAILABLE":
        raise CredentialStoreUnavailableError()
    return bool(connection["credentials_stored"] and connection.get("source") == "user")


def _paused_reason() -> Optional[str]:
    flags = read_control_flags()
    if flags["emergency_disabled"]:
        return "emergency_disabled"
    if flags["maintenance_mode"]:
        return "maintenance"
    try:
        if state.pause_remaining() > 0:
            return "rate_limited"
    except state.StateStoreUnavailable:
        return None
    return None


def describe(user, connected: bool) -> Dict[str, Any]:
    """The response body for both routes. Blocking (Redis)."""
    if is_guest_user(user):
        user_state = state.AutoSyncState()
        lock_owner = None
    else:
        user_state = state.read_state(user.id)
        lock_owner = locks.user_sync_lock_owner(user.id)

    enabled = user.auto_sync_enabled is True
    active = enabled and connected
    interval = config.effective_interval_minutes(user.sync_interval_minutes)
    scheduled = next_run_at(user.id, user.last_sync_at, user.sync_interval_minutes, user_state) if active else None
    auto_disabled = not enabled and user_state.disabled_reason is not None

    return {
        "success": True,
        "auto_sync": {
            "enabled": enabled,
            "connected": connected,
            # What the scheduler acts on: switched on and an account to sync.
            "active": active,
            "interval_minutes": interval,
            "min_interval_minutes": config.MIN_INTERVAL_MINUTES,
            "max_interval_minutes": config.MAX_INTERVAL_MINUTES,
            "last_sync_at": _iso(user.last_sync_at),
            "last_sync_status": user.last_sync_status,
            "last_error": user.sync_error_message,
            # Null with `due_now` true means "at the scheduler's next tick".
            "next_run_at": _iso(scheduled.replace(microsecond=0)) if scheduled is not None else None,
            "due_now": active and (scheduled is None or scheduled <= utcnow_naive()),
            "consecutive_failures": user_state.consecutive_failures,
            "auth_failures": user_state.auth_failures,
            "max_auth_failures": config.MAX_AUTH_FAILURES,
            "auto_disabled": auto_disabled,
            "auto_disabled_reason": user_state.disabled_reason if auto_disabled else None,
            "auto_disabled_at": _iso_ts(user_state.disabled_at) if auto_disabled else None,
            "last_run": {
                "at": _iso_ts(user_state.last_attempt_at),
                "result": user_state.last_result,
                "failed_stage": user_state.last_stage,
                "error": user_state.last_error,
                "error_code": user_state.last_error_code,
                "note": user_state.last_note,
            },
            "sync_in_progress": lock_owner is not None,
            "sync_in_progress_by": lock_owner,
            "scheduler_running": state.scheduler_alive(),
            "paused": _paused_reason(),
        },
    }


@router.get("/sync/auto", response_model=Dict[str, Any])
def get_auto_sync(
    current_user: User = Depends(get_current_active_user),
):
    """Automatic sync settings and the state of the caller's runs."""
    connected = False if is_guest_user(current_user) else _stored_credentials(current_user)
    return describe(current_user, connected)


@router.put("/sync/auto", response_model=Dict[str, Any])
def update_auto_sync(
    payload: AutoSyncUpdate,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Turn automatic sync on or off and set how often it runs.

    Requires a connected Binance account. Turning it on clears earlier failures
    and any automatic switch-off, so the next run is not held back by them.
    """
    if not _stored_credentials(current_user):
        raise BinanceNotConnectedError()

    # The row is read again for the update instead of writing through the
    # object the auth dependency loaded: that one may be detached, and its
    # other columns may be stale by now.
    user = (
        db.query(User).filter(User.id == current_user.id)
        .populate_existing().with_for_update().first()
    )
    if user is None:
        raise AuthenticationError("User not found")
    if not user.encrypted_api_key or not user.encrypted_api_secret:
        db.rollback()
        raise BinanceNotConnectedError()

    changes = []
    if payload.enabled is not None and (user.auto_sync_enabled is True) != payload.enabled:
        changes.append("enabled" if payload.enabled else "disabled")
    if payload.enabled is not None:
        user.auto_sync_enabled = payload.enabled
    if payload.interval_minutes is not None:
        if user.sync_interval_minutes != payload.interval_minutes:
            changes.append(f"interval {payload.interval_minutes} min")
        user.sync_interval_minutes = payload.interval_minutes
    db.commit()
    user_id = user.id

    if payload.enabled:
        state.reset_failures(user_id)
    bump_user_version(user_id)
    if changes:
        log_audit_event(
            db, user_id, "auto_sync_settings", f"Automatic sync settings changed: {', '.join(changes)}",
            entity_type="user", entity_id=user_id,
        )
    return describe(user, True)
