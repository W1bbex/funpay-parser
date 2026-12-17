"""Internal SQL write helpers shared by SellersRepository transactions."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import sqlite3

from funpay_parser.domain.models import (
    ParsedLot,
    ParsedProfileHtml,
    ParsedReview,
    ScrapedSeller,
    SnapshotStatus,
)
from funpay_parser.domain.time_utils import parse_snapshot_time
from funpay_parser.storage.repositories._projection import SellerProjectionState

_LOT_LOOKUP_CHUNK_SIZE = 500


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


def check_lot_owners(cursor: sqlite3.Cursor, seller_id: int, lot_ids: list[int]) -> None:
    """Ensure none of the lot_ids belong to a different seller."""
    if not lot_ids:
        return
    existing_owners: dict[int, object] = {}
    for start in range(0, len(lot_ids), _LOT_LOOKUP_CHUNK_SIZE):
        chunk = lot_ids[start : start + _LOT_LOOKUP_CHUNK_SIZE]
        placeholders = ", ".join("?" for _ in chunk)
        cursor.execute(
            f"SELECT id, seller_id FROM lots WHERE id IN ({placeholders})",
            chunk,
        )
        for row in cursor.fetchall():
            existing_owners[int(row[0])] = row[1]

    for lot_id in lot_ids:
        existing_owner = existing_owners.get(lot_id)
        if existing_owner is not None and str(existing_owner) != str(seller_id):
            raise ValueError(f"Конфликт владельца: лот {lot_id} уже принадлежит продавцу {existing_owner}")


def collect_scrape_records(
    seller: ScrapedSeller,
) -> tuple[dict[int, ParsedLot], list[tuple[str, int]], list[tuple[str, ParsedReview]]]:
    """Validate and deduplicate lots, category candidate links, and reviews in ScrapedSeller."""
    unique_lots: dict[int, ParsedLot] = {}
    for lot in seller.active_lots:
        if lot.lot_id <= 0:
            raise ValueError(f"lot_id must be positive, got {lot.lot_id}")
        prev = unique_lots.get(lot.lot_id)
        if prev is not None and lot_identity_signature(prev) != lot_identity_signature(lot):
            raise ValueError(f"Конфликт данных для лота {lot.lot_id} в пределах одного снимка")
        unique_lots[lot.lot_id] = lot

    candidate_links: list[tuple[str, int]] = []
    seen_links: set[tuple[str, int]] = set()
    parsed_reviews: list[tuple[str, ParsedReview]] = []

    for cat in seller.categories:
        for lot in cat.candidate_lots:
            if lot.lot_id <= 0:
                raise ValueError(f"lot_id must be positive, got {lot.lot_id}")
            prev = unique_lots.get(lot.lot_id)
            if prev is not None and lot_identity_signature(prev) != lot_identity_signature(lot):
                raise ValueError(f"Конфликт данных для лота {lot.lot_id} в разных категориях")
            unique_lots[lot.lot_id] = lot
            link = (cat.name, lot.lot_id)
            if link not in seen_links:
                seen_links.add(link)
                candidate_links.append(link)
        for rev in cat.reviews:
            if rev.price_minor < 0:
                raise ValueError(f"price_minor must be >= 0, got {rev.price_minor}")
            parsed_reviews.append((cat.name, rev))

    return unique_lots, candidate_links, parsed_reviews


def load_seller_write_context(
    cursor: sqlite3.Cursor,
    seller_id: int,
) -> tuple[dict[int, int], sqlite3.Row | None]:
    """Load pre-existing lot activity flags and current seller row before upsert."""
    pre_existing_lots = {
        int(r[0]): int(r[1])
        for r in cursor.execute(
            "SELECT id, is_active FROM lots WHERE seller_id = ?",
            (seller_id,),
        ).fetchall()
    }
    existing_seller = cursor.execute(
        "SELECT last_seen_at, reviews_count, rating FROM sellers WHERE id = ?",
        (seller_id,),
    ).fetchone()
    return pre_existing_lots, existing_seller


def upsert_raw_snapshot(
    cursor: sqlite3.Cursor,
    *,
    source_type: str,
    seller_id: int,
    content_sha256: str,
    compressed_path: str | None,
    parser_status: str,
    fetched_at_utc: str,
    metadata_json: str,
) -> int:
    """Insert or update a raw_snapshots row and return its integer ID."""
    cursor.execute(
        """
        INSERT INTO raw_snapshots (
            source_type, external_id, seller_id, fetched_at_utc,
            content_sha256, compressed_path, parser_status, parser_version, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
            fetched_at_utc = excluded.fetched_at_utc,
            compressed_path = excluded.compressed_path,
            parser_status = excluded.parser_status,
            parser_version = excluded.parser_version,
            metadata_json = excluded.metadata_json
        """,
        (
            source_type,
            str(seller_id),
            seller_id,
            fetched_at_utc,
            content_sha256,
            compressed_path,
            parser_status,
            "v3",
            metadata_json,
        ),
    )
    snap_row = cursor.execute(
        """
        SELECT id FROM raw_snapshots
        WHERE source_type = ? AND external_id = ? AND content_sha256 = ?
        """,
        (source_type, str(seller_id), content_sha256),
    ).fetchone()
    if snap_row is None:
        raise RuntimeError(f"Failed to read raw_snapshot ID for seller {seller_id}")
    return int(snap_row[0])


def upsert_seller_row_from_scrape(
    cursor: sqlite3.Cursor,
    seller: ScrapedSeller,
    *,
    collected_iso: str,
    reviews_count: int,
    existing_seller: sqlite3.Row | None,
    proj: SellerProjectionState,
) -> None:
    """Insert or update sellers projection row from a scraped snapshot."""
    if existing_seller is None:
        cursor.execute(
            "INSERT INTO sellers (id, name, rating, reviews_count, last_seen_at) VALUES (?, ?, ?, ?, ?)",
            (seller.seller_id, seller.username, seller.rating, reviews_count, collected_iso),
        )
        return

    next_reviews_count = (
        proj.resolved_reviews_count if proj.resolved_reviews_count is not None else existing_seller[1]
    )
    next_rating = proj.resolved_rating if proj.resolved_rating is not None else existing_seller[2]
    if proj.should_update_identity:
        cursor.execute(
            "UPDATE sellers SET name = ?, rating = ?, reviews_count = ?, last_seen_at = ? WHERE id = ?",
            (seller.username, next_rating, next_reviews_count, collected_iso, seller.seller_id),
        )
    elif next_rating != existing_seller[2] or next_reviews_count != existing_seller[1]:
        cursor.execute(
            "UPDATE sellers SET rating = ?, reviews_count = ? WHERE id = ?",
            (next_rating, next_reviews_count, seller.seller_id),
        )


def upsert_seller_row_from_profile(
    cursor: sqlite3.Cursor,
    profile: ParsedProfileHtml,
    *,
    observed_iso: str,
    existing_seller: sqlite3.Row | None,
    proj: SellerProjectionState,
) -> None:
    """Insert or update sellers projection row from a saved HTML profile."""
    if existing_seller is None:
        cursor.execute(
            """
            INSERT INTO sellers (
                id, name, status, registered_at, rating, reviews_count, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.seller_id,
                profile.username,
                profile.status_text,
                profile.registered_at_text,
                profile.rating,
                profile.reviews_count,
                observed_iso,
            ),
        )
        return

    next_reviews_count = (
        proj.resolved_reviews_count if proj.resolved_reviews_count is not None else existing_seller[1]
    )
    next_rating = proj.resolved_rating if proj.resolved_rating is not None else existing_seller[2]
    if proj.should_update_identity:
        cursor.execute(
            """
            UPDATE sellers
            SET name = ?, status = ?, registered_at = ?, rating = ?, reviews_count = ?, last_seen_at = ?
            WHERE id = ?
            """,
            (
                profile.username,
                profile.status_text,
                profile.registered_at_text,
                next_rating,
                next_reviews_count,
                observed_iso,
                profile.seller_id,
            ),
        )
    elif next_rating != existing_seller[2] or next_reviews_count != existing_seller[1]:
        cursor.execute(
            "UPDATE sellers SET rating = ?, reviews_count = ? WHERE id = ?",
            (next_rating, next_reviews_count, profile.seller_id),
        )


