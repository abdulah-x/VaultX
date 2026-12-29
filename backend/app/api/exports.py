"""
Tax & audit exports — CSV / PDF downloads of spot history.

Two endpoints:
- /api/export/transactions : the user's stored trades.
- /api/export/tax          : trades + deposits + withdrawals + P2P orders +
  conversions, laid out for tax.

Both are built from what the account has STORED, whatever its source: trades
imported from Binance, from a CSV file or entered by hand, and the completed
deposits and withdrawals of the `transfers` table (imported or entered by
hand). So an account that never connected Binance gets its full report, and an
account with nothing recorded gets a valid file with the header row only. The
USD figures come from the shared rules and nowhere else: a trade's realized
P&L is its stored `Trade.realized_pnl_usd`, its USD value is
`QuoteConverter.quote_usd`, a transfer's USD value is the one stored with it.
A figure that is unknown is an empty cell, never 0.

Conversions (the Convert tradeFlow endpoint and the dust log, small balances
swept into BNB) are disposals a tax report has to account for, and they are
stored nowhere: they exist only on Binance. They are the one part still
fetched live, from the CALLING USER's own Binance account, for accounts that
have one connected, and are best-effort: when a source cannot be read the
export is still delivered and the `X-Export-Warnings` header names what is
missing. An account with no Binance connection has no conversions to miss, so
it gets no warning. Guest sessions never trigger a live call.

Binance bounds the time span of each convert-history call (30 days), so it is
fetched in windows. The requested range is bounded for the same reason and to
bound the size of a report: nothing before `EXPORT_EARLIEST`, nothing past
tomorrow (UTC), and at most `TAX_MAX_SPAN_DAYS` per tax export.

A PDF is rendered by at most `PDF_RENDER_SLOTS` requests per process at a time,
one per user; a request that cannot get a slot within a few seconds is answered
429 `RATE_LIMITED` with `Retry-After` instead of holding a worker thread.

All timestamps are UTC, written as ISO-8601 with a trailing Z.
"""
import csv
import io
import logging
import re
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from api.portfolio import ConcurrencyGate
from core.dependencies import get_db, get_current_active_user
from core.errors import APIError, ValidationError
from core.guest import is_guest_user
from database.models import User, Trade, Asset
from services.analytics.valuation import QuoteConverter
from services.binance.client import get_user_client, ms_from_utc, run_sync
from services.ledger.transfers import KIND_OPENING, KIND_P2P_ORDER, load_transfers

router = APIRouter()
logger = logging.getLogger(__name__)

TRADE_COLUMNS = [
    "executed_at", "symbol", "side", "order_type", "quantity", "price",
    "quote_quantity", "commission", "commission_asset", "realized_pnl_usd",
]
# usd_value: what the row's amount was worth in USD when it happened (a trade's
# quote amount, a transfer's amount). realized_pnl_usd: only on a SELL. Both are
# empty when unknown. fiat_currency / fiat_amount: what a P2P order was paid in,
# exactly as paid; empty on every other row.
TAX_COLUMNS = [
    "record_type", "datetime", "asset", "side", "amount", "price",
    "quote_amount", "quote_asset", "fee", "fee_asset", "status", "reference",
    "usd_value", "realized_pnl_usd", "fiat_currency", "fiat_amount",
]

# Binance rejects wider spans: convert/tradeFlow 30 days.
CONVERT_WINDOW_DAYS = 30
CONVERT_PAGE_LIMIT = 1000

# Requested ranges. Binance opened in July 2017, so nothing can predate that
# year; an end date may run one day past today (UTC) so that "today" in any
# time zone is accepted.
EXPORT_EARLIEST = datetime(2017, 1, 1, tzinfo=timezone.utc)
EXPORT_FUTURE_SLACK = timedelta(days=1)
# Three tax years (with a leap day) per tax export. For an account with Binance
# connected every 30 days of it is one convert-history call, made one after the
# other while the request waits.
TAX_MAX_SPAN_DAYS = 1096
# Hard ceiling on the windows one source is fetched in, whatever the range.
MAX_UPSTREAM_WINDOWS = 40

