"""Manual and CSV trades: validation, de-duplication, and the writes themselves.

A manual trade is an ordinary `trades` row with `import_source` 'manual' (one
trade through the API) or 'csv' (a CSV import). Rows from Binance
('binance_api', 'order_endpoint') stay read-only: only their `notes` may change.

Units are the ones every other trade uses: `price` and `quote_quantity` in the
pair's QUOTE asset, `commission` in `commission_asset`. Nothing here converts
to USD; realized P&L comes from `recompute_realized_pnl` and USD figures from
`services.analytics.valuation`, exactly as for imported trades.

De-duplication. Exchange CSV exports carry no trade id, so a trade is
identified by its content: (pair, side, quantity, price, execution time to the
second). A new trade is a duplicate when a stored trade OF ANY SOURCE has the
same content, which also stops a Binance CSV export from doubling trades
already imported through the API. Rows that are identical within one file are
duplicates of each other by default ("skip"); "keep" treats them as separate
fills and stores each of them once, however often the file is imported. A row
with an `external_id` is identified by that id instead.

The stored key is `trades.binance_trade_id` ("m:<content hash>:<n>" or
"x:<external id>"), so the existing unique constraint on
(user_id, symbol, binance_trade_id) backs the check at the database level.

Every write runs under the per-user ledger lock, in ONE transaction: the trade
rows, the realized P&L of the whole history, and (ledger-mode accounts only)
the holdings either all change or none do. See `services.ledger.holdings` for
when holdings follow the trade list.
"""
import hashlib
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from api.portfolio_sync import get_or_create_asset
from api.trade_import import SymbolSplitError, UNKNOWN_ORDER_TYPE, split_symbol
from core.errors import APIError, NotFoundError, ValidationError
from database.models import Asset, Trade
from services.ledger.holdings import (
    MANUAL_SOURCES, LedgerReplay, apply_trade_list_change, holdings_mode, publish_change, take_ledger_lock,
)

logger = logging.getLogger(__name__)

MANUAL_SOURCE = "manual"
CSV_SOURCE = "csv"

ZERO = Decimal("0")
QUANTUM = Decimal("0.00000001")
# Far above any real spot trade; the product must fit DECIMAL(20, 8).
MAX_QUANTITY = Decimal("1000000000")
MAX_PRICE = Decimal("1000000000")
MAX_QUOTE_QUANTITY = Decimal("1000000000000")
MAX_NOTES_LENGTH = 2000
MAX_EXTERNAL_ID_LENGTH = 60

EARLIEST_TRADE = datetime(2009, 1, 3)
FUTURE_TOLERANCE = timedelta(minutes=5)

# Per-user ceilings on hand-entered data. Every write replays the whole trade
# list, and every held asset is one more symbol the price feed subscribes to.
MAX_LEDGER_TRADES = int(os.getenv("LEDGER_MAX_TRADES", "50000"))
MAX_LEDGER_ASSETS = int(os.getenv("LEDGER_MAX_ASSETS", "200"))
# Assets one request may add to the shared `assets` table.
MAX_NEW_ASSETS_PER_REQUEST = int(os.getenv("LEDGER_MAX_NEW_ASSETS_PER_REQUEST", "25"))

_ORDER_TYPES = ("MARKET", "LIMIT", UNKNOWN_ORDER_TYPE)
_ASSET_RE = re.compile(r"^[A-Z0-9]{1,15}$")
_FEE_ASSET_RE = re.compile(r"^[A-Z0-9]{1,10}$")  # trades.commission_asset is VARCHAR(10)
_EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,%d}$" % MAX_EXTERNAL_ID_LENGTH)
_PLAIN_NUMBER_RE = re.compile(r"^\+?(\d+(\.\d*)?|\.\d+)$")
_GROUPED_NUMBER_RE = re.compile(r"^\+?\d{1,3}(,\d{3})+(\.\d*)?$")
_EPOCH_RE = re.compile(r"^\d{10}(\d{3})?$")
_INSERT_CHUNK = 1000
_LOOKUP_CHUNK = 5000


