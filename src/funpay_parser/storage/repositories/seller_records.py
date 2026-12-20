"""Pure canonical hashing, metadata JSON serialization, and validation for seller writes."""

from __future__ import annotations

import hashlib
import json

from funpay_parser.domain.models import (
    ParsedLot,
    ParsedProfileHtml,
    ParsedReview,
    ScrapedSeller,
    SnapshotStatus,
)


def compute_scrape_canonical_sha256(
    seller: ScrapedSeller,
    *,
    currency: str,
    collected_iso: str,
) -> str:
    """Compute a deterministic digest of the in-memory ScrapedSeller without writing JSON files."""
    canonical = {
        "schema": "funpay_parser.scrape.v3",
        "seller_id": seller.seller_id,
        "username": seller.username,
        "collected_at_utc": collected_iso,
        "currency": currency,
        "total_reviews": seller.total_reviews,
        "rating": seller.rating,
        "status": seller.status.value,
        "max_reviews_limit": seller.max_reviews_limit,
        "active_lots": [
            {
                "lot_id": lot.lot_id,
                "section_name": lot.section_name,
                "title": lot.title,
                "price_minor": lot.price_minor,
                "stock": lot.stock,
                "category_id": lot.category_id,
                "data_s_decimal": lot.data_s_decimal,
                "auto_delivery": lot.auto_delivery,
                "is_disabled": lot.is_disabled,
            }
            for lot in seller.active_lots
        ],
        "categories": [
            {
                "name": cat.name,
                "lot_filter_status": cat.lot_filter_status.value,
                "candidate_lot_ids": [lot.lot_id for lot in cat.candidate_lots],
                "reviews": [
                    {
                        "price_minor": rev.price_minor,
                        "rating": rev.rating,
                        "text": rev.text,
                        "date_text": rev.date_text,
                        "reply": rev.reply,
                        "order_id": rev.order_id,
                        "buyer_id": rev.buyer_id,
                        "buyer_name": rev.buyer_name,
                    }
                    for rev in cat.reviews
                ],
            }
            for cat in seller.categories
        ],
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_scrape_metadata_json(
    seller: ScrapedSeller,
    *,
    currency: str,
    collected_iso: str,
    reviews_count: int,
    disabled_lot_ids: list[int],
) -> str:
    """Serialize snapshot metadata for an in-memory ScrapedSeller."""
    meta_payload: dict[str, object] = {
        "currency": currency,
        "collected_at": collected_iso,
        "is_complete": seller.status is SnapshotStatus.SUCCESS,
        "total_reviews": reviews_count,
    }
    if seller.rating is not None:
        meta_payload["rating"] = float(seller.rating)
    if disabled_lot_ids:
        meta_payload["disabled_lot_ids"] = disabled_lot_ids
    if seller.status is SnapshotStatus.PARTIAL:
        meta_payload["is_partial"] = True
    elif seller.status is SnapshotStatus.LIMITED:
        meta_payload["truncated_by_limit"] = True
    if seller.max_reviews_limit is not None:
        meta_payload["max_reviews"] = seller.max_reviews_limit
    return json.dumps(meta_payload, ensure_ascii=False)


def build_profile_metadata_json(
    profile: ParsedProfileHtml,
    *,
    observed_iso: str,
    ingested_iso: str,
    disabled_lot_ids: list[int],
) -> str:
    """Serialize snapshot metadata for an imported HTML profile."""
    meta_dict: dict[str, object] = {
        "observed_at": observed_iso,
        "imported_at": ingested_iso,
        "reviews_count": profile.reviews_count,
        "skipped_offers_count": profile.skipped_offers_count,
    }
    if profile.rating is not None:
        meta_dict["rating"] = float(profile.rating)
    if disabled_lot_ids:
        meta_dict["disabled_lot_ids"] = disabled_lot_ids
    return json.dumps(meta_dict, ensure_ascii=False)


def lot_identity_signature(lot: ParsedLot) -> tuple[object, ...]:
    """Return comparable value signature to detect conflicting duplicate lot_id definitions."""
    return (
        lot.section_name,
        lot.title,
        lot.price_minor,
        lot.stock,
        lot.category_id,
        lot.data_s_decimal,
        lot.auto_delivery,
        lot.is_disabled,
    )


def _record_unique_lot(unique_lots: dict[int, ParsedLot], lot: ParsedLot, context: str) -> None:
    if lot.lot_id <= 0:
        raise ValueError(f"lot_id must be positive, got {lot.lot_id}")
    prev = unique_lots.get(lot.lot_id)
    if prev is not None and lot_identity_signature(prev) != lot_identity_signature(lot):
        raise ValueError(f"Конфликт данных для лота {lot.lot_id} {context}")
    unique_lots[lot.lot_id] = lot


def collect_scrape_records(
    seller: ScrapedSeller,
) -> tuple[dict[int, ParsedLot], list[tuple[str, int]], list[tuple[str, ParsedReview]]]:
    """Validate and deduplicate lots, category candidate links, and reviews in ScrapedSeller."""
    unique_lots: dict[int, ParsedLot] = {}
    for lot in seller.active_lots:
        _record_unique_lot(unique_lots, lot, "в пределах одного снимка")

    candidate_links: list[tuple[str, int]] = []
    seen_links: set[tuple[str, int]] = set()
    parsed_reviews: list[tuple[str, ParsedReview]] = []

    for cat in seller.categories:
        for lot in cat.candidate_lots:
            _record_unique_lot(unique_lots, lot, "в разных категориях")
            link = (cat.name, lot.lot_id)
            if link not in seen_links:
                seen_links.add(link)
                candidate_links.append(link)
        for rev in cat.reviews:
            if rev.price_minor < 0:
                raise ValueError(f"price_minor must be >= 0, got {rev.price_minor}")
            parsed_reviews.append((cat.name, rev))

    return unique_lots, candidate_links, parsed_reviews


__all__ = [
    "build_profile_metadata_json",
    "build_scrape_metadata_json",
    "collect_scrape_records",
    "compute_scrape_canonical_sha256",
    "lot_identity_signature",
]