_PLAIN_NUMBER = re.compile(r"^[+-]?\d+(\.\d+)?$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _utc(dt: datetime) -> datetime:
    """Aware UTC; a naive datetime is taken to be UTC."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> str:
    """The one timestamp format used in every export row."""
    if dt is None:
        return ""
    dt = _utc(dt)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _iso_from_binance(value) -> str:
    """Binance sends epoch ms on most endpoints and 'YYYY-MM-DD HH:MM:SS' (UTC)
    on a few, e.g. withdrawal applyTime."""
    if isinstance(value, (int, float)) and value:
        return _iso(datetime.fromtimestamp(value / 1000, tz=timezone.utc))
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.isdigit():
            return _iso(datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc))
        try:
            return _iso(datetime.fromisoformat(text.replace(" ", "T", 1).replace("Z", "+00:00")))
        except ValueError:
            return text
    return ""


def _plain(value) -> str:
    """A decimal without exponent notation ('1E-8' is not a number to a spreadsheet)."""
    if value is None or value == "":
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    try:
        return format(Decimal(str(value)), "f")
    except Exception:
        return str(value)


def _bounded_utc(value: datetime, name: str, latest: datetime) -> datetime:
    """`value` as aware UTC, or a 422 when it lies outside what an export can cover."""
    earliest_text = f"{EXPORT_EARLIEST:%Y-%m-%d}"
    try:
        moment = _utc(value)
    except (OverflowError, ValueError):
        # Year 1 or 9999 with a UTC offset has no UTC equivalent.
        raise ValidationError(
            f"{name} is out of range: use a date between {earliest_text} and today"
        )
    if moment < EXPORT_EARLIEST:
        raise ValidationError(f"{name} must not be earlier than {earliest_text}")
    if moment > latest:
        raise ValidationError(f"{name} must not be in the future")
    return moment


def resolve_range(start_date: Optional[datetime], end_date: Optional[datetime],
                  default_days: Optional[int] = None,
                  max_span_days: Optional[int] = None) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Normalize a requested range to aware-UTC [start, end) bounds.

    The end date is inclusive: a date with no time of day covers that whole day,
    so start_date == end_date selects one full day. An end with a time of day is
    included to the millisecond.

    Raises ValidationError (422) for a date before `EXPORT_EARLIEST`, a start
    after now, an end later than tomorrow (UTC), a reversed range, and a range
    longer than `max_span_days` when that is given.
    """
    now = datetime.now(timezone.utc)
    start = _bounded_utc(start_date, "start_date", now) if start_date else None
    end = None
    if end_date:
        # Checked before any arithmetic: adding a day to 9999-12-31 overflows.
        end = _bounded_utc(end_date, "end_date", now + EXPORT_FUTURE_SLACK)
        if end_date.time() == datetime.min.time():
            end = end + timedelta(days=1)
        else:
            end = end + timedelta(milliseconds=1)
    if default_days is not None:
        if end is None:
            end = now
        if start is None:
            start = max(end - timedelta(days=default_days), EXPORT_EARLIEST)
    if start is not None and end is not None:
        if start >= end:
            raise ValidationError("start_date must not be after end_date")
        if max_span_days is not None and end - start > timedelta(days=max_span_days, milliseconds=1):
            raise ValidationError(
                f"Date range too long: at most {max_span_days} days per export. "
                "Pass start_date and end_date for a shorter period and export the rest separately."
            )
    return start, end


def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    """Trade.executed_at is stored as naive UTC."""
    return _utc(dt).replace(tzinfo=None) if dt is not None else None


def _trade_rows(db: Session, user_id: int, start: datetime = None, end: datetime = None,
                with_usd_value: bool = False):
    """Stored trades with start <= executed_at < end.

    `with_usd_value` adds `usd_value`, the quote amount in USD by the shared
    rule (`QuoteConverter.quote_usd`: the amount itself for a USD stablecoin
    quote, otherwise at the quote asset's price around the trade), empty when
    that is unknown. Two extra statements for the whole export.
    """
    # Plain column rows: an export reads thousands of trades and never needs
    # them as ORM entities.
    query = db.query(
        Trade.executed_at, Trade.symbol, Trade.side, Trade.order_type, Trade.quantity,
        Trade.price, Trade.quote_quantity, Trade.commission, Trade.commission_asset,
        Trade.realized_pnl_usd, Trade.base_asset_id, Trade.quote_asset_id,
        Trade.binance_trade_id, Trade.binance_order_id, Trade.status,
    ).filter(Trade.user_id == user_id)
    if start:
        query = query.filter(Trade.executed_at >= _naive(start))
    if end:
        query = query.filter(Trade.executed_at < _naive(end))
    trades = query.order_by(Trade.executed_at, Trade.id).all()
    asset_ids = {t.base_asset_id for t in trades} | {t.quote_asset_id for t in trades}
    symbols = dict(db.query(Asset.id, Asset.symbol).filter(Asset.id.in_(asset_ids)).all()) if asset_ids else {}
    converter = QuoteConverter(db).seed(symbols=symbols).preload(trades) if with_usd_value and trades else None
    for t in trades:
        yield {
            "usd_value": _plain(converter.quote_usd(t)) if converter is not None else "",
            "executed_at": _iso(t.executed_at),
            "symbol": t.symbol,
            "side": t.side,
            "order_type": t.order_type,
            "quantity": _plain(t.quantity),
            "price": _plain(t.price),
            "quote_quantity": _plain(t.quote_quantity),
            "commission": _plain(t.commission or Decimal("0")),
            "commission_asset": t.commission_asset or "",
            "realized_pnl_usd": _plain(t.realized_pnl_usd),
            "base_asset": symbols.get(t.base_asset_id, ""),
            "quote_asset": symbols.get(t.quote_asset_id, ""),
            "reference": t.binance_trade_id or t.binance_order_id or "",
            "status": t.status or "FILLED",
        }


def _tax_row(**fields):
    row = {c: "" for c in TAX_COLUMNS}
    row.update(fields)
    return row


def _windows(start: datetime, end: datetime, days: int):
    """Consecutive [start, end) windows of at most `days` days covering the range.

    Raises ValueError for a range that needs more than `MAX_UPSTREAM_WINDOWS`
    windows, before any of them is yielded: each window is at least one call to
    Binance, and a partly fetched source would read as a complete one.
    `resolve_range` keeps valid requests far below the ceiling.
    """
    needed = -(-(end - start) // timedelta(days=days))  # ceiling division
    if needed > MAX_UPSTREAM_WINDOWS:
        raise ValueError(f"range needs {needed} windows of {days} days; the limit is {MAX_UPSTREAM_WINDOWS}")
    window_start = start
    while window_start < end:
        window_end = min(window_start + timedelta(days=days), end)
        yield window_start, window_end
        window_start = window_end


def _stored_moment(text: Optional[str]) -> str:
    """A transfer's `occurred_at` (ISO 8601 with a trailing Z, as
    `services.ledger.transfers.load_transfers` gives it) in the export's own
    fixed-width format, so every row sorts as text."""
    if not text:
        return ""
    return _iso(datetime.fromisoformat(text.rstrip("Z")))


def _transfer_rows(db: Session, user_id: int, start: datetime, end: datetime):
    """Stored deposits and withdrawals with start <= occurred_at < end.

    Completed ones only: a pending, failed or cancelled transfer moved no
    balance, and it is the completed ones the cost basis is built on. The fee
    is in the transferred asset. `usd_value` is the value stored with the
    transfer, empty when none was.

    A P2P order is P2P_BUY or P2P_SELL (with `side` and the fiat that changed
    hands), and a balance from before the recorded history OPENING_BALANCE, so
    neither reads as a transfer between the user's own wallets. A P2P_BUY's
    amount is what arrived, after the fee.
    """
    for t in load_transfers(db, user_id, start, end):
        fee = t["fee"] if t["fee"] else None
        deposit = t["direction"] == "deposit"
        side = ""
        if t["kind"] == KIND_P2P_ORDER:
            side = "BUY" if deposit else "SELL"
            record_type = f"P2P_{side}"
        elif t["kind"] == KIND_OPENING:
            record_type = "OPENING_BALANCE"
        else:
            record_type = "DEPOSIT" if deposit else "WITHDRAWAL"
        yield _tax_row(
            record_type=record_type,
            datetime=_stored_moment(t["occurred_at"]),
            asset=t["asset"],
            side=side,
            amount=_plain(t["amount"]),
            fee=_plain(fee),
            fee_asset=t["asset"] if fee else "",
            status=t["status"],
            # A manual transfer's external id is generated: it identifies
            # nothing outside this application.
            reference=t["tx_id"] or (t["external_id"] if t["source"] != "manual" else "") or "",
            usd_value=_plain(t["usd_value"]),
            fiat_currency=t["fiat_currency"] or "",
            fiat_amount=_plain(t["fiat_amount"]),
        )


async def _convert_window(client, start_ms: int, end_ms: int):
    """All conversions with start_ms <= createTime <= end_ms.

    tradeFlow has no offset or cursor, only a `moreData` flag, so a window that
    holds more than one page is split in half until each piece fits.
    """
    result = await run_sync(
        client.get_convert_trade_history,
        startTime=start_ms, endTime=end_ms, limit=CONVERT_PAGE_LIMIT,
    ) or {}
    items = result.get("list") or []
    truncated = bool(result.get("moreData")) or len(items) >= CONVERT_PAGE_LIMIT
    if not truncated or end_ms <= start_ms:
        return items
    middle = (start_ms + end_ms) // 2
    return (
        await _convert_window(client, start_ms, middle)
        + await _convert_window(client, middle + 1, end_ms)
    )


async def _convert_rows(client, start: datetime, end: datetime):
    """Convert tradeFlow history.

    A conversion is a disposal of one asset and an acquisition of another, so it
    emits two rows — CONVERT_OUT and CONVERT_IN — sharing the same quoteId. A tax
    report that recorded only one side would understate either proceeds or basis.
    """
    rows = []
    for window_start, window_end in _windows(start, end, CONVERT_WINDOW_DAYS):
        for c in await _convert_window(client, ms_from_utc(window_start), ms_from_utc(window_end) - 1):
            ts = _iso_from_binance(c.get("createTime"))
            ref = str(c.get("quoteId") or c.get("orderId") or "")
            status = str(c.get("orderStatus", ""))
            rows.append(_tax_row(
                record_type="CONVERT_OUT", datetime=ts, asset=c.get("fromAsset", ""),
                amount=_plain(c.get("fromAmount", "")), status=status, reference=ref,
            ))
            rows.append(_tax_row(
                record_type="CONVERT_IN", datetime=ts, asset=c.get("toAsset", ""),
                amount=_plain(c.get("toAmount", "")), status=status, reference=ref,
            ))
    return rows


async def _dust_rows(client, start: datetime, end: datetime):
    """Dust conversions — small balances swept into BNB.

    Structurally the same event as a convert (disposal + acquisition), so it uses
    the same CONVERT_OUT/CONVERT_IN record types rather than inventing a third.
    """
    result = await run_sync(
        client.get_dust_log, startTime=ms_from_utc(start), endTime=ms_from_utc(end) - 1
    ) or {}
    rows = []
    for dribblet in (result.get("userAssetDribblets") or []):
        for item in (dribblet.get("userAssetDribbletDetails") or []):
            ts = _iso_from_binance(item.get("operateTime"))
            ref = str(item.get("transId", ""))
            rows.append(_tax_row(
                record_type="CONVERT_OUT", datetime=ts, asset=item.get("fromAsset", ""),
                amount=_plain(item.get("amount", "")),
                fee=_plain(item.get("serviceChargeAmount", "")), fee_asset="BNB",
                status="DUST", reference=ref,
            ))
            rows.append(_tax_row(
                record_type="CONVERT_IN", datetime=ts, asset="BNB",
                amount=_plain(item.get("transferedAmount", "")),
                status="DUST", reference=ref,
            ))
    return rows


def csv_safe(value) -> str:
    """Neutralize spreadsheet formula injection.

    A cell starting with = + - @ (or tab / carriage return) is run as a formula
    by Excel and others. Such cells get a leading apostrophe unless they are a
    plain number, so negative amounts stay numeric.
    """
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES) and not _PLAIN_NUMBER.match(text):
        return "'" + text
    return text


def _csv_response(columns, rows, filename):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow({c: csv_safe(r.get(c, "")) for c in columns})
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers=_attachment(filename),
    )


