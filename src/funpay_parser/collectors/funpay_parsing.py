"""Pure HTML and review batch parsing helpers for the FunPay collector."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag

from funpay_parser.collectors.proxies import (
    extract_seller_id,
    get_sec_ch_ua,
    get_user_agent_for_browser,
)
from funpay_parser.domain.models import ParsedLot, ParsedReview
from funpay_parser.domain.money import (
    decimal_to_minor,
    extract_price_and_currency,
    normalize_currency,
    to_price_minor,
)
from funpay_parser.logging import logger

_SYMBOL_TO_CURRENCY: dict[str, str] = {
    "₽": "RUB",
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₴": "UAH",
    "₸": "KZT",
}


def extract_positive_int(raw: object) -> int | None:
    """Parse a strictly positive integer from int or ASCII digit string."""
    if type(raw) is int:
        return raw if raw > 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.isascii() and cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
    return None


def _normalize_char_currency(char_attr: object) -> str | None:
    if not isinstance(char_attr, str) or not char_attr.strip():
        return None
    stripped = char_attr.strip()
    if stripped in _SYMBOL_TO_CURRENCY:
        return _SYMBOL_TO_CURRENCY[stripped]
    return normalize_currency(stripped)


def _extract_review_price_minor(order_total: object) -> tuple[int, str | None, bool]:
    """Extract `(price_minor, currency, is_valid)` from a parsed review order_total."""
    if order_total is None:
        return 0, None, True

    raw_source = getattr(order_total, "raw_source", None)
    if isinstance(raw_source, str) and raw_source.strip():
        price, currency = extract_price_and_currency(raw_source)
        if currency is None and price == 0.0 and not raw_source.strip().startswith("0"):
            return 0, None, False
        try:
            minor = decimal_to_minor(Decimal(str(price)))
        except (InvalidOperation, ValueError):
            return 0, None, False
        return minor, currency, minor >= 0

    currency = _normalize_char_currency(getattr(order_total, "character", None))
    raw_val = getattr(order_total, "value", None)
    if isinstance(raw_val, (int, float, Decimal)) and not isinstance(raw_val, bool):
        try:
            minor = to_price_minor(raw_val, expected_currency=currency or "RUB")
        except ValueError:
            return 0, currency, False
        return minor, currency, True
    return 0, currency, True


def _extract_offer_category_id(title_div: Tag) -> str | None:
    title_link = title_div.find("a")
    if title_link is None:
        return None
    href_cat = str(title_link.get("href") or "")
    cat_match = re.search(r"/(?:lots|chips)/(\d+)/", href_cat)
    return cat_match.group(1) if cat_match else None


def _is_disabled_anchor(anchor: Tag) -> bool:
    raw_classes = anchor.get("class")
    if isinstance(raw_classes, list):
        return "warning" in raw_classes
    if isinstance(raw_classes, str):
        return "warning" in raw_classes.split()
    return False


def _parse_stock_text(amount_text: str) -> int | None:
    m_amount = re.search(r"\d[\d\s\xa0]*", amount_text)
    if not m_amount:
        return None
    amount_str = re.sub(r"[\s\xa0]+", "", m_amount.group(0))
    if amount_str.isascii() and amount_str.isdigit():
        return int(amount_str)
    return None


def _parse_lot_anchor(
    anchor: Tag,
    *,
    seller_id: int,
    section_name: str,
    category_id: str | None,
    seen_lot_ids: set[int],
) -> ParsedLot | None:
    href = str(anchor.get("href") or "")
    qs = parse_qs(urlparse(href).query)
    id_values = qs.get("id", [])
    raw_id = id_values[0].strip() if id_values else ""
    lot_id = extract_positive_int(raw_id)
    if lot_id is None:
        logger.warning(f"[ID {seller_id}] Пропущен лот без корректного ID (href: {href})")
        return None
    if lot_id in seen_lot_ids:
        return None

    price_div = anchor.find("div", class_="tc-price")
    price_text = price_div.text if price_div is not None else ""
    price, currency = extract_price_and_currency(price_text)
    if currency is not None and currency != "RUB":
        logger.warning(
            f"[ID {seller_id}] Пропущен лот с неподдерживаемой валютой {currency} (ID: {lot_id})"
        )
        return None
    if price <= 0:
        logger.warning(f"[ID {seller_id}] Пропущен лот с некорректной ценой (ID: {lot_id})")
        return None

    try:
        price_minor = to_price_minor(price_text, expected_currency="RUB")
    except ValueError:
        price_minor = decimal_to_minor(Decimal(str(price)))

    seen_lot_ids.add(lot_id)
    data_s: str | None = None
    if price_div is not None:
        raw_ds = price_div.get("data-s")
        if isinstance(raw_ds, str) and raw_ds.strip():
            data_s = raw_ds.strip()

    title_elem = anchor.find("div", class_="tc-desc")
    title = title_elem.text.strip() if title_elem else "Лот"
    amount_div = anchor.find("div", class_="tc-amount")
    stock = _parse_stock_text(amount_div.text) if amount_div else None

    return ParsedLot(
        lot_id=lot_id,
        section_name=section_name,
        title=title,
        price_minor=price_minor,
        stock=stock,
        category_id=category_id,
        data_s_decimal=data_s,
        is_disabled=_is_disabled_anchor(anchor),
    )


def extract_profile_lots(soup: BeautifulSoup, seller_id: int) -> tuple[ParsedLot, ...]:
    """Extract active and disabled seller lots from a parsed FunPay profile HTML BeautifulSoup."""
    active_lots: list[ParsedLot] = []
    seen_lot_ids: set[int] = set()

    for offer in soup.select("div.mb20 div.offer"):
        title_div = offer.find("div", class_="offer-list-title")
        if title_div is None:
            continue
        section_name = title_div.text.strip().replace("\n", " ")
        category_id = _extract_offer_category_id(title_div)
        for anchor in offer.find_all("a", class_="tc-item"):
            parsed_lot = _parse_lot_anchor(
                anchor,
                seller_id=seller_id,
                section_name=section_name,
                category_id=category_id,
                seen_lot_ids=seen_lot_ids,
            )
            if parsed_lot is not None:
                active_lots.append(parsed_lot)

    return tuple(active_lots)


def build_profile_headers(user_agent: str | None) -> dict[str, str]:
    """Build HTTP headers mimicking a desktop browser for FunPay profile requests."""
    effective_ua = user_agent or get_user_agent_for_browser("chrome120", platform="Windows")
    platform = '"macOS"' if ("Macintosh" in effective_ua or "Mac OS X" in effective_ua) else '"Windows"'
    return {
        "User-Agent": effective_ua,
        "X-Requested-With": "XMLHttpRequest",
        "Sec-Ch-Ua": get_sec_ch_ua(user_agent=effective_ua),
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": platform,
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    }


def validate_and_extract_username(soup: BeautifulSoup, seller_id: int) -> str | None:
    """Validate canonical seller ID and return the profile username if present."""
    canonical_link = soup.find("link", rel="canonical")
    if canonical_link is not None:
        href_val = canonical_link.get("href")
        if href_val:
            canonical_uid = extract_seller_id(str(href_val))
            if canonical_uid is not None and canonical_uid != seller_id:
                logger.error(f"[ID {seller_id}] Несоответствие canonical ID профиля: получен {canonical_uid}.")
                return None

    username_elem = soup.find("span", class_="mr4")
    if username_elem is None:
        logger.error(f"[ID {seller_id}] Ошибка парсинга: не удалось извлечь никнейм пользователя.")
        return None
    return str(username_elem.text).strip()


def _parse_single_review(review: object, *, seller_id: int) -> tuple[ParsedReview | None, bool]:
    """Parse one raw review object into `(ParsedReview, has_currency_or_price_error)`."""
    order_total = getattr(review, "order_total", None)
    price_minor, review_currency, price_valid = _extract_review_price_minor(order_total)
    if not price_valid or (review_currency is not None and review_currency != "RUB"):
        logger.warning(
            f"[ID {seller_id}] Неподдерживаемая валюта или некорректная цена в отзыве: "
            f"{getattr(order_total, 'raw_source', order_total)!r}"
        )
        return None, True

    raw_oid = getattr(review, "order_id", None)
    oid = raw_oid.strip() if isinstance(raw_oid, str) and raw_oid.strip() else None
    raw_date = getattr(review, "date_text", None)
    date_text = str(raw_date).strip() if isinstance(raw_date, str) else ""
    raw_cat = getattr(review, "category_str", None)
    category = str(raw_cat).strip() if isinstance(raw_cat, str) and raw_cat.strip() else "Неизвестно"
    raw_rating = getattr(review, "rating", None)
    rating = raw_rating if (type(raw_rating) is int) else None
    raw_text = getattr(review, "text", None)
    text_val = str(raw_text) if isinstance(raw_text, str) else ""
    raw_reply = getattr(review, "reply", None)
    reply_val = str(raw_reply) if isinstance(raw_reply, str) else None

    return (
        ParsedReview(
            category_name=category,
            price_minor=price_minor,
            rating=rating,
            text=text_val,
            date_text=date_text,
            reply=reply_val,
            order_id=oid,
        ),
        False,
    )


@dataclass(slots=True)
class ReviewBatchCollector:
    """Accumulates deduplicated reviews across profile and pagination batches."""

    seller_id: int
    max_reviews: int | None
    total_reviews: int = 0
    limit_truncated: bool = False
    currency_mismatch: bool = False
    seen_order_ids: set[str] = field(default_factory=set)
    categories_reviews: dict[str, list[ParsedReview]] = field(default_factory=dict)

    def ingest_batch(self, batch_obj: object) -> int:
        batch_reviews = getattr(batch_obj, "reviews", None) or []
        added = 0
        for review in batch_reviews:
            if self.max_reviews is not None and self.total_reviews >= self.max_reviews:
                self.limit_truncated = True
                break

            parsed, bad_currency = _parse_single_review(review, seller_id=self.seller_id)
            if bad_currency or parsed is None:
                self.currency_mismatch = True
                return 0

            if parsed.order_id is not None:
                if parsed.order_id in self.seen_order_ids:
                    continue
                self.seen_order_ids.add(parsed.order_id)

            self.categories_reviews.setdefault(parsed.category_name, []).append(parsed)
            self.total_reviews += 1
            added += 1
        return added


__all__ = [
    "ReviewBatchCollector",
    "build_profile_headers",
    "extract_positive_int",
    "extract_profile_lots",
    "validate_and_extract_username",
]
