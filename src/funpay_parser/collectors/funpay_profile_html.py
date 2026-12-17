"""Pure parser for saved FunPay seller profile HTML captures."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup
from funpayparsers.exceptions import ParsingError
from funpayparsers.parsers import ProfilePageParser

from funpay_parser.domain.models import ParsedLot, ParsedProfileHtml
from funpay_parser.domain.money import decimal_to_minor
from funpay_parser.domain.time_utils import ensure_utc

_DATA_S_PATTERNS = (
    re.compile(r'<div[^>]*class="[^"]*tc-price[^"]*"[^>]*data-s="([\d.]+)"'),
    re.compile(r'<div[^>]*data-s="([\d.]+)"[^>]*class="[^"]*tc-price[^"]*"'),
    re.compile(r'class="[^"]*tc-price[^"]*"[^>]*data-s="([\d.]+)"'),
    re.compile(r'data-s="([\d.]+)"[^>]*class="[^"]*tc-price[^"]*"'),
)


def _extract_data_s(raw_source: object) -> str | None:
    if not raw_source:
        return None
    css_first = getattr(raw_source, "css_first", None)
    if callable(css_first):
        price_node = css_first(".tc-price")
        if price_node is not None:
            attrs = getattr(price_node, "attributes", None)
            if isinstance(attrs, dict) and "data-s" in attrs:
                val = attrs.get("data-s")
                if val is not None:
                    return str(val)
    raw_source_str = str(raw_source)
    for pattern in _DATA_S_PATTERNS:
        match = pattern.search(raw_source_str)
        if match:
            return match.group(1)
    return None


def _extract_section_names(html_content: str) -> tuple[dict[tuple[str, int], str], dict[int, str]]:
    soup = BeautifulSoup(html_content, "html.parser")
    by_space: dict[tuple[str, int], str] = {}
    by_cat: dict[int, str] = {}
    for title_div in soup.select("div.offer-list-title"):
        a_tag = title_div.find("a")
        if a_tag is None:
            continue
        href = a_tag.get("href")
        if not isinstance(href, str):
            continue
        match = re.search(r"/(lots|chips)/(\d+)/", href)
        if not match:
            continue
        space = match.group(1).lower()
        cat_id = int(match.group(2))
        title_text = title_div.text.strip()
        by_space[(space, cat_id)] = title_text
        by_cat[cat_id] = title_text
    return by_space, by_cat


def _parse_offer_id(raw_id: object, raw_source: object) -> int | None:
    if type(raw_id) is int:
        return raw_id if raw_id > 0 else None
    if isinstance(raw_id, str):
        cleaned = raw_id.strip()
        if cleaned.isascii() and cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
        if "id=" in cleaned or "&" in cleaned:
            qs = parse_qs(cleaned if "id=" in cleaned else f"id={cleaned}")
            cand = (qs.get("id") or [""])[0].strip()
            if cand.isascii() and cand.isdigit():
                val = int(cand)
                return val if val > 0 else None
    if isinstance(raw_source, str) and "id=" in raw_source:
        m_href = re.search(r'href\s*=\s*["\']([^"\']+)["\']', raw_source)
        if m_href:
            qs = parse_qs(urlparse(m_href.group(1)).query)
            cand = (qs.get("id") or [""])[0].strip()
            if cand.isascii() and cand.isdigit():
                val = int(cand)
                return val if val > 0 else None
    return None


def parse_profile_html(html_content: str, *, observed_at_utc: datetime) -> ParsedProfileHtml:
    """Parse saved FunPay seller profile HTML into a pure ParsedProfileHtml model."""
    try:
        profile_data = ProfilePageParser(html_content).parse()
    except ParsingError as exc:
        raise ValueError(f"Не удалось определить ID продавца из HTML: {exc}") from exc
    raw_seller_id = getattr(profile_data, "user_id", None)
    if type(raw_seller_id) is not int or raw_seller_id <= 0:
        raise ValueError("Не удалось определить ID продавца из HTML")
    seller_id = raw_seller_id

    section_by_space, section_by_cat = _extract_section_names(html_content)

    parsed_lots: dict[int, ParsedLot] = {}
    skipped_offers_count = 0
    offers_map = getattr(profile_data, "offers", None) or {}

    if hasattr(offers_map, "items"):
        for subcat_key, categories in offers_map.items():
            if not categories or not hasattr(categories, "items"):
                continue
            space = "chips" if "chips" in str(subcat_key).lower() else "lots"
            for raw_cat_id, offers_list in categories.items():
                if not offers_list:
                    continue
                cat_id = int(raw_cat_id)
                section_name = section_by_space.get(
                    (space, cat_id),
                    section_by_cat.get(cat_id, "Unknown"),
                )
                for offer in offers_list:
                    offer_id = getattr(offer, "id", None)
                    raw_source = getattr(offer, "raw_source", None)
                    if offer_id is None:
                        skipped_offers_count += 1
                        continue
                    lot_id = _parse_offer_id(offer_id, raw_source)
                    if lot_id is None:
                        skipped_offers_count += 1
                        continue

                    price_obj = getattr(offer, "price", None)
                    price_val = getattr(price_obj, "value", None) if price_obj is not None else None
                    price_minor: int | None = None
                    if price_val is not None:
                        try:
                            dec = Decimal(str(price_val))
                            if dec.is_finite() and dec >= 0:
                                price_minor = decimal_to_minor(dec)
                        except (InvalidOperation, ValueError):
                            price_minor = None

                    raw_amount = getattr(offer, "amount", None)
                    stock_val = raw_amount if (type(raw_amount) is int and raw_amount >= 0) else None
                    raw_title = getattr(offer, "title", None)
                    title = str(raw_title) if isinstance(raw_title, str) and raw_title else "Лот"
                    raw_auto = getattr(offer, "auto_delivery", None)
                    auto_delivery = bool(raw_auto) if isinstance(raw_auto, bool) else None
                    is_disabled = getattr(offer, "disabled", None) is True

                    parsed_lots[lot_id] = ParsedLot(
                        lot_id=lot_id,
                        section_name=section_name,
                        title=title,
                        price_minor=price_minor,
                        stock=stock_val,
                        category_id=str(cat_id),
                        data_s_decimal=_extract_data_s(raw_source),
                        auto_delivery=auto_delivery,
                        is_disabled=is_disabled,
                    )

    raw_username = getattr(profile_data, "username", None)
    username = str(raw_username) if isinstance(raw_username, str) and raw_username.strip() else None

    raw_status = getattr(profile_data, "status_text", None)
    status_text = str(raw_status) if isinstance(raw_status, str) and raw_status.strip() else None

    raw_reg = getattr(profile_data, "registration_date_text", None)
    registered_at_text = str(raw_reg) if isinstance(raw_reg, str) and raw_reg.strip() else None

    rating_obj = getattr(profile_data, "rating", None)
    rating: float | None = None
    reviews_count = 0
    if rating_obj is not None:
        raw_stars = getattr(rating_obj, "stars", None)
        if isinstance(raw_stars, (int, float)) and not isinstance(raw_stars, bool):
            rating = float(raw_stars)
        raw_revs = getattr(rating_obj, "reviews_amount", None)
        if type(raw_revs) is int and raw_revs >= 0:
            reviews_count = raw_revs

    return ParsedProfileHtml(
        seller_id=seller_id,
        username=username,
        status_text=status_text,
        registered_at_text=registered_at_text,
        rating=rating,
        reviews_count=reviews_count,
        lots=tuple(parsed_lots.values()),
        observed_at_utc=ensure_utc(observed_at_utc),
        skipped_offers_count=skipped_offers_count,
    )


__all__ = ["parse_profile_html"]
