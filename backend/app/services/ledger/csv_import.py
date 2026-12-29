"""Reading a trade-history CSV into rows for `services.ledger.trades.normalize_trade`.

Three layouts are recognised from the header row alone:

generic
    VaultX's own documented layout (`GENERIC_COLUMNS`). Column order is free,
    header names are case-insensitive and a few aliases are accepted.

binance_spot
    Binance's "Spot Trade History" export:
        Date(UTC), Pair, Side, Price, Executed, Amount, Fee
    where Executed, Amount and Fee carry their asset as a suffix
    ("0.00100000BTC", "57.00000000USDT", "0.00000100BTC").

binance_spot_legacy
    The older Binance trade-history export:
        Date(UTC), Market, Type, Price, Amount, Total, Fee, Fee Coin

A header that matches none of them is an error that names the columns found
and the columns expected: a file is never imported on a guess. Both Binance
layouts state times in UTC and carry no trade id, so their rows are identified
by content (see `services.ledger.trades`).

Parsing is pure (no database, no I/O) and never raises for a bad row: every
problem is returned as a row error so the caller can report all of them.
"""
import csv
import io
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from api.trade_import import QUOTE_ASSETS
from core.errors import APIError, ValidationError

MAX_CSV_BYTES = int(os.getenv("TRADE_CSV_MAX_BYTES", str(2 * 1024 * 1024)))
# The layouts have at most twelve; exports from elsewhere carry a few more.
MAX_CSV_COLUMNS = 100
MAX_CSV_ROWS = int(os.getenv("TRADE_CSV_MAX_ROWS", "5000"))
# A cell longer than this is not a trade field (notes are capped at 2000).
_MAX_CELL_CHARS = 4000

FORMAT_GENERIC = "generic"
FORMAT_BINANCE = "binance_spot"
FORMAT_BINANCE_LEGACY = "binance_spot_legacy"
FORMATS = (FORMAT_GENERIC, FORMAT_BINANCE, FORMAT_BINANCE_LEGACY)

# name, required, description
GENERIC_COLUMNS: List[Tuple[str, bool, str]] = [
    ("executed_at", True, "When the trade executed, UTC. ISO 8601 (2026-03-01T14:30:00Z or 2026-03-01 14:30:00) "
                          "or a Unix timestamp in seconds or milliseconds."),
    ("symbol", True, "Trading pair: BTCUSDT or BTC/USDT. May be left out when base_asset and quote_asset are given."),
    ("side", True, "BUY or SELL (of the base asset)."),
    ("quantity", True, "Amount of the base asset bought or sold. Up to 8 decimal places."),
    ("price", True, "Price of one unit of the base asset, in the quote asset."),
    ("quote_quantity", False, "Total in the quote asset. Defaults to quantity x price; must agree with it within 1%."),
    ("fee", False, "Fee charged, in fee_asset. Defaults to 0."),
    ("fee_asset", False, "Asset the fee was charged in (required when fee is above 0)."),
    ("notes", False, "Free text, up to 2000 characters."),
    ("external_id", False, "Your own id for the trade. When present, a trade is identified by it instead of by its content."),
    ("base_asset", False, "Base asset, with quote_asset, instead of symbol (for pairs that cannot be split unambiguously)."),
    ("quote_asset", False, "Quote asset, with base_asset."),
]
GENERIC_HEADER = "executed_at,symbol,side,quantity,price,quote_quantity,fee,fee_asset,notes,external_id"
GENERIC_EXAMPLE = (
    GENERIC_HEADER + "\n"
    "2026-03-01T14:30:00Z,BTCUSDT,BUY,0.05,60000,3000,3,USDT,first buy,\n"
    "2026-03-04 09:15:00,ETH/BTC,BUY,1.5,0.05,0.075,0.0015,ETH,,\n"
    "2026-03-09T18:00:00Z,BTCUSDT,SELL,0.02,65000,1300,0.002,BNB,took some profit,my-id-42\n"
)