class DuplicateTradeError(APIError):
    def __init__(self, existing_trade_ids: List[int]):
        super().__init__(
            message=(
                "An identical trade (same pair, side, quantity, price and time) is already "
                "recorded. Send allow_duplicate=true if this really is a separate fill."
            ),
            status_code=409,
            error_code="DUPLICATE_TRADE",
            details={"existing_trade_ids": existing_trade_ids},
        )


class ImportedRecordReadOnlyError(APIError):
    def __init__(self, what: str = "trade"):
        super().__init__(
            message=(
                f"This {what} was imported from an exchange and cannot be changed or deleted "
                "here. Only records entered by hand or by CSV can."
            ),
            status_code=409,
            error_code="IMPORTED_RECORD_READ_ONLY",
        )


@dataclass
class TradeInput:
    """One validated trade, in the units of the Trade columns."""
    symbol: str
    base: str
    quote: str
    side: str
    quantity: Decimal
    price: Decimal
    quote_quantity: Decimal
    commission: Decimal
    commission_asset: Optional[str]
    executed_at: datetime  # naive UTC
    order_type: str = UNKNOWN_ORDER_TYPE
    notes: Optional[str] = None
    external_id: Optional[str] = None
    row: Optional[int] = None  # 1-based data row of a CSV file

    @property
    def content_key(self) -> Tuple:
        return (self.symbol, self.side, self.quantity, self.price, self.executed_at.replace(microsecond=0))


# ── Field parsing ───────────────────────────────────────────────────────────

def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def parse_amount(value: Any, field: str, *, positive: bool, maximum: Decimal) -> Decimal:
    """An exact decimal with at most 8 places. Raises ValueError with the reason.

    Accepts a string, an int or a float (a JSON number). Strings must be plain
    decimals; "1,234.50" is read as 1234.50. Exponents, NaN and infinities are
    refused rather than guessed at.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field} must be a finite number")
        number = Decimal(repr(value))
    else:
        text = str(value).strip().replace(" ", "")
        if _GROUPED_NUMBER_RE.match(text):
            text = text.replace(",", "")
        if not _PLAIN_NUMBER_RE.match(text):
            raise ValueError(f"{field} must be a plain decimal number such as 0.5 or 1234.56")
        try:
            number = Decimal(text)
        except InvalidOperation:
            raise ValueError(f"{field} must be a plain decimal number")
    if not number.is_finite():
        raise ValueError(f"{field} must be a finite number")
    if number < 0 or (positive and number == 0):
        raise ValueError(f"{field} must be {'greater than zero' if positive else 'zero or more'}")
    if number > maximum:
        raise ValueError(f"{field} must be at most {_plain(maximum)}")
    if number != number.quantize(QUANTUM):
        raise ValueError(f"{field} may have at most 8 decimal places")
    return number.quantize(QUANTUM)


def parse_time(value: Any, field: str = "executed_at") -> datetime:
    """A moment as naive UTC. Raises ValueError with the reason.

    ISO 8601 ("2026-03-01T14:30:00Z", "2026-03-01 14:30:00", with or without an
    offset; no offset means UTC; a date alone means 00:00 UTC) or a Unix
    timestamp in seconds or milliseconds.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field} is not a valid date and time")
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if isinstance(value, (int, float)):
            text = str(int(value))
        if _EPOCH_RE.match(text):
            seconds = int(text) / (1000 if len(text) == 13 else 1)
            moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
        else:
            try:
                moment = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
            except ValueError:
                raise ValueError(
                    f"{field} must be an ISO 8601 date and time in UTC, e.g. 2026-03-01T14:30:00Z"
                )
    if moment.tzinfo is not None:
        try:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
        except OverflowError:  # year 1 or 9999, moved out of range by its offset
            raise ValueError(f"{field} is not a valid date and time")
    if moment < EARLIEST_TRADE:
        raise ValueError(f"{field} is before {EARLIEST_TRADE:%Y-%m-%d}")
    if moment > datetime.now(timezone.utc).replace(tzinfo=None) + FUTURE_TOLERANCE:
        raise ValueError(f"{field} is in the future")
    return moment


