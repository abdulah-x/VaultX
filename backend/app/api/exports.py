"""
Tax & audit exports — CSV / PDF downloads of spot history.

Two endpoints:
- /api/export/transactions : the user's stored trades (always available).
- /api/export/tax          : trades + deposits + withdrawals + conversions,
  laid out for tax.

Deposits, withdrawals, and conversions are fetched live from the CALLING USER's
own Binance account and are best-effort — a user with no connected account (or
a guest), or a testnet key, still gets the export of their stored trades, and
the `X-Export-Warnings` header lists what is missing. Conversions cover both the
Convert tradeFlow endpoint and the dust log (small balances swept into BNB),
since both are disposals that a tax report has to account for.

Binance bounds the time span of each history call (90 days for deposits and
withdrawals, 30 for convert), so every source is fetched in windows and paged.

All timestamps are UTC, written as ISO-8601 with a trailing Z.
"""
import csv
import io
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from core.dependencies import get_db, get_current_active_user
from core.errors import APIError, ValidationError
from core.guest import is_guest_user
from database.models import User, Trade, Asset
from services.binance.client import get_user_client, ms_from_utc, run_sync

router = APIRouter()
logger = logging.getLogger(__name__)

TRADE_COLUMNS = [
    "executed_at", "symbol", "side", "order_type", "quantity", "price",
    "quote_quantity", "commission", "commission_asset", "realized_pnl_usd",
]
TAX_COLUMNS = [
    "record_type", "datetime", "asset", "side", "amount", "price",
    "quote_amount", "quote_asset", "fee", "fee_asset", "status", "reference",
]

# Binance rejects wider spans: convert/tradeFlow 30 days, deposit and withdrawal
# history "less than 90 days".
CONVERT_WINDOW_DAYS = 30
TRANSFER_WINDOW_DAYS = 89
TRANSFER_PAGE_LIMIT = 1000
CONVERT_PAGE_LIMIT = 1000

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


def resolve_range(start_date: Optional[datetime], end_date: Optional[datetime],
                  default_days: Optional[int] = None) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Normalize a requested range to aware-UTC [start, end) bounds.

    The end date is inclusive: a date with no time of day covers that whole day,
    so start_date == end_date selects one full day. An end with a time of day is
    included to the millisecond. Raises ValidationError for a reversed range.
    """
    start = _utc(start_date) if start_date else None
    end = None
    if end_date:
        end = _utc(end_date)
        if end_date.time() == datetime.min.time():
            end = end + timedelta(days=1)
        else:
            end = end + timedelta(milliseconds=1)
    if default_days is not None:
        if end is None:
            end = datetime.now(timezone.utc)
        if start is None:
            start = end - timedelta(days=default_days)
    if start is not None and end is not None and start >= end:
        raise ValidationError("start_date must not be after end_date")
    return start, end


def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    """Trade.executed_at is stored as naive UTC."""
    return _utc(dt).replace(tzinfo=None) if dt is not None else None


def _trade_rows(db: Session, user_id: int, start: datetime = None, end: datetime = None):
    """Stored trades with start <= executed_at < end."""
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
    for t in trades:
        yield {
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
    window_start = start
    while window_start < end:
        window_end = min(window_start + timedelta(days=days), end)
        yield window_start, window_end
        window_start = window_end


async def _paged_transfers(method, list_key: str, start: datetime, end: datetime):
    """Deposit/withdrawal history over any range: 89-day windows, offset-paged."""
    records = []
    for window_start, window_end in _windows(start, end, TRANSFER_WINDOW_DAYS):
        offset = 0
        while True:
            page = await run_sync(
                method,
                startTime=ms_from_utc(window_start),
                # endTime is inclusive on Binance; windows must not overlap.
                endTime=ms_from_utc(window_end) - 1,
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


async def _deposit_rows(client, start: datetime, end: datetime):
    deposits = await _paged_transfers(client.get_deposit_history, "depositList", start, end)
    return [
        _tax_row(
            record_type="DEPOSIT",
            datetime=_iso_from_binance(d.get("insertTime")),
            asset=d.get("coin", ""),
            amount=_plain(d.get("amount", "")),
            status=str(d.get("status", "")),
            reference=str(d.get("txId", "") or ""),
        )
        for d in deposits
    ]


async def _withdrawal_rows(client, start: datetime, end: datetime):
    withdrawals = await _paged_transfers(client.get_withdraw_history, "withdrawList", start, end)
    return [
        _tax_row(
            record_type="WITHDRAWAL",
            datetime=_iso_from_binance(w.get("applyTime")),
            asset=w.get("coin", ""),
            amount=_plain(w.get("amount", "")),
            fee=_plain(w.get("transactionFee", "")),
            fee_asset=w.get("coin", "") if w.get("transactionFee") not in (None, "") else "",
            status=str(w.get("status", "")),
            reference=str(w.get("txId") or w.get("id") or ""),
        )
        for w in withdrawals
    ]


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

    Row data comes from Binance (asset names, txIds, statuses), so a single
    non-latin-1 character anywhere would otherwise raise and 500 the whole
    export. Substitute rather than fail — a mangled character in one cell beats
    losing the report.
    """
    return str(text).encode("latin-1", "replace").decode("latin-1")


