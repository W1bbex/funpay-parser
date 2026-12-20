"""Pure FunPay review bucket windows and candidate lot matching logic (no I/O)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from funpay_parser.domain.models import (
    CategoryData,
    LotFilterStatus,
    ParsedLot,
    ParsedReview,
)


def _parse_positive_decimal(value: object) -> Decimal | None:
    """Convert numeric input to a positive finite Decimal, or return None."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        val = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not val.is_finite() or val <= 0:
        return None
    return val


def _price_minor_to_decimal(price_minor: int | None) -> Decimal | None:
    if isinstance(price_minor, bool) or not isinstance(price_minor, int) or price_minor <= 0:
        return None
    return Decimal(price_minor) / Decimal("100")


def get_review_interval(price: float | int | Decimal) -> tuple[Decimal, Decimal] | None:
    """Calculate the order-total price window for a rounded FunPay review price."""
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
    """Check whether some positive integer quantity of the lot fits in [lower, upper)."""
    lp = _parse_positive_decimal(lot_price)
    if lp is None or not lower.is_finite() or not upper.is_finite():
        return False
    q_min = max(Decimal("1"), (lower / lp).to_integral_value(rounding=ROUND_CEILING))
    return (lp * q_min) < upper


def is_exact_candidate(lot_price: float | int | Decimal, target_price: Decimal) -> bool:
    """Check whether lot unit price evenly divides an exact unbucketed review total."""
    lp = _parse_positive_decimal(lot_price)
    if lp is None or not target_price.is_finite() or target_price <= 0:
        return False
    return target_price >= lp and (target_price % lp) == 0


def _fold_category(value: str) -> str:
    return re.sub(r"\s+", " ", value).casefold().strip()


def _normalize_category(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", value)).casefold().strip()


def _group_lots_by_category(
    active_lots: Sequence[ParsedLot],
    known_categories: Sequence[str],
) -> dict[str, list[ParsedLot]]:
    grouped_lots: dict[str, list[ParsedLot]] = {cat: [] for cat in known_categories}
    matchers: list[tuple[str, str, re.Pattern[str] | None, re.Pattern[str] | None]] = []
    for cat in known_categories:
        cat_fold = _fold_category(cat)
        cat_norm = _normalize_category(cat)
        punct_re = (
            re.compile(rf"(?:^|[\s,;/|()\-:]){re.escape(cat_fold)}(?:$|[\s,;/|()\-:])")
            if cat_fold and cat_norm
            else None
        )
        norm_re = re.compile(rf"(?<!\w){re.escape(cat_norm)}(?!\w)") if cat_norm else None
        matchers.append((cat, cat_fold, punct_re, norm_re))

    for lot in active_lots:
        if lot.is_disabled:
            continue
        sec_fold = _fold_category(lot.section_name)
        exact_matches = [cat for cat, cat_fold, _, _ in matchers if sec_fold and cat_fold == sec_fold]
        if exact_matches:
            grouped_lots[exact_matches[0]].append(lot)
            continue

        punct_matches = [
            cat for cat, _, punct_re, _ in matchers if punct_re is not None and punct_re.search(sec_fold)
        ]
        if punct_matches:
            grouped_lots[max(punct_matches, key=len)].append(lot)
            continue

        sec_norm = _normalize_category(lot.section_name)
        norm_matches = [
            cat for cat, _, _, norm_re in matchers if norm_re is not None and norm_re.search(sec_norm)
        ]
        if norm_matches:
            grouped_lots[max(norm_matches, key=len)].append(lot)

    return grouped_lots


def _extract_price_signals(
    cat_reviews: tuple[ParsedReview, ...],
) -> tuple[set[tuple[Decimal, Decimal]], set[Decimal]]:
    intervals: set[tuple[Decimal, Decimal]] = set()
    exact_targets: set[Decimal] = set()
    for rev in cat_reviews:
        price_dec = _price_minor_to_decimal(rev.price_minor)
        if price_dec is None:
            continue
        iv = get_review_interval(price_dec)
        if iv is not None:
            intervals.add(iv)
        else:
            exact_targets.add(price_dec.normalize())
    return intervals, exact_targets


def _resolve_filter_status(
    intervals: set[tuple[Decimal, Decimal]],
    exact_targets: set[Decimal],
) -> LotFilterStatus:
    if intervals and exact_targets:
        return LotFilterStatus.FILTERED_MIXED
    if intervals:
        return LotFilterStatus.FILTERED_BUCKETS
    return LotFilterStatus.FILTERED_EXACT


def _filter_category_lots(
    cat_name: str,
    cat_reviews: tuple[ParsedReview, ...],
    cat_lots: Sequence[ParsedLot],
) -> CategoryData:
    intervals, exact_targets = _extract_price_signals(cat_reviews)
    if not intervals and not exact_targets:
        return CategoryData(
            name=cat_name,
            reviews=cat_reviews,
            candidate_lots=tuple(cat_lots),
            lot_filter_status=LotFilterStatus.UNFILTERED_NO_VALID_PRICES,
        )

    sorted_intervals = sorted(intervals)
    sorted_exact = sorted(exact_targets)
    price_cache: dict[Decimal, bool] = {}
    filtered_lots: list[ParsedLot] = []

    for lot in cat_lots:
        lot_price = _price_minor_to_decimal(lot.price_minor)
        if lot_price is None:
            continue
        matched = price_cache.get(lot_price)
        if matched is None:
            matched = any(
                is_candidate(lot_price, lower, upper) for lower, upper in sorted_intervals
            ) or any(is_exact_candidate(lot_price, target) for target in sorted_exact)
            price_cache[lot_price] = matched
        if matched:
            filtered_lots.append(lot)

    return CategoryData(
        name=cat_name,
        reviews=cat_reviews,
        candidate_lots=tuple(filtered_lots),
        lot_filter_status=_resolve_filter_status(intervals, exact_targets),
    )


def match_and_filter_lots(
    active_lots: Sequence[ParsedLot],
    reviews_by_category: Mapping[str, Sequence[ParsedReview]],
) -> tuple[CategoryData, ...]:
    """Match active seller lots to review categories and filter by price signals."""
    known_categories = list(reviews_by_category.keys())
    grouped_lots = _group_lots_by_category(active_lots, known_categories)
    return tuple(
        _filter_category_lots(cat_name, tuple(reviews_by_category[cat_name]), grouped_lots[cat_name])
        for cat_name in known_categories
    )


__all__ = [
    "get_review_interval",
    "is_candidate",
    "is_exact_candidate",
    "match_and_filter_lots",
]