def clean_notes(value: Any) -> Optional[str]:
    """Notes as stored: no control characters except line breaks and tabs."""
    if _blank(value):
        return None
    if not isinstance(value, str):
        raise ValueError("notes must be text")
    text = "".join(ch for ch in value if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127 and not 0xD800 <= ord(ch) <= 0xDFFF)).strip()
    if len(text) > MAX_NOTES_LENGTH:
        raise ValueError(f"notes may be at most {MAX_NOTES_LENGTH} characters")
    return text or None


def resolve_pair(symbol: Any, base: Any, quote: Any) -> Tuple[str, str, str]:
    """(pair, base, quote) from a pair, a "BASE/QUOTE" string, or the two assets.

    Raises ValueError with the reason. A bare pair is split by the same rule as
    imported trades (`split_symbol`); when that cannot tell the two assets
    apart the caller is asked for them instead of the split being guessed.
    """
    symbol = "" if _blank(symbol) else str(symbol).strip().upper()
    base = "" if _blank(base) else str(base).strip().upper()
    quote = "" if _blank(quote) else str(quote).strip().upper()

    if bool(base) != bool(quote):
        raise ValueError("give both base_asset and quote_asset, or a symbol")
    if not base:
        if not symbol:
            raise ValueError("symbol is required (a pair such as BTCUSDT, or base_asset and quote_asset)")
        parts = re.split(r"[/\-_]", symbol)
        if len(parts) == 2:
            base, quote = parts
            symbol = ""
        elif len(parts) > 2:
            raise ValueError(f"'{symbol}' is not a trading pair")
        else:
            if not re.match(r"^[A-Z0-9]{2,20}$", symbol):
                raise ValueError("symbol must be 2-20 letters or digits, e.g. BTCUSDT")
            try:
                base, quote = split_symbol(symbol)
            except SymbolSplitError:
                raise ValueError(
                    f"cannot tell the base asset from the quote asset in '{symbol}': "
                    "send base_asset and quote_asset (or BASE/QUOTE)"
                )
    for label, asset in (("base asset", base), ("quote asset", quote)):
        if not _ASSET_RE.match(asset):
            raise ValueError(f"{label} must be 1-15 letters or digits")
    if base == quote:
        raise ValueError("base and quote asset must differ")
    pair = base + quote
    if len(pair) > 20:
        raise ValueError("the trading pair may be at most 20 characters")
    if symbol and re.sub(r"[/\-_]", "", symbol) != pair:
        raise ValueError(f"symbol '{symbol}' does not match base_asset {base} and quote_asset {quote}")
    return pair, base, quote