_GENERIC_ALIASES = {
    "executed_at": ("executed_at", "date", "datetime", "timestamp", "time", "date(utc)"),
    "symbol": ("symbol", "pair", "market"),
    "side": ("side", "type"),
    "quantity": ("quantity", "qty"),
    "price": ("price",),
    "quote_quantity": ("quote_quantity", "total", "quote_qty"),
    "fee": ("fee", "commission"),
    "fee_asset": ("fee_asset", "fee_coin", "commission_asset", "fee_currency"),
    "notes": ("notes", "note"),
    "external_id": ("external_id", "trade_id", "id"),
    "base_asset": ("base_asset", "base"),
    "quote_asset": ("quote_asset", "quote"),
}
_GENERIC_LOOKUP = {alias: name for name, aliases in _GENERIC_ALIASES.items() for alias in aliases}

_BINANCE_HEADER = ("date(utc)", "pair", "side", "price", "executed", "amount", "fee")
_BINANCE_LEGACY_HEADER = ("date(utc)", "market", "type", "price", "amount", "total", "fee", "fee_coin")

# "57.00000000USDT" / "1,234.50USDT": a number, then an asset that starts with a letter.
_SUFFIXED_RE = re.compile(r"^([0-9][0-9,]*(?:\.[0-9]*)?)([A-Z][A-Z0-9]*)$")
_NUMBER_PREFIX_RE = re.compile(r"^[0-9][0-9,]*(?:\.[0-9]*)?$")


class PayloadTooLargeError(APIError):
    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message=message, status_code=413, error_code="PAYLOAD_TOO_LARGE", details=details)


@dataclass
class ParsedCsv:
    format: str
    rows_total: int = 0                                         # data rows, blank lines excluded
    rows: List[Dict[str, Any]] = field(default_factory=list)   # normalize_trade input, each with "row"
    errors: List[Dict[str, Any]] = field(default_factory=list)  # {row, field, message}


def _normalize_header(cell: str) -> str:
    return re.sub(r"\s+", "_", cell.strip().lower())


def _delimiter(header_line: str) -> str:
    counts = {d: header_line.count(d) for d in (",", ";", "\t")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] > 0 else ","


def _detect(header: List[str], requested: str) -> Tuple[str, Dict[str, int]]:
    """(format, {field: column index}). Raises ValidationError for an unknown layout."""
    if len(header) > MAX_CSV_COLUMNS:
        raise ValidationError(f"The CSV has {len(header)} columns; at most {MAX_CSV_COLUMNS} are expected.")
    names = [_normalize_header(cell) for cell in header]
    duplicates = sorted(n for n, times in Counter(names).items() if n and times > 1)
    if duplicates:
        raise ValidationError(f"The CSV header repeats a column: {', '.join(duplicates)}")
    present = set(names)
    index = {name: i for i, name in enumerate(names)}

    def expected():
        return {
            "found_columns": [cell.strip() for cell in header][:40],
            "expected": {
                FORMAT_GENERIC: GENERIC_HEADER,
                FORMAT_BINANCE: "Date(UTC),Pair,Side,Price,Executed,Amount,Fee",
                FORMAT_BINANCE_LEGACY: "Date(UTC),Market,Type,Price,Amount,Total,Fee,Fee Coin",
            },
        }

    is_binance = present.issuperset(_BINANCE_HEADER)
    is_legacy = present.issuperset(_BINANCE_LEGACY_HEADER)
    if requested in (FORMAT_BINANCE, FORMAT_BINANCE_LEGACY):
        wanted = is_binance if requested == FORMAT_BINANCE else is_legacy
        if not wanted:
            raise ValidationError(f"The CSV header is not the {requested} layout.", expected())
        return requested, index
    if requested == "auto":
        # "Executed" only exists in the current export and "Fee Coin" only in the
        # legacy one, so the two cannot be confused with each other or with the
        # generic layout (which has neither column).
        if is_binance:
            return FORMAT_BINANCE, index
        if is_legacy:
            return FORMAT_BINANCE_LEGACY, index

    mapping: Dict[str, int] = {}
    for i, name in enumerate(names):
        target = _GENERIC_LOOKUP.get(name)
        if target is None:
            continue  # unknown columns are ignored
        if target in mapping:
            raise ValidationError(
                f"The CSV header has two columns for {target}: '{header[mapping[target]].strip()}' and '{header[i].strip()}'"
            )
        mapping[target] = i
    missing = [name for name in ("executed_at", "side", "quantity", "price") if name not in mapping]
    if "symbol" not in mapping and not ("base_asset" in mapping and "quote_asset" in mapping):
        missing.append("symbol (or base_asset and quote_asset)")
    if missing:
        raise ValidationError(
            f"Unrecognised CSV layout: missing column(s) {', '.join(missing)}.", expected()
        )
    return FORMAT_GENERIC, mapping


