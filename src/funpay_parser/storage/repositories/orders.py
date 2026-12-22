"""Repository for transactional persistence of validated own seller orders."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence

from funpay_parser.domain.models import OrderImportResult, ParsedOwnOrder
from funpay_parser.domain.money import normalize_currency
from funpay_parser.logging import logger
from funpay_parser.storage.db import Database
from funpay_parser.storage.raw_lake import RawBlob, RawLake

_MAX_SQLITE_INT = (1 << 63) - 1


def _validate_own_orders(orders: Sequence[ParsedOwnOrder]) -> None:
    for order in orders:
        if not order.order_id.strip():
            raise ValueError("order_id must not be empty")
        if not order.title_raw.strip():
            raise ValueError(f"Order #{order.order_id}: title_raw must not be empty")
        if not order.category_text.strip():
            raise ValueError(f"Order #{order.order_id}: category_text must not be empty")
        if order.seller_total_minor < 0 or order.seller_total_minor > _MAX_SQLITE_INT:
            raise ValueError(
                f"Order #{order.order_id}: seller_total_minor out of SQLite int64 range: {order.seller_total_minor}"
            )


class OrdersRepository:
    """Persists raw MHTML/HTML captures and parsed own_orders rows atomically."""

    def __init__(self, db: Database, raw_lake: RawLake) -> None:
        self._db = db
        self._raw_lake = raw_lake

    def _has_committed_reference(self, content_sha256: str) -> bool:
        if not self._db.db_path.is_file():
            return False
        try:
            with self._db.connection(readonly=True) as conn:
                row = conn.execute(
                    "SELECT 1 FROM raw_snapshots WHERE source_type = 'own_orders' AND content_sha256 = ? LIMIT 1",
                    (content_sha256,),
                ).fetchone()
                return row is not None
        except sqlite3.Error as exc:
            logger.warning(
                "Skipping own_orders raw blob cleanup for %s: reference check failed (%s)",
                content_sha256,
                exc,
            )
            return True

    def _cleanup_orphan_blob(self, blob: RawBlob | None) -> None:
        if (
            blob is not None
            and blob.created
            and blob.path.exists()
            and not self._has_committed_reference(blob.sha256)
        ):
            try:
                blob.path.unlink()
            except OSError:
                pass

    def save_own_orders(
        self,
        orders: Sequence[ParsedOwnOrder],
        raw_bytes: bytes,
        *,
        extension: str,
        rejected_errors: Sequence[str] = (),
    ) -> OrderImportResult:
        """Persist validated orders and raw file snapshot in a single transaction."""
        errors_tuple = tuple(rejected_errors)
        if not orders:
            return OrderImportResult(accepted=0, errors=errors_tuple, snapshot_id=None)

        _validate_own_orders(orders)
        parser_status = "partial" if errors_tuple else "success"
        metadata_json = json.dumps(
            {"accepted": len(orders), "rejected": len(errors_tuple)},
            ensure_ascii=False,
        )

        expected_sha256 = RawLake.compute_sha256(raw_bytes)
        blob: RawBlob | None = None

        with self._raw_lake.digest_lock("own_orders", expected_sha256):
            blob = self._raw_lake.save("own_orders", raw_bytes, extension=extension)
            try:
                return self._persist_orders_tx(orders, blob, parser_status, metadata_json, errors_tuple)
            except Exception:
                self._cleanup_orphan_blob(blob)
                raise

    def _persist_orders_tx(
        self,
        orders: Sequence[ParsedOwnOrder],
        blob: RawBlob,
        parser_status: str,
        metadata_json: str,
        errors_tuple: tuple[str, ...],
    ) -> OrderImportResult:
        with self._db.transaction() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO raw_snapshots (
                    source_type, external_id, content_sha256, compressed_path,
                    parser_status, parser_version, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
                    parser_status = excluded.parser_status,
                    compressed_path = excluded.compressed_path,
                    parser_version = excluded.parser_version,
                    metadata_json = excluded.metadata_json
                """,
                ("own_orders", "file", blob.sha256, blob.relative_path, parser_status, "v3", metadata_json),
            )
            snap_row = cursor.execute(
                """
                SELECT id FROM raw_snapshots
                WHERE source_type = ? AND external_id = ? AND content_sha256 = ?
                """,
                ("own_orders", "file", blob.sha256),
            ).fetchone()
            if snap_row is None:
                raise RuntimeError("Не удалось получить ID raw_snapshot для own_orders")
            snapshot_id = int(snap_row[0])

            cursor.executemany(
                """
                INSERT INTO own_orders (
                    order_id, seller_id, title_raw, category_text,
                    seller_total_minor, currency, raw_snapshot_id
                ) VALUES (?, NULL, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    title_raw = excluded.title_raw,
                    category_text = excluded.category_text,
                    seller_total_minor = excluded.seller_total_minor,
                    currency = excluded.currency,
                    raw_snapshot_id = excluded.raw_snapshot_id
                """,
                [
                    (
                        order.order_id,
                        order.title_raw,
                        order.category_text,
                        order.seller_total_minor,
                        normalize_currency(order.currency),
                        snapshot_id,
                    )
                    for order in orders
                ],
            )
            return OrderImportResult(
                accepted=len(orders),
                errors=errors_tuple,
                snapshot_id=snapshot_id,
            )


__all__ = ["OrdersRepository"]