def normalize_trade(raw: Mapping[str, Any], row: Optional[int] = None) -> Tuple[Optional[TradeInput], List[Dict[str, str]]]:
    """Validate one trade. Returns (trade, []) or (None, [{field, message}, ...]).

    Every problem with the row is reported, not only the first.
    Fields: symbol | base_asset + quote_asset, side, quantity, price,
    executed_at, and optionally quote_quantity, fee, fee_asset, order_type,
    notes, external_id.
    """
    errors: List[Dict[str, str]] = []

    def attempt(field, parse, *args, **kwargs):
        try:
            return parse(*args, **kwargs)
        except ValueError as e:
            errors.append({"field": field, "message": str(e)})
            return None

    def required(field):
        if _blank(raw.get(field)):
            errors.append({"field": field, "message": f"{field} is required"})
            return False
        return True

    pair = attempt("symbol", resolve_pair, raw.get("symbol"), raw.get("base_asset"), raw.get("quote_asset"))

    side = None
    if required("side"):
        side = str(raw["side"]).strip().upper()
        if side not in ("BUY", "SELL"):
            errors.append({"field": "side", "message": "side must be BUY or SELL"})
            side = None

    quantity = attempt("quantity", parse_amount, raw["quantity"], "quantity", positive=True,
                       maximum=MAX_QUANTITY) if required("quantity") else None
    price = attempt("price", parse_amount, raw["price"], "price", positive=True,
                    maximum=MAX_PRICE) if required("price") else None
    executed_at = attempt("executed_at", parse_time, raw["executed_at"]) if required("executed_at") else None

    quote_quantity = None
    if quantity is not None and price is not None:
        computed = quantity * price
        if _blank(raw.get("quote_quantity")):
            quote_quantity = computed.quantize(QUANTUM, rounding=ROUND_HALF_UP)
            if quote_quantity <= 0:
                errors.append({"field": "quote_quantity", "message": "quantity x price is below 0.00000001"})
            elif quote_quantity >= MAX_QUOTE_QUANTITY:
                errors.append({"field": "quote_quantity", "message": "quantity x price is too large"})
        else:
            quote_quantity = attempt("quote_quantity", parse_amount, raw["quote_quantity"], "quote_quantity",
                                     positive=True, maximum=MAX_QUOTE_QUANTITY - QUANTUM)
            # Exchanges round the total; anything further off than 1% is a
            # mixed-up column, not rounding.
            if quote_quantity is not None and abs(quote_quantity - computed) > computed / 100 + QUANTUM:
                errors.append({
                    "field": "quote_quantity",
                    "message": f"quote_quantity {_plain(quote_quantity)} does not match quantity x price "
                               f"({_plain(computed.quantize(QUANTUM, rounding=ROUND_HALF_UP))})",
                })

    commission = ZERO
    commission_asset = None
    if not _blank(raw.get("fee")):
        commission = attempt("fee", parse_amount, raw["fee"], "fee", positive=False, maximum=MAX_QUANTITY)
    if not _blank(raw.get("fee_asset")):
        commission_asset = str(raw["fee_asset"]).strip().upper()
        if not _FEE_ASSET_RE.match(commission_asset):
            errors.append({"field": "fee_asset", "message": "fee_asset must be 1-10 letters or digits"})
    if commission is not None and commission > 0 and commission_asset is None:
        errors.append({"field": "fee_asset", "message": "fee_asset is required when a fee is given"})
    if commission is not None and commission == 0:
        commission_asset = None
    if (commission and quantity is not None and pair is not None
            and commission_asset == pair[1] and commission >= quantity):
        errors.append({"field": "fee", "message": "a fee in the base asset must be smaller than the quantity"})

    order_type = UNKNOWN_ORDER_TYPE
    if not _blank(raw.get("order_type")):
        order_type = str(raw["order_type"]).strip().upper()
        if order_type not in _ORDER_TYPES:
            errors.append({"field": "order_type", "message": "order_type must be MARKET or LIMIT"})

    notes = attempt("notes", clean_notes, raw.get("notes"))

    external_id = None
    if not _blank(raw.get("external_id")):
        external_id = str(raw["external_id"]).strip()
        if not _EXTERNAL_ID_RE.match(external_id):
            errors.append({
                "field": "external_id",
                "message": f"external_id may be up to {MAX_EXTERNAL_ID_LENGTH} letters, digits or . _ : -",
            })

    if errors:
        return None, errors
    return TradeInput(
        symbol=pair[0], base=pair[1], quote=pair[2], side=side, quantity=quantity, price=price,
        quote_quantity=quote_quantity, commission=commission, commission_asset=commission_asset,
        executed_at=executed_at, order_type=order_type, notes=notes, external_id=external_id, row=row,
    ), []


# ── De-duplication ──────────────────────────────────────────────────────────

def _fingerprint(trade: TradeInput) -> str:
    symbol, side, quantity, price, moment = trade.content_key
    material = "|".join((symbol, side, _plain(quantity), _plain(price), moment.isoformat()))
    return hashlib.sha256(material.encode("ascii")).hexdigest()[:40]


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


@dataclass
class ImportPlan:
    to_insert: List[Tuple[TradeInput, str]]  # (trade, stored dedup key)
    duplicates: List[Dict[str, Any]]


