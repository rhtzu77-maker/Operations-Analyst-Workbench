"""Generic numeric, null, and unit normalization helpers (domain-agnostic, inspired by R12)."""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional


def to_decimal(value: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
    """Convert any numeric or string input to Decimal safely without float drift."""
    if value is None:
        return default
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            return default
        return value
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return default
        return Decimal(str(value))
    s = str(value).strip().replace(",", "")
    if not s or s.lower() in {"null", "none", "nan", "n/a", "-", "—"}:
        return default
    is_pct = s.endswith("%")
    if is_pct:
        s = s[:-1].strip()
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return default
    return dec / Decimal("100") if is_pct else dec


def safe_divide(
    numerator: Optional[Decimal],
    denominator: Optional[Decimal],
    scale: int = 6,
) -> Optional[Decimal]:
    """Exact Decimal division returning None on zero or missing denominator."""
    if numerator is None or denominator is None or denominator == 0:
        return None
    q = Decimal("1").scaleb(-scale)
    return (numerator / denominator).quantize(q, rounding=ROUND_HALF_UP)


def quantize_money(value: Decimal, places: int = 2) -> Decimal:
    q = Decimal("1").scaleb(-places)
    return value.quantize(q, rounding=ROUND_HALF_UP)


def format_value(value: Any, unit: str = "currency") -> str:
    dec = to_decimal(value)
    if dec is None:
        return "—"
    if unit == "ratio":
        pct = (dec * Decimal("100")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return f"{pct}%"
    if unit in ("units", "orders", "customers"):
        return f"{int(dec.quantize(Decimal('1'), rounding=ROUND_HALF_UP)):,}"
    return f"{quantize_money(dec, 2):,.2f}"