def _latin1(text) -> str:
    """fpdf's built-in Helvetica is latin-1 only.

    Row data comes from Binance and from what users typed in (asset names,
    txIds, statuses), so a single
    non-latin-1 character anywhere would otherwise raise and 500 the whole
    export. Substitute rather than fail — a mangled character in one cell beats
    losing the report.
    """
    return str(text).encode("latin-1", "replace").decode("latin-1")


def _column_widths(pdf, columns, rows, total_width: float):
    """Width per column, proportional to its widest content, within bounds.

    A cell wider than its column wraps onto more lines (see render_pdf).
    """
    wanted = []
    for c in columns:
        longest = max([pdf.get_string_width(_latin1(c))] + [
            pdf.get_string_width(_pdf_text(r.get(c, ""))) for r in rows[:500]
        ])
        wanted.append(min(max(longest + 3, 12), 60))
    scale = total_width / sum(wanted)
    return [w * scale for w in wanted]


PDF_LINE_HEIGHT = 3.5
# Cells this close (mm) to their column's usable width are wrapped.
_FIT_TOLERANCE = 0.01
# A page holds about fifty rows, and rendering is CPU time every other request
# waits for. More than this belongs in a spreadsheet, which the CSV is for.
MAX_PDF_ROWS = 5000
# Longer text (a reference may have 255 characters, a transaction hash has 64)
# is shortened in the PDF; the CSV has it in full.
MAX_PDF_CELL = 120


