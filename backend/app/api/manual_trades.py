"""
Manual trades and CSV import

Trades entered by hand or uploaded as CSV, for accounts that do not (or do not
only) trade on a connected Binance account. They are ordinary `trades` rows
(`import_source` 'manual' or 'csv'), so every trade, P&L and analytics endpoint
sees them like any other trade. Imported Binance trades stay read-only here;
only their notes can be edited.

Every static path below lives under /trades/..., so this router must be
registered BEFORE api/trades.py, whose `/trades/{symbol}` would otherwise
answer `GET /trades/manual` and `GET /trades/import/csv/template`.

Units, de-duplication and transaction rules: services/ledger/trades.py.
When holdings follow the trade list: services/ledger/holdings.py.
CSV layouts: services/ledger/csv_import.py.
"""
import json
import logging
import os
from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.audit import log_audit_event
from core.decimal_utils import stringify_decimals
from core.dependencies import enforce_rate_limit, get_current_active_user, get_db, require_not_guest
from core.errors import APIError, ValidationError
from database.models import User
from services.binance.client import release_db, utcnow_naive
from services.binance.daily_closes import refresh_after_write
from services.ledger import csv_import
from services.ledger import trades as ledger
from services.ledger.import_runs import KIND_TRADES, record_import_run

router = APIRouter()
logger = logging.getLogger(__name__)

# Per user, per minute. Each write replays the user's whole trade history.
TRADE_WRITES_PER_MINUTE = int(os.getenv("LEDGER_TRADE_WRITES_PER_MINUTE", "120"))
CSV_IMPORTS_PER_MINUTE = int(os.getenv("LEDGER_CSV_IMPORTS_PER_MINUTE", "10"))

MAX_PAGE = 1_000_000
# How many per-row problems / duplicates a response lists in full.
MAX_REPORTED_ROWS = 100
PREVIEW_ROWS = 20

Number = Union[str, int, float]


class ManualTradeRequest(BaseModel):
    symbol: Optional[str] = Field(None, description="Trading pair: BTCUSDT or BTC/USDT")
    base_asset: Optional[str] = Field(None, description="With quote_asset, instead of symbol")
    quote_asset: Optional[str] = None
    side: str = Field(..., description="BUY or SELL (of the base asset)")
    quantity: Number = Field(..., description="Base-asset amount; a decimal string is exact")
    price: Number = Field(..., description="Price of one base unit, in the quote asset")
    executed_at: Union[str, int] = Field(..., description="ISO 8601 (UTC unless it carries an offset) or a Unix timestamp")
    quote_quantity: Optional[Number] = Field(None, description="Total in the quote asset; defaults to quantity x price")
    fee: Optional[Number] = Field(None, description="Fee charged, in fee_asset")
    fee_asset: Optional[str] = None
    order_type: Optional[str] = Field(None, description="MARKET or LIMIT")
    notes: Optional[str] = None
    allow_duplicate: bool = Field(False, description="Record it even though an identical trade exists")


class TradeNotesRequest(BaseModel):
    notes: Optional[str] = Field(None, description="New notes; null or empty clears them")


def _limit_writes(scope: str, user_id: int, per_minute: int) -> None:
    enforce_rate_limit(scope, user_id, per_minute, 60)


def _validated(payload: ManualTradeRequest) -> ledger.TradeInput:
    trade, errors = ledger.normalize_trade(payload.model_dump(exclude={"allow_duplicate"}))
    if errors:
        raise ValidationError("The trade is not valid.", {"errors": errors})
    return trade


def _audit(db: Session, user_id: int, action: str, description: str, *, trade_id: Optional[int] = None,
           success: bool = True, error_message: Optional[str] = None) -> None:
    log_audit_event(
        db, user_id, action, description,
        entity_type="trade" if trade_id is not None else "user",
        entity_id=trade_id if trade_id is not None else user_id,
        success=success, error_message=error_message,
    )


def _describe(trade: Dict[str, Any]) -> str:
    return f"{trade['side']} {trade['quantity']} {trade['symbol']} @ {trade['price']}"


# Handlers below are plain `def` unless they read the request body themselves:
# they block on the database, so FastAPI runs them in its threadpool.
#
# A write that adds or changes trades schedules `refresh_after_write`: once the
# response is out, the daily closing prices the history needs (non-dollar quote
# assets, fee assets) are fetched from Binance's public candles and, when any
# arrived, realized P&L is derived again. The write itself never waits on that.

