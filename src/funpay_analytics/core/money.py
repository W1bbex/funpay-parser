from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any


_CURRENCY_TOKEN_PATTERN = r"(?:[₽$€¥£₴₸]|(?:RUB|RUR|USD|EUR|UAH|KZT|BYN|GBP|руб\.?|р\.?))"
_UNIT_DENOM_RE = re.compile(r"^(?:\d+\s*)?[a-zA-Zа-яА-ЯёЁ]+\.?$")
_STRICT_NUMBER_PATTERN = (
    r"(?:"
    r"\.\d+"
    r"|\d{1,3}(?:\.\d{3})+\.\d{2}"
    r"|\d{1,3}(?:\.\d{3})+,\d+"
    r"|\d{1,3}(?:,\d{3})+\.\d+"
    r"|\d{1,3}(?: \d{3})+(?:[.,]\d+)?"
    r"|\d{1,3}(?:,\d{3})+"
    r"|\d+(?:[.,]\d+)?"
    r")"
)
_STRICT_PRICE_RE = re.compile(
    rf"^(?:{_CURRENCY_TOKEN_PATTERN}\s*)?(?P<num>{_STRICT_NUMBER_PATTERN})(?:\s*{_CURRENCY_TOKEN_PATTERN})?$",
    re.IGNORECASE,
)


def _normalize_numeric_token(num: str) -> str:
    """Normalizes a validated numeric price token into canonical `<int>[.<frac>]` form."""
    if num.startswith("."):
        return "0" + num
    if " " in num:
        return num.replace(" ", "").replace(",", ".")
    if "," in num and "." in num:
        if num.rfind(".") > num.rfind(","):
            return num.replace(",", "")
        return num.replace(".", "").replace(",", ".")
    if "," in num:
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", num):
            return num.replace(",", "")
        return num.replace(",", ".")
    if num.count(".") > 1:
        parts = num.split(".")
        return "".join(parts[:-1]) + "." + parts[-1]
    return num


def _clean_price_string(val: str) -> str:
    """Parses currency strings via strict numeric + currency + unit-denominator grammar."""
    raw = re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()
    if not raw:
        return ""

    # Allow only a single per-unit denominator tail containing unit letters (e.g., "10 руб. / 1 шт.")
    if "/" in raw:
        left, right = raw.split("/", 1)
        right_clean = right.strip()
        if not right_clean or not _UNIT_DENOM_RE.fullmatch(right_clean):
            return ""
        raw = left.strip()
        if not raw:
            return ""

    match = _STRICT_PRICE_RE.fullmatch(raw)
    if match is None:
        return ""

    return _normalize_numeric_token(match.group("num"))


def to_price_minor(price_val: Any) -> int:
    """Safely converts price value (number or formatted currency string) into minor units (kopecks/cents)."""
    if price_val is None:
        raise ValueError("Цена не может быть None")
    if isinstance(price_val, bool):
        raise ValueError("Цена не может быть boolean")
    if isinstance(price_val, (int, float, Decimal)):
        try:
            val = Decimal(str(price_val))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"Невозможно преобразовать цену {price_val} в Decimal: {exc}") from exc
        if not val.is_finite() or val < 0:
            raise ValueError(f"Некорректное числовое значение цены: {price_val}")
        return int((val * Decimal("100")).to_integral_value())

    cleaned = _clean_price_string(str(price_val))
    if not cleaned:
        raise ValueError(f"Некорректная цена: {price_val}")

    match = re.fullmatch(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        raise ValueError(f"Некорректная цена: {price_val}")
    try:
        val = Decimal(cleaned)
        if not val.is_finite() or val < 0:
            raise ValueError(f"Некорректная цена: {price_val}")
        return int((val * Decimal("100")).to_integral_value())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Невозможно преобразовать цену {price_val} в Decimal: {exc}") from exc


def parse_price(val: Any) -> float:
    """Safely extracts numeric float price from float, int, or currency string."""
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        num = float(val)
        return num if (math.isfinite(num) and num >= 0) else 0.0

    cleaned = _clean_price_string(str(val))
    if not cleaned:
        return 0.0
    try:
        num = float(cleaned)
        return num if (math.isfinite(num) and num >= 0) else 0.0
    except ValueError:
        return 0.0


__all__ = ["parse_price", "to_price_minor"]
