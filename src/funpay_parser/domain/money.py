"""Strict currency and price parsing utilities using fixed-point hundredths (`scale=2`).

All persisted and exported `*_minor` integers represent `1/100` of the major
currency unit (regardless of ISO-4217 decimal exponent, e.g. `100 JPY` -> `10000`)
for uniform cross-table SQLite arithmetic.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_CURRENCY_TOKEN_PATTERN = r"(?:[₽$€¥£₴₸]|(?:RUB|RUR|USD|EUR|UAH|KZT|BYN|GBP|JPY|руб\.?|р\.?))"
_CURRENCY_CODE_MAP: dict[str, str] = {
    "₽": "RUB",
    "rub": "RUB",
    "rur": "RUB",
    "руб": "RUB",
    "руб.": "RUB",
    "р": "RUB",
    "р.": "RUB",
    "$": "USD",
    "usd": "USD",
    "€": "EUR",
    "eur": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "¥": "JPY",
    "jpy": "JPY",
    "₴": "UAH",
    "uah": "UAH",
    "₸": "KZT",
    "kzt": "KZT",
    "byn": "BYN",
}
_UNIT_DENOM_RE = re.compile(r"^(?:\d+\s*)?[a-zA-Zа-яА-ЯёЁ]+\.?$")
_STRICT_NUMBER_PATTERN = (
    r"(?:"
    r"\.\d+"
    r"|[1-9]\d{0,2}(?:\.\d{3})+\.\d{2}"
    r"|[1-9]\d{0,2}(?:\.\d{3})+,\d+"
    r"|[1-9]\d{0,2}(?:,\d{3})+\.\d+"
    r"|[1-9]\d{0,2}(?: \d{3})+(?:[.,]\d+)?"
    r"|[1-9]\d{0,2}(?:,\d{3})+"
    r"|\d+(?:[.,]\d+)?"
    r")"
)
_STRICT_PRICE_RE = re.compile(
    rf"^(?:(?P<cur_pre>{_CURRENCY_TOKEN_PATTERN})\s*)?(?P<num>{_STRICT_NUMBER_PATTERN})(?:\s*(?P<cur_post>{_CURRENCY_TOKEN_PATTERN}))?$",
    re.IGNORECASE,
)


def normalize_currency(currency: str | None, *, default: str = "RUB") -> str:
    """Normalize currency code strings (mapping RUR to RUB)."""
    if not isinstance(currency, str):
        return default
    cleaned = currency.strip().upper()
    if not cleaned:
        return default
    return "RUB" if cleaned == "RUR" else cleaned


def _normalize_currency_token(token: str | None) -> str | None:
    if not token:
        return None
    return _CURRENCY_CODE_MAP.get(token.strip().lower())


def _normalize_numeric_token(num: str) -> str:
    """Normalize a validated numeric price token into canonical `<int>[.<frac>]` form."""
    if num.startswith("."):
        return "0" + num
    if " " in num:
        return num.replace(" ", "").replace(",", ".")
    if "," in num and "." in num:
        if num.rfind(".") > num.rfind(","):
            return num.replace(",", "")
        return num.replace(".", "").replace(",", ".")
    if "," in num:
        if re.fullmatch(r"[1-9]\d{0,2}(?:,\d{3})+", num):
            return num.replace(",", "")
        return num.replace(",", ".")
    if num.count(".") > 1:
        parts = num.split(".")
        return "".join(parts[:-1]) + "." + parts[-1]
    return num


def _parse_price_token_and_currency(val: str) -> tuple[str, str | None]:
    """Parse currency strings via strict numeric + currency + unit-denominator grammar."""
    raw = re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()
    if not raw:
        return "", None

    # Allow only a single per-unit denominator tail containing unit letters (e.g. "10 руб. / 1 шт.")
    if "/" in raw:
        left, right = raw.split("/", 1)
        right_clean = right.strip()
        if not right_clean or not _UNIT_DENOM_RE.fullmatch(right_clean):
            return "", None
        raw = left.strip()
        if not raw:
            return "", None

    match = _STRICT_PRICE_RE.fullmatch(raw)
    if match is None:
        return "", None

    cur_pre = _normalize_currency_token(match.group("cur_pre"))
    cur_post = _normalize_currency_token(match.group("cur_post"))
    if cur_pre and cur_post and cur_pre != cur_post:
        return "", None

    return _normalize_numeric_token(match.group("num")), (cur_pre or cur_post)


def decimal_to_minor(value: Decimal) -> int:
    """Convert a finite non-negative Decimal to fixed-point hundredths (`scale=2`, ROUND_HALF_UP)."""
    if not value.is_finite() or value < 0:
        raise ValueError(f"Некорректное числовое значение цены: {value}")
    return int((value * Decimal("100")).to_integral_value(rounding=ROUND_HALF_UP))


def _numeric_to_price_minor(price_val: int | float | Decimal) -> int:
    try:
        val = Decimal(str(price_val))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Невозможно преобразовать цену {price_val} в Decimal: {exc}") from exc
    if not val.is_finite() or val < 0:
        raise ValueError(f"Некорректное числовое значение цены: {price_val}")
    return decimal_to_minor(val)


def to_price_minor(price_val: object, expected_currency: str | None = None) -> int:
    """Convert a price value (number or formatted currency string) into fixed-point minor units (`scale=2`)."""
    if price_val is None:
        raise ValueError("Цена не может быть None")
    if isinstance(price_val, bool):
        raise ValueError("Цена не может быть boolean")
    if isinstance(price_val, (int, float, Decimal)):
        return _numeric_to_price_minor(price_val)

    cleaned, detected_currency = _parse_price_token_and_currency(str(price_val))
    if not cleaned:
        raise ValueError(f"Некорректная цена: {price_val}")

    if expected_currency is not None:
        expected_code = normalize_currency(expected_currency)
        if detected_currency is not None and detected_currency != expected_code:
            raise ValueError(
                f"Несовместимая валюта цены {detected_currency} (ожидается {expected_code}): {price_val}"
            )

    if not re.fullmatch(r"\d+(?:\.\d+)?", cleaned):
        raise ValueError(f"Некорректная цена: {price_val}")

    try:
        return decimal_to_minor(Decimal(cleaned))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Невозможно преобразовать цену {price_val} в Decimal: {exc}") from exc


def extract_price_and_currency(val: object) -> tuple[float, str | None]:
    """Extract `(price_float, currency_code)` from numbers or formatted currency strings."""
    if val is None or isinstance(val, bool):
        return 0.0, None
    if isinstance(val, (int, float, Decimal)):
        try:
            num = float(val)
        except (TypeError, ValueError, OverflowError):
            return 0.0, None
        return (num, None) if (math.isfinite(num) and num >= 0) else (0.0, None)

    cleaned, currency = _parse_price_token_and_currency(str(val))
    if not cleaned:
        return 0.0, None
    try:
        num = float(cleaned)
        if math.isfinite(num) and num >= 0:
            return num, currency
    except ValueError:
        pass
    return 0.0, None


def parse_price(val: object) -> float:
    """Extract a non-negative float price from numeric or formatted string input."""
    num, _ = extract_price_and_currency(val)
    return num


def minor_to_major(minor: int) -> float:
    """Convert fixed-point hundredth minor units (`scale=2`) to major currency units."""
    return minor / 100.0


def sum_minor(amounts: Iterable[int]) -> int:
    """Sum integer minor currency amounts."""
    return sum(amounts)


__all__ = [
    "decimal_to_minor",
    "extract_price_and_currency",
    "minor_to_major",
    "normalize_currency",
    "parse_price",
    "sum_minor",
    "to_price_minor",
]