def plan_import(db: Session, user_id: int, trades: List[TradeInput], duplicate_rows: str = "skip",
                exclude_trade_id: Optional[int] = None) -> ImportPlan:
    """Decide which of `trades` are new (see the module docstring for the rule).

    `exclude_trade_id` leaves one stored trade out of the comparison: the trade
    being edited is not a duplicate of itself.
    """
    if not trades:
        return ImportPlan([], [])
    symbols = sorted({t.symbol for t in trades})
    first = min(t.executed_at for t in trades).replace(microsecond=0)
    last = max(t.executed_at for t in trades).replace(microsecond=0) + timedelta(seconds=1)

    stored_by_content: Dict[Tuple, List[int]] = {}
    used_keys: set = set()
    for chunk in _chunks(symbols, 200):
        rows = (
            db.query(Trade.id, Trade.symbol, Trade.side, Trade.quantity, Trade.price,
                     Trade.executed_at, Trade.binance_trade_id)
            .filter(Trade.user_id == user_id, Trade.symbol.in_(chunk),
                    Trade.executed_at >= first, Trade.executed_at < last)
            .order_by(Trade.id)
            .all()
        )
        for trade_id, symbol, side, quantity, price, executed_at, stored_key in rows:
            if trade_id == exclude_trade_id:
                continue
            key = (symbol, side, quantity, price, executed_at.replace(microsecond=0))
            stored_by_content.setdefault(key, []).append(trade_id)
            if stored_key:
                used_keys.add((symbol, stored_key))

    stored_by_external: Dict[Tuple[str, str], int] = {}
    external_keys = sorted({f"x:{t.external_id}" for t in trades if t.external_id})
    for chunk in _chunks(external_keys, _LOOKUP_CHUNK):
        rows = (
            db.query(Trade.id, Trade.symbol, Trade.binance_trade_id)
            .filter(Trade.user_id == user_id, Trade.symbol.in_(symbols), Trade.binance_trade_id.in_(chunk))
            .all()
        )
        for trade_id, symbol, stored_key in rows:
            if trade_id != exclude_trade_id:
                stored_by_external[(symbol, stored_key)] = trade_id

    plan = ImportPlan([], [])
    seen_in_file: Dict[Tuple, int] = {}
    first_row_of: Dict[Tuple, Optional[int]] = {}
    seen_external: Dict[Tuple[str, str], Optional[int]] = {}

    def duplicate(trade, reason, **extra):
        plan.duplicates.append({"row": trade.row, "reason": reason, **extra})

    for trade in trades:
        if trade.external_id:
            key = (trade.symbol, f"x:{trade.external_id}")
            if key in stored_by_external:
                duplicate(trade, "already_recorded", existing_trade_id=stored_by_external[key])
            elif key in seen_external:
                duplicate(trade, "repeated_in_file", first_row=seen_external[key])
            else:
                seen_external[key] = trade.row
                plan.to_insert.append((trade, key[1]))
            continue

        content = trade.content_key
        occurrence = seen_in_file.get(content, 0) + 1
        seen_in_file[content] = occurrence
        first_row_of.setdefault(content, trade.row)
        stored = stored_by_content.get(content, [])

        if duplicate_rows not in ("keep", "force") and occurrence > 1:
            duplicate(trade, "repeated_in_file", first_row=first_row_of[content])
            continue
        # "force" is the caller saying this really is another fill (a manual
        # entry with allow_duplicate); a file import never uses it, so a file
        # imported twice still adds nothing the second time.
        if duplicate_rows != "force" and occurrence <= len(stored):
            duplicate(trade, "already_recorded", existing_trade_id=stored[occurrence - 1])
            continue
        fingerprint = _fingerprint(trade)
        number = 1
        while (trade.symbol, f"m:{fingerprint}:{number}") in used_keys:
            number += 1
        stored_key = f"m:{fingerprint}:{number}"
        used_keys.add((trade.symbol, stored_key))
        plan.to_insert.append((trade, stored_key))
    return plan


# ── Reads ───────────────────────────────────────────────────────────────────

def _iso(moment: Optional[datetime]) -> Optional[str]:
    return moment.isoformat() if moment is not None else None


def _trade_query(db: Session, user_id: int):
    quote_asset = aliased(Asset)
    return (
        db.query(
            Trade.id, Trade.binance_order_id, Trade.binance_trade_id, Trade.symbol, Trade.side,
            Trade.order_type, Trade.quantity, Trade.price, Trade.quote_quantity, Trade.commission,
            Trade.commission_asset, Trade.executed_at, Trade.created_at, Trade.realized_pnl_usd,
            Trade.realized_pnl_percentage, Trade.notes, Trade.import_source,
            Asset.symbol.label("base_symbol"), quote_asset.symbol.label("quote_symbol"),
        )
        .join(Asset, Trade.base_asset_id == Asset.id)
        .join(quote_asset, Trade.quote_asset_id == quote_asset.id)
        .filter(Trade.user_id == user_id)
    )


