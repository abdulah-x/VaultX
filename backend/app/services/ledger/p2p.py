"""P2P orders: crypto bought from, or sold to, a person for fiat on Binance P2P.

An order is a row of `transfers` with kind 'p2p' (`services/ledger/transfers.py`):

- BUY: a deposit of the crypto received, `fiat_amount` is what was paid;
- SELL: a withdrawal of the crypto handed over, `fiat_amount` is what came in.

`source` is 'binance_p2p' and `external_id` Binance's order number, from the
API and from the exported file alike, so an order in both is stored once. The
other person's name and the payment method are never stored or logged.

COMMISSION (an assumption). Binance documents `commission` only as "Transaction
Fee (in Crypto)", not which way it goes. Taken here: a BUY receives the order's
amount minus the commission, a SELL gives up the amount plus the commission.
So a BUY is stored with the amount that arrived and its commission in `fee`,
which on a deposit is informational; a SELL with the order's amount and its
commission in `fee`, which on a withdrawal is charged on top.

STATUS. COMPLETED is completed, anything cancelled is cancelled, and every
other state (PENDING, TRADING, BUYER_PAYED, DISTRIBUTING, IN_APPEAL) is
pending: only completed orders move a balance, and an import reads again from
the oldest order that was still pending.

THE API. `GET /sapi/v1/c2c/orderMatch/listUserOrderHistory` keeps the past 6
months, answers for at most 30 days at a time and 100 orders a page, one side
(BUY or SELL) per call. What it does with an older start is not documented, so
a read stays `P2P_MAX_DAYS` back. It does not exist on the testnet. The first
import of an account reads all of that whatever range was asked for, and later
ones at least what is new since the last successful P2P read.

THE FILE. Older orders come from the P2P order history Binance exports:

    Order Number, Order Type, Asset Type, Fiat Type, Total Price, Price,
    Quantity, Exchange rate, Couterparty, Status, Created Time

and in some versions Maker Fee and Taker Fee. This layout is written from
memory and was NOT checked against a real file. Not known either: whether
Created Time is UTC (read as UTC), and whether the fees are in the crypto (read
as the commission above; a user pays one of the two, so they are added). Header
case, spacing and punctuation do not matter; a file without the needed columns
is refused, never guessed at.
"""
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from core.errors import ValidationError
from services.ledger import csv_import
from services.ledger.import_runs import KIND_P2P
from services.ledger.transfers import (
    _ASSET_RE, _amount, _binance_time, _ms, _text, _windows,
    DEPOSIT, FIAT_RE, FILE_STATUS_PREFIX, KIND_P2P_ORDER, MAX_AMOUNT, MAX_FIAT_AMOUNT, SOURCE_P2P,
    WITHDRAWAL, ZERO, incremental_start,
)

SIDES = {"BUY": DEPOSIT, "SELL": WITHDRAWAL}

P2P_WINDOW_DAYS = 30
P2P_PAGE_ROWS = 100
# Six calendar months are at least 181 days; a couple of days inside that.
P2P_MAX_DAYS = 179
# Per side and window: 5000 orders in 30 days. Past that the read is reported
# as incomplete instead of going on without end.
P2P_MAX_PAGES = 50
_SUCCESS_CODE = "000000"


class P2PAnswerError(Exception):
    """Binance answered the P2P history request with something other than a history."""


# ── One order ───────────────────────────────────────────────────────────────

def order_status(raw: Any) -> str:
    """The stored status for Binance's own ("CANCELLED_BY_SYSTEM") or the file's ("Completed")."""
    name = re.sub(r"[^A-Z]+", "_", str(raw or "").upper()).strip("_")
    if "CANCEL" in name:
        return "cancelled"
    return "completed" if name == "COMPLETED" else "pending"


def order_record(order_number: str, side: str, asset: str, fiat: str, quantity: Decimal, total: Decimal,
                 commission: Decimal, status: Any, occurred_at: datetime, from_file: bool = False) -> Dict[str, Any]:
    """One order as Transfer columns (asset still a symbol). Raises ValueError
    when the commission of a BUY leaves nothing."""
    direction = SIDES[side]
    amount = quantity - commission if direction == DEPOSIT else quantity
    if amount <= 0:
        raise ValueError("the fee is not less than the quantity")
    stored_status = order_status(status)
    return {
        "asset": asset, "direction": direction, "kind": KIND_P2P_ORDER, "amount": amount, "fee": commission,
        "fiat_currency": fiat, "fiat_amount": total, "network": None, "tx_id": None,
        "status": stored_status,
        "source_status": _text(f"{FILE_STATUS_PREFIX if from_file else ''}{status or ''}", 20),
        "occurred_at": occurred_at,
        "completed_at": occurred_at if stored_status == "completed" else None,  # not reported
        "source": SOURCE_P2P, "external_id": order_number,
    }