def upsert_lots_and_snapshots(
    cursor: sqlite3.Cursor,
    *,
    seller_id: int,
    snapshot_id: int,
    unique_lots: dict[int, ParsedLot],
    should_update_identity: bool,
    snapshot_time_iso: str,
    ingested_iso: str,
) -> None:
    """Upsert lots and immutable lot_snapshots rows inside an open transaction."""
    if not unique_lots:
        return
    lot_ids = list(unique_lots.keys())
    check_lot_owners(cursor, seller_id, lot_ids)

    if should_update_identity:
        cursor.executemany(
            """
            INSERT INTO lots (id, seller_id, category_id, is_active)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                seller_id = excluded.seller_id,
                category_id = COALESCE(excluded.category_id, lots.category_id)
            """,
            [
                (
                    lot_id,
                    seller_id,
                    unique_lots[lot_id].category_id,
                    0 if unique_lots[lot_id].is_disabled else 1,
                )
                for lot_id in lot_ids
            ],
        )
    else:
        cursor.executemany(
            """
            INSERT INTO lots (id, seller_id, category_id, is_active)
            VALUES (?, ?, ?, 0)
            ON CONFLICT(id) DO UPDATE SET
                seller_id = COALESCE(lots.seller_id, excluded.seller_id),
                category_id = COALESCE(lots.category_id, excluded.category_id)
            """,
            [(lot_id, seller_id, unique_lots[lot_id].category_id) for lot_id in lot_ids],
        )

    cursor.executemany(
        """
        INSERT INTO lot_snapshots (
            lot_id, seller_id, native_section_id, native_section_name,
            title_raw, visible_price_minor, data_s_decimal, stock, auto_delivery,
            snapshot_time_utc, ingested_at_utc, raw_snapshot_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(raw_snapshot_id, lot_id) DO UPDATE SET
            native_section_id = excluded.native_section_id,
            native_section_name = excluded.native_section_name,
            title_raw = excluded.title_raw,
            visible_price_minor = excluded.visible_price_minor,
            data_s_decimal = excluded.data_s_decimal,
            stock = excluded.stock,
            auto_delivery = excluded.auto_delivery,
            snapshot_time_utc = excluded.snapshot_time_utc,
            ingested_at_utc = COALESCE(lot_snapshots.ingested_at_utc, excluded.ingested_at_utc)
        """,
        [
            (
                lot_id,
                seller_id,
                unique_lots[lot_id].category_id,
                unique_lots[lot_id].section_name,
                unique_lots[lot_id].title,
                unique_lots[lot_id].price_minor,
                unique_lots[lot_id].data_s_decimal,
                unique_lots[lot_id].stock,
                unique_lots[lot_id].auto_delivery,
                snapshot_time_iso,
                ingested_iso,
                snapshot_id,
            )
            for lot_id in lot_ids
        ],
    )


