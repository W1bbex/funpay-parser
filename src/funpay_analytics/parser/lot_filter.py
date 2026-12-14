from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from funpay_analytics.core import extract_price_and_currency, logger


def get_review_interval(price: float) -> tuple[Decimal, Decimal] | None:
    """Calculates estimation price window for a completed order review.

    FunPay masks order totals in review cards by rounding to coarse buckets:
    - >= 2000 (step 1000): +/- 500 window around the rounded bucket;
    - 1000 boundary: [950, 1500) where 100-step buckets switch to 1000-step;
    - 100 boundary: [95, 150) where 10-step buckets switch to 100-step;
    - < 1000 (step 100): +/- 50 window; < 100 (step 10): +/- 5 window.
    """
    if price <= 0:
        return None
    if price % 1000 == 0 and price >= 2000:
        p = Decimal(str(price))
        return (p - Decimal("500"), p + Decimal("500"))
    elif price == 1000:
        return (Decimal("950"), Decimal("1500"))
    elif price == 100:
        return (Decimal("95"), Decimal("150"))
    elif price % 100 == 0 and price < 1000:
        p = Decimal(str(price))
        return (p - Decimal("50"), p + Decimal("50"))
    elif price % 10 == 0 and price < 100:
        p = Decimal(str(price))
        return (p - Decimal("5"), p + Decimal("5"))
    return None


def is_candidate(lot_price: float, lower: Decimal, upper: Decimal) -> bool:
    """Checks whether lot unit price could fulfill an order within [lower, upper]."""
    if lot_price <= 0:
        return False
    lp = Decimal(str(lot_price))
    q_min = max(Decimal("1"), Decimal(str(math.ceil(lower / lp))))
    return (lp * q_min) < upper


def parse_lot_price_with_currency(price_div: Any) -> tuple[float, str | None]:
    """Extracts `(price, currency_code)` from a lot price element."""
    if not price_div:
        return 0.0, None
    text = getattr(price_div, "text", str(price_div))
    return extract_price_and_currency(text)


def parse_lot_price(price_div: Any) -> float:
    """Extracts numeric price from lot price element."""
    price, _ = parse_lot_price_with_currency(price_div)
    return price


def extract_profile_lots(soup: BeautifulSoup, user_id: str) -> list[dict[str, Any]]:
    """Extracts active seller lots from profile HTML soup."""
    active_lots: list[dict[str, Any]] = []
    seen_lot_ids: set[str] = set()
    for mb20 in soup.find_all("div", class_="mb20"):
        for offer in mb20.find_all("div", class_="offer"):
            title_div = offer.find("div", class_="offer-list-title")
            if not title_div:
                continue
            section_name = title_div.text.strip().replace("\n", " ")

            for a in offer.find_all("a", class_="tc-item"):
                href = str(a.get("href") or "")
                parsed_url = urlparse(href)
                qs = parse_qs(parsed_url.query)
                id_values = qs.get("id", [])
                raw_id = id_values[0].strip() if id_values else ""
                if not (raw_id.isascii() and raw_id.isdigit() and int(raw_id) > 0):
                    logger.warning(f"[ID {user_id}] Пропущен лот без корректного ID (href: {href})")
                    continue
                lot_id = str(int(raw_id))
                if lot_id in seen_lot_ids:
                    continue

                price_div = a.find("div", class_="tc-price")
                price, currency = parse_lot_price_with_currency(price_div)
                if currency is not None and currency != "RUB":
                    logger.warning(
                        f"[ID {user_id}] Пропущен лот с неподдерживаемой валютой {currency} (ID: {lot_id})"
                    )
                    continue

                if price <= 0:
                    logger.warning(f"[ID {user_id}] Пропущен лот с некорректной ценой (ID: {lot_id})")
                    continue

                seen_lot_ids.add(lot_id)

                title_elem = a.find("div", class_="tc-desc")
                title = title_elem.text.strip() if title_elem else "Лот"

                amount_div = a.find("div", class_="tc-amount")
                stock = None
                if amount_div:
                    m_amount = re.search(r"\d[\d\s\xa0]*", amount_div.text)
                    if m_amount:
                        amount_str = re.sub(r"[\s\xa0]+", "", m_amount.group(0))
                        if amount_str.isascii() and amount_str.isdigit():
                            stock = int(amount_str)

                active_lots.append({
                    "id": lot_id,
                    "section": section_name,
                    "text": title,
                    "price": price,
                    "stock": stock,
                })
    return active_lots


def match_and_filter_lots(all_active_lots: list[dict[str, Any]], categories_reviews: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Matches active lots with review categories and performs price window filtering."""
    categories: dict[str, Any] = {}
    known_review_categories = list(categories_reviews.keys())

    for cat in known_review_categories:
        categories[cat] = {"reviews": categories_reviews[cat], "candidate_lots": []}

    def normalize_cat(c: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", c)).casefold().strip()

    def fold_cat(c: str) -> str:
        return re.sub(r"\s+", " ", c).casefold().strip()

    for lot in all_active_lots:
        sec_raw = lot["section"]
        sec_fold = fold_cat(sec_raw)
        exact_matches = [rc for rc in known_review_categories if fold_cat(rc) == sec_fold and sec_fold]
        if exact_matches:
            matched_cat = exact_matches[0]
            categories[matched_cat]["candidate_lots"].append(lot)
            continue

        punct_matches = [
            rc
            for rc in known_review_categories
            if fold_cat(rc)
            and normalize_cat(rc)
            and re.search(
                rf"(?:^|[\s,;/|()\-:]){re.escape(fold_cat(rc))}(?:$|[\s,;/|()\-:])",
                sec_fold,
            )
        ]
        if punct_matches:
            matched_cat = max(punct_matches, key=len)
            categories[matched_cat]["candidate_lots"].append(lot)
            continue

        sec_norm = normalize_cat(sec_raw)
        matches = []
        for rc in known_review_categories:
            norm_rc = normalize_cat(rc)
            if norm_rc:
                if re.search(rf"(?<!\w){re.escape(norm_rc)}(?!\w)", sec_norm):
                    matches.append(rc)

        if matches:
            matched_cat = max(matches, key=len)
            categories[matched_cat]["candidate_lots"].append(lot)

    for _cat_name, data in categories.items():
        reviews = data["reviews"]
        lots = data["candidate_lots"]
        filtered_lots = []

        intervals = []
        for r in reviews:
            iv = get_review_interval(r["price"])
            if iv is not None:
                intervals.append(iv)

        if not intervals:
            filtered_lots = lots.copy()
        else:
            for lot in lots:
                is_valid = False
                for lower, upper in intervals:
                    if is_candidate(lot["price"], lower, upper):
                        is_valid = True
                        break
                if is_valid:
                    filtered_lots.append(lot)

        data["candidate_lots"] = filtered_lots

    return categories