# ── The API ─────────────────────────────────────────────────────────────────

def window_start(db: Session, user_id: int, now: datetime, requested: Optional[datetime] = None) -> datetime:
    """Where a P2P read starts: all Binance keeps the first time, afterwards
    what is new since the last successful P2P read; earlier when an earlier
    start was `requested`, but never further back than Binance keeps. Blocking."""
    start = incremental_start(db, user_id, now, KIND_P2P, SOURCE_P2P, P2P_MAX_DAYS, P2P_MAX_DAYS)
    if requested is not None:
        start = min(start, requested)
    return max(start, now - timedelta(days=P2P_MAX_DAYS))


def fetch_orders(client: Any, start: datetime, end: datetime) -> Tuple[List[Any], bool]:
    """(every order with start <= createTime < end, whether that is all of
    them). Blocking. Raises when Binance refuses or does not answer; incomplete
    only when a window holds more than P2P_MAX_PAGES pages."""
    orders: List[Any] = []
    complete = True
    for side in SIDES:
        for from_, to in _windows(start, end, P2P_WINDOW_DAYS):
            for page in range(1, P2P_MAX_PAGES + 1):
                answer = client.get_c2c_trade_history(
                    # The end is taken as inclusive; windows must not overlap.
                    tradeType=side, startTimestamp=_ms(from_), endTimestamp=_ms(to) - 1,
                    page=page, rows=P2P_PAGE_ROWS,
                )
                if (not isinstance(answer, dict) or answer.get("success") is False
                        or str(answer.get("code")) != _SUCCESS_CODE):
                    raise P2PAnswerError()
                rows = answer.get("data") or []
                if not isinstance(rows, list):
                    raise P2PAnswerError()
                orders.extend({"tradeType": side, **row} if isinstance(row, dict) else row for row in rows)
                if len(rows) < P2P_PAGE_ROWS:
                    break
            else:
                complete = False
    return orders, complete


