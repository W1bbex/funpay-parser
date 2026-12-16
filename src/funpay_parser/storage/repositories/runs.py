"""Repository for SQLite-backed scrape runs, seller queue items, and failed pages."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import sqlite3

from funpay_parser.domain.models import (
    FailedPage,
    RunItem,
    RunItemStatus,
    ScrapeRun,
    ScrapeRunStatus,
)
from funpay_parser.domain.time_utils import ensure_utc, parse_snapshot_time, utc_now
from funpay_parser.storage.db import Database


def _parse_required_utc(value: object) -> datetime:
    parsed = parse_snapshot_time(value)
    if parsed is None:
        raise ValueError(f"Corrupt UTC timestamp in database: {value!r}")
    return parsed


def _row_to_scrape_run(row: sqlite3.Row) -> ScrapeRun:
    raw_finished = row["finished_at_utc"]
    return ScrapeRun(
        run_id=int(row["id"]),
        source=str(row["source"]),
        target_count=int(row["target_count"]),
        status=ScrapeRunStatus(str(row["status"])),
        started_at_utc=_parse_required_utc(row["started_at_utc"]),
        finished_at_utc=parse_snapshot_time(raw_finished) if raw_finished is not None else None,
    )


def _row_to_run_item(row: sqlite3.Row) -> RunItem:
    raw_expected = row["expected_reviews"]
    raw_snap_id = row["raw_snapshot_id"]
    raw_error = row["error_text"]
    return RunItem(
        run_id=int(row["run_id"]),
        seller_id=int(row["seller_id"]),
        expected_reviews=int(raw_expected) if raw_expected is not None else None,
        status=RunItemStatus(str(row["status"])),
        attempts=int(row["attempts"]),
        raw_snapshot_id=int(raw_snap_id) if raw_snap_id is not None else None,
        reused_snapshot=bool(int(row["reused_snapshot"])),
        error_text=str(raw_error) if raw_error is not None else None,
        updated_at_utc=_parse_required_utc(row["updated_at_utc"]),
    )


class RunsRepository:
    """Transactional persistence for scrape_runs, scrape_run_items, and failed pages."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def create_run(
        self,
        *,
        source: str,
        target_count: int = 0,
        started_at_utc: datetime | None = None,
    ) -> ScrapeRun:
        if target_count < 0:
            raise ValueError(f"target_count must be >= 0, got {target_count}")
        started = ensure_utc(started_at_utc) if started_at_utc is not None else utc_now()
        started_iso = started.isoformat()

        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO scrape_runs (source, target_count, status, started_at_utc, finished_at_utc)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (source, target_count, ScrapeRunStatus.RUNNING.value, started_iso),
            )
            run_id = cursor.lastrowid
            if run_id is None:
                raise RuntimeError("Failed to obtain inserted scrape_run ID")
            row = conn.execute(
                "SELECT id, source, target_count, status, started_at_utc, finished_at_utc FROM scrape_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"Inserted scrape_run {run_id} could not be read back")
            return _row_to_scrape_run(row)

    def get_run(self, run_id: int) -> ScrapeRun | None:
        if not self._db.db_path.is_file():
            return None
        with self._db.connection(readonly=True) as conn:
            row = conn.execute(
                "SELECT id, source, target_count, status, started_at_utc, finished_at_utc FROM scrape_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            return _row_to_scrape_run(row) if row is not None else None

    def get_latest_run(self) -> ScrapeRun | None:
        if not self._db.db_path.is_file():
            return None
        with self._db.connection(readonly=True) as conn:
            row = conn.execute(
                """
                SELECT id, source, target_count, status, started_at_utc, finished_at_utc
                FROM scrape_runs
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            return _row_to_scrape_run(row) if row is not None else None

    def enqueue_sellers(
        self,
        run_id: int,
        sellers: Sequence[tuple[int, int | None]],
        *,
        updated_at_utc: datetime | None = None,
    ) -> int:
        if not sellers:
            return 0
        now_iso = (ensure_utc(updated_at_utc) if updated_at_utc is not None else utc_now()).isoformat()
        deduped: list[tuple[int, int | None]] = []
        seen: set[int] = set()
        for seller_id, expected in sellers:
            if seller_id <= 0 or seller_id in seen:
                continue
            seen.add(seller_id)
            deduped.append((seller_id, expected if (expected is not None and expected >= 0) else None))

        if not deduped:
            return 0

        with self._db.transaction() as conn:
            before_changes = conn.total_changes
            conn.executemany(
                """
                INSERT INTO scrape_run_items (
                    run_id, seller_id, expected_reviews, status, attempts,
                    raw_snapshot_id, reused_snapshot, error_text, updated_at_utc
                ) VALUES (?, ?, ?, ?, 0, NULL, 0, NULL, ?)
                ON CONFLICT(run_id, seller_id) DO NOTHING
                """,
                [
                    (run_id, seller_id, expected, RunItemStatus.PENDING.value, now_iso)
                    for seller_id, expected in deduped
                ],
            )
            return conn.total_changes - before_changes

    def claim_pending_items(
        self,
        run_id: int,
        *,
        limit: int = 100,
        updated_at_utc: datetime | None = None,
    ) -> list[RunItem]:
        if limit < 1:
            return []
        now_iso = (ensure_utc(updated_at_utc) if updated_at_utc is not None else utc_now()).isoformat()

        with self._db.transaction() as conn:
            pending_rows = conn.execute(
                """
                SELECT seller_id
                FROM scrape_run_items
                WHERE run_id = ? AND status = ?
                ORDER BY seller_id ASC
                LIMIT ?
                """,
                (run_id, RunItemStatus.PENDING.value, limit),
            ).fetchall()
            if not pending_rows:
                return []

            seller_ids = [int(r["seller_id"]) for r in pending_rows]
            placeholders = ", ".join("?" for _ in seller_ids)
            conn.execute(
                f"""
                UPDATE scrape_run_items
                SET status = ?,
                    attempts = attempts + 1,
                    updated_at_utc = ?
                WHERE run_id = ? AND seller_id IN ({placeholders})
                """,
                [RunItemStatus.IN_PROGRESS.value, now_iso, run_id, *seller_ids],
            )
            claimed_rows = conn.execute(
                f"""
                SELECT run_id, seller_id, expected_reviews, status, attempts,
                       raw_snapshot_id, reused_snapshot, error_text, updated_at_utc
                FROM scrape_run_items
                WHERE run_id = ? AND seller_id IN ({placeholders})
                ORDER BY seller_id ASC
                """,
                [run_id, *seller_ids],
            ).fetchall()
            return [_row_to_run_item(r) for r in claimed_rows]

    def mark_run_running(self, run_id: int) -> None:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE scrape_runs
                SET status = ?,
                    finished_at_utc = NULL
                WHERE id = ?
                """,
                (ScrapeRunStatus.RUNNING.value, run_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Scrape run {run_id} does not exist")

    def requeue_in_progress(self, run_id: int, *, updated_at_utc: datetime | None = None) -> int:
        now_iso = (ensure_utc(updated_at_utc) if updated_at_utc is not None else utc_now()).isoformat()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE scrape_run_items
                SET status = ?,
                    updated_at_utc = ?
                WHERE run_id = ? AND status = ?
                """,
                (RunItemStatus.PENDING.value, now_iso, run_id, RunItemStatus.IN_PROGRESS.value),
            )
            return cursor.rowcount

    def requeue_failed_items(self, run_id: int, *, updated_at_utc: datetime | None = None) -> int:
        now_iso = (ensure_utc(updated_at_utc) if updated_at_utc is not None else utc_now()).isoformat()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE scrape_run_items
                SET status = ?,
                    error_text = NULL,
                    updated_at_utc = ?
                WHERE run_id = ? AND status = ?
                """,
                (RunItemStatus.PENDING.value, now_iso, run_id, RunItemStatus.FAILED.value),
            )
            return cursor.rowcount

    def mark_item_result(
        self,
        run_id: int,
        seller_id: int,
        *,
        status: RunItemStatus,
        raw_snapshot_id: int | None = None,
        reused_snapshot: bool = False,
        error_text: str | None = None,
        updated_at_utc: datetime | None = None,
    ) -> None:
        now_iso = (ensure_utc(updated_at_utc) if updated_at_utc is not None else utc_now()).isoformat()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE scrape_run_items
                SET status = ?,
                    raw_snapshot_id = ?,
                    reused_snapshot = ?,
                    error_text = ?,
                    updated_at_utc = ?
                WHERE run_id = ? AND seller_id = ?
                """,
                (
                    status.value,
                    raw_snapshot_id,
                    1 if reused_snapshot else 0,
                    error_text,
                    now_iso,
                    run_id,
                    seller_id,
                ),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Run item ({run_id}, {seller_id}) does not exist")

    def list_items(self, run_id: int, *, status: RunItemStatus | None = None) -> list[RunItem]:
        if not self._db.db_path.is_file():
            return []
        with self._db.connection(readonly=True) as conn:
            if status is None:
                rows = conn.execute(
                    """
                    SELECT run_id, seller_id, expected_reviews, status, attempts,
                           raw_snapshot_id, reused_snapshot, error_text, updated_at_utc
                    FROM scrape_run_items
                    WHERE run_id = ?
                    ORDER BY seller_id ASC
                    """,
                    (run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT run_id, seller_id, expected_reviews, status, attempts,
                           raw_snapshot_id, reused_snapshot, error_text, updated_at_utc
                    FROM scrape_run_items
                    WHERE run_id = ? AND status = ?
                    ORDER BY seller_id ASC
                    """,
                    (run_id, status.value),
                ).fetchall()
            return [_row_to_run_item(r) for r in rows]

    def save_failed_pages(
        self,
        run_id: int,
        failed_pages: Mapping[int, str],
        *,
        updated_at_utc: datetime | None = None,
    ) -> None:
        if not failed_pages:
            return
        now_iso = (ensure_utc(updated_at_utc) if updated_at_utc is not None else utc_now()).isoformat()
        with self._db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO scrape_run_failed_pages (run_id, page_number, error_text, updated_at_utc)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id, page_number) DO UPDATE SET
                    error_text = excluded.error_text,
                    updated_at_utc = excluded.updated_at_utc
                """,
                [
                    (run_id, page_num, err_msg, now_iso)
                    for page_num, err_msg in sorted(failed_pages.items())
                ],
            )

    def clear_failed_pages(self, run_id: int, pages: Sequence[int]) -> int:
        unique_pages = sorted({int(p) for p in pages if int(p) >= 1})
        if not unique_pages:
            return 0
        placeholders = ", ".join("?" for _ in unique_pages)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"DELETE FROM scrape_run_failed_pages WHERE run_id = ? AND page_number IN ({placeholders})",
                [run_id, *unique_pages],
            )
            return cursor.rowcount

    def list_failed_pages(self, run_id: int) -> list[FailedPage]:
        if not self._db.db_path.is_file():
            return []
        with self._db.connection(readonly=True) as conn:
            rows = conn.execute(
                """
                SELECT run_id, page_number, error_text, updated_at_utc
                FROM scrape_run_failed_pages
                WHERE run_id = ?
                ORDER BY page_number ASC
                """,
                (run_id,),
            ).fetchall()
            return [
                FailedPage(
                    run_id=int(r["run_id"]),
                    page_number=int(r["page_number"]),
                    error_text=str(r["error_text"]),
                    updated_at_utc=_parse_required_utc(r["updated_at_utc"]),
                )
                for r in rows
            ]

    def finish_run(
        self,
        run_id: int,
        *,
        status: ScrapeRunStatus,
        finished_at_utc: datetime | None = None,
    ) -> ScrapeRun:
        finished = ensure_utc(finished_at_utc) if finished_at_utc is not None else utc_now()
        finished_iso = finished.isoformat()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE scrape_runs
                SET status = ?,
                    finished_at_utc = ?
                WHERE id = ?
                """,
                (status.value, finished_iso, run_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Scrape run {run_id} does not exist")
            row = conn.execute(
                "SELECT id, source, target_count, status, started_at_utc, finished_at_utc FROM scrape_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"Updated scrape_run {run_id} could not be read back")
            return _row_to_scrape_run(row)


__all__ = ["RunsRepository"]
