"""
Symbol handling shared by every analytics/P&L/trades route.

Callers pass either a base asset ("BTC") or a trading pair ("BTCUSDT"); routes
used to disagree on which one they wanted. `resolve_symbol` accepts both and
always yields the base asset, so a route can match all of that asset's pairs.
"""
import re
from dataclasses import dataclass
from typing import Optional, Tuple

from sqlalchemy.orm import Session

from core.errors import NotFoundError, ValidationError
from database.models import Asset

# Mirrors api.trade_import.QUOTE_ASSETS / USD_QUOTE_ASSETS. Kept here as well
# because api.trade_import imports this package (via trade_stats), so importing
# it back at module load would be circular.
_QUOTE_ASSETS = ['USDT', 'FDUSD', 'BUSD', 'USDC', 'TUSD', 'USDP', 'DAI', 'BTC', 'ETH', 'BNB']
USD_QUOTE_ASSETS = frozenset({'USDT', 'USDC', 'BUSD', 'FDUSD', 'TUSD', 'DAI', 'USDP'})


def split_pair(symbol: str) -> Optional[Tuple[str, str]]:
    """('BTC', 'USDT') for a trading pair like 'BTCUSDT'; None if it is not one.

    Delegates to api.trade_import.split_symbol, the canonical rule, when that
    module can be imported; the Binance client stack it depends on is optional
    for analytics.
    """
    symbol = symbol.upper()
    try:
        from api.trade_import import split_symbol as canonical_split
    except Exception:
        canonical_split = None
    if canonical_split is not None:
        try:
            base, quote = canonical_split(symbol)
        except ValueError:
            return None
        return (base, quote) if base and quote and base + quote == symbol else None

    for quote in _QUOTE_ASSETS:
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return symbol[: -len(quote)], quote
    return None


_SYMBOL_RE = re.compile(r'^[A-Z0-9]{1,20}$')


def validate_symbol(raw: str) -> str:
    """Uppercased symbol, or a 422 if it is not 1-20 alphanumerics."""
    symbol = (raw or "").strip().upper()
    if not _SYMBOL_RE.match(symbol):
        raise ValidationError("Invalid symbol: use 1-20 letters or digits, e.g. BTC or BTCUSDT")
    return symbol


@dataclass(frozen=True)
class ResolvedSymbol:
    requested: str            # validated, uppercased input
    base: str                 # base asset symbol
    asset: Optional[Asset]    # None when the base asset is not in the assets table
    pair: Optional[str]       # the trading pair, only when the caller passed one


def resolve_symbol(db: Session, raw: str, required: bool = False) -> ResolvedSymbol:
    """Resolve a base asset or trading pair to its base asset.

    An exact asset match wins, so an asset whose own ticker happens to end in a
    quote suffix is not split. `required=True` turns an unknown asset into a 404.
    """
    symbol = validate_symbol(raw)
    asset = db.query(Asset).filter(Asset.symbol == symbol).first()
    if asset:
        return ResolvedSymbol(symbol, symbol, asset, None)

    split = split_pair(symbol)
    if split:
        asset = db.query(Asset).filter(Asset.symbol == split[0]).first()
    if asset is None and required:
        raise NotFoundError(f"Unknown symbol: {symbol}")
    return ResolvedSymbol(symbol, split[0] if split else symbol, asset, symbol if split else None)
