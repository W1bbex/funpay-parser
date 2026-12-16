"""Tests for SQLite database connections, initialization, and transactional migrations."""
from __future__ import annotations

import pytest

import funpay_analytics.storage.db as db_mod
from funpay_analytics.storage.db import get_connection


def test_db_dirname_empty_safety(tmp_path, monkeypatch):
    test_db = tmp_path / "test_local.sqlite3"
    monkeypatch.delenv("FUNPAY_DB_PATH", raising=False)
    monkeypatch.setattr(db_mod, "DB_PATH", str(test_db.name))
    monkeypatch.chdir(tmp_path)

    conn = db_mod.get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT 1;")
        assert cursor.fetchone()[0] == 1
    finally:
        conn.close()


def test_db_get_connection_dynamic_env(tmp_path, monkeypatch):
    custom_db = tmp_path / "custom_dynamic.sqlite3"
    monkeypatch.setenv("FUNPAY_DB_PATH", str(custom_db))

    conn = get_connection()
    try:
        assert custom_db.exists()
    finally:
        conn.close()


def test_init_db_transactional_migration_and_duplicate_column_idempotency(tmp_path, monkeypatch):
    db_file = tmp_path / "test_migrations.sqlite3"
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "001_init.sql").write_text(
        "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT);\n"
        "ALTER TABLE items ADD COLUMN extra TEXT;\n"
        "ALTER TABLE items ADD COLUMN extra TEXT;\n",
        encoding="utf-8",
    )
    (mig_dir / "002_broken.sql").write_text(
        "ALTER TABLE items ADD COLUMN temp_col TEXT;\n"
        "INSERT INTO non_existent_table VALUES (1);\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FUNPAY_DB_PATH", str(db_file))
    monkeypatch.setattr(db_mod, "MIGRATIONS_DIR", str(mig_dir))

    with pytest.raises(Exception, match="Migration failed 002_broken.sql"):
        db_mod.init_db()

    with db_mod.get_db() as conn:
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()]
        assert versions == [1]
        cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
        assert "extra" in cols
        assert "temp_col" not in cols


def test_migration_rolls_back_if_existing_column_has_wrong_definition(tmp_path, monkeypatch):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_schema.sql").write_text(
        "CREATE TABLE items (id INTEGER PRIMARY KEY, extra INTEGER);",
        encoding="utf-8",
    )
    (migrations / "002_upgrade.sql").write_text(
        "ALTER TABLE items ADD COLUMN added TEXT;\n"
        "-- Preserve legacy values only when the column has the expected definition.\n"
        "ALTER TABLE items ADD COLUMN extra TEXT;\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "migration.sqlite3"))
    monkeypatch.setattr(db_mod, "MIGRATIONS_DIR", str(migrations))

    with pytest.raises(RuntimeError, match="Migration failed 002_upgrade.sql"):
        db_mod.init_db()

    with db_mod.get_db() as conn:
        assert [row["version"] for row in conn.execute("SELECT version FROM schema_migrations")] == [1]
        assert {row["name"]: row["type"] for row in conn.execute("PRAGMA table_info(items)")} == {
            "id": "INTEGER",
            "extra": "INTEGER",
        }


def test_init_db_immediate_transaction(tmp_path, monkeypatch):
    test_db = tmp_path / "test_init_db.sqlite3"
    monkeypatch.setenv("FUNPAY_DB_PATH", str(test_db))
    db_mod.init_db()
    with db_mod.get_db() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        assert "schema_migrations" in tables
        assert "sellers" in tables
        assert "lots" in tables
        assert "raw_snapshots" in tables

    # Verify rollback on broken migration preserves prior schema version
    broken_mig_dir = tmp_path / "migrations"
    broken_mig_dir.mkdir()
    (broken_mig_dir / "001_ok.sql").write_text("CREATE TABLE ok_items (id INTEGER PRIMARY KEY);", encoding="utf-8")
    (broken_mig_dir / "002_fail.sql").write_text(
        "CREATE TABLE partial_tbl (id INTEGER PRIMARY KEY); INVALID SQL SYNTAX;", encoding="utf-8"
    )
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "rollback_init.sqlite3"))
    monkeypatch.setattr(db_mod, "MIGRATIONS_DIR", str(broken_mig_dir))
    with pytest.raises(RuntimeError, match="Migration failed 002_fail.sql"):
        db_mod.init_db()
    with db_mod.get_db() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        assert "ok_items" in tables
        assert "partial_tbl" not in tables


def test_init_db_fails_explicitly_when_migrations_missing(tmp_path, monkeypatch):
    empty_migrations = tmp_path / "empty_migrations"
    empty_migrations.mkdir()
    monkeypatch.setattr(db_mod, "MIGRATIONS_DIR", str(empty_migrations))
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "test.sqlite3"))

    with pytest.raises(RuntimeError, match="No SQL migration files found"):
        db_mod.init_db()