def _split_suffixed(text: str, candidates: Tuple[str, ...] = ()) -> Optional[Tuple[str, str]]:
    """('57.00000000', 'USDT') from '57.00000000USDT'. `candidates` are assets
    tried first as the suffix, which settles assets that start with a digit
    ('5.000000001INCH' is 5.00000000 of 1INCH when the pair says so)."""
    text = text.strip().upper().replace(" ", "")
    for asset in candidates:
        if asset and text.endswith(asset) and _NUMBER_PREFIX_RE.match(text[: -len(asset)]):
            return text[: -len(asset)], asset
    match = _SUFFIXED_RE.match(text)
    return (match.group(1), match.group(2)) if match else None


def _binance_row(cells: Dict[str, str]) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    errors: List[Dict[str, str]] = []
    pair = cells["pair"].strip().upper()
    amount = _split_suffixed(cells["amount"])
    base = quote = None
    if amount is None:
        errors.append({"field": "Amount", "message": "Amount must be a number followed by the quote asset, e.g. 57.00USDT"})
    else:
        quote = amount[1]
        if not pair.endswith(quote) or len(pair) <= len(quote):
            errors.append({"field": "Pair", "message": f"Pair {pair} does not end with the Amount asset {quote}"})
        else:
            base = pair[: -len(quote)]
    executed = _split_suffixed(cells["executed"], (base,) if base else ())
    if executed is None:
        errors.append({"field": "Executed", "message": "Executed must be a number followed by the base asset, e.g. 0.001BTC"})
    elif base and executed[1] != base:
        errors.append({"field": "Executed", "message": f"Executed is in {executed[1]} but the pair's base asset is {base}"})

    fee_text = cells["fee"].strip()
    fee = fee_asset = None
    if fee_text:
        split = _split_suffixed(fee_text, tuple(a for a in (base, quote, "BNB") if a))
        if split is None:
            errors.append({"field": "Fee", "message": "Fee must be a number followed by its asset, e.g. 0.000001BTC"})
        else:
            fee, fee_asset = split
    if errors:
        return {}, errors
    return {
        "executed_at": cells["date(utc)"],
        "base_asset": base,
        "quote_asset": quote,
        "side": cells["side"],
        "price": cells["price"],
        "quantity": executed[0],
        "quote_quantity": amount[0],
        "fee": fee,
        "fee_asset": fee_asset,
    }, []


def _legacy_row(cells: Dict[str, str]) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    return {
        "executed_at": cells["date(utc)"],
        "symbol": cells["market"],
        "side": cells["type"],
        "price": cells["price"],
        "quantity": cells["amount"],
        "quote_quantity": cells["total"],
        "fee": cells["fee"],
        "fee_asset": cells["fee_coin"],
    }, []


def read_table(text: str) -> Tuple[List[str], List[List[str]]]:
    """(header cells, data rows) of CSV text, blank lines left out. The
    delimiter is taken from the header line. Raises ValidationError for text
    that is not a CSV."""
    text = text.lstrip("\ufeff")
    if "\x00" in text:
        raise ValidationError("The CSV contains NUL characters; export it again as plain UTF-8 text.")
    lines = text.splitlines()
    first_line = next((line for line in lines if line.strip()), None)
    if first_line is None:
        raise ValidationError("The CSV is empty.")

    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(first_line))
        records = [record for record in reader if any(cell.strip() for cell in record)]
    except csv.Error as e:
        raise ValidationError(f"The CSV could not be read: {e}")
    if not records:
        raise ValidationError("The CSV is empty.")

    return records[0], records[1:]