def _pdf_text(value) -> str:
    """A cell as the PDF shows it: one run of latin-1 text, of bounded length."""
    text = " ".join(_latin1("" if value is None else value).split())
    return text if len(text) <= MAX_PDF_CELL else text[: MAX_PDF_CELL - 3] + "..."


def _wrap(text: str, usable: float, width_of) -> List[str]:
    """The lines `text` takes in a column: broken at spaces, and inside a word
    only when the word alone is wider than the column."""
    if width_of(text) <= usable:
        return [text]
    lines: List[str] = []
    current = ""
    for word in text.split(" "):
        joined = f"{current} {word}" if current else word
        if width_of(joined) <= usable:
            current = joined
            continue
        if current:
            lines.append(current)
            current = ""
        for ch in word:
            if current and width_of(current + ch) > usable:
                lines.append(current)
                current = ch
            else:
                current += ch
    lines.append(current)
    return lines


def render_pdf(title, columns, rows) -> bytes:
    """A bordered table, header repeated on every page, cell text wrapped.

    Blocking and CPU-bound: call it from a worker thread.

    Lays the table out directly instead of through `FPDF.table()`. That API
    renders every cell twice with `multi_cell` (once to measure, once to draw),
    which made a 5,000-row export take ~13 s, and several times that with long
    references. Here the lines of a cell are worked out from cached character
    widths and drawn with `cell()`. Geometry (column widths, row heights,
    vertical centring, page breaks) follows the same rules as `FPDF.table()`.
    """
    from fpdf import FPDF

    pdf = FPDF(orientation="L")
    pdf.set_auto_page_break(auto=True, margin=10)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 10, _latin1(title), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 6)
    total_width = pdf.w - pdf.l_margin - pdf.r_margin
    widths = _column_widths(pdf, columns, rows, total_width)

    scale = total_width / sum(widths)
    col_widths = [w * scale for w in widths]
    col_x = []
    offset = 0.0
    for w in col_widths:
        col_x.append(offset)
        offset += w
    left = pdf.l_margin
    line = PDF_LINE_HEIGHT
    usable = [w - 2 * pdf.c_margin - _FIT_TOLERANCE for w in col_widths]

    def widths_in_current_font():
        """Text width as the sum of its characters', which is what the built-in fonts add up to."""
        known: Dict[str, float] = {}

        def width_of(text: str) -> float:
            total = 0.0
            for ch in text:
                width = known.get(ch)
                if width is None:
                    width = known[ch] = pdf.get_string_width(ch)
                total += width
            return total

        return width_of

    def lay_out(texts, width_of):
        cells = [_wrap(text, usable[j], width_of) if text else [] for j, text in enumerate(texts)]
        return cells, max([1] + [len(lines) for lines in cells]) * line

    def draw(cells, row_height):
        y = pdf.y
        for j, lines in enumerate(cells):
            x = left + col_x[j]
            if row_height == line:
                pdf.set_xy(x, y)
                pdf.cell(col_widths[j], line, lines[0] if lines else "", border=1, align="L")
                continue
            pdf.rect(x, y, col_widths[j], row_height)
            top = y + (row_height - len(lines) * line) / 2  # vertically centred
            for i, text in enumerate(lines):
                pdf.set_xy(x, top + i * line)
                pdf.cell(col_widths[j], line, text, align="L")
        pdf.set_xy(left, y + row_height)

    regular_width = widths_in_current_font()
    pdf.set_font("Helvetica", "B", 6)
    header_cells, header_height = lay_out([_pdf_text(c) for c in columns], widths_in_current_font())

    def draw_header():
        pdf.set_font("Helvetica", "B", 6)
        draw(header_cells, header_height)
        pdf.set_font("Helvetica", "", 6)

    if pdf.will_page_break(header_height):
        pdf.add_page(same=True)
    draw_header()

    for r in rows:
        cells, row_height = lay_out([_pdf_text(r.get(c, "")) for c in columns], regular_width)
        if pdf.will_page_break(row_height):
            pdf.add_page(same=True)
            draw_header()
        draw(cells, row_height)
    return bytes(pdf.output())  # fpdf2 returns a bytearray