def test_migration_preserves_historical_prices_without_raw_snapshot(tmp_path, monkeypatch):
    from pathlib import Path

    from funpay_analytics.storage import db

    full_migrations = Path(db.MIGRATIONS_DIR)
    old_migrations = tmp_path / "old-migrations"
    old_migrations.mkdir()
    for migration in full_migrations.glob("00[12]_*.sql"):
        (old_migrations / migration.name).write_bytes(migration.read_bytes())

    with monkeypatch.context() as staging:
        staging.setattr(db, "MIGRATIONS_DIR", str(old_migrations))
        db.init_db()

    with db.get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name) VALUES (10, 'Seller')")
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (20, 10)")
        conn.executemany(
            "INSERT INTO lot_snapshots (lot_id, seller_id, visible_price_minor) VALUES (20, 10, ?)",
            [(10000,), (20000,)],
        )
        conn.commit()

    db.init_db()
    with db.get_db() as conn:
        prices = conn.execute("SELECT visible_price_minor FROM lot_snapshots ORDER BY id").fetchall()
    assert [r[0] for r in prices] == [10000, 20000]


def test_init_db_works_inside_directory_with_brackets_and_readonly_skips_missing(tmp_path, monkeypatch):
    from pathlib import Path

    from funpay_analytics.storage import db

    mig_bracket = tmp_path / "project [stable]" / "migrations"
    mig_bracket.mkdir(parents=True)
    for src in Path(db.MIGRATIONS_DIR).glob("*.sql"):
        (mig_bracket / src.name).write_bytes(src.read_bytes())

    db_file = tmp_path / "project [stable]" / "db.sqlite3"
    monkeypatch.setattr(db, "MIGRATIONS_DIR", str(mig_bracket))
    monkeypatch.setenv("FUNPAY_DB_PATH", str(db_file))
    db.init_db()
    assert db_file.exists()

    missing_db = tmp_path / "never_created.sqlite3"
    monkeypatch.setenv("FUNPAY_DB_PATH", str(missing_db))
    with pytest.raises(FileNotFoundError):
        with db.get_db(readonly=True):
            pass
    assert not missing_db.exists()


def test_migration_005_backfills_lot_snapshot_time_from_raw_and_preserves_ingested_time(tmp_path, monkeypatch):
    from pathlib import Path

    from funpay_analytics.storage import db

    full_migrations = Path(db.MIGRATIONS_DIR)
    pre_005_migrations = tmp_path / "pre_005_migrations"
    pre_005_migrations.mkdir()
    for migration in full_migrations.glob("00[1-4]_*.sql"):
        (pre_005_migrations / migration.name).write_bytes(migration.read_bytes())

    with monkeypatch.context() as staging:
        staging.setattr(db, "MIGRATIONS_DIR", str(pre_005_migrations))
        db.init_db()

    with db.get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name) VALUES (10, 'Seller')")
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (20, 10)")
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (21, 10)")
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, seller_id, parser_status, fetched_at_utc, created_at_utc, metadata_json) "
            "VALUES (1, 'seller_snapshot_v2', 10, 'success', '2026-12-13 12:00:00', '2026-12-13 12:00:00', ?)",
            ('{"collected_at": "2024-01-03T10:00:00+00:00"}',),
        )
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, seller_id, parser_status, fetched_at_utc, created_at_utc) "
            "VALUES (2, 'profile', 10, 'success', '2024-05-01T08:00:00Z', '2026-12-13 12:05:00')"
        )
        conn.execute(
            "INSERT INTO lot_snapshots (lot_id, seller_id, visible_price_minor, snapshot_time_utc, raw_snapshot_id) "
            "VALUES (20, 10, 10000, '2026-12-13 12:00:00', 1)"
        )
        conn.execute(
            "INSERT INTO lot_snapshots (lot_id, seller_id, visible_price_minor, snapshot_time_utc, raw_snapshot_id) "
            "VALUES (21, 10, 20000, '2026-12-13 12:05:00', 2)"
        )
        conn.commit()

    db.init_db()
    with db.get_db() as conn:
        rows = {
            row["lot_id"]: (row["snapshot_time_utc"], row["ingested_at_utc"])
            for row in conn.execute("SELECT lot_id, snapshot_time_utc, ingested_at_utc FROM lot_snapshots").fetchall()
        }
    assert rows[20] == ("2024-01-03T10:00:00+00:00", "2026-12-13 12:00:00")
    assert rows[21] == ("2024-05-01T08:00:00Z", "2026-12-13 12:05:00")
