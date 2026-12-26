"""
Deposits and withdrawals

Stored transfers: imported from the caller's own Binance account (also done at
the end of every portfolio sync) or entered by hand. Binance records are
read-only here; manual ones can be edited and deleted.

A completed transfer moves cost basis: a deposit is acquired at its USD value
at the time, a withdrawal leaves at average cost with no P&L (see
services/ledger/transfers.py). Every write therefore replays the ledger, and
its response says what happened to the holdings (`holdings`).
"""
import logging
import os
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.audit import log_audit_event
from core.cache import bump_user_version
from core.decimal_utils import stringify_decimals
from core.dependencies import enforce_rate_limit, get_current_active_user, get_db, require_not_guest
from core.errors import APIError, ExternalAPIError, ValidationError
from database.models import User
from services.analytics.symbols import validate_symbol
from services.binance.client import get_user_connection, release_db, utcnow_naive
from services.binance.daily_closes import refresh_after_write, reprice_pending
from services.ledger import transfers as ledger
from services.ledger.import_runs import KIND_TRANSFERS, last_import_run
from services.scheduler.locks import user_sync_guard

router = APIRouter()
logger = logging.getLogger(__name__)

TRANSFER_WRITES_PER_MINUTE = int(os.getenv("LEDGER_TRANSFER_WRITES_PER_MINUTE", "120"))
# Each import is up to two Binance calls per 89 days requested.
TRANSFER_IMPORTS_PER_MINUTE = int(os.getenv("LEDGER_TRANSFER_IMPORTS_PER_MINUTE", "6"))

MAX_PAGE = 1_000_000

Number = Union[str, int, float]


class ManualTransferRequest(BaseModel):
    asset: str = Field(..., description="Asset symbol, e.g. BTC")
    direction: str = Field(..., description="deposit or withdrawal")
    amount: Number = Field(..., description="Amount of the asset; a decimal string is exact")
    occurred_at: Union[str, int] = Field(..., description="ISO 8601 (UTC unless it carries an offset) or a Unix timestamp")
    fee: Optional[Number] = Field(
        None,
        description=(
            "Fee, in the same asset. On a withdrawal it is charged on top of amount "
            "(amount + fee left the account); on a deposit it is informational"
        ),
    )
    network: Optional[str] = None
    tx_id: Optional[str] = None
    status: Optional[str] = Field(None, description="completed (default), pending, failed, cancelled or rejected")
    completed_at: Optional[Union[str, int]] = None
    usd_value: Optional[Number] = Field(
        None,
        description=(
            "What the amount was worth in USD; defaults to the stored price around occurred_at. "
            "For a deposit this is its cost basis"
        ),
    )
    notes: Optional[str] = None
    allow_duplicate: bool = Field(
        False, description="Record it even if an identical transfer (asset, direction, amount, time) exists"
    )


def _audit(db: Session, user_id: int, action: str, description: str, transfer_id: Optional[int] = None) -> None:
    log_audit_event(
        db, user_id, action, description,
        entity_type="transfer" if transfer_id is not None else "user",
        entity_id=transfer_id if transfer_id is not None else user_id,
    )


def _describe(transfer: Dict[str, Any]) -> str:
    return f"{transfer['direction']} {transfer['amount']} {transfer['asset']}"


def _changed(user_id: int) -> None:
    """A transfer moves cost basis, realized P&L and the growth rate: drop the user's cached results."""
    try:
        bump_user_version(user_id)
    except Exception as e:
        logger.warning("Could not invalidate cached results for user %s: %s", user_id, type(e).__name__)


