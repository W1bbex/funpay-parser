from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from funpay_analytics.core import extract_price_and_currency, logger


def _parse_positive_decimal(value: Any) -> Decimal | None:
    """Converts a numeric value to a positive finite Decimal, or returns None."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        val = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not val.is_finite() or val <= 0:
        return None
    return val


def get_review_interval(price: float | int | Decimal) -> tuple[Decimal, Decimal] | None:
    """Calculates estimation price window for a completed order review.

    FunPay masks order totals in review cards by rounding to coarse buckets:
    - >= 2000 (step 1000): +/- 500 window around the rounded bucket;
    - 1000 boundary: [950, 1500) where 100-step buckets switch to 1000-step;
    - 100 boundary: [95, 150) where 10-step buckets switch to 100-step;
    - < 1000 (step 100): +/- 50 window; < 100 (step 10): +/- 5 window.
    """
    p = _parse_positive_decimal(price)
    if p is None:
        return None
    if p >= Decimal("2000") and p % Decimal("1000") == 0:
        p_int = Decimal(int(p))
        return (p_int - Decimal("500"), p_int + Decimal("500"))
    if p == Decimal("1000"):
        return (Decimal("950"), Decimal("1500"))
    if p == Decimal("100"):
        return (Decimal("95"), Decimal("150"))
    if p < Decimal("1000") and p % Decimal("100") == 0:
        p_int = Decimal(int(p))
        return (p_int - Decimal("50"), p_int + Decimal("50"))
    if p < Decimal("100") and p % Decimal("10") == 0:
        p_int = Decimal(int(p))
        return (p_int - Decimal("5"), p_int + Decimal("5"))
    return None


def is_candidate(lot_price: float | int | Decimal, lower: Decimal, upper: Decimal) -> bool:
    """Checks whether lot unit price could fulfill an order within [lower, upper]."""
    lp = _parse_positive_decimal(lot_price)
    if lp is None or not lower.is_finite() or not upper.is_finite():
        return False
    q_min = max(Decimal("1"), (lower / lp).to_integral_value(rounding=ROUND_CEILING))
    return (lp * q_min) < upper


def is_exact_candidate(lot_price: float | int | Decimal, target_price: Decimal) -> bool:
    """Checks whether lot unit price evenly divides an exact unbucketed review total."""
    lp = _parse_positive_decimal(lot_price)
    if lp is None or not target_price.is_finite() or target_price <= 0:
        return False
    return target_price >= lp and (target_price % lp) == 0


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

    category_matchers = []
    for rc in known_review_categories:
        rc_fold = fold_cat(rc)
        rc_norm = normalize_cat(rc)
        punct_re = (
            re.compile(rf"(?:^|[\s,;/|()\-:]){re.escape(rc_fold)}(?:$|[\s,;/|()\-:])")
            if rc_fold and rc_norm
            else None
        )
        norm_re = re.compile(rf"(?<!\w){re.escape(rc_norm)}(?!\w)") if rc_norm else None
        category_matchers.append((rc, rc_fold, punct_re, norm_re))

    for lot in all_active_lots:
        sec_raw = lot["section"]
        sec_fold = fold_cat(sec_raw)
        exact_matches = [rc for rc, rc_fold, _, _ in category_matchers if rc_fold == sec_fold and sec_fold]
        if exact_matches:
            matched_cat = exact_matches[0]
            categories[matched_cat]["candidate_lots"].append(lot)
            continue

        punct_matches = [
            rc
            for rc, _, punct_re, _ in category_matchers
            if punct_re is not None and punct_re.search(sec_fold)
        ]
        if punct_matches:
            matched_cat = max(punct_matches, key=len)
            categories[matched_cat]["candidate_lots"].append(lot)
            continue

        sec_norm = normalize_cat(sec_raw)
        matches = [
            rc
            for rc, _, _, norm_re in category_matchers
            if norm_re is not None and norm_re.search(sec_norm)
        ]

        if matches:
            matched_cat = max(matches, key=len)
            categories[matched_cat]["candidate_lots"].append(lot)

    for _cat_name, data in categories.items():
        reviews = data["reviews"]
        lots = data["candidate_lots"]
        filtered_lots = []

        intervals: set[tuple[Decimal, Decimal]] = set()
        exact_targets: set[Decimal] = set()
        for r in reviews:
            price_dec = _parse_positive_decimal(r.get("price") if isinstance(r, dict) else None)
            if price_dec is None:
                continue
            iv = get_review_interval(price_dec)
            if iv is not None:
                intervals.add(iv)
            else:
                exact_targets.add(price_dec.normalize())

        if not intervals and not exact_targets:
            filtered_lots = lots.copy()
            filter_status = "unfiltered_no_valid_prices"
        else:
            sorted_intervals = sorted(intervals)
            sorted_exact = sorted(exact_targets)
            price_cache: dict[Decimal, bool] = {}
            for lot in lots:
                lp = _parse_positive_decimal(lot.get("price") if isinstance(lot, dict) else None)
                if lp is None:
                    continue
                matched = price_cache.get(lp)
                if matched is None:
                    matched = any(
                        is_candidate(lp, lower, upper) for lower, upper in sorted_intervals
                    ) or any(is_exact_candidate(lp, target) for target in sorted_exact)
                    price_cache[lp] = matched
                if matched:
                    filtered_lots.append(lot)

            if intervals and exact_targets:
                filter_status = "filtered_mixed"
            elif intervals:
                filter_status = "filtered_buckets"
            else:
                filter_status = "filtered_exact"

        data["candidate_lots"] = filtered_lots
        data["lot_filter_status"] = filter_status

    return categories