def _trade_payload(row) -> Dict[str, Any]:
    """The shape /api/trades uses for a trade, plus notes and where it came from."""
    return {
        "id": row.id,
        "binance_order_id": row.binance_order_id,
        "binance_trade_id": row.binance_trade_id,
        "symbol": row.symbol,
        "base_asset": row.base_symbol,
        "quote_asset": row.quote_symbol,
        "side": row.side,
        "order_type": row.order_type,
        "quantity": row.quantity,
        "price": row.price,
        "quote_quantity": row.quote_quantity,
        "commission": row.commission,
        "commission_asset": row.commission_asset,
        "executed_at": _iso(row.executed_at),
        "created_at": _iso(row.created_at),
        "realized_pnl_usd": row.realized_pnl_usd,
        "realized_pnl_percentage": row.realized_pnl_percentage,
        "notes": row.notes,
        "import_source": row.import_source,
        "editable": row.import_source in MANUAL_SOURCES,
    }


def load_trade_payloads(db: Session, user_id: int, trade_ids: Iterable[int]) -> List[Dict[str, Any]]:
    trade_ids = list(trade_ids)
    if not trade_ids:
        return []
    rows = _trade_query(db, user_id).filter(Trade.id.in_(trade_ids)).order_by(Trade.id).all()
    return [_trade_payload(row) for row in rows]


def list_manual_trades(db: Session, user_id: int, page: int, page_size: int,
                       source: Optional[str] = None) -> Dict[str, Any]:
    sources = (source,) if source else MANUAL_SOURCES
    condition = Trade.import_source.in_(sources)
    total = db.query(func.count(Trade.id)).filter(Trade.user_id == user_id, condition).scalar()
    rows = (
        _trade_query(db, user_id).filter(condition)
        .order_by(Trade.executed_at.desc(), Trade.id.desc())
        .offset((page - 1) * page_size).limit(page_size).all()
    )
    total_pages = (total + page_size - 1) // page_size
    return {
        "trades": [_trade_payload(row) for row in rows],
        "pagination": {
            "total_count": total, "page": page, "page_size": page_size, "total_pages": total_pages,
            "has_next": page < total_pages, "has_previous": page > 1,
        },
    }


# ── Writes ──────────────────────────────────────────────────────────────────

def _check_ceilings(db: Session, user_id: int, new_trades: List[TradeInput],
                    adding: Optional[int] = None) -> List[str]:
    """Enforce the per-user ceilings; returns the asset symbols that do not exist yet.

    `adding` is how many rows the request adds (default: all of `new_trades`;
    0 for an edit, which names assets but adds no row).
    """
    adding = len(new_trades) if adding is None else adding
    stored_count = (
        db.query(func.count(Trade.id))
        .filter(Trade.user_id == user_id, Trade.import_source.in_(MANUAL_SOURCES))
        .scalar()
    )
    if adding and stored_count + adding > MAX_LEDGER_TRADES:
        raise ValidationError(
            f"An account can hold at most {MAX_LEDGER_TRADES} manual or CSV trades "
            f"({stored_count} stored, {adding} more requested).",
            {"limit": MAX_LEDGER_TRADES, "stored": stored_count},
        )

    wanted: List[str] = []
    for trade in new_trades:
        for symbol in (trade.base, trade.quote):
            if symbol not in wanted:
                wanted.append(symbol)
    known = {
        symbol for (symbol,) in db.query(Asset.symbol).filter(Asset.symbol.in_(wanted)).all()
    } if wanted else set()
    new_assets = [symbol for symbol in wanted if symbol not in known]
    if len(new_assets) > MAX_NEW_ASSETS_PER_REQUEST:
        raise ValidationError(
            f"This request names {len(new_assets)} assets VaultX has never seen; at most "
            f"{MAX_NEW_ASSETS_PER_REQUEST} can be added at once. Check the asset symbols.",
            {"new_assets": new_assets[:50], "limit": MAX_NEW_ASSETS_PER_REQUEST},
        )

    held = {
        symbol for (symbol,) in (
            db.query(Asset.symbol)
            .join(Trade, Trade.base_asset_id == Asset.id)
            .filter(Trade.user_id == user_id, Trade.import_source.in_(MANUAL_SOURCES))
            .distinct().all()
        )
    }
    total_assets = len(held | {t.base for t in new_trades})
    if total_assets > MAX_LEDGER_ASSETS:
        raise ValidationError(
            f"Manual and CSV trades can cover at most {MAX_LEDGER_ASSETS} different assets per account.",
            {"limit": MAX_LEDGER_ASSETS},
        )
    return new_assets


