from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any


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


def _normalize_currency_token(token: str | None) -> str | None:
    if not token:
        return None
    return _CURRENCY_CODE_MAP.get(token.strip().lower())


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
        if re.fullmatch(r"[1-9]\d{0,2}(?:,\d{3})+", num):
            return num.replace(",", "")
        return num.replace(",", ".")
    if num.count(".") > 1:
        parts = num.split(".")
        return "".join(parts[:-1]) + "." + parts[-1]
    return num


def _parse_price_token_and_currency(val: str) -> tuple[str, str | None]:
    """Parses currency strings via strict numeric + currency + unit-denominator grammar."""
    raw = re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()
    if not raw:
        return "", None

    # Allow only a single per-unit denominator tail containing unit letters (e.g., "10 руб. / 1 шт.")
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


def _clean_price_string(val: str) -> str:
    """Returns normalized numeric token extracted from a formatted currency string."""
    cleaned, _ = _parse_price_token_and_currency(val)
    return cleaned


def to_price_minor(price_val: Any, expected_currency: str | None = None) -> int:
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

    cleaned, detected_currency = _parse_price_token_and_currency(str(price_val))
    if not cleaned:
        raise ValueError(f"Некорректная цена: {price_val}")

    if expected_currency is not None:
        expected_code = expected_currency.strip().upper()
        if expected_code == "RUR":
            expected_code = "RUB"
        if detected_currency is not None and detected_currency != expected_code:
            raise ValueError(
                f"Несовместимая валюта цены {detected_currency} (ожидается {expected_code}): {price_val}"
            )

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


def extract_price_and_currency(val: Any) -> tuple[float, str | None]:
    """Safely extracts `(price, currency_code)` from numbers or formatted currency strings."""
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


def parse_price(val: Any) -> float:
    """Safely extracts numeric float price from float, int, or currency string."""
    num, _ = extract_price_and_currency(val)
    return num


__all__ = ["extract_price_and_currency", "parse_price", "to_price_minor"]



def sum_review_prices_minor(reviews: list[Any], expected_currency: str | None = "RUB") -> int:
    total = 0
    for review in reviews:
        if isinstance(review, dict):
            try:
                total += to_price_minor(review.get("price"), expected_currency=expected_currency)
            except ValueError:
                continue
    return total