def _attachment(filename: str) -> dict:
    return {"Content-Disposition": f'attachment; filename="{filename}"'}


def _pdf_response(title, columns, rows, filename):
    return Response(
        content=render_pdf(title, columns, rows),
        media_type="application/pdf",
        headers=_attachment(filename),
    )


# Rendering a PDF is pure Python under the GIL: twenty at once take as long in
# total as twenty in a row, but every one of them then finishes last. A couple
# at a time per process lets the early ones return early.
PDF_RENDER_SLOTS = 2
# How long a PDF request may wait for a render slot before it is answered 429.
PDF_RENDER_WAIT_SECONDS = 5.0

# Per process: two renders at a time, one per user, so a single account never
# holds both slots. A user's second PDF request waits for their first (for
# PDF_RENDER_WAIT_SECONDS at most); a third is refused at once, as is any
# request that would be the ninth thread waiting here. Requests used to queue
# on a semaphore inside the threadpool with no bound: 90 exports from one
# account parked every worker thread and other users' requests timed out.
_PDF_GATE = ConcurrencyGate(
    "PDF export", slots=PDF_RENDER_SLOTS, owner_slots=1, owner_in_flight=2,
    max_waiting=8, retry_after=2,
)


def _pdf_admission(format: str, user_id: int):
    """Counts a PDF request as in flight for its user from the first line of
    the handler, so one that is refused costs neither a query nor a render."""
    return _PDF_GATE.admitted(user_id) if format == "pdf" else nullcontext()