def _trade_columns(trade: TradeInput, stored_key: str, source: str, asset_ids: Dict[str, int]) -> Dict[str, Any]:
    return {
        "binance_order_id": trade.external_id or source,
        "binance_trade_id": stored_key,
        "symbol": trade.symbol,
        "base_asset_id": asset_ids[trade.base],
        "quote_asset_id": asset_ids[trade.quote],
        "side": trade.side,
        "order_type": trade.order_type,
        "quantity": trade.quantity,
        "price": trade.price,
        "quote_quantity": trade.quote_quantity,
        "commission": trade.commission,
        "commission_asset": trade.commission_asset,
        "executed_at": trade.executed_at,
        "notes": trade.notes,
    }


def _uncovered_sell_warnings(payloads: List[Dict[str, Any]]) -> List[str]:
    if any(p["side"] == "SELL" and p["realized_pnl_usd"] is None for p in payloads):
        return [
            "A SELL has no realized P&L: it sells more than the trades recorded before it "
            "bought, or its quote asset had no USD price at the time."
        ]
    return []


def import_trades(db: Session, user_id: int, trades: List[TradeInput], source: str, *,
                  duplicate_rows: str = "skip", dry_run: bool = False) -> Dict[str, Any]:
    """Store new trades and bring realized P&L (and ledger holdings) up to date.

    All or nothing: one transaction. With `dry_run` nothing is written, and the
    result says what would be. Blocking: call from a worker thread.
    """
    wrote = False
    replay = LedgerReplay()
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id)
        plan = plan_import(db, user_id, trades, duplicate_rows)
        new_trades = [trade for trade, _key in plan.to_insert]
        new_assets = _check_ceilings(db, user_id, new_trades)

        result: Dict[str, Any] = {
            "new_trades": len(new_trades),
            "duplicates": plan.duplicates,
            "new_assets": new_assets,
            "trade_ids": [],
            "holdings": mode.describe(False),
        }
        if dry_run or not new_trades:
            db.rollback()
            if dry_run:
                # What a real run would do to holdings, without doing it.
                result["holdings"]["would_update"] = bool(mode.ledger and new_trades)
            return result

        asset_ids: Dict[str, int] = {}
        for trade in new_trades:
            for symbol in (trade.base, trade.quote):
                if symbol not in asset_ids:
                    asset_ids[symbol] = get_or_create_asset(db, symbol).id

        rows = [
            {
                "user_id": user_id,
                "status": "FILLED",
                "import_source": source,
                **_trade_columns(trade, stored_key, source, asset_ids),
            }
            for trade, stored_key in plan.to_insert
        ]
        table = Trade.__table__
        statement = table.insert().returning(table.c.id)
        trade_ids: List[int] = []
        for chunk in _chunks(rows, _INSERT_CHUNK):
            trade_ids.extend(row[0] for row in db.execute(statement, chunk).all())

        result["holdings"] = apply_trade_list_change(db, user_id, mode, replay)
        result["trade_ids"] = trade_ids
        result["trades"] = load_trade_payloads(db, user_id, trade_ids[:50])
        db.commit()
        wrote = True
        return result
    except IntegrityError:
        # Only reachable when another writer slipped the same trade in outside
        # the ledger lock; the unique key caught it.
        db.rollback()
        raise DuplicateTradeError([])
    except Exception:
        db.rollback()
        raise
    finally:
        if wrote:
            publish_change(user_id, replay)


