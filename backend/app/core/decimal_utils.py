"""Shared helpers for Decimal money math and for serializing it without precision loss."""
import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from typing import Optional

ZERO = Decimal("0")

# Money columns are DECIMAL(20,8); percentages are reported to 4 places.
MONEY_QUANTUM = Decimal("0.00000001")
PERCENT_QUANTUM = Decimal("0.0001")


def to_decimal(value) -> Optional[Decimal]:
    """Decimal from a DB/JSON value, or None when there is no value."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def percent(numerator: Optional[Decimal], denominator: Optional[Decimal]) -> Decimal:
    """`numerator / denominator` as a percentage, quantized to 4 places.

    A non-positive or missing base has no meaningful percentage, so it yields 0
    rather than a division error or a sign-flipped ratio.
    """
    if numerator is None or denominator is None or denominator <= 0:
        return ZERO.quantize(PERCENT_QUANTUM)
    return (numerator / denominator * 100).quantize(PERCENT_QUANTUM, rounding=ROUND_HALF_EVEN)


def format_decimal(value: Decimal) -> Optional[str]:
    """Plain fixed-point string, at most 8 decimal places, never an exponent.

    `str(Decimal)` switches to scientific notation for small or zero-scaled
    values ("0E-8", "1.3E-29"), and products of two DECIMAL(20,8) columns carry
    16 places; neither is a form a JSON consumer should have to parse.
    """
    if not value.is_finite():
        return None
    if value.as_tuple().exponent < -8:
        try:
            value = value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_EVEN)
        except InvalidOperation:
            # More than 28 significant digits once scaled to 8 places; emit as is.
            pass
    if value == 0:
        # Avoids "-0.00000000" and "0E+8".
        value = abs(value) if value.as_tuple().exponent <= 0 else ZERO
    return format(value, "f")


def stringify_decimals(obj):
    """Recursively convert Decimal values to strings for JSON output.

    Monetary columns are stored as DECIMAL(20,8); casting them to float on the
    way out (float(value)) silently loses precision (e.g. 0.1+0.2 drift). Emitting
    them as strings preserves the exact stored value. Applied to the whole
    response at the end so internal math/sorting still runs on real Decimals.

    Non-finite numbers (NaN/Infinity, Decimal or float) become null: they are
    not valid JSON and would otherwise fail the whole response.
    """
    if isinstance(obj, Decimal):
        return format_decimal(obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: stringify_decimals(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [stringify_decimals(v) for v in obj]
    return obj
