from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from typing import Any

from funpay_analytics.core.snapshot_time import snapshot_time_key

if sys.version_info >= (3, 11):
    from typing import TypedDict
else:
    from typing_extensions import TypedDict


class CandidateLotDict(TypedDict, total=False):
    id: int | str
    section: str | None
    text: str | None
    title: str | None
    price: float | str | None
    price_minor: int | None
    stock: int | None


class ReviewDict(TypedDict, total=False):
    rating: int | None
    text: str | None
    reply: str | None
    date: str | None
    price: float | str | None
    price_minor: int | None
    category: str | None
    order_id: str | None
    buyer_id: int | None
    buyer_name: str | None


class CategoryDataDict(TypedDict, total=False):
    reviews: list[ReviewDict]
    candidate_lots: list[CandidateLotDict]


class SellerReportDict(TypedDict, total=False):
    schema_version: int
    seller_id: int | str
    username: str
    currency: str
    total_reviews: int
    collected_at: str
    categories: dict[str, CategoryDataDict]


@dataclass
class CategorySummary:
    name: str
    review_count: int = 0
    total_rub: float = 0.0
    lot_count: int = 0


@dataclass
class SellerSummary:
    seller_id: int
    username: str
    total_reviews: int = 0
    rating: float | None = None
    source: str = "sqlite"
    categories: list[CategorySummary] = field(default_factory=list)
    is_complete: bool = True
    completeness_status: str = "complete"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SellerSummary:
        """Constructs a SellerSummary from a report dict (e.g. from JSON)."""
        from funpay_analytics.core import parse_price

        if not isinstance(data, dict):
            raise ValueError(f"Ожидается dict для SellerSummary.from_dict, получен {type(data).__name__}")

        raw_id = data.get("seller_id", 0)
        if isinstance(raw_id, bool) or raw_id is None:
            seller_id = 0
        else:
            try:
                seller_id = int(raw_id)
            except (TypeError, ValueError):
                seller_id = 0

        raw_username = data.get("username")
        username = str(raw_username) if raw_username is not None else "Unknown"

        raw_total = data.get("total_reviews")
        total_reviews = 0
        if isinstance(raw_total, int) and not isinstance(raw_total, bool):
            total_reviews = max(0, raw_total)
        elif isinstance(raw_total, str) and raw_total.strip().isascii() and raw_total.strip().isdigit():
            total_reviews = int(raw_total.strip())

        raw_cats = data.get("categories") or {}

        categories: list[CategorySummary] = []
        if isinstance(raw_cats, dict):
            for cat_name, cat_val in raw_cats.items():
                if not isinstance(cat_val, dict):
                    continue
                revs = cat_val.get("reviews") or []
                lots = cat_val.get("candidate_lots") or []
                rev_count = len(revs) if isinstance(revs, list) else 0
                lot_count = len(lots) if isinstance(lots, list) else 0
                total_sum = 0.0
                if isinstance(revs, list):
                    for r in revs:
                        if isinstance(r, dict):
                            total_sum += parse_price(r.get("price"))
                categories.append(
                    CategorySummary(
                        name=str(cat_name),
                        review_count=rev_count,
                        total_rub=total_sum,
                        lot_count=lot_count,
                    )
                )

        if not total_reviews and categories:
            total_reviews = sum(c.review_count for c in categories)

        raw_rating = data.get("rating")
        rating: float | None = None
        if raw_rating is not None:
            try:
                rating = float(raw_rating)
            except (TypeError, ValueError):
                rating = None

        is_partial = bool(data.get("pagination_truncated") or data.get("status") == "partial")
        is_limited = bool(data.get("truncated_by_limit"))
        if is_partial:
            completeness_status = "partial"
            is_complete = False
        elif is_limited:
            completeness_status = "limited"
            is_complete = False
        else:
            completeness_status = "complete"
            is_complete = True

        categories.sort(key=lambda c: c.total_rub, reverse=True)
        return cls(
            seller_id=seller_id,
            username=username,
            total_reviews=total_reviews,
            rating=rating,
            source="json",
            categories=categories,
            is_complete=is_complete,
            completeness_status=completeness_status,
        )

    @classmethod
    def from_db(cls, conn: Any, seller_id: int) -> SellerSummary | None:
        """Loads seller summary and category breakdown directly from SQLite."""
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, rating, reviews_count FROM sellers WHERE id = ?",
            (seller_id,),
        )
        seller_row = cursor.fetchone()
        if not seller_row:
            return None

        username = seller_row[1] or f"User_{seller_id}"
        rating = float(seller_row[2]) if seller_row[2] is not None else None
        total_reviews = int(seller_row[3]) if seller_row[3] is not None else 0

        # Aggregate reviews from the latest complete snapshot (falling back to partial/limited only if no complete exists)
        conn.create_function("snapshot_time_key", 1, snapshot_time_key, deterministic=True)
        snapshot_order_expr = """COALESCE(
            snapshot_time_key(CASE WHEN json_valid(rs.metadata_json) THEN json_extract(rs.metadata_json, '$.collected_at') END),
            snapshot_time_key(rs.fetched_at_utc),
            snapshot_time_key(rs.created_at_utc)
        )"""
        completeness_rank_expr = """CASE
            WHEN rs.parser_status = 'success' THEN 2
            WHEN COALESCE(rs.parser_status, 'pending') NOT IN ('failed', 'error', 'partial', 'limited') THEN 1
            ELSE 0
        END"""
        cursor.execute(
            f"""
            SELECT rs.id, rs.parser_status, rs.metadata_json
            FROM raw_snapshots rs
            WHERE rs.seller_id = ?
              AND rs.source_type IN ('seller_snapshot_v2', 'reviews')
              AND (
                  rs.parser_status IN ('success', 'partial', 'limited')
                  OR (
                      COALESCE(rs.parser_status, 'pending') NOT IN ('failed', 'error')
                      AND EXISTS (SELECT 1 FROM reviews r WHERE r.raw_snapshot_id = rs.id)
                  )
              )
            ORDER BY {completeness_rank_expr} DESC, {snapshot_order_expr} DESC, rs.id DESC LIMIT 1
            """,
            (seller_id,),
        )
        review_snap_row = cursor.fetchone()
        is_complete = True
        completeness_status = "complete"
        snap_total_reviews: int | None = None
        if review_snap_row is not None:
            snap_status = review_snap_row[1]
            snap_meta_raw = review_snap_row[2]
            meta_obj: dict[str, Any] | None = None
            if isinstance(snap_meta_raw, str) and snap_meta_raw:
                try:
                    parsed_meta = json.loads(snap_meta_raw)
                    if isinstance(parsed_meta, dict):
                        meta_obj = parsed_meta
                except ValueError:
                    meta_obj = None
            if meta_obj is not None:
                raw_snap_total = meta_obj.get("total_reviews")
                if isinstance(raw_snap_total, int) and not isinstance(raw_snap_total, bool) and raw_snap_total >= 0:
                    snap_total_reviews = raw_snap_total

            if snap_status in ("partial", "limited"):
                is_complete = False
                completeness_status = str(snap_status)
            elif meta_obj is not None and meta_obj.get("is_complete") is False:
                is_complete = False
                completeness_status = "partial" if meta_obj.get("is_partial") else "limited"
            cursor.execute(
                """
                SELECT category_text, COUNT(*) as rev_c, COALESCE(SUM(price_minor), 0) as sum_minor
                FROM reviews
                WHERE seller_id = ?
                  AND raw_snapshot_id = ?
                  AND category_text IS NOT NULL
                GROUP BY category_text
                """,
                (seller_id, review_snap_row[0]),
            )
            cat_stats = {
                row[0]: {"review_count": int(row[1]), "total_rub": float(row[2]) / 100.0}
                for row in cursor.fetchall()
            }
        else:
            cursor.execute(
                f"""
                SELECT r.category_text, COUNT(*) as rev_c, COALESCE(SUM(r.price_minor), 0) as sum_minor
                FROM reviews r
                WHERE r.seller_id = ?
                  AND r.raw_snapshot_id = (
                      SELECT r2.raw_snapshot_id
                      FROM reviews r2
                      JOIN raw_snapshots rs ON rs.id = r2.raw_snapshot_id
                      WHERE r2.seller_id = ?
                        AND COALESCE(rs.parser_status, 'pending') NOT IN ('failed', 'error')
                      ORDER BY {completeness_rank_expr} DESC, {snapshot_order_expr} DESC, r2.raw_snapshot_id DESC LIMIT 1
                  )
                  AND r.category_text IS NOT NULL
                GROUP BY r.category_text
                """,
                (seller_id, seller_id),
            )
            cat_stats = {
                row[0]: {"review_count": int(row[1]), "total_rub": float(row[2]) / 100.0}
                for row in cursor.fetchall()
            }

        # Aggregate lots strictly from the latest valid snapshot of the matching type
        cursor.execute(
            f"""
            SELECT rs.id, rs.source_type
            FROM raw_snapshots rs
            WHERE rs.seller_id = ?
              AND rs.source_type IN ('seller_snapshot_v2', 'profile')
              AND (
                  rs.parser_status IN ('success', 'partial', 'limited')
                  OR (
                      COALESCE(rs.parser_status, 'pending') NOT IN ('failed', 'error')
                      AND (
                          EXISTS (SELECT 1 FROM snapshot_candidate_lots scl WHERE scl.raw_snapshot_id = rs.id)
                          OR EXISTS (SELECT 1 FROM lot_snapshots ls WHERE ls.raw_snapshot_id = rs.id)
                      )
                  )
              )
            ORDER BY {completeness_rank_expr} DESC, {snapshot_order_expr} DESC, rs.id DESC LIMIT 1
            """,
            (seller_id,),
        )
        lot_snap_row = cursor.fetchone()
        lot_counts: dict[str, int] = {}
        if lot_snap_row is not None:
            latest_snap_id, latest_source_type = lot_snap_row[0], lot_snap_row[1]
            if latest_source_type == "seller_snapshot_v2":
                cursor.execute(
                    """
                    SELECT scl.category_text, COUNT(DISTINCT scl.lot_id) as lot_c
                    FROM snapshot_candidate_lots scl
                    WHERE scl.raw_snapshot_id = ?
                    GROUP BY scl.category_text
                    """,
                    (latest_snap_id,),
                )
                lot_counts = {row[0]: int(row[1]) for row in cursor.fetchall()}
            else:
                cursor.execute(
                    """
                    SELECT COALESCE(ls.native_section_name, 'Unknown') as cat_name, COUNT(DISTINCT ls.lot_id) as lot_c
                    FROM lot_snapshots ls
                    WHERE ls.seller_id = ?
                      AND ls.raw_snapshot_id = ?
                    GROUP BY COALESCE(ls.native_section_name, 'Unknown')
                    """,
                    (seller_id, latest_snap_id),
                )
                lot_counts = {row[0]: int(row[1]) for row in cursor.fetchall()}

        all_cat_names = set(cat_stats.keys()) | set(lot_counts.keys())
        categories: list[CategorySummary] = []
        for cat_name in all_cat_names:
            c_stat = cat_stats.get(cat_name, {"review_count": 0, "total_rub": 0.0})
            l_count = lot_counts.get(cat_name, 0)
            categories.append(
                CategorySummary(
                    name=str(cat_name),
                    review_count=int(c_stat["review_count"]),
                    total_rub=float(c_stat["total_rub"]),
                    lot_count=l_count,
                )
            )

        if not is_complete:
            total_reviews = (
                snap_total_reviews
                if snap_total_reviews is not None
                else sum(c.review_count for c in categories)
            )
        elif snap_total_reviews is not None:
            total_reviews = snap_total_reviews
        elif not total_reviews and categories:
            total_reviews = sum(c.review_count for c in categories)

        categories.sort(key=lambda c: c.total_rub, reverse=True)
        return cls(
            seller_id=seller_id,
            username=username,
            total_reviews=total_reviews,
            rating=rating,
            source="sqlite",
            categories=categories,
            is_complete=is_complete,
            completeness_status=completeness_status,
        )