def _export_response(format: str, title, columns, rows, filename, user_id: Optional[int] = None):
    """Build the download body. Blocking and CPU-bound (the PDF especially):
    call it from a worker thread, after the database session has been released.

    A PDF waits for a render slot for PDF_RENDER_WAIT_SECONDS at most and
    raises RateLimitError (429) after that.
    """
    if format == "csv":
        return _csv_response(columns, rows, filename)
    if len(rows) > MAX_PDF_ROWS:
        raise ValidationError(
            f"A PDF can hold {MAX_PDF_ROWS} rows and this report has {len(rows)}. "
            "Choose a shorter period, or export it as CSV.",
            {"rows": len(rows), "max_rows": MAX_PDF_ROWS},
        )
    with _PDF_GATE.slot(user_id, time.monotonic() + PDF_RENDER_WAIT_SECONDS):
        return _pdf_response(title, columns, rows, filename)


def _load_trade_rows(db: Session, user_id: int, start, end):
    """Read the trades, then give the connection back: nothing after this point
    (CSV/PDF rendering) needs the database, and a PDF can take seconds to
    render."""
    try:
        return list(_trade_rows(db, user_id, start, end))
    finally:
        db.close()


def _load_tax_rows(db: Session, user_id: int, start, end):
    """Everything the tax sheet takes from the database (trades, deposits,
    withdrawals), then give the connection back: nothing after this point
    (Binance calls, CSV/PDF rendering) needs it."""
    try:
        rows = [
            _tax_row(
                record_type="TRADE",
                datetime=t["executed_at"],
                asset=t["base_asset"] or t["symbol"],
                side=t["side"],
                amount=t["quantity"],
                price=t["price"],
                quote_amount=t["quote_quantity"],
                quote_asset=t["quote_asset"],
                fee=t["commission"],
                fee_asset=t["commission_asset"],
                status=t["status"],
                reference=t["reference"],
                usd_value=t["usd_value"],
                realized_pnl_usd=t["realized_pnl_usd"],
            )
            for t in _trade_rows(db, user_id, start, end, with_usd_value=True)
        ]
        rows.extend(_transfer_rows(db, user_id, start, end))
        return rows
    finally:
        db.close()