def check_row_count(data: List[List[str]], records_name: str) -> None:
    """Refuse a file with no data rows, or with more than MAX_CSV_ROWS."""
    if not data:
        raise ValidationError(f"The CSV has a header but no {records_name}.")
    if len(data) > MAX_CSV_ROWS:
        raise PayloadTooLargeError(
            f"The CSV has {len(data)} rows; at most {MAX_CSV_ROWS} can be imported at once. Split the file.",
            {"rows": len(data), "max_rows": MAX_CSV_ROWS},
        )


def row_shape_error(record: List[str], width: int) -> Optional[str]:
    """What is wrong with a data row before any of its cells is read, or None."""
    if len(record) != width:
        return f"expected {width} columns, found {len(record)}"
    if any(len(cell) > _MAX_CELL_CHARS for cell in record):
        return "a cell is too long"
    return None


def parse_trade_csv(text: str, requested_format: str = "auto") -> ParsedCsv:
    """Read CSV text into rows ready for validation.

    Raises ValidationError for a file that cannot be read at all (empty, no
    recognisable header) and PayloadTooLargeError past MAX_CSV_ROWS. Problems
    with individual rows are returned in `errors`.
    """
    if requested_format not in ("auto",) + FORMATS:
        raise ValidationError(f"format must be one of: auto, {', '.join(FORMATS)}")
    header, data = read_table(text)
    detected, columns = _detect(header, requested_format)
    check_row_count(data, "trades")

    parsed = ParsedCsv(format=detected, rows_total=len(data))
    width = len(header)
    for number, record in enumerate(data, start=1):
        problem = row_shape_error(record, width)
        if problem is not None:
            parsed.errors.append({"row": number, "field": None, "message": problem})
            continue
        cells = {name: record[i] for name, i in columns.items()}
        if detected == FORMAT_BINANCE:
            raw, row_errors = _binance_row(cells)
        elif detected == FORMAT_BINANCE_LEGACY:
            raw, row_errors = _legacy_row(cells)
        else:
            raw, row_errors = dict(cells), []
        if row_errors:
            parsed.errors.extend({"row": number, **e} for e in row_errors)
            continue
        raw["row"] = number
        parsed.rows.append(raw)
    return parsed


def template() -> Dict[str, Any]:
    """What GET /api/trades/import/csv/template returns."""
    return {
        "format": FORMAT_GENERIC,
        "header": GENERIC_HEADER,
        "example": GENERIC_EXAMPLE,
        "columns": [
            {
                "name": name,
                "required": required,
                "description": description,
                "aliases": [a for a in _GENERIC_ALIASES[name] if a != name],
            }
            for name, required, description in GENERIC_COLUMNS
        ],
        "rules": [
            "The first row is the header. Column order is free; unknown columns are ignored.",
            "Times are UTC. Numbers use a dot as the decimal separator and at most 8 decimal places.",
            "price and quote_quantity are in the pair's quote asset, never converted to USD by you.",
            "A trade is identified by pair, side, quantity, price and time (to the second), or by "
            "external_id when given; trades already recorded are skipped, not imported twice.",
            "By default every row must be valid or nothing is imported. Use dry_run=true to check a file first.",
        ],
        "also_accepted": {
            FORMAT_BINANCE: "Binance 'Spot Trade History' export: Date(UTC),Pair,Side,Price,Executed,Amount,Fee",
            FORMAT_BINANCE_LEGACY: "Older Binance trade history export: Date(UTC),Market,Type,Price,Amount,Total,Fee,Fee Coin",
        },
        "limits": {"max_rows": MAX_CSV_ROWS, "max_bytes": MAX_CSV_BYTES},
        "known_quote_assets": list(QUOTE_ASSETS),
    }
