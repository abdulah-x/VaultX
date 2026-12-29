"""Deposits and withdrawals: import from Binance, manual entry, and reads.

WHAT A TRANSFER WAS (`kind`)

- 'transfer': sent to or from another wallet.
- 'p2p': bought from (deposit) or sold to (withdrawal) a person for fiat, with
  what was paid in `fiat_currency` / `fiat_amount`. Imported from Binance or
  from its exported file (`services/ledger/p2p.py`), or entered by hand.
- 'opening': what the user already had of an asset before their recorded
  history starts ("Opening balances" below).

The kind changes no quantity rule: a p2p buy and an opening balance are
deposits, a p2p sale is a withdrawal.

WHAT A STORED TRANSFER DOES (the rule itself is in
`services/analytics/valuation.py`, "Transfers"). A COMPLETED transfer of
anything but a USD stablecoin is an event in the same time-ordered replay as
the trades:

- a deposit is acquired at its USD value at the time (`usd_value`; quantity
  whose value is unknown carries no cost and a later sale of it has unknown
  P&L, never a profit against zero);
- a withdrawal removes `amount + fee` at average cost and realizes nothing.
  `amount` is what was sent on; `fee` is charged on top of it, in the same
  asset (Binance's `amount` / `transactionFee`). A fee recorded on a deposit
  was paid before it arrived and moves nothing.

So every write here (manual create / edit / delete, and a Binance import that
stored or changed something) replays the ledger: `Trade.realized_pnl_usd` is
rewritten, the holdings of a ledger-mode account are rebuilt
(`services/ledger/holdings.py`), and the user's cached results are dropped.
The replayed P&L (`api/advanced_pnl.py`), invested capital and the growth rate
(`services/analytics/irr.py`) read the same transfers. For an exchange-mode
account the holdings stay what the balance sync wrote: a sync prices a balance
increase at the market price of the moment it runs
(`portfolio_sync.balance_figures`), not at the deposit's value.
The tax export (`api/exports.py`) still reads transfers live from Binance.

Binance. `GET /sapi/v1/capital/deposit/hisrec` and
`GET /sapi/v1/capital/withdraw/history` only answer for a span under 90 days,
so a range is fetched in 89-day windows, each paged by offset, the way
`api/exports.py` does it. Neither endpoint exists on the spot testnet. Rows are
upserted on (user, source, direction, external id), so importing an overlapping
range again only refreshes status, completion time and tx id. P2P orders come
from a third history with rules of its own (`services/ledger/p2p.py`) and go
through the same upsert.

Times are naive UTC. `occurred_at` is when the transfer was created (deposit
insertTime, withdrawal applyTime); `completed_at` is Binance's completeTime
when it reports one. `usd_value` is `amount` at the asset's stored USD price
nearest `occurred_at` (within 48 hours, the rule realized P&L uses for quote
assets), or NULL when no such price is stored. A later import fills in a
value that was NULL; it replaces one only when Binance corrected the amount or
the time it belongs to.

Opening balances. At most one per user and asset (`external_id` is
'opening:<ASSET>', so the unique key says so too). With a date it stays where
the user put it, never after their first record. Without one it is placed one
second before the first recorded trade or transfer, or now when there is none,
and follows: `settle_opening_dates` runs inside every replay that rewrites
realized P&L (`api.trade_import.recompute_realized_pnl`, which every write to
the history ends in) and moves it back when older history has arrived.
`source_status` tells the cases apart (`OPENING_AUTO`, `OPENING_AUTO_VALUED`,
NULL for a date the user gave).

Blocking functions say so; call them from a worker thread or `run_sync`.
"""
import hashlib
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from core.errors import APIError, NotFoundError, ValidationError
from database.models import Asset, Trade, Transfer
from services.analytics.symbols import USD_QUOTE_ASSETS
from services.ledger.import_runs import KIND_P2P, KIND_TRANSFERS, last_import_run, record_import_run

if TYPE_CHECKING:
    from services.ledger.holdings import LedgerReplay

logger = logging.getLogger(__name__)

SOURCE_BINANCE = "binance"
SOURCE_MANUAL = "manual"
# P2P orders, from the API and from Binance's exported file alike, so an order
# in both is one row. A row that only a file has reported carries this prefix in
# `source_status`; it goes when Binance itself reports the order.
SOURCE_P2P = "binance_p2p"
FILE_STATUS_PREFIX = "file:"
DEPOSIT = "deposit"
WITHDRAWAL = "withdrawal"
DIRECTIONS = (DEPOSIT, WITHDRAWAL)
KIND_TRANSFER = "transfer"
KIND_P2P_ORDER = "p2p"
KIND_OPENING = "opening"
STATUSES = ("completed", "pending", "failed", "cancelled", "rejected")

# Binance refuses a span of 90 days or more.
TRANSFER_WINDOW_DAYS = 89
TRANSFER_PAGE_LIMIT = 1000
# First import started by a portfolio sync, and the widest explicit import.
SYNC_INITIAL_DAYS = int(os.getenv("TRANSFERS_SYNC_INITIAL_DAYS", "365"))
MAX_IMPORT_DAYS = 1825
# A later sync re-reads this much before the previous import, to pick up
# transfers that were still pending then.
SYNC_OVERLAP = timedelta(days=7)

ZERO = Decimal("0")
QUANTUM = Decimal("0.00000001")
MAX_AMOUNT = Decimal("1000000000000") - QUANTUM  # DECIMAL(20, 8)
MAX_FIAT_AMOUNT = Decimal("10000000000000000") - QUANTUM  # DECIMAL(24, 8)
MAX_NOTES_LENGTH = 2000
MAX_MANUAL_TRANSFERS = int(os.getenv("LEDGER_MAX_MANUAL_TRANSFERS", "20000"))

_ASSET_RE = re.compile(r"^[A-Z0-9]{1,15}$")
FIAT_RE = re.compile(r"^[A-Z]{3,10}$")

# `source_status` of an opening balance VaultX dated itself: valued from the
# stored prices (and valued again when it moves), or at the user's own value.
OPENING_AUTO = "auto_date"
OPENING_AUTO_VALUED = "auto_date_own_value"
_BEFORE_FIRST_RECORD = timedelta(seconds=1)