def _column_widths(pdf, columns, rows, total_width: float):
    """Width per column, proportional to its widest content, within bounds.

    A cell wider than its column wraps onto more lines (see render_pdf); it is
    never cut.
    """
    wanted = []
    for c in columns:
        longest = max([pdf.get_string_width(_latin1(c))] + [
            pdf.get_string_width(_latin1(r.get(c, ""))) for r in rows[:500]
        ])
        wanted.append(min(max(longest + 3, 12), 60))
    scale = total_width / sum(wanted)
    return [w * scale for w in wanted]


PDF_LINE_HEIGHT = 3.5
# Text that can only ever be laid out as one line when it fits its column:
# printable ASCII words separated by single spaces. Anything else (line breaks,
# soft hyphens, runs of spaces, non-ASCII) takes the wrapping path.
_ONE_LINE_TEXT = re.compile(r"^[\x21-\x7e]+(?: [\x21-\x7e]+)*$")
# Cells this close (mm) to their column's usable width are measured by the
# wrapping path instead of being assumed to fit.
_FIT_TOLERANCE = 0.01


def render_pdf(title, columns, rows) -> bytes:
    """A bordered table, header repeated on every page, cell text wrapped.

    Blocking and CPU-bound: call it from a worker thread.

    Lays the table out directly instead of through `FPDF.table()`. That API
    renders every cell twice with `multi_cell` (once to measure, once to draw),
    which made a 5,000-row export take ~13 s. Here a cell that provably fits on
    one line is drawn with a single `cell()`; only a row that really needs
    wrapping pays for `multi_cell`. Geometry (column widths, row heights,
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
    one_line = _ONE_LINE_TEXT.match

    def measure(texts, text_widths):
        """(row height, per-cell text heights or None when every cell is one line)."""
        for j, text in enumerate(texts):
            if text and not (one_line(text) and text_widths(text) <= usable[j]):
                break
        else:
            return line, None
        heights = []
        y = pdf.y
        for j, text in enumerate(texts):
            if not text:
                heights.append(0)
            elif one_line(text) and text_widths(text) <= usable[j]:
                heights.append(line)
            else:
                # Measured from the top of the page so the dry run never meets
                # the page-break trigger.
                pdf.y = pdf.t_margin
                heights.append(pdf.multi_cell(
                    w=col_widths[j], h=line, text=text, max_line_height=line, border=0,
                    align="L", new_x="RIGHT", new_y="TOP", dry_run=True, output="HEIGHT",
                ))
                pdf.y = y
        return (max(heights) or line), heights

    def draw(texts, row_height, heights):
        y = pdf.y
        if heights is None:
            for j, text in enumerate(texts):
                pdf.set_xy(left + col_x[j], y)
                pdf.cell(col_widths[j], line, text, border=1, align="L")
        else:
            for j, text in enumerate(texts):
                x = left + col_x[j]
                pdf.rect(x, y, col_widths[j], row_height)
                if text:
                    # Vertically centred, as FPDF.table() does by default.
                    pdf.set_xy(x, y + (row_height - heights[j]) / 2)
                    pdf.multi_cell(
                        w=col_widths[j], h=line, text=text, max_line_height=line, border=0,
                        align="L", new_x="RIGHT", new_y="TOP",
                    )
        pdf.set_xy(left, y + row_height)

    regular_widths = {}

    def regular_width(text):
        width = regular_widths.get(text)
        if width is None:
            width = regular_widths[text] = pdf.get_string_width(text)
        return width

    header = [_latin1(c) for c in columns]
    pdf.set_font("Helvetica", "B", 6)
    header_height, header_heights = measure(header, pdf.get_string_width)

    def draw_header():
        pdf.set_font("Helvetica", "B", 6)
        draw(header, header_height, header_heights)
        pdf.set_font("Helvetica", "", 6)

    if pdf.will_page_break(header_height):
        pdf.add_page(same=True)
    draw_header()

    for r in rows:
        texts = [_latin1(r.get(c, "")) for c in columns]
        row_height, heights = measure(texts, regular_width)
        if pdf.will_page_break(row_height):
            pdf.add_page(same=True)
            draw_header()
        draw(texts, row_height, heights)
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
_PDF_RENDER_SLOTS = threading.BoundedSemaphore(2)


def _export_response(format: str, title, columns, rows, filename):
    """Build the download body. Blocking and CPU-bound (the PDF especially):
    call it from a worker thread, after the database session has been released."""
    if format == "csv":
        return _csv_response(columns, rows, filename)
    with _PDF_RENDER_SLOTS:
        return _pdf_response(title, columns, rows, filename)


def _load_trade_rows(db: Session, user_id: int, start, end):
    """Read the trades, then give the connection back: nothing after this point
    (Binance calls, CSV/PDF rendering) needs the database, and a PDF can take
    seconds to render."""
    try:
        return list(_trade_rows(db, user_id, start, end))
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
    rows = _load_trade_rows(db, current_user.id, start, end)
    fname = f"vaultx_transactions_{datetime.now(timezone.utc):%Y%m%d}.{format}"
    return _export_response(format, "VaultX Transactions", TRADE_COLUMNS, rows, fname)


@router.get("/export/tax")
async def export_tax(
    format: str = Query("csv", pattern="^(csv|pdf)$"),
    start_date: datetime = Query(None, description="Period start (ISO 8601). Defaults to 1 year before the end."),
    end_date: datetime = Query(None, description="Period end, inclusive (ISO 8601). Defaults to now."),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Tax/audit sheet: trades, deposits, withdrawals, and conversions.

    Trades come from our own DB and are always present. The other three are
    fetched live from the caller's own Binance account and are best-effort —
    each is isolated so one failing source can't sink the export. Anything
    unavailable is named in the `X-Export-Warnings` response header
    (`binance_not_connected` when the caller has no connected account).
    """
    start, end = resolve_range(start_date, end_date, default_days=365)

    rows = []
    warnings = []

    # Trades (always available, from our own DB). Loaded in a worker thread;
    # the session is closed there, so no connection is held while Binance is
    # awaited or the document is rendered. `current_user` stays readable: its
    # columns are already loaded.
    user_id = current_user.id
    for t in await run_in_threadpool(_load_trade_rows, db, user_id, start, end):
        rows.append(_tax_row(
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
        ))

    client = None
    if is_guest_user(current_user):
        warnings.append("binance_not_connected")
    else:
        try:
            client = await get_user_client(current_user)
        except APIError as e:
            logger.info("Tax export without Binance data for user %s: %s", user_id, e.error_code)
            warnings.append(e.error_code.lower())

    if client is not None:
        sources = [
            ("deposits", _deposit_rows),
            ("withdrawals", _withdrawal_rows),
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
    response = await run_in_threadpool(_export_response, format, title, TAX_COLUMNS, rows, fname)

    if warnings:
        response.headers["X-Export-Warnings"] = ",".join(warnings)
    return response
