"""
Deposits and withdrawals

Stored transfers: imported from the caller's own Binance account (also done at
the end of every portfolio sync) or entered by hand. Binance records are
read-only here; manual ones can be edited and deleted. `kind` says what one
was: a 'transfer' from or to another wallet, a 'p2p' order paid in fiat
(services/ledger/p2p.py; older ones come from Binance's exported file), or the
'opening' balance of an asset, which has routes of its own.

A completed transfer moves cost basis: a deposit is acquired at its USD value
at the time, a withdrawal leaves at average cost with no P&L (see
services/ledger/transfers.py). Every write therefore replays the ledger, and
its response says what happened to the holdings (`holdings`).
"""
import logging
import os
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from api.manual_trades import CSV_IMPORTS_PER_MINUTE, MAX_REPORTED_ROWS, _csv_request
from core.audit import log_audit_event
from core.decimal_utils import stringify_decimals
from core.dependencies import enforce_rate_limit, get_current_active_user, get_db, require_not_guest
from core.errors import APIError, ExternalAPIError, ValidationError
from database.models import User
from services.analytics.symbols import validate_symbol
from services.binance.client import get_user_connection, release_db, utcnow_naive
from services.binance.daily_closes import refresh_after_write, reprice_pending
from services.ledger import p2p
from services.ledger.holdings import LedgerReplay, publish_change
from services.ledger import transfers as ledger
from services.ledger.import_runs import KIND_P2P, KIND_TRANSFERS, last_import_run, record_import_run
from services.scheduler.locks import user_sync_guard

router = APIRouter()
logger = logging.getLogger(__name__)

TRANSFER_WRITES_PER_MINUTE = int(os.getenv("LEDGER_TRANSFER_WRITES_PER_MINUTE", "120"))
# Each import is up to two Binance calls per 89 days requested, and two per 30
# days of P2P orders not read yet (at most 179 days of them).
TRANSFER_IMPORTS_PER_MINUTE = int(os.getenv("LEDGER_TRANSFER_IMPORTS_PER_MINUTE", "6"))

MAX_PAGE = 1_000_000

Number = Union[str, int, float]


class ManualTransferRequest(BaseModel):
    asset: str = Field(..., description="Asset symbol, e.g. BTC")
    direction: str = Field(..., description="deposit or withdrawal")
    kind: Optional[str] = Field(None, description="transfer (default) or p2p: bought (deposit) or sold (withdrawal) for fiat")
    fiat_currency: Optional[str] = Field(None, description="p2p only, required: what it was paid in, e.g. PKR")
    fiat_amount: Optional[Number] = Field(None, description="p2p only, required: how much was paid or received")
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


class OpeningBalanceRequest(BaseModel):
    asset: str = Field(..., description="Asset symbol, e.g. USDT")
    amount: Number = Field(..., description="How much you held before your recorded history starts")
    occurred_at: Optional[Union[str, int]] = Field(
        None, description="Not after your first record; left out, it is kept just before that record",
    )
    usd_value: Optional[Number] = Field(
        None, description="What it cost in USD; not for a USD stablecoin. Defaults to the stored price at that time",
    )
    notes: Optional[str] = None


def _audit(db: Session, user_id: int, action: str, description: str, transfer_id: Optional[int] = None) -> None:
    log_audit_event(
        db, user_id, action, description,
        entity_type="transfer" if transfer_id is not None else "user",
        entity_id=transfer_id if transfer_id is not None else user_id,
    )


def _describe(transfer: Dict[str, Any]) -> str:
    return f"{transfer['direction']} {transfer['amount']} {transfer['asset']}"