def create_manual_trade(db: Session, user_id: int, trade: TradeInput, allow_duplicate: bool = False) -> Dict[str, Any]:
    """Store one hand-entered trade. Raises DuplicateTradeError unless allowed."""
    result = import_trades(db, user_id, [trade], MANUAL_SOURCE,
                           duplicate_rows="force" if allow_duplicate else "skip")
    if not result["trade_ids"]:
        raise DuplicateTradeError([d["existing_trade_id"] for d in result["duplicates"] if d.get("existing_trade_id")])
    payloads = result.get("trades") or []
    return {
        "trade": payloads[0] if payloads else None,
        "holdings": result["holdings"],
        "new_assets": result["new_assets"],
        "warnings": _uncovered_sell_warnings(payloads),
    }


def _editable_trade(db: Session, user_id: int, trade_id: int) -> Trade:
    # Above the INTEGER range the lookup itself would fail; no such row can exist.
    trade = (
        db.query(Trade).filter(Trade.id == trade_id, Trade.user_id == user_id).with_for_update().first()
        if 0 < trade_id <= 2_147_483_647 else None
    )
    if trade is None:
        raise NotFoundError(f"Trade with ID {trade_id} not found")
    if trade.import_source not in MANUAL_SOURCES:
        raise ImportedRecordReadOnlyError("trade")
    return trade


def update_manual_trade(db: Session, user_id: int, trade_id: int, trade: TradeInput,
                        allow_duplicate: bool = False) -> Dict[str, Any]:
    """Replace every field of a manual/CSV trade. Blocking."""
    wrote = False
    replay = LedgerReplay()
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id)
        stored = _editable_trade(db, user_id, trade_id)

        plan = plan_import(db, user_id, [trade], "force" if allow_duplicate else "skip",
                           exclude_trade_id=trade_id)
        if not plan.to_insert:
            raise DuplicateTradeError(
                [d["existing_trade_id"] for d in plan.duplicates if d.get("existing_trade_id")]
            )
        _trade, stored_key = plan.to_insert[0]
        new_assets = _check_ceilings(db, user_id, [trade], adding=0)
        asset_ids = {symbol: get_or_create_asset(db, symbol).id for symbol in (trade.base, trade.quote)}
        for name, value in _trade_columns(trade, stored_key, stored.import_source, asset_ids).items():
            setattr(stored, name, value)
        db.flush()

        holdings = apply_trade_list_change(db, user_id, mode, replay)
        payloads = load_trade_payloads(db, user_id, [trade_id])
        db.commit()
        wrote = True
        return {
            "trade": payloads[0] if payloads else None,
            "holdings": holdings,
            "new_assets": new_assets,
            "warnings": _uncovered_sell_warnings(payloads),
        }
    except IntegrityError:
        db.rollback()
        raise DuplicateTradeError([])
    except Exception:
        db.rollback()
        raise
    finally:
        if wrote:
            publish_change(user_id, replay)


def delete_manual_trade(db: Session, user_id: int, trade_id: int) -> Dict[str, Any]:
    """Delete a manual/CSV trade and re-derive everything that depended on it. Blocking."""
    wrote = False
    replay = LedgerReplay()
    try:
        take_ledger_lock(db, user_id)
        mode = holdings_mode(db, user_id)
        stored = _editable_trade(db, user_id, trade_id)
        deleted = load_trade_payloads(db, user_id, [trade_id])
        db.delete(stored)
        db.flush()
        holdings = apply_trade_list_change(db, user_id, mode, replay)
        db.commit()
        wrote = True
        return {"deleted": deleted[0] if deleted else {"id": trade_id}, "holdings": holdings}
    except Exception:
        db.rollback()
        raise
    finally:
        if wrote:
            publish_change(user_id, replay)


def update_trade_notes(db: Session, user_id: int, trade_id: int, notes: Optional[str]) -> Dict[str, Any]:
    """Set or clear the notes of any of the user's trades, imported ones included. Blocking."""
    try:
        trade = (
            db.query(Trade).filter(Trade.id == trade_id, Trade.user_id == user_id).with_for_update().first()
            if 0 < trade_id <= 2_147_483_647 else None
        )
        if trade is None:
            raise NotFoundError(f"Trade with ID {trade_id} not found")
        trade.notes = notes
        db.flush()
        payloads = load_trade_payloads(db, user_id, [trade_id])
        db.commit()
    except Exception:
        db.rollback()
        raise
    publish_change(user_id)
    return {"trade": payloads[0] if payloads else None}