@router.get("/trades/manual", response_model=Dict[str, Any])
def list_manual_trades(
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(50, ge=1, le=1000),
    source: Optional[str] = Query(None, pattern="^(manual|csv)$", description="Only trades from this source"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """The caller's manual and CSV trades, newest first, with notes."""
    result = ledger.list_manual_trades(db, current_user.id, page, page_size, source)
    return stringify_decimals({"success": True, "data": result})


@router.post("/trades/manual", response_model=Dict[str, Any], status_code=201)
def create_manual_trade(
    payload: ManualTradeRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Record one trade by hand.

    `price` and `quote_quantity` are in the pair's quote asset and `fee` is in
    `fee_asset`; nothing is converted to USD on the way in. Realized P&L of the
    whole history is recomputed. `holdings` in the response says whether the
    holdings followed (accounts with no exchange connection) or were left as
    synced (see services/ledger/holdings.py). An identical trade is refused
    with 409 DUPLICATE_TRADE unless `allow_duplicate` is true.
    """
    user_id, username = current_user.id, current_user.username
    _limit_writes("ledger_trade_write", user_id, TRADE_WRITES_PER_MINUTE)
    trade = _validated(payload)
    result = ledger.create_manual_trade(db, user_id, trade, allow_duplicate=payload.allow_duplicate)
    stored = result["trade"]
    _audit(db, user_id, "manual_trade_create", f"Manual trade by '{username}': {_describe(stored)}",
           trade_id=stored["id"])
    background_tasks.add_task(refresh_after_write, user_id)
    return stringify_decimals({"success": True, **result})


@router.put("/trades/manual/{trade_id}", response_model=Dict[str, Any])
def update_manual_trade(
    trade_id: int,
    payload: ManualTradeRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Replace a manual or CSV trade (every field, as in POST).

    404 for a trade that is not the caller's, 409 IMPORTED_RECORD_READ_ONLY for
    one that came from an exchange.
    """
    user_id, username = current_user.id, current_user.username
    _limit_writes("ledger_trade_write", user_id, TRADE_WRITES_PER_MINUTE)
    trade = _validated(payload)
    result = ledger.update_manual_trade(db, user_id, trade_id, trade, allow_duplicate=payload.allow_duplicate)
    _audit(db, user_id, "manual_trade_update",
           f"Manual trade {trade_id} changed by '{username}': {_describe(result['trade'])}", trade_id=trade_id)
    background_tasks.add_task(refresh_after_write, user_id)
    return stringify_decimals({"success": True, **result})


@router.delete("/trades/manual/{trade_id}", response_model=Dict[str, Any])
def delete_manual_trade(
    trade_id: int,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Delete a manual or CSV trade; realized P&L (and ledger holdings) are re-derived."""
    user_id, username = current_user.id, current_user.username
    _limit_writes("ledger_trade_write", user_id, TRADE_WRITES_PER_MINUTE)
    result = ledger.delete_manual_trade(db, user_id, trade_id)
    _audit(db, user_id, "manual_trade_delete",
           f"Manual trade {trade_id} deleted by '{username}': {_describe(result['deleted'])}", trade_id=trade_id)
    return stringify_decimals({"success": True, **result})


# PATCH is the natural verb; PUT is accepted too because the API's CORS policy
# does not list PATCH, so a browser on another origin could not send it.
@router.api_route("/trades/{trade_id:int}/notes", methods=["PATCH", "PUT"], response_model=Dict[str, Any])
def update_trade_notes(
    trade_id: int,
    payload: TradeNotesRequest,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Set or clear the notes on any of the caller's trades, imported ones included."""
    user_id = current_user.id
    _limit_writes("ledger_trade_write", user_id, TRADE_WRITES_PER_MINUTE)
    try:
        notes = ledger.clean_notes(payload.notes)
    except ValueError as e:
        raise ValidationError(str(e))
    result = ledger.update_trade_notes(db, user_id, trade_id, notes)
    _audit(db, user_id, "trade_notes_update",
           f"Notes {'set' if notes else 'cleared'} on trade {trade_id}", trade_id=trade_id)
    return stringify_decimals({"success": True, **result})


# ── CSV import ──────────────────────────────────────────────────────────────

@router.get("/trades/import/csv/template")
def csv_template(
    format: str = Query("json", pattern="^(json|csv)$", description="json: the description; csv: the example file"),
    current_user: User = Depends(get_current_active_user),
):
    """The CSV layout POST /trades/import/csv expects: header, columns, an example and the limits."""
    if format == "csv":
        return PlainTextResponse(
            csv_import.GENERIC_EXAMPLE, media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="vaultx_trades_template.csv"'},
        )
    return {"success": True, "template": csv_import.template()}


async def _read_body(request: Request, limit: int) -> bytes:
    """The request body, refused with 413 as soon as it is known to exceed `limit`."""
    too_large = csv_import.PayloadTooLargeError(
        f"The upload is too large: at most {csv_import.MAX_CSV_BYTES} bytes of CSV can be imported at once.",
        {"max_bytes": csv_import.MAX_CSV_BYTES},
    )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    size = 0
    chunks: List[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise too_large
        chunks.append(chunk)
    return b"".join(chunks)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValidationError("The CSV must be UTF-8 text.")


def _flag(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes", "false", "0", "no", ""):
        return value.strip().lower() in ("true", "1", "yes")
    raise ValidationError(f"{name} must be true or false")


async def _csv_request(request: Request, options: Dict[str, Any]) -> Dict[str, Any]:
    """CSV text and options from either accepted body: JSON {"csv": "..."} or a
    raw text/csv body. `options` are the query parameters; a JSON body may
    carry the same options, and then they win."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type == "application/json":
        # JSON escaping can double the size of the text it carries.
        raw = await _read_body(request, csv_import.MAX_CSV_BYTES * 2 + 4096)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):  # not JSON, or nested without end
            raise ValidationError("The request body is not valid JSON.")
        if not isinstance(body, dict) or not isinstance(body.get("csv"), str):
            raise ValidationError('Send {"csv": "<the CSV text>"} or the CSV itself with Content-Type: text/csv.')
        text = body["csv"]
        if len(text.encode("utf-8", "replace")) > csv_import.MAX_CSV_BYTES:
            raise csv_import.PayloadTooLargeError(
                f"The CSV is too large: at most {csv_import.MAX_CSV_BYTES} bytes can be imported at once.",
                {"max_bytes": csv_import.MAX_CSV_BYTES},
            )
        for name in options:
            if body.get(name) is not None:
                options[name] = body[name]
    elif content_type in ("text/csv", "text/plain", "application/csv"):
        text = _decode(await _read_body(request, csv_import.MAX_CSV_BYTES))
    else:
        raise APIError(
            "Send the CSV as JSON ({\"csv\": \"...\"}) or as a raw body with Content-Type: text/csv.",
            status_code=415, error_code="UNSUPPORTED_MEDIA_TYPE",
        )

    duplicate_rows = str(options["duplicate_rows"]).strip().lower()
    if duplicate_rows not in ("skip", "keep"):
        raise ValidationError("duplicate_rows must be skip or keep")
    return {
        "text": text,
        "dry_run": _flag(options["dry_run"], "dry_run"),
        "skip_invalid": _flag(options["skip_invalid"], "skip_invalid"),
        "duplicate_rows": duplicate_rows,
        "format": str(options["format"]).strip().lower(),
    }


def _preview(trade: ledger.TradeInput) -> Dict[str, Any]:
    return {
        "row": trade.row,
        "symbol": trade.symbol,
        "base_asset": trade.base,
        "quote_asset": trade.quote,
        "side": trade.side,
        "quantity": trade.quantity,
        "price": trade.price,
        "quote_quantity": trade.quote_quantity,
        "commission": trade.commission,
        "commission_asset": trade.commission_asset,
        "executed_at": trade.executed_at.isoformat(),
        "notes": trade.notes,
        "external_id": trade.external_id,
    }


def _import_csv(db: Session, user_id: int, username: str, options: Dict[str, Any]) -> Dict[str, Any]:
    """Parse, validate and import. Blocking: runs in a worker thread."""
    started_at = utcnow_naive()
    dry_run = options["dry_run"]

    def record(status: str, **counts) -> None:
        if dry_run:
            return
        error = counts.pop("error", None)
        record_import_run(db, user_id, KIND_TRADES, ledger.CSV_SOURCE, status, started_at, error=error, **counts)
        _audit(db, user_id, "trade_csv_import",
               f"CSV trade import by '{username}': {status}, {counts.get('imported', 0)} imported, "
               f"{counts.get('skipped', 0)} duplicates skipped",
               success=status != "failed", error_message=error)

    try:
        parsed = csv_import.parse_trade_csv(options["text"], options["format"])
        errors = list(parsed.errors)
        trades: List[ledger.TradeInput] = []
        for raw in parsed.rows:
            trade, row_errors = ledger.normalize_trade(raw, row=raw["row"])
            if trade is not None:
                trades.append(trade)
            else:
                errors.extend({"row": raw["row"], **e} for e in row_errors)
        errors.sort(key=lambda e: e["row"])
        invalid_rows = len({e["row"] for e in errors})

        report: Dict[str, Any] = {
            "format": parsed.format,
            "rows_total": parsed.rows_total,
            "valid_rows": len(trades),
            "invalid_rows": invalid_rows,
            "errors": errors[:MAX_REPORTED_ROWS],
            "errors_truncated": len(errors) > MAX_REPORTED_ROWS,
        }
        blocked = bool(errors) and not options["skip_invalid"]
        if blocked or not trades:
            if dry_run:
                return {
                    "success": True, "dry_run": True, "valid": False, "would_import": 0,
                    "message": "Nothing would be imported: fix the rows listed in errors.", **report,
                }
            raise ValidationError(
                f"{invalid_rows} of {parsed.rows_total} rows are not valid; nothing was imported."
                if errors else "The CSV has no trades to import.",
                report,
            )

        result = ledger.import_trades(db, user_id, trades, ledger.CSV_SOURCE,
                                      duplicate_rows=options["duplicate_rows"], dry_run=dry_run)
    except APIError as e:
        db.rollback()
        record("failed", error=e.message)
        raise
    except Exception as e:
        db.rollback()
        record("failed", error=type(e).__name__)
        raise

    duplicates = result["duplicates"]
    count_key = "would_import" if dry_run else "imported"
    response: Dict[str, Any] = {
        "success": True,
        "dry_run": dry_run,
        "valid": not errors,
        count_key: result["new_trades"],
        **report,
        "duplicates": {
            "count": len(duplicates),
            "already_recorded": sum(1 for d in duplicates if d["reason"] == "already_recorded"),
            "repeated_in_file": sum(1 for d in duplicates if d["reason"] == "repeated_in_file"),
            "rows": duplicates[:MAX_REPORTED_ROWS],
            "rows_truncated": len(duplicates) > MAX_REPORTED_ROWS,
        },
        "duplicate_rows": options["duplicate_rows"],
        "new_assets": result["new_assets"],
        "holdings": result["holdings"],
    }
    if dry_run:
        duplicate_row_numbers = {d["row"] for d in duplicates}
        response["preview"] = [
            _preview(t) for t in trades if t.row not in duplicate_row_numbers
        ][:PREVIEW_ROWS]
    else:
        response["trade_ids"] = result["trade_ids"]
        record("partial" if errors else "success", imported=result["new_trades"], skipped=len(duplicates))
    return stringify_decimals(response)


@router.post(
    "/trades/import/csv",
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
                            "duplicate_rows": {"type": "string", "enum": ["skip", "keep"], "default": "skip"},
                            "format": {
                                "type": "string", "default": "auto",
                                "enum": ["auto", *csv_import.FORMATS],
                            },
                        },
                    }
                },
                "text/csv": {"schema": {"type": "string"}},
            },
        }
    },
)
async def import_trades_csv(
    request: Request,
    background_tasks: BackgroundTasks,
    dry_run: bool = Query(False, description="Validate and report what would be imported; write nothing"),
    skip_invalid: bool = Query(False, description="Import the valid rows even when others are not (default: all or nothing)"),
    duplicate_rows: str = Query("skip", pattern="^(skip|keep)$", description="Rows identical within the file: skip (one is kept) or keep (separate fills)"),
    format: str = Query("auto", description="auto, generic, binance_spot or binance_spot_legacy"),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Import trades from CSV text.

    Body: JSON `{"csv": "<text>", "dry_run": false, ...}` or the CSV itself with
    `Content-Type: text/csv` and the options as query parameters. Layouts and
    limits: GET /trades/import/csv/template. Binance's own spot trade-history
    export is recognised from its header.

    Every row is validated first. By default one invalid row means nothing is
    imported (422 with each row's problems); `skip_invalid=true` imports the
    rest. Trades already recorded, and rows repeated within the file, are
    skipped and listed under `duplicates`. `dry_run=true` returns the same
    report plus a preview and writes nothing.
    """
    user_id, username = current_user.id, current_user.username
    # Nothing below needs the connection the auth lookup used until the import
    # itself, which takes a fresh one.
    release_db(db)
    await run_in_threadpool(_limit_writes, "ledger_csv_import", user_id, CSV_IMPORTS_PER_MINUTE)
    options = await _csv_request(request, {
        "dry_run": dry_run, "skip_invalid": skip_invalid, "duplicate_rows": duplicate_rows, "format": format,
    })
    response = await run_in_threadpool(_import_csv, db, user_id, username, options)
    if not options["dry_run"]:
        background_tasks.add_task(refresh_after_write, user_id)
    return response
