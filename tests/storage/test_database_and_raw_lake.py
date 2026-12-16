"""Integration tests for funpay_parser.storage.db and RawLake."""

from __future__ import annotations

import gzip
from pathlib import Path
import sqlite3

import pytest

from funpay_parser.config import Settings
from funpay_parser.storage.db import Database
from funpay_parser.storage.locks import interprocess_file_lock
from funpay_parser.storage.raw_lake import RawLake


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "funpay_parser.sqlite3",
        raw_dir=tmp_path / "data" / "raw",
        logs_dir=tmp_path / "data" / "logs",
        proxies_file=tmp_path / "proxies.txt",
    )


def test_database_init_schema_applies_all_migrations_idempotently(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))

    applied_first = db.init_schema()
    assert applied_first == [1, 2, 3, 4, 5, 6]

    applied_second = db.init_schema()
    assert applied_second == []

    with db.connection(readonly=True) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        fk_enabled = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert int(fk_enabled) == 1

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        expected_tables = {
            "schema_migrations",
            "raw_snapshots",
            "own_orders",
            "sellers",
            "lots",
            "lot_snapshots",
            "reviews",
            "snapshot_candidate_lots",
            "scrape_runs",
            "scrape_run_items",
            "scrape_run_failed_pages",
            "proxy_health",
        }
        assert expected_tables <= tables


def test_database_readonly_raises_when_missing(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))
    with pytest.raises(FileNotFoundError):
        db.connect(readonly=True)


def test_database_transaction_rolls_back_on_error(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))
    db.init_schema()

    with pytest.raises(RuntimeError, match="boom"):
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO sellers (id, name) VALUES (?, ?)",
                (9001, "RollbackSeller"),
            )
            raise RuntimeError("boom")

    with db.connection(readonly=True) as conn:
        row = conn.execute("SELECT id FROM sellers WHERE id = 9001").fetchone()
        assert row is None


def test_raw_lake_save_dedupe_and_repair_corrupt_blob(tmp_path: Path) -> None:
    lake = RawLake(tmp_path / "data" / "raw")
    payload = b"<html><body>Seller HTML</body></html>"

    first = lake.save("profile", payload, extension="html")
    assert first.created is True
    assert first.path.is_file()
    assert first.relative_path == f"profile/{first.sha256}.html.gz"
    assert gzip.decompress(first.path.read_bytes()) == payload

    second = lake.save("profile", payload, extension="html")
    assert second.created is False
    assert second.sha256 == first.sha256

    # Corrupt existing blob and ensure save() repairs it
    first.path.write_bytes(b"corrupt-not-gzip")
    repaired = lake.save("profile", payload, extension="html")
    assert repaired.sha256 == first.sha256
    assert gzip.decompress(repaired.path.read_bytes()) == payload


def test_interprocess_file_lock_context(tmp_path: Path) -> None:
    lock_file = tmp_path / "locks" / "test.lock"
    with interprocess_file_lock(lock_file, timeout=5.0):
        assert lock_file.is_file()


def test_database_foreign_keys_cascade_and_set_null(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))
    db.init_schema()

    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, parser_status) "
            "VALUES ('scrape', '10', 10, 'abc', 'success')"
        )
        snap_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO scrape_runs (source, target_count, status, started_at_utc) "
            "VALUES ('manual', 1, 'running', '2026-12-01T10:00:00+00:00')"
        )
        run_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO scrape_run_items (run_id, seller_id, status, raw_snapshot_id, updated_at_utc) "
            "VALUES (?, 10, 'completed', ?, '2026-12-01T10:01:00+00:00')",
            (run_id, snap_id),
        )
        conn.execute("DELETE FROM raw_snapshots WHERE id = ?", (snap_id,))
        row = conn.execute(
            "SELECT raw_snapshot_id FROM scrape_run_items WHERE run_id = ? AND seller_id = 10",
            (run_id,),
        ).fetchone()
        assert row is not None
        assert row["raw_snapshot_id"] is None

        conn.execute("DELETE FROM scrape_runs WHERE id = ?", (run_id,))
        items = conn.execute("SELECT COUNT(*) FROM scrape_run_items WHERE run_id = ?", (run_id,)).fetchone()[0]
        assert int(items) == 0

    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO scrape_run_items (run_id, seller_id, status, updated_at_utc) "
                "VALUES (99999, 10, 'pending', '2026-12-01T10:00:00+00:00')"
            )


def test_raw_lake_save_propagates_permission_error_without_replacing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lake = RawLake(tmp_path / "data" / "raw")
    payload = b"<html><body>Protected HTML</body></html>"
    blob = lake.save("profile", payload, extension="html")
    original_bytes = blob.path.read_bytes()

    real_gzip_open = gzip.open

    def _deny_read(filename: object, mode: str = "rb", *args: object, **kwargs: object) -> object:
        if Path(str(filename)) == blob.path and "r" in mode:
            raise PermissionError("transient antivirus lock")
        return real_gzip_open(filename, mode, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(gzip, "open", _deny_read)
    with pytest.raises(PermissionError, match="transient antivirus lock"):
        lake.save("profile", payload, extension="html")

    assert blob.path.read_bytes() == original_bytes