@router.get("/transfers", response_model=Dict[str, Any])
def list_transfers(
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(50, ge=1, le=1000),
    direction: Optional[str] = Query(None, pattern="^(deposit|withdrawal)$"),
    asset: Optional[str] = Query(None, description="Asset symbol, e.g. BTC"),
    status: Optional[str] = Query(None, pattern="^(completed|pending|failed|cancelled|rejected)$"),
    source: Optional[str] = Query(None, pattern="^(binance|binance_p2p|manual)$"),
    kind: Optional[str] = Query(None, pattern="^(transfer|p2p|opening)$"),
    start_date: Optional[date] = Query(None, description="From this date (YYYY-MM-DD, UTC)"),
    end_date: Optional[date] = Query(None, description="Up to and including this date (YYYY-MM-DD, UTC)"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """The caller's stored deposits and withdrawals, newest first.

    `summary` counts the whole filtered set per direction and totals its USD
    value; `without_usd_value` is how many of them had no known price and are
    therefore missing from that total. `last_import` is the latest Binance
    import of deposits and withdrawals and how it ended, `last_p2p_import` the
    same for P2P orders (from Binance, or `source` "csv" for a file).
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
        kind=kind,
    )
    return stringify_decimals({
        "success": True,
        "data": {
            **result,
            "filters": {
                "direction": direction, "asset": asset.strip().upper() if asset else None,
                "status": status, "source": source, "kind": kind,
                "start_date": start_date.isoformat() if start_date else None,
                "end_date": end_date.isoformat() if end_date else None,
            },
            "last_import": last_import_run(db, current_user.id, KIND_TRANSFERS),
            "last_p2p_import": last_import_run(db, current_user.id, KIND_P2P),
        },
    })


@router.post("/transfers/import", response_model=Dict[str, Any])
async def import_transfers(
    background_tasks: BackgroundTasks,
    days_back: int = Query(90, ge=1, le=ledger.MAX_IMPORT_DAYS, description="Days of history to read from Binance"),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Import deposits, withdrawals and P2P orders from the caller's own Binance account.

    Safe to repeat: a transfer already stored is refreshed (status, completion
    time, tx id), never duplicated. 409 BINANCE_NOT_CONNECTED without a
    connected account, 409 BINANCE_TESTNET_UNSUPPORTED for a testnet key (the
    testnet has no wallet history), 502 when Binance answered for none of the
    histories. `status` is "partial" when some could not be read (`unavailable`:
    deposits, withdrawals, p2p). P2P orders are read for `days_back` too, and
    further back when they have not been read yet: Binance keeps 6 months.
    """
    user_id, username = current_user.id, current_user.username
    release_db(db)  # no pooled connection is held while Binance is called
    await run_in_threadpool(
        enforce_rate_limit, "ledger_transfer_import", user_id, TRANSFER_IMPORTS_PER_MINUTE, 60
    )
    # After the response: closes this import stored also price other accounts.
    background_tasks.add_task(reprice_pending)
    connection = await get_user_connection(current_user, patient=True)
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

    await run_in_threadpool(record)
    if result["status"] == "unavailable":
        raise APIError(
            "Deposit, withdrawal and P2P history is not available on the Binance testnet.",
            status_code=409, error_code="BINANCE_TESTNET_UNSUPPORTED",
        )
    if result["status"] == "failed":
        raise ExternalAPIError(
            "Could not read deposit, withdrawal or P2P history from Binance.",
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

    With `kind` "p2p" it is crypto bought from (deposit) or sold to
    (withdrawal) a person, and `fiat_currency` and `fiat_amount` are required.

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
    """Replace a manual transfer (every field, as in POST). 409 for an imported
    one, and for an opening balance."""
    user_id = current_user.id
    enforce_rate_limit("ledger_transfer_write", user_id, TRANSFER_WRITES_PER_MINUTE, 60)
    transfer, holdings = ledger.update_manual_transfer(
        db, user_id, transfer_id, ledger.normalize_transfer(payload.model_dump()),
        allow_duplicate=payload.allow_duplicate,
    )
    _audit(db, user_id, "manual_transfer_update", f"Manual transfer {transfer_id} changed: {_describe(transfer)}", transfer_id)
    background_tasks.add_task(refresh_after_write, user_id)
    return stringify_decimals({"success": True, "transfer": transfer, "holdings": holdings})


@router.delete("/transfers/manual/{transfer_id}", response_model=Dict[str, Any])
def delete_manual_transfer(
    transfer_id: int,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Delete a manual transfer. 409 for an imported one, except a P2P order that
    only an uploaded file reported (`deletable` in the list says which)."""
    user_id = current_user.id
    enforce_rate_limit("ledger_transfer_write", user_id, TRANSFER_WRITES_PER_MINUTE, 60)
    transfer, holdings = ledger.delete_manual_transfer(db, user_id, transfer_id)
    _audit(db, user_id, "manual_transfer_delete", f"Manual transfer {transfer_id} deleted: {_describe(transfer)}", transfer_id)
    return stringify_decimals({"success": True, "deleted": transfer, "holdings": holdings})


# ── Opening balances ────────────────────────────────────────────────────────

@router.put("/transfers/opening-balance", response_model=Dict[str, Any])
def set_opening_balance(
    payload: OpeningBalanceRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Say how much of an asset you already held before your recorded history
    starts. One per asset: sending it again replaces it.

    It counts as a deposit of kind "opening". Without `occurred_at` it is
    placed just before the first recorded trade or transfer, and stays before
    it when older history is imported later (`auto_dated`). A date after the
    first record is refused (422).
    """
    user_id = current_user.id
    enforce_rate_limit("ledger_transfer_write", user_id, TRANSFER_WRITES_PER_MINUTE, 60)
    data = ledger.normalize_opening_balance(payload.model_dump())
    transfer, holdings, created = ledger.set_opening_balance(db, user_id, data)
    _audit(db, user_id, "opening_balance_set",
           f"Opening balance: {transfer['amount']} {transfer['asset']}", transfer["id"])
    background_tasks.add_task(refresh_after_write, user_id)
    return stringify_decimals({
        "success": True, "created": created, "auto_dated": not data["dated"],
        "transfer": transfer, "holdings": holdings,
    })


@router.delete("/transfers/opening-balance", response_model=Dict[str, Any])
def delete_opening_balance(
    asset: str = Query(..., description="Asset symbol, e.g. USDT"),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Delete the opening balance of one asset. 404 when there is none."""
    user_id = current_user.id
    enforce_rate_limit("ledger_transfer_write", user_id, TRANSFER_WRITES_PER_MINUTE, 60)
    transfer, holdings = ledger.delete_opening_balance(db, user_id, validate_symbol(asset))
    _audit(db, user_id, "opening_balance_delete", f"Opening balance deleted: {_describe(transfer)}", transfer["id"])
    return stringify_decimals({"success": True, "deleted": transfer, "holdings": holdings})


# ── Binance's exported P2P order history ────────────────────────────────────

def _import_p2p_file(db: Session, user_id: int, options: Dict[str, Any]) -> Dict[str, Any]:
    """Parse, validate and store. Blocking: runs in a worker thread."""
    started_at = utcnow_naive()
    dry_run = options["dry_run"]

    def record(status: str, counts: Dict[str, Any], error: Optional[str] = None) -> None:
        if dry_run:
            return
        imported, updated = counts.get("imported", 0), counts.get("updated", 0)
        record_import_run(db, user_id, KIND_P2P, "csv", status, started_at, imported=imported, updated=updated,
                          skipped=counts.get("unchanged", 0), error=error)
        log_audit_event(
            db, user_id, "p2p_csv_import", f"P2P file import: {status}, {imported} new, {updated} updated",
            entity_type="user", entity_id=user_id, success=status != "failed", error_message=error,
        )

    replay = LedgerReplay()
    try:
        parsed = p2p.parse_file(options["text"])
        invalid_rows = len({e["row"] for e in parsed.errors})
        report: Dict[str, Any] = {
            "rows_total": parsed.rows_total,
            "valid_rows": len(parsed.rows),
            "invalid_rows": invalid_rows,
            "errors": parsed.errors[:MAX_REPORTED_ROWS],
            "errors_truncated": len(parsed.errors) > MAX_REPORTED_ROWS,
        }
        if not parsed.rows or (parsed.errors and not options["skip_invalid"]):
            if dry_run:
                return {
                    "success": True, "dry_run": True, "valid": False, "would_import": 0,
                    "message": "Nothing would be imported: fix the rows listed in errors.", **report,
                }
            raise ValidationError(
                f"{invalid_rows} of {parsed.rows_total} rows are not valid; nothing was imported.", report
            )
        counts = ledger.store_binance_transfers(db, user_id, parsed.rows, replay, from_file=True, dry_run=dry_run)
    except Exception as e:
        db.rollback()
        # The code only: a message may quote the file, which names other people.
        record("failed", {}, getattr(e, "error_code", None) or type(e).__name__)
        raise
    if not dry_run and (counts["imported"] or counts["updated"]):
        publish_change(user_id, replay)
    record("partial" if parsed.errors else "success", counts)
    return stringify_decimals({
        "success": True, "dry_run": dry_run, "valid": not parsed.errors,
        "would_import" if dry_run else "imported": counts["imported"],
        "would_update" if dry_run else "updated": counts["updated"],
        "unchanged": counts["unchanged"], **report, "holdings": counts["holdings"],
    })


@router.post(
    "/transfers/p2p/import/csv",
    response_model=Dict[str, Any],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["csv"],
                        "properties": {
                            "csv": {"type": "string", "description": "The CSV text"},
                            "dry_run": {"type": "boolean", "default": False},
                            "skip_invalid": {"type": "boolean", "default": False},
                        },
                    }
                },
                "text/csv": {"schema": {"type": "string"}},
            },
        }
    },
)
async def import_p2p_csv(
    request: Request,
    background_tasks: BackgroundTasks,
    dry_run: bool = Query(False, description="Validate and report what would be imported; write nothing"),
    skip_invalid: bool = Query(False, description="Import the valid rows even when others are not (default: all or nothing)"),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Import the P2P order history file Binance exports, for orders older than
    the 6 months its API still reports.

    Body and options as in POST /trades/import/csv: JSON `{"csv": "<text>"}` or
    the CSV itself with `Content-Type: text/csv`. Needed columns: Order Number,
    Order Type, Asset Type, Fiat Type, Total Price, Quantity, Status, Created
    Time (read as UTC). Other people's names and anything else in the file are
    not read. An order is stored once however often, and from wherever, it is
    imported; one that Binance itself reported is never changed by a file.
    """
    user_id = current_user.id
    release_db(db)
    await run_in_threadpool(enforce_rate_limit, "ledger_csv_import", user_id, CSV_IMPORTS_PER_MINUTE, 60)
    options = await _csv_request(request, {
        "dry_run": dry_run, "skip_invalid": skip_invalid, "duplicate_rows": "skip", "format": "auto",
    })
    response = await run_in_threadpool(_import_p2p_file, db, user_id, options)
    if not options["dry_run"]:
        background_tasks.add_task(refresh_after_write, user_id)
    return response