# Binance deposit status codes: 0 pending, 6 credited but cannot withdraw,
# 7 wrong deposit, 8 waiting for user confirmation, 1 success, 2 rejected.
_DEPOSIT_STATUS = {0: "pending", 6: "completed", 7: "failed", 8: "pending", 1: "completed", 2: "rejected"}
# Withdraw status 0 email sent, 1 cancelled, 2 awaiting approval, 3 rejected,
# 4 processing, 5 failure, 6 completed.
_WITHDRAW_STATUS = {0: "pending", 1: "cancelled", 2: "pending", 3: "rejected", 4: "pending", 5: "failed", 6: "completed"}


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def _ms(moment: datetime) -> int:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def _binance_time(value: Any) -> Optional[datetime]:
    """Binance sends epoch ms on most fields and 'YYYY-MM-DD HH:MM:SS' (UTC) on
    a few (withdrawal applyTime / completeTime). Naive UTC, or None."""
    if isinstance(value, bool) or value in (None, "", 0, "0"):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).replace(tzinfo=None)
        text = str(value).strip()
        if text.isdigit():
            return datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc).replace(tzinfo=None)
        return _naive_utc(datetime.fromisoformat(text.replace(" ", "T", 1).replace("Z", "+00:00")))
    except (ValueError, OverflowError, OSError):
        return None


def _amount(value: Any, maximum: Decimal = MAX_AMOUNT) -> Optional[Decimal]:
    """A non-negative amount of at most `maximum` (DECIMAL(20, 8)), or None."""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not number.is_finite() or number < 0 or number > maximum:
        return None
    return number.quantize(QUANTUM)


def _text(value: Any, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127).strip()
    return text[:limit] or None


# ── Binance: fetch ──────────────────────────────────────────────────────────

def _windows(start: datetime, end: datetime, days: int):
    window_start = start
    while window_start < end:
        window_end = min(window_start + timedelta(days=days), end)
        yield window_start, window_end
        window_start = window_end