def api_record(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One row of the API's answer as Transfer columns, or None when it lacks
    what an order needs."""
    order_number = _text(raw.get("orderNumber"), 150)
    side = str(raw.get("tradeType") or "").upper()
    asset = str(raw.get("asset") or "").strip().upper()
    fiat = str(raw.get("fiat") or "").strip().upper()
    quantity = _amount(raw.get("amount"))
    total = _amount(raw.get("totalPrice"), MAX_FIAT_AMOUNT)
    commission = ZERO if raw.get("commission") in (None, "") else _amount(raw["commission"])
    occurred_at = _binance_time(raw.get("createTime"))
    if (not order_number or side not in SIDES or not _ASSET_RE.match(asset) or not FIAT_RE.match(fiat)
            or not quantity or not total or commission is None or occurred_at is None):
        return None
    try:
        return order_record(order_number, side, asset, fiat, quantity, total, commission,
                            raw.get("orderStatus"), occurred_at)
    except ValueError:
        return None


# ── The exported file ───────────────────────────────────────────────────────

FILE_HEADER = (
    "Order Number,Order Type,Asset Type,Fiat Type,Total Price,Price,Quantity,"
    "Exchange rate,Couterparty,Status,Created Time"
)
# field -> the header names taken for it, as letters and digits only.
_FILE_COLUMNS = {
    "order_number": ("ordernumber", "orderno", "orderid"),
    "order_type": ("ordertype", "tradetype", "side", "type"),
    "asset": ("assettype", "asset", "crypto", "coin"),
    "fiat": ("fiattype", "fiat", "fiatcurrency"),
    "total_price": ("totalprice", "total", "totalamount", "fiatamount"),
    "quantity": ("quantity", "qty", "cryptoamount"),
    "status": ("status", "orderstatus"),
    "created_time": ("createdtime", "createtime", "createdtimeutc", "createtimeutc"),
    "maker_fee": ("makerfee",),
    "taker_fee": ("takerfee",),
}
_FILE_LOOKUP = {name: column for column, names in _FILE_COLUMNS.items() for name in names}
_OPTIONAL_COLUMNS = ("maker_fee", "taker_fee")
# Spreadsheets turn a long number into 2.04E+19; such an order has lost its id.
_ORDER_NUMBER_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def _file_columns(header: List[str]) -> Dict[str, int]:
    if len(header) > csv_import.MAX_CSV_COLUMNS:
        raise ValidationError(
            f"The CSV has {len(header)} columns; at most {csv_import.MAX_CSV_COLUMNS} are expected."
        )
    columns: Dict[str, int] = {}
    for i, cell in enumerate(header):
        column = _FILE_LOOKUP.get(re.sub(r"[^a-z0-9]", "", cell.lower()))
        if column is None:
            continue  # the counterparty, the unit price and anything unknown are not read
        if column in columns:
            raise ValidationError(f"The CSV header has two columns for {column}.")
        columns[column] = i
    missing = [name for name in _FILE_COLUMNS if name not in columns and name not in _OPTIONAL_COLUMNS]
    if missing:
        raise ValidationError(
            f"This is not a Binance P2P order history: missing column(s) {', '.join(missing)}.",
            {"found_columns": [cell.strip()[:60] for cell in header][:40], "expected": FILE_HEADER},
        )
    return columns


def _number(cell: str, unit: str) -> str:
    """A cell that may carry its unit: '100.5 USDT' -> '100.5'."""
    split = csv_import._split_suffixed(cell, (unit,))
    return split[0] if split and split[1] == unit else cell


def _file_order(cells: Dict[str, str]) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, str]]]:
    """(the order as Transfer columns or None, what is wrong with the row)."""
    from services.ledger.trades import parse_amount, parse_time

    errors: List[Dict[str, str]] = []

    def attempt(field, parse, *args, **kwargs):
        try:
            return parse(*args, **kwargs)
        except ValueError as e:
            errors.append({"field": field, "message": str(e)})
            return None

    order_number = cells["order_number"].strip(" \t'\"=")
    if not _ORDER_NUMBER_RE.match(order_number):
        errors.append({"field": "order_number", "message": (
            "order_number must be Binance's order number in full (a spreadsheet may have shortened it)"
        )})
    side = cells["order_type"].strip().upper()
    if side not in SIDES:
        errors.append({"field": "order_type", "message": "order_type must be Buy or Sell"})
    asset = cells["asset"].strip().upper()
    if not _ASSET_RE.match(asset):
        errors.append({"field": "asset", "message": "asset must be 1-15 letters or digits, e.g. USDT"})
    fiat = cells["fiat"].strip().upper()
    if not FIAT_RE.match(fiat):
        errors.append({"field": "fiat", "message": "fiat must be 3-10 letters, e.g. PKR"})
    status = cells["status"].strip()
    if not status:
        errors.append({"field": "status", "message": "status is empty"})
    total = attempt("total_price", parse_amount, _number(cells["total_price"], fiat), "total_price",
                    positive=True, maximum=MAX_FIAT_AMOUNT)
    quantity = attempt("quantity", parse_amount, _number(cells["quantity"], asset), "quantity",
                       positive=True, maximum=MAX_AMOUNT)
    commission = ZERO
    for field in _OPTIONAL_COLUMNS:
        cell = cells.get(field, "").strip()
        if cell.strip("-"):
            commission += attempt(field, parse_amount, _number(cell, asset), field,
                                  positive=False, maximum=MAX_AMOUNT) or ZERO
    occurred_at = attempt("created_time", parse_time, cells["created_time"], "created_time")
    if errors:
        return None, errors
    record = attempt("quantity", order_record, order_number, side, asset, fiat, quantity, total, commission,
                     status, occurred_at, from_file=True)
    return record, errors


def parse_file(text: str) -> csv_import.ParsedCsv:
    """Read an exported P2P order history. `rows` holds records ready to store.

    Raises ValidationError for a file that is not one and PayloadTooLargeError
    past the row limit. Problems with single rows are returned in `errors`.
    """
    header, data = csv_import.read_table(text)
    columns = _file_columns(header)
    csv_import.check_row_count(data, "orders")
    parsed = csv_import.ParsedCsv(format="binance_p2p", rows_total=len(data))
    for number, row in enumerate(data, start=1):
        problem = csv_import.row_shape_error(row, len(header))
        if problem is not None:
            parsed.errors.append({"row": number, "field": None, "message": problem})
            continue
        record, errors = _file_order({name: row[i] for name, i in columns.items()})
        if record is not None:
            parsed.rows.append(record)
        parsed.errors.extend({"row": number, **e} for e in errors)
    return parsed
