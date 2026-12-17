"""Read-only SQL analytical queries returning pure domain DTOs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import sqlite3

from funpay_parser.domain.models import (
    CategoryBreakdown,
    MarketAnalytics,
    SellerCard,
    SnapshotStatus,
)
from funpay_parser.domain.money import normalize_currency
from funpay_parser.domain.time_utils import parse_snapshot_time
from funpay_parser.storage.db import Database

_CHUNK_SIZE = 500


@dataclass(slots=True)
class _CatAccumulator:
    review_count: int = 0
    total_minor: int = 0
    sellers: set[int] = field(default_factory=set)


@dataclass(slots=True)
class _MarketSnapshotBuckets:
    complete_snap_ids: list[int] = field(default_factory=list)
    partial_snap_ids: list[int] = field(default_factory=list)
    new_snapshots_count: int = 0
    reused_snapshots_count: int = 0
    skipped_non_target_currency: int = 0
    collected_times: list[datetime] = field(default_factory=list)


def _parse_json_dict(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        loaded: object = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    return {str(k): v for k, v in loaded.items()}


def _parse_nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _resolve_snapshot_completeness(parser_status: object, meta: dict[str, object] | None) -> SnapshotStatus:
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


def _resolve_snapshot_collected_at(
    meta: dict[str, object] | None,
    fetched_at: object,
    created_at: object,
) -> datetime | None:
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


def _snapshot_order_sql(alias: str = "rs") -> str:
    return f"""COALESCE(
        snapshot_time_key(CASE WHEN json_valid({alias}.metadata_json) THEN json_extract({alias}.metadata_json, '$.collected_at') END),
        snapshot_time_key({alias}.fetched_at_utc),
        snapshot_time_key({alias}.created_at_utc)
    )"""


def _completeness_rank_sql(alias: str = "rs") -> str:
    return f"""CASE
        WHEN {alias}.parser_status = 'success' THEN 2
        WHEN COALESCE({alias}.parser_status, 'pending') NOT IN ('failed', 'error', 'partial', 'limited') THEN 1
        ELSE 0
    END"""


def _fetch_seller_review_snapshot(
    cursor: sqlite3.Cursor,
    seller_id: int,
    snapshot_id: int | None,
) -> sqlite3.Row | None:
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

    comp_rank = _completeness_rank_sql("rs")
    snap_order = _snapshot_order_sql("rs")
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


def _load_snapshot_category_stats(
    cursor: sqlite3.Cursor,
    seller_id: int,
    snap_id: int,
) -> tuple[dict[str, tuple[int, int]], dict[str, int]]:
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


def _load_profile_lot_counts(cursor: sqlite3.Cursor, seller_id: int) -> tuple[tuple[str, int], ...]:
    comp_rank = _completeness_rank_sql("rs")
    snap_order = _snapshot_order_sql("rs")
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


def _build_seller_categories(
    cat_stats: dict[str, tuple[int, int]],
    lot_counts: dict[str, int],
) -> tuple[CategoryBreakdown, ...]:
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


def _resolve_card_total_reviews(
    *,
    has_snapshot: bool,
    completeness: SnapshotStatus | None,
    snap_total_reviews: int | None,
    seller_total_reviews: int,
    categories: tuple[CategoryBreakdown, ...],
) -> int:
    if not has_snapshot:
        return seller_total_reviews
    if completeness is not SnapshotStatus.SUCCESS:
        return snap_total_reviews if snap_total_reviews is not None else sum(c.review_count for c in categories)
    if snap_total_reviews is not None:
        return snap_total_reviews
    if not seller_total_reviews and categories:
        return sum(c.review_count for c in categories)
    return seller_total_reviews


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

    comp_rank = _completeness_rank_sql("rs")
    snap_order = _snapshot_order_sql("rs")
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


def _classify_market_snapshots(
    snap_rows: list[sqlite3.Row],
    target_currency: str,
) -> _MarketSnapshotBuckets:
    buckets = _MarketSnapshotBuckets()
    for row in snap_rows:
        snap_id = int(row[0])
        meta = _parse_json_dict(row[3])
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

        collected_dt = _resolve_snapshot_collected_at(meta, row[4], row[5])
        if collected_dt is not None:
            buckets.collected_times.append(collected_dt)

        comp = _resolve_snapshot_completeness(row[2], meta)
        if comp is SnapshotStatus.SUCCESS:
            buckets.complete_snap_ids.append(snap_id)
        else:
            buckets.partial_snap_ids.append(snap_id)
    return buckets


def _aggregate_review_buckets(
    cursor: sqlite3.Cursor,
    complete_snap_ids: list[int],
    partial_snap_ids: list[int],
) -> tuple[int, int, int, int, dict[str, _CatAccumulator]]:
    complete_reviews_count = 0
    complete_turnover_minor = 0
    partial_reviews_count = 0
    partial_turnover_minor = 0
    cat_agg: dict[str, _CatAccumulator] = {}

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
                acc = cat_agg.setdefault(cat_name, _CatAccumulator())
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

        snap_row = _fetch_seller_review_snapshot(cursor, seller_id, snapshot_id)
        completeness: SnapshotStatus | None = None
        collected_at_utc: datetime | None = None
        snap_total_reviews: int | None = None
        currency = "RUB"
        cat_stats: dict[str, tuple[int, int]] = {}
        lot_counts: dict[str, int] = {}

        if snap_row is not None:
            snap_id = int(snap_row[0])
            meta = _parse_json_dict(snap_row[2])
            completeness = _resolve_snapshot_completeness(snap_row[1], meta)
            collected_at_utc = _resolve_snapshot_collected_at(meta, snap_row[3], snap_row[4])
            if meta is not None:
                snap_total_reviews = _parse_nonneg_int(meta.get("total_reviews"))
                raw_curr = meta.get("currency")
                if isinstance(raw_curr, str) and raw_curr.strip():
                    currency = normalize_currency(raw_curr)
            cat_stats, lot_counts = _load_snapshot_category_stats(cursor, seller_id, snap_id)

        categories = _build_seller_categories(cat_stats, lot_counts)
        total_reviews = _resolve_card_total_reviews(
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
            profile_lot_counts=_load_profile_lot_counts(cursor, seller_id),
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
        buckets = _classify_market_snapshots(snap_rows, target_currency)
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