@router.get("/transfers", response_model=Dict[str, Any])
def list_transfers(
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(50, ge=1, le=1000),
    direction: Optional[str] = Query(None, pattern="^(deposit|withdrawal)$"),
    asset: Optional[str] = Query(None, description="Asset symbol, e.g. BTC"),
    status: Optional[str] = Query(None, pattern="^(completed|pending|failed|cancelled|rejected)$"),
    source: Optional[str] = Query(None, pattern="^(binance|manual)$"),
    start_date: Optional[date] = Query(None, description="From this date (YYYY-MM-DD, UTC)"),
    end_date: Optional[date] = Query(None, description="Up to and including this date (YYYY-MM-DD, UTC)"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """The caller's stored deposits and withdrawals, newest first.

    `summary` counts the whole filtered set per direction and totals its USD
    value; `without_usd_value` is how many of them had no known price and are
    therefore missing from that total. `last_import` is the latest Binance
    transfer import and how it ended.
    """
    if start_date and end_date and start_date > end_date:
        raise ValidationError("start_date must not be after end_date")
    result = ledger.list_transfers(
        db, current_user.id, page, page_size,
        start=datetime.combine(start_date, time.min) if start_date else None,
        end=datetime.combine(end_date, time.min) + timedelta(days=1) if end_date else None,
        direction=direction,
        statuses=(status,) if status else None,
        asset=validate_symbol(asset) if asset else None,
        source=source,
    )
    return stringify_decimals({
        "success": True,
        "data": {
            **result,
            "filters": {
                "direction": direction, "asset": asset.strip().upper() if asset else None,
                "status": status, "source": source,
                "start_date": start_date.isoformat() if start_date else None,
                "end_date": end_date.isoformat() if end_date else None,
            },
            "last_import": last_import_run(db, current_user.id, KIND_TRANSFERS),
        },
    })


@router.post("/transfers/import", response_model=Dict[str, Any])
async def import_transfers(
    background_tasks: BackgroundTasks,
    days_back: int = Query(90, ge=1, le=ledger.MAX_IMPORT_DAYS, description="Days of history to read from Binance"),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Import deposits and withdrawals from the caller's own Binance account.

    Safe to repeat: a transfer already stored is refreshed (status, completion
    time, tx id), never duplicated. 409 BINANCE_NOT_CONNECTED without a
    connected account, 409 BINANCE_TESTNET_UNSUPPORTED for a testnet key (the
    testnet has no wallet history), 502 when Binance answered for neither
    history. `status` is "partial" when only one of the two could be read.
    """
    user_id, username = current_user.id, current_user.username
    release_db(db)  # no pooled connection is held while Binance is called
    await run_in_threadpool(
        enforce_rate_limit, "ledger_transfer_import", user_id, TRANSFER_IMPORTS_PER_MINUTE, 60
    )
    # After the response: closes this import stored also price other accounts.
    background_tasks.add_task(reprice_pending)
    connection = await get_user_connection(current_user)
    end = utcnow_naive()
    # Same per-user lock as the scheduler and the manual sync/import routes;
    # raises UserSyncBusyError (409) when one of them is already running.
    async with user_sync_guard(user_id):
        result = await ledger.import_binance_transfers(
            db, user_id, connection, start=end - timedelta(days=days_back), end=end
        )

    def record():
        log_audit_event(
            db, user_id, "transfer_import",
            f"Transfer import for '{username}': {result['status']}, {result['imported']} new, {result['updated']} updated",
            entity_type="user", entity_id=user_id, success=result["status"] in ("success", "partial"),
            error_message=", ".join(result["unavailable"]) or None,
        )
        if result["imported"] or result["updated"]:
            _changed(user_id)

    await run_in_threadpool(record)
    if result["status"] == "unavailable":
        raise APIError(
            "Deposit and withdrawal history is not available on the Binance testnet.",
            status_code=409, error_code="BINANCE_TESTNET_UNSUPPORTED",
        )
    if result["status"] == "failed":
        raise ExternalAPIError(
            "Could not read deposit or withdrawal history from Binance.",
            {"unavailable": result["unavailable"]},
        )
    return stringify_decimals({"success": True, "days_back": days_back, **result})


@router.post("/transfers/manual", response_model=Dict[str, Any], status_code=201)
def create_manual_transfer(
    payload: ManualTransferRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Record a deposit or withdrawal by hand (for transfers VaultX cannot import).

    A completed deposit is acquired at `usd_value`; a completed withdrawal
    takes `amount + fee` out at average cost with no P&L. Realized P&L is
    recomputed, and for an account whose holdings come from its own ledger the
    holdings are rebuilt (`holdings` in the response says which).
    """
    user_id = current_user.id
    enforce_rate_limit("ledger_transfer_write", user_id, TRANSFER_WRITES_PER_MINUTE, 60)
    transfer, holdings = ledger.create_manual_transfer(
        db, user_id, ledger.normalize_transfer(payload.model_dump()), allow_duplicate=payload.allow_duplicate
    )
    _changed(user_id)
    _audit(db, user_id, "manual_transfer_create", f"Manual transfer: {_describe(transfer)}", transfer["id"])
    # After the response: fetch the asset's daily closes when the transfer has
    # no USD value yet, and value the history again if any arrived.
    background_tasks.add_task(refresh_after_write, user_id)
    return stringify_decimals({"success": True, "transfer": transfer, "holdings": holdings})


@router.put("/transfers/manual/{transfer_id}", response_model=Dict[str, Any])
def update_manual_transfer(
    transfer_id: int,
    payload: ManualTransferRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Replace a manual transfer (every field, as in POST). 409 for an imported one."""
    user_id = current_user.id
    enforce_rate_limit("ledger_transfer_write", user_id, TRANSFER_WRITES_PER_MINUTE, 60)
    transfer, holdings = ledger.update_manual_transfer(
        db, user_id, transfer_id, ledger.normalize_transfer(payload.model_dump()),
        allow_duplicate=payload.allow_duplicate,
    )
    _changed(user_id)
    _audit(db, user_id, "manual_transfer_update", f"Manual transfer {transfer_id} changed: {_describe(transfer)}", transfer_id)
    background_tasks.add_task(refresh_after_write, user_id)
    return stringify_decimals({"success": True, "transfer": transfer, "holdings": holdings})


@router.delete("/transfers/manual/{transfer_id}", response_model=Dict[str, Any])
def delete_manual_transfer(
    transfer_id: int,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Delete a manual transfer. 409 for an imported one."""
    user_id = current_user.id
    enforce_rate_limit("ledger_transfer_write", user_id, TRANSFER_WRITES_PER_MINUTE, 60)
    transfer, holdings = ledger.delete_manual_transfer(db, user_id, transfer_id)
    _changed(user_id)
    _audit(db, user_id, "manual_transfer_delete", f"Manual transfer {transfer_id} deleted: {_describe(transfer)}", transfer_id)
    return stringify_decimals({"success": True, "deleted": transfer, "holdings": holdings})
