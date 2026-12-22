"""Repository for saving scraped sellers, HTML profiles, and looking up fresh snapshots."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime

from funpay_parser.domain.models import (
    ParsedLot,
    ParsedProfileHtml,
    ScrapedSeller,
    SnapshotStatus,
)
from funpay_parser.domain.money import normalize_currency
from funpay_parser.domain.time_utils import ensure_utc, parse_snapshot_time, utc_now
from funpay_parser.logging import logger
from funpay_parser.storage.db import Database
from funpay_parser.storage.raw_lake import RawBlob, RawLake
from funpay_parser.storage.repositories._projection import (
    compute_seller_projection_state,
    recompute_seller_lots_active,
)
from funpay_parser.storage.repositories._seller_writes import (
    build_profile_metadata_json,
    build_scrape_metadata_json,
    collect_scrape_records,
    compute_scrape_canonical_sha256,
    load_seller_write_context,
    resolve_locked_profile_observed_dt,
    sync_snapshot_candidates_and_reviews,
    upsert_lots_and_snapshots,
    upsert_raw_snapshot,
    upsert_seller_row_from_profile,
    upsert_seller_row_from_scrape,
)


class SellersRepository:
    """Direct transactional persistence of seller scrapes and saved HTML profiles."""

    def __init__(self, db: Database, raw_lake: RawLake | None = None) -> None:
        self._db = db
        self._raw_lake = raw_lake

    def _has_committed_raw_reference(self, *, source_type: str, content_sha256: str) -> bool:
        if not self._db.db_path.is_file():
            return False
        try:
            with self._db.connection(readonly=True) as conn:
                row = conn.execute(
                    "SELECT 1 FROM raw_snapshots WHERE source_type = ? AND content_sha256 = ? LIMIT 1",
                    (source_type, content_sha256),
                ).fetchone()
                return row is not None
        except sqlite3.Error as exc:
            logger.warning(
                "Skipping %s raw blob cleanup for %s: reference check failed (%s)",
                source_type,
                content_sha256,
                exc,
            )
            return True

    def _cleanup_orphan_blob(self, blob: RawBlob | None) -> None:
        if (
            blob is not None
            and blob.created
            and blob.path.exists()
            and not self._has_committed_raw_reference(source_type="profile", content_sha256=blob.sha256)
        ):
            try:
                blob.path.unlink()
            except OSError:
                pass

    def save_scraped_seller(
        self,
        seller: ScrapedSeller,
        *,
        ingested_at_utc: datetime | None = None,
    ) -> int:
        """Persist a ScrapedSeller directly to SQLite in one transaction (zero JSON files)."""
        if seller.seller_id <= 0:
            raise ValueError(f"seller_id must be positive, got {seller.seller_id}")
        if seller.status is SnapshotStatus.FAILED:
            raise ValueError("Cannot persist ScrapedSeller with status='failed' as a valid seller snapshot")

        currency = normalize_currency(seller.currency)
        collected_dt = ensure_utc(seller.collected_at_utc)
        collected_iso = collected_dt.isoformat()
        ingested_iso = (ensure_utc(ingested_at_utc) if ingested_at_utc is not None else utc_now()).isoformat()

        unique_lots, candidate_links, parsed_reviews = collect_scrape_records(seller)
        disabled_lot_ids = sorted(lot_id for lot_id, lot in unique_lots.items() if lot.is_disabled)
        reviews_count = seller.total_reviews if seller.total_reviews >= 0 else len(parsed_reviews)
        content_sha256 = compute_scrape_canonical_sha256(
            seller,
            currency=currency,
            collected_iso=collected_iso,
        )
        metadata_json = build_scrape_metadata_json(
            seller,
            currency=currency,
            collected_iso=collected_iso,
            reviews_count=reviews_count,
            disabled_lot_ids=disabled_lot_ids,
        )

        with self._db.transaction() as conn:
            cursor = conn.cursor()
            pre_existing_lots, existing_seller = load_seller_write_context(cursor, seller.seller_id)
            snapshot_id = upsert_raw_snapshot(
                cursor,
                source_type="scrape",
                seller_id=seller.seller_id,
                content_sha256=content_sha256,
                compressed_path=None,
                parser_status=seller.status.value,
                fetched_at_utc=collected_iso,
                metadata_json=metadata_json,
            )
            existing_last_seen = existing_seller[0] if existing_seller is not None else None
            proj = compute_seller_projection_state(
                cursor,
                seller.seller_id,
                snapshot_id,
                existing_last_seen,
            )
            upsert_seller_row_from_scrape(
                cursor,
                seller,
                collected_iso=collected_iso,
                reviews_count=reviews_count,
                existing_seller=existing_seller,
                proj=proj,
            )
            upsert_lots_and_snapshots(
                cursor,
                seller_id=seller.seller_id,
                snapshot_id=snapshot_id,
                unique_lots=unique_lots,
                should_update_identity=proj.should_update_identity,
                snapshot_time_iso=collected_iso,
                ingested_iso=ingested_iso,
            )
            sync_snapshot_candidates_and_reviews(
                cursor,
                seller_id=seller.seller_id,
                snapshot_id=snapshot_id,
                candidate_links=candidate_links,
                parsed_reviews=parsed_reviews,
            )
            recompute_seller_lots_active(
                cursor,
                seller.seller_id,
                manual_anchor_key=proj.manual_anchor_key,
                pre_existing_lots=pre_existing_lots,
            )
            return snapshot_id

    def save_profile_html(
        self,
        profile: ParsedProfileHtml,
        raw_html_bytes: bytes,
        *,
        observed_at_explicit: bool = False,
        ingested_at_utc: datetime | None = None,
    ) -> tuple[int, int, datetime]:
        """Persist a parsed HTML profile page with its gzipped raw HTML blob."""
        if self._raw_lake is None:
            raise RuntimeError("SellersRepository requires RawLake to save HTML profiles")
        if profile.seller_id <= 0:
            raise ValueError(f"seller_id must be positive, got {profile.seller_id}")

        observed_dt = ensure_utc(profile.observed_at_utc)
        ingested_iso = (ensure_utc(ingested_at_utc) if ingested_at_utc is not None else utc_now()).isoformat()

        unique_lots: dict[int, ParsedLot] = {}
        for lot in profile.lots:
            if lot.lot_id <= 0:
                raise ValueError(f"lot_id must be positive, got {lot.lot_id}")
            unique_lots[lot.lot_id] = lot

        expected_sha256 = RawLake.compute_sha256(raw_html_bytes)
        blob: RawBlob | None = None

        with self._raw_lake.digest_lock("profile", expected_sha256):
            blob = self._raw_lake.save("profile", raw_html_bytes, extension="html")
            try:
                with self._db.transaction() as conn:
                    cursor = conn.cursor()
                    observed_dt = resolve_locked_profile_observed_dt(
                        cursor,
                        seller_id=profile.seller_id,
                        sha256=blob.sha256,
                        observed_dt=observed_dt,
                        observed_at_explicit=observed_at_explicit,
                    )
                    observed_iso = observed_dt.isoformat()
                    disabled_lot_ids = sorted(
                        lot_id for lot_id, lot in unique_lots.items() if lot.is_disabled
                    )
                    snap_metadata = build_profile_metadata_json(
                        profile,
                        observed_iso=observed_iso,
                        ingested_iso=ingested_iso,
                        disabled_lot_ids=disabled_lot_ids,
                    )
                    pre_existing_lots, existing_seller = load_seller_write_context(cursor, profile.seller_id)
                    snapshot_id = upsert_raw_snapshot(
                        cursor,
                        source_type="profile",
                        seller_id=profile.seller_id,
                        content_sha256=blob.sha256,
                        compressed_path=blob.relative_path,
                        parser_status="success",
                        fetched_at_utc=observed_iso,
                        metadata_json=snap_metadata,
                    )
                    existing_last_seen = existing_seller[0] if existing_seller is not None else None
                    proj = compute_seller_projection_state(
                        cursor,
                        profile.seller_id,
                        snapshot_id,
                        existing_last_seen,
                    )
                    upsert_seller_row_from_profile(
                        cursor,
                        profile,
                        observed_iso=observed_iso,
                        existing_seller=existing_seller,
                        proj=proj,
                    )
                    upsert_lots_and_snapshots(
                        cursor,
                        seller_id=profile.seller_id,
                        snapshot_id=snapshot_id,
                        unique_lots=unique_lots,
                        should_update_identity=proj.should_update_identity,
                        snapshot_time_iso=observed_iso,
                        ingested_iso=ingested_iso,
                    )
                    recompute_seller_lots_active(
                        cursor,
                        profile.seller_id,
                        manual_anchor_key=proj.manual_anchor_key,
                        pre_existing_lots=pre_existing_lots,
                    )
                    return snapshot_id, len(unique_lots), observed_dt
            except Exception:
                self._cleanup_orphan_blob(blob)
                raise

    def get_latest_complete_snapshot_id(
        self,
        seller_id: int,
        *,
        max_age_seconds: float | None = None,
        now_utc: datetime | None = None,
    ) -> int | None:
        """Return latest complete scrape snapshot ID for seller_id, optionally enforcing max age."""
        if max_age_seconds is not None and (
            isinstance(max_age_seconds, bool)
            or not math.isfinite(max_age_seconds)
            or max_age_seconds < 0
        ):
            raise ValueError(f"max_age_seconds must be a finite number >= 0, got {max_age_seconds}")
        if not self._db.db_path.is_file():
            return None
        ref_now = ensure_utc(now_utc) if now_utc is not None else utc_now()

        with self._db.connection(readonly=True) as conn:
            row = conn.execute(
                """
                SELECT rs.id,
                       COALESCE(
                           CASE WHEN json_valid(rs.metadata_json) THEN json_extract(rs.metadata_json, '$.collected_at') END,
                           rs.fetched_at_utc,
                           rs.created_at_utc
                       ) AS effective_ts
                FROM raw_snapshots rs
                WHERE rs.seller_id = ?
                  AND rs.source_type IN ('scrape', 'seller_snapshot_v2')
                  AND rs.parser_status = 'success'
                ORDER BY COALESCE(
                    snapshot_time_key(CASE WHEN json_valid(rs.metadata_json) THEN json_extract(rs.metadata_json, '$.collected_at') END),
                    snapshot_time_key(rs.fetched_at_utc),
                    snapshot_time_key(rs.created_at_utc)
                ) DESC, rs.id DESC
                LIMIT 1
                """,
                (seller_id,),
            ).fetchone()
            if row is None:
                return None

            if max_age_seconds is not None:
                snap_dt = parse_snapshot_time(row["effective_ts"])
                if snap_dt is None:
                    return None
                if (ref_now - snap_dt).total_seconds() > max_age_seconds:
                    return None

            return int(row["id"])


__all__ = ["SellersRepository"]