@router.get("/export/transactions")
def export_transactions(
    format: str = Query("csv", pattern="^(csv|pdf)$"),
    start_date: datetime = Query(None, description="Include trades from this date (ISO 8601, UTC if no offset)"),
    end_date: datetime = Query(None, description="Include trades up to and including this date (ISO 8601)"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Download the user's trade history as CSV or PDF, optionally date-bounded."""
    # A plain `def`: the query and the rendering are blocking, so FastAPI runs
    # the whole handler in its threadpool.
    start, end = resolve_range(start_date, end_date)
    user_id = current_user.id
    with _pdf_admission(format, user_id):
        rows = _load_trade_rows(db, user_id, start, end)
        fname = f"vaultx_transactions_{datetime.now(timezone.utc):%Y%m%d}.{format}"
        return _export_response(format, "VaultX Transactions", TRADE_COLUMNS, rows, fname, user_id)


@router.get("/export/tax")
async def export_tax(
    format: str = Query("csv", pattern="^(csv|pdf)$"),
    start_date: datetime = Query(None, description="Period start (ISO 8601). Defaults to 1 year before the end."),
    end_date: datetime = Query(None, description="Period end, inclusive (ISO 8601). Defaults to now."),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Tax/audit sheet: trades, deposits, withdrawals, P2P orders, and conversions.

    Trades, deposits, withdrawals and P2P orders come from what the account has stored
    (imported from Binance or a CSV file, or entered by hand), so the sheet
    does not need a Binance connection; with nothing recorded in the period it
    is a valid file with the header row only. Each trade carries its USD value
    and, on a sell, its realized P&L; each transfer its stored USD value. An
    unknown figure is an empty cell.

    Conversions exist only on Binance. For an account with Binance connected
    they are fetched live, best-effort: each source is isolated so one failing
    cannot sink the export, and anything unavailable is named in the
    `X-Export-Warnings` response header.

    The period may not start before 2017 or end in the future, and covers at
    most `TAX_MAX_SPAN_DAYS` days (three tax years); anything else is a 422.
    """
    start, end = resolve_range(
        start_date, end_date, default_days=365, max_span_days=TAX_MAX_SPAN_DAYS
    )
    with _pdf_admission(format, current_user.id):
        return await _tax_export(format, start, end, current_user, db)


async def _tax_export(format: str, start: datetime, end: datetime, current_user: User, db: Session):
    warnings = []

    # Stored records, loaded in a worker thread; the session is closed there,
    # so no connection is held while Binance is awaited or the document is
    # rendered. `current_user` stays readable: its columns are already loaded.
    user_id = current_user.id
    rows = await run_in_threadpool(_load_tax_rows, db, user_id, start, end)

    # Conversions are stored nowhere; only a connected account can have any.
    client = None
    if not is_guest_user(current_user):
        try:
            client = await get_user_client(current_user, patient=True)
        except APIError as e:
            if e.error_code != "BINANCE_NOT_CONNECTED":
                # Connected, but unreachable right now: its conversions are missing.
                logger.info("Tax export without conversions for user %s: %s", user_id, e.error_code)
                warnings.append(e.error_code.lower())

    if client is not None:
        sources = [
            ("conversions", _convert_rows),
            ("dust_conversions", _dust_rows),
        ]
        for name, fetch in sources:
            try:
                rows.extend(await fetch(client, start, end))
            except Exception as e:
                logger.warning("Tax export: %s unavailable (%s)", name, type(e).__name__)
                warnings.append(name)

    # Chronological across every record type, so the sheet reads as one ledger.
    # Every datetime is the same fixed-width UTC format, so text order is time order.
    rows.sort(key=lambda r: r["datetime"] or "")

    fname = f"vaultx_tax_{datetime.now(timezone.utc):%Y%m%d}.{format}"
    last_day = end - timedelta(milliseconds=1)
    title = f"VaultX Tax & Audit Export - {start:%Y-%m-%d} to {last_day:%Y-%m-%d} (UTC)"
    response = await run_in_threadpool(
        _export_response, format, title, TAX_COLUMNS, rows, fname, user_id
    )

    if warnings:
        response.headers["X-Export-Warnings"] = ",".join(warnings)
    return response