def fetch_paged(method: Callable, list_key: str, start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """Every record `method` reports with start <= time < end. Blocking.

    `method` is `client.get_deposit_history` or `client.get_withdraw_history`.
    """
    records: List[Dict[str, Any]] = []
    for window_start, window_end in _windows(start, end, TRANSFER_WINDOW_DAYS):
        offset = 0
        while True:
            page = method(
                startTime=_ms(window_start),
                # endTime is inclusive on Binance; windows must not overlap.
                endTime=_ms(window_end) - 1,
                offset=offset,
                limit=TRANSFER_PAGE_LIMIT,
            ) or []
            if not isinstance(page, list):
                page = page.get(list_key, [])
            records.extend(page)
            if len(page) < TRANSFER_PAGE_LIMIT:
                break
            offset += len(page)
    return records


def _fallback_id(*parts: Any) -> str:
    return "h:" + hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8", "replace")).hexdigest()[:40]


def deposit_record(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One deposit/hisrec row as Transfer columns (asset still a symbol), or
    None when it lacks what a transfer needs (coin, amount, time)."""
    coin = _text(raw.get("coin"), 20)
    amount = _amount(raw.get("amount"))
    occurred_at = _binance_time(raw.get("insertTime"))
    if not coin or amount is None or amount <= 0 or occurred_at is None:
        return None
    tx_id = _text(raw.get("txId"), 255)
    external_id = _text(raw.get("id"), 150) or (tx_id[:150] if tx_id else None) or _fallback_id(
        coin, amount, raw.get("insertTime")
    )
    status_code = raw.get("status")
    status = _DEPOSIT_STATUS.get(status_code, "pending") if isinstance(status_code, int) else "pending"
    completed_at = _binance_time(raw.get("completeTime"))
    if completed_at is None and status == "completed":
        completed_at = occurred_at
    return {
        "asset": coin.upper(), "direction": DEPOSIT, "amount": amount, "fee": ZERO,
        "network": _text(raw.get("network"), 50), "tx_id": tx_id,
        "status": status, "source_status": _text(status_code, 20),
        "occurred_at": occurred_at, "completed_at": completed_at,
        "source": SOURCE_BINANCE, "external_id": external_id,
    }


def withdrawal_record(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One withdraw/history row as Transfer columns, or None when unusable."""
    coin = _text(raw.get("coin"), 20)
    amount = _amount(raw.get("amount"))
    occurred_at = _binance_time(raw.get("applyTime"))
    if not coin or amount is None or amount <= 0 or occurred_at is None:
        return None
    tx_id = _text(raw.get("txId"), 255)
    external_id = _text(raw.get("id"), 150) or (tx_id[:150] if tx_id else None) or _fallback_id(
        coin, amount, raw.get("applyTime")
    )
    status_code = raw.get("status")
    status = _WITHDRAW_STATUS.get(status_code, "pending") if isinstance(status_code, int) else "pending"
    return {
        "asset": coin.upper(), "direction": WITHDRAWAL, "amount": amount,
        "fee": _amount(raw.get("transactionFee")) or ZERO,
        "network": _text(raw.get("network"), 50), "tx_id": tx_id,
        "status": status, "source_status": _text(status_code, 20),
        "occurred_at": occurred_at, "completed_at": _binance_time(raw.get("completeTime")),
        "source": SOURCE_BINANCE, "external_id": external_id,
    }


# ── Store ───────────────────────────────────────────────────────────────────

def _usd_values(db: Session, records: List[Dict[str, Any]]) -> None:
    """Set `usd_value` on each record from the stored price history."""
    from api.trade_import import history_usd_rate

    usd_rate = history_usd_rate(db)
    usd_rate.preload((r["asset"], r["occurred_at"]) for r in records)
    for record in records:
        price = usd_rate(record["asset"], record["occurred_at"])
        value = record["amount"] * price if price is not None else None
        record["usd_value"] = value.quantize(QUANTUM) if value is not None and value <= MAX_AMOUNT else None


# What Binance can change about a record it already reported.
_REFRESHED = ("status", "source_status", "completed_at", "tx_id", "network", "amount", "fee")
# An order that a file reported first takes these from Binance too.
_REFRESHED_P2P = _REFRESHED + ("occurred_at", "fiat_currency", "fiat_amount")


def _check_file_assets(new_assets: List[str]) -> None:
    from services.ledger.trades import MAX_NEW_ASSETS_PER_REQUEST

    if len(new_assets) > MAX_NEW_ASSETS_PER_REQUEST:
        raise ValidationError(
            f"This file names {len(new_assets)} assets VaultX has never seen; at most "
            f"{MAX_NEW_ASSETS_PER_REQUEST} can be added at once. Check the asset symbols.",
            {"new_assets": new_assets[:50], "limit": MAX_NEW_ASSETS_PER_REQUEST},
        )


def _check_file_rows(db: Session, user_id: int, adding: int) -> None:
    stored = (
        db.query(func.count(Transfer.id))
        .filter(Transfer.user_id == user_id, Transfer.source == SOURCE_P2P,
                Transfer.source_status.startswith(FILE_STATUS_PREFIX)).scalar()
    )
    if stored + adding > MAX_MANUAL_TRANSFERS:
        raise ValidationError(
            f"An account can hold at most {MAX_MANUAL_TRANSFERS} P2P orders from files "
            f"({stored} stored, {adding} more requested).",
            {"limit": MAX_MANUAL_TRANSFERS, "stored": stored},
        )


def store_binance_transfers(db: Session, user_id: int, records: List[Dict[str, Any]],
                            replay: Optional["LedgerReplay"] = None, *,
                            from_file: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    """Upsert records built by `deposit_record`, `withdrawal_record` or
    `services/ledger/p2p.py`. Blocking; commits.

    `from_file`: the records come from a file the user uploaded. Such a record
    never changes an order Binance itself reported, and a ledger-mode account
    stays one: its holdings are rebuilt, and `holdings` in the result says what
    happened to them. `dry_run` writes nothing and returns what would be.

    Returns {"imported", "updated", "unchanged"}. A stored row is updated only
    when something Binance can change has changed. When anything was stored or
    changed, the realized P&L of the user's trades is recomputed in the same
    transaction. Holdings are never rebuilt for an API import: an account that imports from
    an exchange follows its balances in quantity; their cost basis follows the
    history (`holdings.apply_history_cost_basis`). `replay`, when given, is
    filled in for `holdings.publish_change`, which the caller owes the user
    when anything was stored or changed.
    """
    from api.portfolio_sync import get_or_create_asset
    from api.trade_import import recompute_realized_pnl
    from services.ledger.holdings import (
        apply_history_cost_basis, apply_trade_list_change, holdings_mode, take_ledger_lock,
    )

    counts: Dict[str, Any] = {"imported": 0, "updated": 0, "unchanged": 0}
    # The same record twice in one batch (overlapping pages): the last wins.
    unique: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for record in records:
        unique[(record["source"], record["direction"], record["external_id"])] = record
    records = list(unique.values())
    if not records:
        return counts
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id) if from_file else None
        if mode is not None:
            counts["holdings"] = _holdings_note(mode.describe(False))
        _usd_values(db, records)
        asset_ids = dict(
            db.query(Asset.symbol, Asset.id).filter(Asset.symbol.in_({r["asset"] for r in records})).all()
        )
        if from_file:
            _check_file_assets(sorted({r["asset"] for r in records} - set(asset_ids)))
        for record in records:
            if record["asset"] not in asset_ids:
                asset_ids[record["asset"]] = get_or_create_asset(db, record["asset"]).id

        external_ids = sorted({r["external_id"] for r in records})
        stored: Dict[Tuple[str, str, str], Any] = {}
        for start in range(0, len(external_ids), 5000):
            for row in (
                db.query(Transfer)
                .filter(Transfer.user_id == user_id, Transfer.source.in_({r["source"] for r in records}),
                        Transfer.external_id.in_(external_ids[start:start + 5000]))
                .all()
            ):
                stored[(row.source, row.direction, row.external_id)] = row

        now = utcnow_naive()
        new_rows = []
        for record in records:
            row = stored.get((record["source"], record["direction"], record["external_id"]))
            if row is None:
                values = {k: v for k, v in record.items() if k != "asset"}
                new_rows.append({
                    "kind": KIND_TRANSFER, "fiat_currency": None, "fiat_amount": None, **values,
                    "user_id": user_id, "asset_id": asset_ids[record["asset"]],
                    "notes": None, "created_at": now, "updated_at": now,
                })
                continue
            if from_file and not (row.source_status or "").startswith(FILE_STATUS_PREFIX):
                counts["unchanged"] += 1  # Binance reported it: the file has nothing to add
                continue
            changed = set()
            for name in _REFRESHED_P2P if row.source == SOURCE_P2P else _REFRESHED:
                if getattr(row, name) != record[name]:
                    setattr(row, name, record[name])
                    changed.add(name)
            if record["usd_value"] is not None and record["usd_value"] != row.usd_value and (
                row.usd_value is None or changed & {"amount", "occurred_at"}
            ):
                row.usd_value = record["usd_value"]
                changed.add("usd_value")
            counts["updated" if changed else "unchanged"] += 1

        if from_file and new_rows:
            _check_file_rows(db, user_id, len(new_rows))
        if dry_run:
            db.rollback()
            counts["imported"] = len(new_rows)
            if mode is not None:
                counts["holdings"]["would_update"] = bool(mode.ledger and (new_rows or counts["updated"]))
            return counts
        if new_rows:
            table = Transfer.__table__
            # Two imports can both see "not stored"; the unique key decides.
            statement = (
                pg_insert(table)
                .on_conflict_do_nothing(constraint="uq_transfers_user_source_direction_external_id")
                .returning(table.c.id)
            )
            inserted = 0
            for start in range(0, len(new_rows), 1000):
                inserted += len(db.execute(statement, new_rows[start:start + 1000]).all())
            counts["imported"] = inserted
            counts["unchanged"] += len(new_rows) - inserted
        if counts["imported"] or counts["updated"]:
            db.flush()
            if mode is not None:
                counts["holdings"] = _holdings_note(apply_trade_list_change(db, user_id, mode, replay))
            else:
                positions: Dict[str, List[Any]] = {}
                if replay is not None:
                    replay.begin(user_id)
                recompute_realized_pnl(db, user_id, positions=positions)
                apply_history_cost_basis(db, user_id, positions)
                if replay is not None:
                    replay.positions = positions
        db.commit()
        return counts
    except Exception:
        db.rollback()
        raise


def incremental_start(db: Session, user_id: int, now: datetime, kind: str, source: str,
                      first_days: int, furthest_days: int) -> datetime:
    """Where the next read of one Binance history starts. Blocking.

    The first time: `first_days` back. Afterwards: a little before the last
    successful run of this `kind`, or the oldest record still pending if that is
    earlier (never more than `furthest_days` back).
    """
    last = last_import_run(db, user_id, kind, statuses=("success",), source=source)
    if last is None:
        return now - timedelta(days=first_days)
    # Reads from where the last successful run STARTED: anything created while
    # it was running is still covered.
    start = datetime.fromisoformat(last["started_at"].rstrip("Z")) - SYNC_OVERLAP
    oldest_pending = (
        db.query(func.min(Transfer.occurred_at))
        .filter(Transfer.user_id == user_id, Transfer.source == source, Transfer.status == "pending")
        .scalar()
    )
    if oldest_pending is not None:
        start = min(start, oldest_pending)
    return max(start, now - timedelta(days=furthest_days))


def sync_window_start(db: Session, user_id: int, now: datetime) -> datetime:
    """Where a sync-triggered import of deposits and withdrawals starts reading. Blocking."""
    return incremental_start(db, user_id, now, KIND_TRANSFERS, SOURCE_BINANCE,
                             SYNC_INITIAL_DAYS, TRANSFER_WINDOW_DAYS)


async def import_binance_transfers(db: Session, user_id: int, connection,
                                   start: Optional[datetime] = None,
                                   end: Optional[datetime] = None) -> Dict[str, Any]:
    """Fetch the user's deposits, withdrawals and P2P orders from Binance and store them.

    `connection` is the caller's `BinanceConnection` (services.binance.client).
    Never raises for a Binance or storage failure: the result's `status` is
    "success", "partial" (some of the three histories failed), "failed" or
    "unavailable" (testnet), with the reason in `unavailable`. With no `start`
    the range is chosen by `sync_window_start`. The P2P range is chosen apart
    (`p2p.window_start`: at least what has not been read yet, at most what
    Binance keeps). Releases the session's connection before calling Binance.
    Records one import run for deposits and withdrawals and one for P2P orders,
    so that a failure of one never moves the other's window. Drops the user's
    cached results when anything was stored or changed (it moves cost basis).
    """
    from fastapi.concurrency import run_in_threadpool
    from services.binance import daily_closes
    from services.binance.client import release_db, run_sync
    from services.ledger import p2p
    from services.ledger.holdings import LedgerReplay, publish_change

    started_at = utcnow_naive()
    end = _naive_utc(end) or started_at
    result: Dict[str, Any] = {
        "status": "success", "imported": 0, "updated": 0, "unchanged": 0,
        "deposits_found": 0, "withdrawals_found": 0, "p2p_found": 0, "skipped_records": 0, "unavailable": [],
    }
    if getattr(connection, "testnet", False):
        # The wallet endpoints do not exist on the spot testnet.
        result.update(status="unavailable", unavailable=["not_available_on_testnet"])
        return result

    # Each part is stored, and its run recorded, on its own. "answered": Binance
    # gave at least some of it; "missing": what could not be read.
    wallet: Dict[str, Any] = {"kind": KIND_TRANSFERS, "source": SOURCE_BINANCE,
                              "records": [], "missing": [], "answered": False}
    orders: Dict[str, Any] = {"kind": KIND_P2P, "source": SOURCE_P2P,
                              "records": [], "missing": [], "answered": False}
    parts = (wallet, orders)

    def collect(part: Dict[str, Any], name: str, raw: List[Any], convert: Callable) -> None:
        part["answered"] = True
        result[f"{name}_found"] = len(raw)
        for item in raw:
            record = convert(item) if isinstance(item, dict) else None
            if record is None:
                result["skipped_records"] += 1
            else:
                part["records"].append(record)

    price_report: Dict[str, Any] = {}
    try:
        p2p_start = await run_in_threadpool(p2p.window_start, db, user_id, started_at, _naive_utc(start))
        if start is None:
            start = await run_in_threadpool(sync_window_start, db, user_id, started_at)
        start = _naive_utc(start)
        result["range"] = {"start": start.isoformat() + "Z", "end": end.isoformat() + "Z"}
        result["p2p_range"] = {"start": p2p_start.isoformat() + "Z", "end": end.isoformat() + "Z"}
        release_db(db)

        client = connection.client
        for name, method_name, list_key, convert in (
            ("deposits", "get_deposit_history", "depositList", deposit_record),
            ("withdrawals", "get_withdraw_history", "withdrawList", withdrawal_record),
        ):
            try:
                raw = await run_sync(fetch_paged, getattr(client, method_name), list_key, start, end)
            except Exception as e:
                logger.warning("Transfer import: %s unavailable for user %s (%s)", name, user_id, type(e).__name__)
                wallet["missing"].append(name)
                continue
            collect(wallet, name, raw, convert)
        try:
            raw, complete = await run_sync(p2p.fetch_orders, client, p2p_start, end)
            collect(orders, "p2p", raw, p2p.api_record)
        except Exception as e:
            logger.warning("Transfer import: p2p unavailable for user %s (%s)", user_id, type(e).__name__)
            complete = False
        if not complete:
            orders["missing"].append("p2p")

        if any(part["answered"] for part in parts):
            # A transfer's USD value is the asset's price on the day. Those
            # daily closes are fetched (public candles, best effort) before the
            # records are stored, so `usd_value` and the cost basis that follows
            # from a deposit are set from them.
            price_report = await daily_closes.ensure_user_closes_async(
                user_id, [(r["asset"], r["occurred_at"]) for part in parts for r in part["records"]], client
            )
            result["historic_prices"] = price_report
    except Exception as e:
        logger.error("Transfer import failed for user %s: %s: %s", user_id, type(e).__name__, e)
        for part in parts:
            part["answered"] = False
            part["missing"] = part["missing"] or ["storage"]

    replay = LedgerReplay()
    for part in parts:
        counts = {"imported": 0, "updated": 0, "unchanged": 0}
        part["status"] = "partial" if part["missing"] else "success"
        if not part["answered"]:
            part["status"] = "failed"
        else:
            try:
                counts = await run_in_threadpool(store_binance_transfers, db, user_id, part["records"], replay)
            except Exception as e:
                logger.error("Transfer import: storing %s failed for user %s: %s",
                             part["kind"], user_id, type(e).__name__)
                part["status"] = "failed"
                part["missing"] = part["missing"] or ["p2p" if part is orders else "storage"]
        for name, count in counts.items():
            result[name] += count
        result["unavailable"] += [name for name in part["missing"] if name not in result["unavailable"]]
        await run_in_threadpool(
            record_import_run, db, user_id, part["kind"], part["source"], part["status"], started_at,
            imported=counts["imported"], updated=counts["updated"], skipped=counts["unchanged"],
            error=", ".join(part["missing"]) or None,
        )

    if result["imported"] or result["updated"]:
        await run_in_threadpool(publish_change, user_id, replay)
    elif price_report.get("stored_days"):
        # Nothing new, but prices that were missing have arrived.
        try:
            await run_in_threadpool(daily_closes.reprice_user, user_id)
        except Exception as e:
            logger.warning("Transfer import: repricing user %s failed (%s)", user_id, type(e).__name__)

    statuses = {part["status"] for part in parts}
    result["status"] = statuses.pop() if len(statuses) == 1 else "partial"
    return result


# ── Reads ───────────────────────────────────────────────────────────────────

def _iso(moment: Optional[datetime]) -> Optional[str]:
    return moment.isoformat() + "Z" if moment is not None else None


def _from_file(transfer: Transfer) -> bool:
    return transfer.source == SOURCE_P2P and (transfer.source_status or "").startswith(FILE_STATUS_PREFIX)


def _payload(transfer: Transfer, asset_symbol: str) -> Dict[str, Any]:
    return {
        "id": transfer.id,
        "asset": asset_symbol,
        "direction": transfer.direction,
        "kind": transfer.kind,
        "amount": transfer.amount,
        "fiat_currency": transfer.fiat_currency,
        "fiat_amount": transfer.fiat_amount,
        "fee": transfer.fee,
        "fee_asset": asset_symbol if transfer.fee else None,
        "network": transfer.network,
        "tx_id": transfer.tx_id,
        "status": transfer.status,
        "source_status": transfer.source_status,
        "occurred_at": _iso(transfer.occurred_at),
        "completed_at": _iso(transfer.completed_at),
        "source": transfer.source,
        "external_id": transfer.external_id,
        "usd_value": transfer.usd_value,
        "notes": transfer.notes,
        # Through /transfers/manual/{id}. An opening balance has a route of its own.
        "editable": transfer.source == SOURCE_MANUAL and transfer.kind != KIND_OPENING,
        "deletable": transfer.source == SOURCE_MANUAL or _from_file(transfer),
    }


def _filtered(db: Session, user_id: int, *, start=None, end=None, direction=None, statuses=None,
              asset=None, source=None, kind=None):
    query = (
        db.query(Transfer, Asset.symbol)
        .join(Asset, Transfer.asset_id == Asset.id)
        .filter(Transfer.user_id == user_id)
    )
    if start is not None:
        query = query.filter(Transfer.occurred_at >= _naive_utc(start))
    if end is not None:
        query = query.filter(Transfer.occurred_at < _naive_utc(end))
    if direction:
        query = query.filter(Transfer.direction == direction)
    if statuses:
        query = query.filter(Transfer.status.in_(tuple(statuses)))
    if asset:
        query = query.filter(Asset.symbol == asset)
    if source:
        query = query.filter(Transfer.source == source)
    if kind:
        query = query.filter(Transfer.kind == kind)
    return query


def load_transfers(db: Session, user_id: int, start: Optional[datetime] = None,
                   end: Optional[datetime] = None, *, direction: Optional[str] = None,
                   statuses: Optional[Tuple[str, ...]] = ("completed",),
                   asset: Optional[str] = None, source: Optional[str] = None) -> List[Dict[str, Any]]:
    """The user's stored transfers with start <= occurred_at < end, oldest first.

    The read for anything that wants transfers as full records (the analytics
    use the lighter `valuation.load_transfer_events`). Each item is a dict: id, asset (symbol), direction ('deposit' |
    'withdrawal'), kind ('transfer' | 'p2p' | 'opening'), amount and fee
    (Decimal, in the asset), fee_asset, fiat_currency and fiat_amount (what a
    p2p order was paid in, else None), network, tx_id, status, source_status,
    occurred_at and completed_at (ISO 8601 UTC strings with a trailing Z),
    source ('binance' | 'binance_p2p' | 'manual'), external_id, usd_value
    (Decimal or None), notes, editable, deletable.

    `statuses` defaults to completed transfers only, which is what moved a
    balance; pass None for every status. `start` / `end` may be naive (UTC) or
    aware. Blocking.
    """
    rows = (
        _filtered(db, user_id, start=start, end=end, direction=direction, statuses=statuses,
                  asset=asset, source=source)
        .order_by(Transfer.occurred_at.asc(), Transfer.id.asc())
        .all()
    )
    return [_payload(transfer, symbol) for transfer, symbol in rows]


def list_transfers(db: Session, user_id: int, page: int, page_size: int, **filters) -> Dict[str, Any]:
    """One page, newest first, plus the totals of the whole filtered set. Blocking."""
    query = _filtered(db, user_id, **filters)
    summary_rows = (
        query.with_entities(Transfer.direction, func.count(Transfer.id), func.sum(Transfer.usd_value),
                            func.count(Transfer.usd_value))
        .group_by(Transfer.direction).all()
    )
    summary = {
        direction: {"count": 0, "usd_value": ZERO, "without_usd_value": 0} for direction in DIRECTIONS
    }
    for direction, count, usd_value, valued in summary_rows:
        summary[direction] = {
            "count": count, "usd_value": usd_value or ZERO, "without_usd_value": count - valued,
        }
    total = sum(entry["count"] for entry in summary.values())
    rows = (
        query.order_by(Transfer.occurred_at.desc(), Transfer.id.desc())
        .offset((page - 1) * page_size).limit(page_size).all()
    )
    total_pages = (total + page_size - 1) // page_size
    return {
        "transfers": [_payload(transfer, symbol) for transfer, symbol in rows],
        "summary": summary,
        "pagination": {
            "total_count": total, "page": page, "page_size": page_size, "total_pages": total_pages,
            "has_next": page < total_pages, "has_previous": page > 1,
        },
    }


# ── Manual entry ────────────────────────────────────────────────────────────

def normalize_transfer(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a hand-entered transfer. Raises ValidationError naming every problem.

    Fields: asset, direction, amount, occurred_at, and optionally fee (in the
    same asset), network, tx_id, status (default completed), completed_at,
    usd_value (what the amount was worth, when the caller knows better than
    the stored price history), notes, and kind: 'transfer' (default) or 'p2p',
    which needs fiat_currency and fiat_amount (a plain transfer has neither).
    """
    from services.ledger.trades import clean_notes, parse_amount, parse_time

    errors: List[Dict[str, str]] = []

    def attempt(field, parse, *args, **kwargs):
        try:
            return parse(*args, **kwargs)
        except ValueError as e:
            errors.append({"field": field, "message": str(e)})
            return None

    def blank(value):
        return value is None or (isinstance(value, str) and not value.strip())

    asset = None if blank(raw.get("asset")) else str(raw["asset"]).strip().upper()
    if asset is None or not _ASSET_RE.match(asset):
        errors.append({"field": "asset", "message": "asset must be 1-15 letters or digits, e.g. BTC"})

    direction = None if blank(raw.get("direction")) else str(raw["direction"]).strip().lower()
    if direction not in DIRECTIONS:
        errors.append({"field": "direction", "message": "direction must be deposit or withdrawal"})

    amount = None
    if blank(raw.get("amount")):
        errors.append({"field": "amount", "message": "amount is required"})
    else:
        amount = attempt("amount", parse_amount, raw["amount"], "amount", positive=True, maximum=MAX_AMOUNT)

    fee = ZERO
    if not blank(raw.get("fee")):
        fee = attempt("fee", parse_amount, raw["fee"], "fee", positive=False, maximum=MAX_AMOUNT)

    occurred_at = None
    if blank(raw.get("occurred_at")):
        errors.append({"field": "occurred_at", "message": "occurred_at is required"})
    else:
        occurred_at = attempt("occurred_at", parse_time, raw["occurred_at"], "occurred_at")

    status = "completed" if blank(raw.get("status")) else str(raw["status"]).strip().lower()
    if status not in STATUSES:
        errors.append({"field": "status", "message": f"status must be one of: {', '.join(STATUSES)}"})

    completed_at = None
    if not blank(raw.get("completed_at")):
        completed_at = attempt("completed_at", parse_time, raw["completed_at"], "completed_at")
        if completed_at is not None and occurred_at is not None and completed_at < occurred_at:
            errors.append({"field": "completed_at", "message": "completed_at is before occurred_at"})
    elif status == "completed":
        completed_at = occurred_at

    usd_value = None
    if not blank(raw.get("usd_value")):
        usd_value = attempt("usd_value", parse_amount, raw["usd_value"], "usd_value", positive=False,
                            maximum=MAX_AMOUNT)

    kind = KIND_TRANSFER if blank(raw.get("kind")) else str(raw["kind"]).strip().lower()
    fiat_currency = None if blank(raw.get("fiat_currency")) else str(raw["fiat_currency"]).strip().upper()
    fiat_amount = None
    if kind == KIND_P2P_ORDER:
        if fiat_currency is None or not FIAT_RE.match(fiat_currency):
            errors.append({"field": "fiat_currency", "message": "a p2p order needs a fiat_currency of 3-10 letters, e.g. PKR"})
        if blank(raw.get("fiat_amount")):
            errors.append({"field": "fiat_amount", "message": "a p2p order needs the fiat_amount that was paid"})
        else:
            fiat_amount = attempt("fiat_amount", parse_amount, raw["fiat_amount"], "fiat_amount", positive=True,
                                  maximum=MAX_FIAT_AMOUNT)
    elif kind == KIND_TRANSFER:
        for field in ("fiat_currency", "fiat_amount"):
            if not blank(raw.get(field)):
                errors.append({"field": field, "message": f"{field} belongs to a p2p order; send kind=p2p with it"})
    else:
        errors.append({"field": "kind", "message": "kind must be transfer or p2p (an opening balance has its own route)"})

    notes = attempt("notes", clean_notes, raw.get("notes"))
    network = _text(raw.get("network"), 50)
    tx_id = _text(raw.get("tx_id"), 255)
    for field, value, limit in (("network", raw.get("network"), 50), ("tx_id", raw.get("tx_id"), 255)):
        if value is not None and (not isinstance(value, str) or len(value) > limit):
            errors.append({"field": field, "message": f"{field} must be text of at most {limit} characters"})

    if errors:
        raise ValidationError("The transfer is not valid.", {"errors": errors})
    return {
        "asset": asset, "direction": direction, "amount": amount, "fee": fee, "network": network,
        "tx_id": tx_id, "status": status, "occurred_at": occurred_at, "completed_at": completed_at,
        "kind": kind, "fiat_currency": fiat_currency, "fiat_amount": fiat_amount,
        "usd_value": usd_value, "usd_value_given": usd_value is not None, "notes": notes,
    }


def _apply_manual(db: Session, transfer: Transfer, data: Dict[str, Any]) -> str:
    """Copy validated fields onto a manual transfer; returns the asset symbol."""
    from api.portfolio_sync import get_or_create_asset

    asset = db.query(Asset).filter(Asset.symbol == data["asset"]).first() or get_or_create_asset(db, data["asset"])
    usd_value = data["usd_value"]
    if not data["usd_value_given"]:
        record = {"asset": data["asset"], "occurred_at": data["occurred_at"], "amount": data["amount"]}
        _usd_values(db, [record])
        usd_value = record["usd_value"]
    transfer.asset_id = asset.id
    transfer.direction = data["direction"]
    transfer.kind = data["kind"]
    transfer.fiat_currency = data["fiat_currency"]
    transfer.fiat_amount = data["fiat_amount"]
    transfer.amount = data["amount"]
    transfer.fee = data["fee"]
    transfer.network = data["network"]
    transfer.tx_id = data["tx_id"]
    transfer.status = data["status"]
    transfer.source_status = None
    transfer.occurred_at = data["occurred_at"]
    transfer.completed_at = data["completed_at"]
    transfer.usd_value = usd_value
    transfer.notes = data["notes"]
    return asset.symbol


class OpeningBalanceReadOnlyError(APIError):
    def __init__(self):
        super().__init__(
            message="An opening balance cannot be edited as a transfer. Send it to PUT /api/transfers/opening-balance.",
            status_code=409,
            error_code="OPENING_BALANCE_READ_ONLY",
        )


def _manual_transfer(db: Session, user_id: int, transfer_id: int, *, deleting: bool = False) -> Transfer:
    """The caller's transfer, locked, if it may be changed by hand. A P2P order
    that only a file reported may be deleted, not edited."""
    from services.ledger.trades import ImportedRecordReadOnlyError

    transfer = (
        db.query(Transfer).filter(Transfer.id == transfer_id, Transfer.user_id == user_id).with_for_update().first()
        if 0 < transfer_id <= 2_147_483_647 else None
    )
    if transfer is None:
        raise NotFoundError(f"Transfer with ID {transfer_id} not found")
    if transfer.source != SOURCE_MANUAL and not (deleting and _from_file(transfer)):
        raise ImportedRecordReadOnlyError("transfer")
    if transfer.kind == KIND_OPENING and not deleting:
        raise OpeningBalanceReadOnlyError()
    return transfer


class DuplicateTransferError(APIError):
    def __init__(self, existing_transfer_ids: List[int]):
        super().__init__(
            message=(
                "An identical transfer (same asset, direction, amount and time) is already "
                "recorded. Send allow_duplicate=true if this really is a separate transfer."
            ),
            status_code=409,
            error_code="DUPLICATE_TRANSFER",
            details={"existing_transfer_ids": existing_transfer_ids},
        )


def _holdings_note(description: Dict[str, Any]) -> Dict[str, Any]:
    """`HoldingsMode.describe` worded for a transfer."""
    return {**description, "reason": description["reason"].replace("this trade", "this transfer")}


def _refuse_duplicate(db: Session, user_id: int, transfer: Transfer) -> None:
    """Raise when another stored transfer of this user (from any source, so a
    deposit Binance already reported counts) has the same asset, direction,
    amount and time to the second. The caller holds the user's ledger lock."""
    second = transfer.occurred_at.replace(microsecond=0)
    query = db.query(Transfer.id).filter(
        Transfer.user_id == user_id, Transfer.asset_id == transfer.asset_id,
        Transfer.direction == transfer.direction, Transfer.amount == transfer.amount,
        Transfer.occurred_at >= second, Transfer.occurred_at < second + timedelta(seconds=1),
    )
    if transfer.id is not None:
        query = query.filter(Transfer.id != transfer.id)
    existing = [row[0] for row in query.order_by(Transfer.id).limit(20).all()]
    if existing:
        raise DuplicateTransferError(existing)


def _check_manual_ceiling(db: Session, user_id: int) -> None:
    stored = (
        db.query(func.count(Transfer.id))
        .filter(Transfer.user_id == user_id, Transfer.source == SOURCE_MANUAL).scalar()
    )
    if stored >= MAX_MANUAL_TRANSFERS:
        raise ValidationError(f"An account can hold at most {MAX_MANUAL_TRANSFERS} manual transfers.")


def create_manual_transfer(db: Session, user_id: int, data: Dict[str, Any],
                           allow_duplicate: bool = False) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Store one hand-entered transfer and replay the ledger. Blocking; commits.

    Drops the user's cached results. Returns (the transfer, what happened to
    the holdings: `HoldingsMode.describe`).
    """
    from services.ledger.holdings import (
        LedgerReplay, apply_trade_list_change, holdings_mode, publish_change, take_ledger_lock,
    )

    replay = LedgerReplay()
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id)
        _check_manual_ceiling(db, user_id)
        transfer = Transfer(user_id=user_id, source=SOURCE_MANUAL, external_id=uuid.uuid4().hex)
        symbol = _apply_manual(db, transfer, data)
        if not allow_duplicate:
            _refuse_duplicate(db, user_id, transfer)
        db.add(transfer)
        db.flush()
        payload = _payload(transfer, symbol)
        holdings = _holdings_note(apply_trade_list_change(db, user_id, mode, replay))
        db.commit()
    except Exception:
        db.rollback()
        raise
    publish_change(user_id, replay)
    return payload, holdings


def update_manual_transfer(db: Session, user_id: int, transfer_id: int, data: Dict[str, Any],
                           allow_duplicate: bool = False) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Replace every field of a manual transfer and replay the ledger. Blocking; commits."""
    from services.ledger.holdings import (
        LedgerReplay, apply_trade_list_change, holdings_mode, publish_change, take_ledger_lock,
    )

    replay = LedgerReplay()
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id)
        transfer = _manual_transfer(db, user_id, transfer_id)
        with db.no_autoflush:
            symbol = _apply_manual(db, transfer, data)
            if not allow_duplicate:
                _refuse_duplicate(db, user_id, transfer)
        db.flush()
        payload = _payload(transfer, symbol)
        holdings = _holdings_note(apply_trade_list_change(db, user_id, mode, replay))
        db.commit()
    except Exception:
        db.rollback()
        raise
    publish_change(user_id, replay)
    return payload, holdings


def delete_manual_transfer(db: Session, user_id: int, transfer_id: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Delete a manual transfer, an opening balance, or a P2P order that only a
    file reported, and replay the ledger. Blocking; commits."""
    from services.ledger.holdings import (
        LedgerReplay, apply_trade_list_change, holdings_mode, publish_change, take_ledger_lock,
    )

    replay = LedgerReplay()
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id)
        transfer = _manual_transfer(db, user_id, transfer_id, deleting=True)
        symbol = db.query(Asset.symbol).filter(Asset.id == transfer.asset_id).scalar()
        payload = _payload(transfer, symbol)
        db.delete(transfer)
        db.flush()
        holdings = _holdings_note(apply_trade_list_change(db, user_id, mode, replay))
        db.commit()
    except Exception:
        db.rollback()
        raise
    publish_change(user_id, replay)
    return payload, holdings


# ── Opening balances ────────────────────────────────────────────────────────

def _first_record_at(db: Session, user_id: int) -> Optional[datetime]:
    """When the user's recorded history starts: their first trade or transfer
    of any kind, opening balances aside."""
    moments = (
        db.query(func.min(Trade.executed_at)).filter(Trade.user_id == user_id).scalar(),
        db.query(func.min(Transfer.occurred_at))
        .filter(Transfer.user_id == user_id, Transfer.kind != KIND_OPENING).scalar(),
    )
    return min((moment for moment in moments if moment is not None), default=None)


def settle_opening_dates(db: Session, user_id: int) -> None:
    """Move the opening balances VaultX dated itself back before the first
    record, when older history has arrived since. Never moves one forward.

    Part of every replay that rewrites realized P&L; runs in that transaction
    and does not commit. One small query for a user who has none to move.
    """
    openings = (
        db.query(Transfer, Asset.symbol)
        .join(Asset, Transfer.asset_id == Asset.id)
        .filter(Transfer.user_id == user_id, Transfer.source == SOURCE_MANUAL, Transfer.kind == KIND_OPENING,
                Transfer.source_status.in_((OPENING_AUTO, OPENING_AUTO_VALUED)))
        .all()
    )
    if not openings:
        return
    first = _first_record_at(db, user_id)
    moving = [(row, symbol) for row, symbol in openings if first is not None and row.occurred_at >= first]
    if not moving:
        return
    moment = first - _BEFORE_FIRST_RECORD
    records = [{"asset": symbol, "occurred_at": moment, "amount": row.amount} for row, symbol in moving]
    _usd_values(db, records)
    for (row, _symbol), record in zip(moving, records):
        row.occurred_at = row.completed_at = moment
        if row.source_status == OPENING_AUTO:
            row.usd_value = record["usd_value"]  # the old value was the price of another day
    db.flush()


def _opening_id(asset: str) -> str:
    return f"opening:{asset}"


def normalize_opening_balance(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Validate an opening balance: asset, amount, and optionally occurred_at,
    usd_value (not for a USD stablecoin, which counts 1 USD a unit) and notes."""
    given = raw.get("occurred_at")
    dated = given is not None and str(given).strip() != ""
    data = normalize_transfer({
        "asset": raw.get("asset"), "amount": raw.get("amount"), "usd_value": raw.get("usd_value"),
        "notes": raw.get("notes"), "direction": DEPOSIT, "occurred_at": given if dated else utcnow_naive(),
    })
    if data["usd_value_given"] and data["asset"] in USD_QUOTE_ASSETS:
        message = f"{data['asset']} counts as 1 USD a unit; leave usd_value out"
        raise ValidationError("The opening balance is not valid.", {"errors": [{"field": "usd_value", "message": message}]})
    return {**data, "kind": KIND_OPENING, "dated": dated}


def set_opening_balance(db: Session, user_id: int,
                        data: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], bool]:
    """Create or replace the user's opening balance of one asset and replay the
    ledger. Blocking; commits. Returns (the transfer, what happened to the
    holdings, whether it is new)."""
    from services.ledger.holdings import (
        LedgerReplay, apply_trade_list_change, holdings_mode, publish_change, take_ledger_lock,
    )

    replay = LedgerReplay()
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id)
        first = _first_record_at(db, user_id)
        if not data["dated"]:
            moment = first - _BEFORE_FIRST_RECORD if first is not None else utcnow_naive()
            data = {**data, "occurred_at": moment, "completed_at": moment}
        elif first is not None and data["occurred_at"] > first:
            raise ValidationError(
                f"An opening balance is what you held before your first record, which is at {_iso(first)}. "
                "Choose an earlier date, or leave the date out.",
                {"first_record_at": _iso(first)},
            )
        transfer = (
            db.query(Transfer)
            .filter(Transfer.user_id == user_id, Transfer.source == SOURCE_MANUAL, Transfer.direction == DEPOSIT,
                    Transfer.external_id == _opening_id(data["asset"]))
            .with_for_update().first()
        )
        created = transfer is None
        if created:
            _check_manual_ceiling(db, user_id)
            transfer = Transfer(user_id=user_id, source=SOURCE_MANUAL, external_id=_opening_id(data["asset"]))
        with db.no_autoflush:
            symbol = _apply_manual(db, transfer, data)
            if not data["dated"]:
                transfer.source_status = OPENING_AUTO_VALUED if data["usd_value_given"] else OPENING_AUTO
        db.add(transfer)
        db.flush()
        payload = _payload(transfer, symbol)
        holdings = _holdings_note(apply_trade_list_change(db, user_id, mode, replay))
        db.commit()
    except Exception:
        db.rollback()
        raise
    publish_change(user_id, replay)
    return payload, holdings, created


def delete_opening_balance(db: Session, user_id: int, asset: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Delete the user's opening balance of `asset`, as `delete_manual_transfer` does."""
    transfer_id = (
        db.query(Transfer.id)
        .filter(Transfer.user_id == user_id, Transfer.source == SOURCE_MANUAL, Transfer.direction == DEPOSIT,
                Transfer.external_id == _opening_id(asset))
        .scalar()
    )
    if transfer_id is None:
        raise NotFoundError(f"There is no opening balance for {asset}")
    return delete_manual_transfer(db, user_id, transfer_id)
