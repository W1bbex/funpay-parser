"""Read-only SQL analytical queries returning pure domain DTOs."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from funpay_parser.domain.models import (
    CategoryBreakdown,
    MarketAnalytics,
    SellerCard,
    SnapshotStatus,
)
from funpay_parser.domain.money import normalize_currency
from funpay_parser.storage.db import Database
from funpay_parser.storage.repositories.analytics_queries import (
    CatAccumulator,
    build_seller_categories,
    classify_market_snapshots,
    completeness_rank_sql,
    fetch_seller_review_snapshot,
    load_profile_lot_counts,
    load_snapshot_category_stats,
    parse_json_dict,
    parse_nonneg_int,
    resolve_card_total_reviews,
    resolve_snapshot_collected_at,
    resolve_snapshot_completeness,
    snapshot_order_sql,
)

_CHUNK_SIZE = 500


def _fetch_market_snapshot_rows(cursor: sqlite3.Cursor, run_id: int | None) -> list[sqlite3.Row]:
    if run_id is not None:
        return cursor.execute(
            """
            SELECT rs.id, rs.seller_id, rs.parser_status, rs.metadata_json,
                   rs.fetched_at_utc, rs.created_at_utc, sri.reused_snapshot
            FROM scrape_run_items sri
            JOIN raw_snapshots rs ON rs.id = sri.raw_snapshot_id
            WHERE sri.run_id = ?
              AND sri.raw_snapshot_id IS NOT NULL
              AND rs.seller_id IS NOT NULL
              AND rs.parser_status IN ('success', 'partial', 'limited')
            ORDER BY sri.seller_id ASC
            """,
            (run_id,),
        ).fetchall()

    comp_rank = completeness_rank_sql("rs")
    snap_order = snapshot_order_sql("rs")
    return cursor.execute(
        f"""
        WITH ranked AS (
            SELECT rs.id,
                   rs.seller_id,
                   rs.parser_status,
                   rs.metadata_json,
                   rs.fetched_at_utc,
                   rs.created_at_utc,
                   0 AS reused_snapshot,
                   ROW_NUMBER() OVER (
                       PARTITION BY rs.seller_id
                       ORDER BY {comp_rank} DESC, {snap_order} DESC, rs.id DESC
                   ) AS rn
            FROM raw_snapshots rs
            WHERE rs.seller_id IS NOT NULL
              AND rs.source_type IN ('scrape', 'seller_snapshot_v2', 'reviews')
              AND rs.parser_status IN ('success', 'partial', 'limited')
        )
        SELECT id, seller_id, parser_status, metadata_json,
               fetched_at_utc, created_at_utc, reused_snapshot
        FROM ranked
        WHERE rn = 1
        ORDER BY seller_id ASC
        """
    ).fetchall()


def _aggregate_review_buckets(
    cursor: sqlite3.Cursor,
    complete_snap_ids: list[int],
    partial_snap_ids: list[int],
) -> tuple[int, int, int, int, dict[str, CatAccumulator]]:
    complete_reviews_count = 0
    complete_turnover_minor = 0
    partial_reviews_count = 0
    partial_turnover_minor = 0
    cat_agg: dict[str, CatAccumulator] = {}

    for snap_ids, is_complete_bucket in ((complete_snap_ids, True), (partial_snap_ids, False)):
        for start in range(0, len(snap_ids), _CHUNK_SIZE):
            chunk = snap_ids[start : start + _CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            sum_row = cursor.execute(
                f"SELECT COUNT(*), COALESCE(SUM(price_minor), 0) FROM reviews WHERE raw_snapshot_id IN ({placeholders})",
                chunk,
            ).fetchone()
            if sum_row is not None:
                cnt, tot = int(sum_row[0]), int(sum_row[1])
                if is_complete_bucket:
                    complete_reviews_count += cnt
                    complete_turnover_minor += tot
                else:
                    partial_reviews_count += cnt
                    partial_turnover_minor += tot

            if not is_complete_bucket:
                continue
            cat_rows = cursor.execute(
                f"""
                SELECT category_text, seller_id, COUNT(*) AS rev_cnt, COALESCE(SUM(price_minor), 0) AS minor_sum
                FROM reviews
                WHERE raw_snapshot_id IN ({placeholders})
                  AND category_text IS NOT NULL
                GROUP BY category_text, seller_id
                """,
                chunk,
            ).fetchall()
            for r in cat_rows:
                cat_name = str(r[0])
                sid = int(r[1]) if r[1] is not None else 0
                acc = cat_agg.setdefault(cat_name, CatAccumulator())
                acc.review_count += int(r[2])
                acc.total_minor += int(r[3])
                if sid > 0:
                    acc.sellers.add(sid)

    return (
        complete_reviews_count,
        complete_turnover_minor,
        partial_reviews_count,
        partial_turnover_minor,
        cat_agg,
    )


class AnalyticsQueries:
    """SQL read-model queries for seller cards and market-wide or run-scoped analytics."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def count_sellers(self) -> int:
        if not self._db.db_path.is_file():
            return 0
        with self._db.connection(readonly=True) as conn:
            row = conn.execute("SELECT COUNT(*) FROM sellers").fetchone()
            return int(row[0]) if row is not None else 0

    def run_exists(self, run_id: int) -> bool:
        """Return True when a scrape run with run_id exists in SQLite."""
        if not self._db.db_path.is_file():
            return False
        with self._db.connection(readonly=True) as conn:
            row = conn.execute("SELECT 1 FROM scrape_runs WHERE id = ?", (run_id,)).fetchone()
            return row is not None

    def get_seller_card(
        self,
        seller_id: int,
        *,
        snapshot_id: int | None = None,
    ) -> SellerCard | None:
        """Load a seller analytical card from SQLite, returning None when absent."""
        if not self._db.db_path.is_file():
            return None

        with self._db.connection(readonly=True) as conn:
            conn.execute("BEGIN")
            try:
                return self._load_seller_card_in_tx(conn, seller_id, snapshot_id=snapshot_id)
            finally:
                if conn.in_transaction:
                    conn.rollback()

    def _load_seller_card_in_tx(
        self,
        conn: sqlite3.Connection,
        seller_id: int,
        *,
        snapshot_id: int | None = None,
    ) -> SellerCard | None:
        cursor = conn.cursor()
        seller_row = cursor.execute(
            "SELECT id, name, rating, reviews_count FROM sellers WHERE id = ?",
            (seller_id,),
        ).fetchone()
        if seller_row is None:
            return None

        username = str(seller_row[1]) if seller_row[1] else f"User_{seller_id}"
        rating = float(seller_row[2]) if seller_row[2] is not None else None
        seller_total_reviews = int(seller_row[3]) if seller_row[3] is not None else 0

        snap_row = fetch_seller_review_snapshot(cursor, seller_id, snapshot_id)
        completeness: SnapshotStatus | None = None
        collected_at_utc: datetime | None = None
        snap_total_reviews: int | None = None
        currency = "RUB"
        cat_stats: dict[str, tuple[int, int]] = {}
        lot_counts: dict[str, int] = {}

        if snap_row is not None:
            snap_id = int(snap_row[0])
            meta = parse_json_dict(snap_row[2])
            completeness = resolve_snapshot_completeness(snap_row[1], meta)
            collected_at_utc = resolve_snapshot_collected_at(meta, snap_row[3], snap_row[4])
            if meta is not None:
                snap_total_reviews = parse_nonneg_int(meta.get("total_reviews"))
                raw_curr = meta.get("currency")
                if isinstance(raw_curr, str) and raw_curr.strip():
                    currency = normalize_currency(raw_curr)
            cat_stats, lot_counts = load_snapshot_category_stats(cursor, seller_id, snap_id)

        categories = build_seller_categories(cat_stats, lot_counts)
        total_reviews = resolve_card_total_reviews(
            has_snapshot=(snap_row is not None),
            completeness=completeness,
            snap_total_reviews=snap_total_reviews,
            seller_total_reviews=seller_total_reviews,
            categories=categories,
        )

        return SellerCard(
            seller_id=seller_id,
            username=username,
            total_reviews=total_reviews,
            rating=rating,
            currency=currency,
            completeness=completeness,
            collected_at_utc=collected_at_utc,
            has_reviews_snapshot=(snap_row is not None),
            categories=categories,
            profile_lot_counts=load_profile_lot_counts(cursor, seller_id),
        )

    def get_market_analytics(
        self,
        *,
        run_id: int | None = None,
        currency: str = "RUB",
    ) -> MarketAnalytics:
        """Compute run-scoped or global market analytics directly from SQLite."""
        target_currency = normalize_currency(currency)
        if not self._db.db_path.is_file():
            return MarketAnalytics(
                run_id=run_id,
                currency=target_currency,
                complete_sellers_count=0,
                complete_reviews_count=0,
                complete_turnover_minor=0,
                partial_sellers_count=0,
                partial_reviews_count=0,
                partial_turnover_minor=0,
                new_snapshots_count=0,
                reused_snapshots_count=0,
                min_collected_at_utc=None,
                max_collected_at_utc=None,
                categories=(),
                skipped_non_rub_sellers=0,
            )

        with self._db.connection(readonly=True) as conn:
            conn.execute("BEGIN")
            try:
                return self._load_market_analytics_in_tx(conn, run_id=run_id, target_currency=target_currency)
            finally:
                if conn.in_transaction:
                    conn.rollback()

    def _load_market_analytics_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: int | None,
        target_currency: str,
    ) -> MarketAnalytics:
        cursor = conn.cursor()
        snap_rows = _fetch_market_snapshot_rows(cursor, run_id)
        buckets = classify_market_snapshots(snap_rows, target_currency)
        (
            complete_reviews_count,
            complete_turnover_minor,
            partial_reviews_count,
            partial_turnover_minor,
            cat_agg,
        ) = _aggregate_review_buckets(cursor, buckets.complete_snap_ids, buckets.partial_snap_ids)

        categories = [
            CategoryBreakdown(
                name=cat_name,
                review_count=acc.review_count,
                total_minor=acc.total_minor,
                lot_count=0,
                seller_count=len(acc.sellers),
            )
            for cat_name, acc in cat_agg.items()
        ]
        categories.sort(key=lambda c: (-c.total_minor, c.name))

        return MarketAnalytics(
            run_id=run_id,
            currency=target_currency,
            complete_sellers_count=len(buckets.complete_snap_ids),
            complete_reviews_count=complete_reviews_count,
            complete_turnover_minor=complete_turnover_minor,
            partial_sellers_count=len(buckets.partial_snap_ids),
            partial_reviews_count=partial_reviews_count,
            partial_turnover_minor=partial_turnover_minor,
            new_snapshots_count=buckets.new_snapshots_count,
            reused_snapshots_count=buckets.reused_snapshots_count,
            min_collected_at_utc=min(buckets.collected_times) if buckets.collected_times else None,
            max_collected_at_utc=max(buckets.collected_times) if buckets.collected_times else None,
            categories=tuple(categories),
            skipped_non_rub_sellers=buckets.skipped_non_target_currency,
        )


__all__ = ["AnalyticsQueries"]
