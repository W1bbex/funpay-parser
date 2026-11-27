from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import glob
import os
import sqlite3

from dotenv import load_dotenv
from funpay_analytics.core import logger

load_dotenv()

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
default_db_path = os.path.join(BASE_DIR, 'data', 'analytics.sqlite3')
DB_PATH = os.environ.get("FUNPAY_DB_PATH", default_db_path)
MIGRATIONS_DIR = os.path.join(os.path.dirname(__file__), 'migrations')

def get_connection() -> sqlite3.Connection:
    active_db_path = os.environ.get("FUNPAY_DB_PATH", DB_PATH)
    db_dir = os.path.dirname(active_db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(active_db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()

def _split_sql_statements(sql_script: str) -> list[str]:
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql_script.splitlines(keepends=True):
        stripped = line.strip()
        if not buffer and (not stripped or stripped.startswith("--")):
            continue
        buffer.append(line)
        candidate = "".join(buffer).strip()
        if candidate and sqlite3.complete_statement(candidate):
            statements.append(candidate)
            buffer.clear()
    remainder = "".join(buffer).strip()
    if remainder:
        statements.append(remainder)
    return statements


def init_db() -> None:
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        cursor = conn.cursor()

        # We need to create schema_migrations first if it doesn't exist
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()

        migration_files = sorted(glob.glob(os.path.join(MIGRATIONS_DIR, "*.sql")))
        if not migration_files:
            raise RuntimeError(f"No SQL migration files found in {MIGRATIONS_DIR}")
        for file_path in migration_files:
            filename = os.path.basename(file_path)
            # Example: 001_initial.sql -> 1
            version = int(filename.split('_')[0])

            try:
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,))
                if cursor.fetchone():
                    conn.rollback()
                    continue

                logger.info(f"Applying migration: {filename}")
                with open(file_path, encoding='utf-8') as f:
                    sql_script = f.read()
                for stmt in _split_sql_statements(sql_script):
                    try:
                        cursor.execute(stmt)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column name" in str(exc).lower() and "alter table" in stmt.lower():
                            continue
                        raise
                cursor.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
                conn.commit()
            except Exception as e:
                if conn.in_transaction:
                    conn.rollback()
                raise RuntimeError(f"Migration failed {filename}: {e}") from e

if __name__ == '__main__':
    init_db()
    logger.info(f"Database initialized at {os.path.abspath(DB_PATH)}")