def sync_snapshot_candidates_and_reviews(
    cursor: sqlite3.Cursor,
    *,
    seller_id: int,
    snapshot_id: int,
    candidate_links: list[tuple[str, int]],
    parsed_reviews: list[tuple[str, ParsedReview]],
) -> None:
    """Replace candidate lot links and synchronize reviews for raw_snapshot_id."""
    cursor.execute("DELETE FROM snapshot_candidate_lots WHERE raw_snapshot_id = ?", (snapshot_id,))
    if candidate_links:
        cursor.executemany(
            """
            INSERT INTO snapshot_candidate_lots (raw_snapshot_id, category_text, lot_id)
            VALUES (?, ?, ?)
            ON CONFLICT(raw_snapshot_id, category_text, lot_id) DO NOTHING
            """,
            [(snapshot_id, cat_name, lot_id) for cat_name, lot_id in candidate_links],
        )

    if parsed_reviews:
        cursor.executemany(
            """
            INSERT INTO reviews (
                raw_snapshot_id, review_index, seller_id, rating, text_content,
                seller_reply, date_text_raw, category_text, price_minor,
                order_id, buyer_id, buyer_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(raw_snapshot_id, review_index) DO UPDATE SET
                rating = excluded.rating,
                text_content = excluded.text_content,
                seller_reply = excluded.seller_reply,
                date_text_raw = excluded.date_text_raw,
                category_text = excluded.category_text,
                price_minor = excluded.price_minor,
                order_id = excluded.order_id,
                buyer_id = excluded.buyer_id,
                buyer_name = excluded.buyer_name
            """,
            [
                (
                    snapshot_id,
                    idx,
                    seller_id,
                    rev.rating,
                    rev.text,
                    rev.reply,
                    rev.date_text,
                    cat_name,
                    rev.price_minor,
                    rev.order_id,
                    rev.buyer_id,
                    rev.buyer_name,
                )
                for idx, (cat_name, rev) in enumerate(parsed_reviews)
            ],
        )

    cursor.execute(
        """
        DELETE FROM reviews
        WHERE raw_snapshot_id = ?
          AND (review_index IS NULL OR review_index < 0 OR review_index >= ?)
        """,
        (snapshot_id, len(parsed_reviews)),
    )


def resolve_locked_profile_observed_dt(
    cursor: sqlite3.Cursor,
    *,
    seller_id: int,
    sha256: str,
    observed_dt: datetime,
    observed_at_explicit: bool,
) -> datetime:
    """Resolve immutable observed_at timestamp when re-importing an existing profile digest."""
    existing_snap_row = cursor.execute(
        """
        SELECT id, fetched_at_utc, created_at_utc FROM raw_snapshots
        WHERE source_type = ? AND external_id = ? AND content_sha256 = ?
        """,
        ("profile", str(seller_id), sha256),
    ).fetchone()
    if existing_snap_row is None:
        return observed_dt

    parsed_existing_dt = (
        parse_snapshot_time(existing_snap_row[1])
        or parse_snapshot_time(existing_snap_row[2])
    )
    if parsed_existing_dt is None:
        return observed_dt
    if observed_at_explicit and observed_dt != parsed_existing_dt:
        raise ValueError(
            f"Снимок уже сохранён с датой {parsed_existing_dt.isoformat()}. "
            "Для этих же данных дата наблюдения фиксирована."
        )
    return parsed_existing_dt
