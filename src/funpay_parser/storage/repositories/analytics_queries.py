"""SQL snapshot classification and helper queries for AnalyticsQueries."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from funpay_parser.domain.models import CategoryBreakdown, SnapshotStatus
from funpay_parser.domain.money import normalize_currency
from funpay_parser.domain.time_utils import parse_snapshot_time


@dataclass(slots=True)
class CatAccumulator:
    """Mutable per-category review and seller accumulator during aggregation."""

    review_count: int = 0
    total_minor: int = 0
    sellers: set[int] = field(default_factory=set)


@dataclass(slots=True)
class MarketSnapshotBuckets:
    """Partitioned snapshot IDs and counters for market analytics."""

    complete_snap_ids: list[int] = field(default_factory=list)
    partial_snap_ids: list[int] = field(default_factory=list)
    new_snapshots_count: int = 0
    reused_snapshots_count: int = 0
    skipped_non_target_currency: int = 0
    collected_times: list[datetime] = field(default_factory=list)


def parse_json_dict(raw: object) -> dict[str, object] | None:
    """Parse a JSON object string into a string-keyed dict, or return None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        loaded: object = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    return {str(k): v for k, v in loaded.items()}


def parse_nonneg_int(value: object) -> int | None:
    """Return value when it is a non-negative non-bool int, else None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def resolve_snapshot_completeness(parser_status: object, meta: dict[str, object] | None) -> SnapshotStatus:
    """Map raw parser_status and metadata flags onto SnapshotStatus."""
    raw = str(parser_status or "").strip().lower()
    if raw == "partial":
        return SnapshotStatus.PARTIAL
    if raw == "limited":
        return SnapshotStatus.LIMITED
    if raw in ("failed", "error"):
        return SnapshotStatus.FAILED
    if meta is not None and meta.get("is_complete") is False:
        return SnapshotStatus.PARTIAL if meta.get("is_partial") else SnapshotStatus.LIMITED
    return SnapshotStatus.SUCCESS


def resolve_snapshot_collected_at(
    meta: dict[str, object] | None,
    fetched_at: object,
    created_at: object,
) -> datetime | None:
    """Resolve the first valid UTC snapshot timestamp from metadata or row columns."""
    candidates: tuple[object, ...] = (
        meta.get("collected_at") if meta is not None else None,
        fetched_at,
        created_at,
    )
    for cand in candidates:
        parsed = parse_snapshot_time(cand)
        if parsed is not None:
            return parsed
    return None


def snapshot_order_sql(alias: str = "rs") -> str:
    """Return SQL expression ordering snapshots by effective collection time."""
    return f"""COALESCE(
        snapshot_time_key(CASE WHEN json_valid({alias}.metadata_json) THEN json_extract({alias}.metadata_json, '$.collected_at') END),
        snapshot_time_key({alias}.fetched_at_utc),
        snapshot_time_key({alias}.created_at_utc)
    )"""


def completeness_rank_sql(alias: str = "rs") -> str:
    """Return SQL CASE expression preferring complete snapshots over partial/limited."""
    return f"""CASE
        WHEN {alias}.parser_status = 'success' THEN 2
        WHEN COALESCE({alias}.parser_status, 'pending') NOT IN ('failed', 'error', 'partial', 'limited') THEN 1
        ELSE 0
    END"""


def fetch_seller_review_snapshot(
    cursor: sqlite3.Cursor,
    seller_id: int,
    snapshot_id: int | None,
) -> sqlite3.Row | None:
    """Fetch an explicit or best latest review snapshot row for a seller."""
    if snapshot_id is not None:
        row: sqlite3.Row | None = cursor.execute(
            """
            SELECT rs.id, rs.parser_status, rs.metadata_json, rs.fetched_at_utc, rs.created_at_utc
            FROM raw_snapshots rs
            WHERE rs.id = ? AND rs.seller_id = ?
            """,
            (snapshot_id, seller_id),
        ).fetchone()
        return row

    comp_rank = completeness_rank_sql("rs")
    snap_order = snapshot_order_sql("rs")
    latest_row: sqlite3.Row | None = cursor.execute(
        f"""
        SELECT rs.id, rs.parser_status, rs.metadata_json, rs.fetched_at_utc, rs.created_at_utc
        FROM raw_snapshots rs
        WHERE rs.seller_id = ?
          AND rs.source_type IN ('scrape', 'seller_snapshot_v2', 'reviews')
          AND (
              rs.parser_status IN ('success', 'partial', 'limited')
              OR (
                  COALESCE(rs.parser_status, 'pending') NOT IN ('failed', 'error')
                  AND EXISTS (SELECT 1 FROM reviews r WHERE r.raw_snapshot_id = rs.id)
              )
          )
        ORDER BY {comp_rank} DESC, {snap_order} DESC, rs.id DESC
        LIMIT 1
        """,
        (seller_id,),
    ).fetchone()
    return latest_row


def load_snapshot_category_stats(
    cursor: sqlite3.Cursor,
    seller_id: int,
    snap_id: int,
) -> tuple[dict[str, tuple[int, int]], dict[str, int]]:
    """Load review aggregates and candidate lot counts per category for a snapshot."""
    rev_rows = cursor.execute(
        """
        SELECT category_text, COUNT(*) AS rev_count, COALESCE(SUM(price_minor), 0) AS total_minor
        FROM reviews
        WHERE seller_id = ?
          AND raw_snapshot_id = ?
          AND category_text IS NOT NULL
        GROUP BY category_text
        """,
        (seller_id, snap_id),
    ).fetchall()
    cat_stats = {str(r[0]): (int(r[1]), int(r[2])) for r in rev_rows}

    lot_rows = cursor.execute(
        """
        SELECT category_text, COUNT(DISTINCT lot_id) AS lot_cnt
        FROM snapshot_candidate_lots
        WHERE raw_snapshot_id = ?
        GROUP BY category_text
        """,
        (snap_id,),
    ).fetchall()
    lot_counts = {str(r[0]): int(r[1]) for r in lot_rows}
    return cat_stats, lot_counts


def load_profile_lot_counts(cursor: sqlite3.Cursor, seller_id: int) -> tuple[tuple[str, int], ...]:
    """Load section-level lot counts from the latest valid seller profile snapshot."""
    comp_rank = completeness_rank_sql("rs")
    snap_order = snapshot_order_sql("rs")
    profile_rows = cursor.execute(
        f"""
        SELECT COALESCE(ls.native_section_name, 'Unknown') AS section_name,
               COUNT(DISTINCT ls.lot_id) AS lot_cnt
        FROM lot_snapshots ls
        WHERE ls.seller_id = ?
          AND ls.raw_snapshot_id = (
              SELECT rs.id
              FROM raw_snapshots rs
              WHERE rs.seller_id = ?
                AND rs.source_type = 'profile'
                AND (
                    rs.parser_status IN ('success', 'partial', 'limited')
                    OR (
                        COALESCE(rs.parser_status, 'pending') NOT IN ('failed', 'error')
                        AND EXISTS (SELECT 1 FROM lot_snapshots p WHERE p.raw_snapshot_id = rs.id)
                    )
                )
              ORDER BY {comp_rank} DESC, {snap_order} DESC, rs.id DESC
              LIMIT 1
          )
        GROUP BY COALESCE(ls.native_section_name, 'Unknown')
        ORDER BY lot_cnt DESC, section_name ASC
        """,
        (seller_id, seller_id),
    ).fetchall()
    return tuple((str(r[0]), int(r[1])) for r in profile_rows)


def build_seller_categories(
    cat_stats: dict[str, tuple[int, int]],
    lot_counts: dict[str, int],
) -> tuple[CategoryBreakdown, ...]:
    """Combine review stats and candidate lot counts into sorted CategoryBreakdown DTOs."""
    categories: list[CategoryBreakdown] = []
    for cat_name in sorted(set(cat_stats.keys()) | set(lot_counts.keys())):
        rev_count, total_minor = cat_stats.get(cat_name, (0, 0))
        lot_cnt = lot_counts.get(cat_name, 0)
        if rev_count == 0 and lot_cnt == 0:
            continue
        categories.append(
            CategoryBreakdown(
                name=cat_name,
                review_count=rev_count,
                total_minor=total_minor,
                lot_count=lot_cnt,
                seller_count=1 if rev_count > 0 else 0,
            )
        )
    categories.sort(key=lambda c: (-c.total_minor, c.name))
    return tuple(categories)


def resolve_card_total_reviews(
    *,
    has_snapshot: bool,
    completeness: SnapshotStatus | None,
    snap_total_reviews: int | None,
    seller_total_reviews: int,
    categories: tuple[CategoryBreakdown, ...],
) -> int:
    """Resolve displayed total review count for a SellerCard."""
    if not has_snapshot:
        return seller_total_reviews
    if completeness is not SnapshotStatus.SUCCESS:
        return snap_total_reviews if snap_total_reviews is not None else sum(c.review_count for c in categories)
    if snap_total_reviews is not None:
        return snap_total_reviews
    if not seller_total_reviews and categories:
        return sum(c.review_count for c in categories)
    return seller_total_reviews


def classify_market_snapshots(
    snap_rows: list[sqlite3.Row],
    target_currency: str,
) -> MarketSnapshotBuckets:
    """Partition snapshot rows by target currency, reuse state, and completeness."""
    buckets = MarketSnapshotBuckets()
    for row in snap_rows:
        snap_id = int(row[0])
        meta = parse_json_dict(row[3])
        raw_curr = meta.get("currency") if meta is not None else None
        snap_currency = normalize_currency(
            raw_curr if isinstance(raw_curr, str) and raw_curr.strip() else "RUB"
        )
        if snap_currency != target_currency:
            buckets.skipped_non_target_currency += 1
            continue

        if bool(int(row[6])):
            buckets.reused_snapshots_count += 1
        else:
            buckets.new_snapshots_count += 1

        collected_dt = resolve_snapshot_collected_at(meta, row[4], row[5])
        if collected_dt is not None:
            buckets.collected_times.append(collected_dt)

        comp = resolve_snapshot_completeness(row[2], meta)
        if comp is SnapshotStatus.SUCCESS:
            buckets.complete_snap_ids.append(snap_id)
        else:
            buckets.partial_snap_ids.append(snap_id)
    return buckets


__all__ = [
    "CatAccumulator",
    "MarketSnapshotBuckets",
    "build_seller_categories",
    "classify_market_snapshots",
    "completeness_rank_sql",
    "fetch_seller_review_snapshot",
    "load_profile_lot_counts",
    "load_snapshot_category_stats",
    "parse_json_dict",
    "parse_nonneg_int",
    "resolve_card_total_reviews",
    "resolve_snapshot_collected_at",
    "resolve_snapshot_completeness",
    "snapshot_order_sql",
]
