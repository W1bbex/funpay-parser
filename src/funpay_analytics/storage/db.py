from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from funpay_analytics.core import logger
from funpay_analytics.storage._env import load_env_paths

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
load_env_paths(project_root=Path(BASE_DIR))
default_db_path = os.path.join(BASE_DIR, 'data', 'analytics.sqlite3')
_raw_db_env = os.environ.get("FUNPAY_DB_PATH")
DB_PATH = _raw_db_env.strip() if isinstance(_raw_db_env, str) and _raw_db_env.strip() else default_db_path
MIGRATIONS_DIR = os.path.join(os.path.dirname(__file__), 'migrations')
_INIT_DB_LOCK = threading.Lock()

_ADD_NULLABLE_COLUMN = re.compile(
    r"(?:\s|--[^\n]*\n|/\*.*?\*/)*"
    r"ALTER\s+TABLE\s+([a-z_][a-z_0-9]*)\s+ADD\s+COLUMN\s+([a-z_][a-z_0-9]*)\s+"
    r"(TEXT|INTEGER|REAL|BLOB|NUMERIC)\s*;?\s*",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)

def get_active_db_path() -> str:
    env_db = os.environ.get("FUNPAY_DB_PATH")
    if isinstance(env_db, str) and env_db.strip():
        return env_db.strip()
    if isinstance(DB_PATH, str) and DB_PATH.strip():
        return DB_PATH.strip()
    return default_db_path


def get_connection(*, readonly: bool = False) -> sqlite3.Connection:
    active_db_path = get_active_db_path()
    if readonly:
        if not os.path.isfile(active_db_path):
            raise FileNotFoundError(f"Файл базы данных не найден: {active_db_path}")
        db_uri = f"{Path(active_db_path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=30.0)
    else:
        db_dir = os.path.dirname(active_db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = sqlite3.connect(active_db_path, timeout=30.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn
    except Exception:
        conn.close()
        raise


@contextmanager
def get_db(*, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    conn = get_connection(readonly=True) if readonly else get_connection()
    try:
        yield conn
    finally:
        conn.close()

def _split_sql_statements(sql_script: str) -> list[str]:
    statements: list[str] = []
    buffer: list[str] = []
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    i = 0
    n = len(sql_script)

    while i < n:
        ch = sql_script[i]
        nxt = sql_script[i + 1] if i + 1 < n else ""

        if in_line_comment:
            buffer.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            buffer.append(ch)
            if ch == "*" and nxt == "/":
                buffer.append(nxt)
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_single:
            buffer.append(ch)
            if ch == "'" and nxt == "'":
                buffer.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            buffer.append(ch)
            if ch == '"' and nxt == '"':
                buffer.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            buffer.append(ch)
            buffer.append(nxt)
            in_line_comment = True
            i += 2
            continue

        if ch == "/" and nxt == "*":
            buffer.append(ch)
            buffer.append(nxt)
            in_block_comment = True
            i += 2
            continue

        if ch == "'":
            in_single = True
            buffer.append(ch)
            i += 1
            continue

        if ch == '"':
            in_double = True
            buffer.append(ch)
            i += 1
            continue

        buffer.append(ch)
        if ch == ";":
            candidate = "".join(buffer).strip()
            if candidate and sqlite3.complete_statement(candidate):
                statements.append(candidate)
                buffer.clear()
        i += 1

    remainder = "".join(buffer).strip()
    if remainder and not all(ln.strip().startswith("--") or not ln.strip() for ln in remainder.splitlines()):
        statements.append(remainder)
    return statements


def _column_already_added(cursor: sqlite3.Cursor, statement: str) -> bool:
    match = _ADD_NULLABLE_COLUMN.fullmatch(statement)
    if match is None:
        return False
    table, column, declared_type = match.groups()
    existing = cursor.execute(
        'SELECT type, "notnull", dflt_value, pk, hidden FROM pragma_table_xinfo(?, \'main\') '
        'WHERE name = ? COLLATE NOCASE',
        (table, column),
    ).fetchone()
    return existing is not None and (
        existing["type"].upper() == declared_type.upper()
        and not existing["notnull"]
        and existing["dflt_value"] is None
        and not existing["pk"]
        and not existing["hidden"]
    )


def _enable_wal_with_retry(conn: sqlite3.Connection, attempts: int = 8) -> None:
    conn.execute("PRAGMA busy_timeout = 30000;")
    for attempt in range(attempts):
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < attempts:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise


def init_db() -> None:
    with _INIT_DB_LOCK:
        with get_db() as conn:
            _enable_wal_with_retry(conn)
            cursor = conn.cursor()

            # We need to create schema_migrations first if it doesn't exist
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()

            mig_path = Path(MIGRATIONS_DIR)
            migration_files = (
                sorted(str(p) for p in mig_path.iterdir() if p.is_file() and p.suffix == ".sql")
                if mig_path.is_dir()
                else []
            )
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
                        if not _column_already_added(cursor, stmt):
                            cursor.execute(stmt)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
                    conn.commit()
                except Exception as e:
                    if conn.in_transaction:
                        conn.rollback()
                    raise RuntimeError(f"Migration failed {filename}: {e}") from e

if __name__ == '__main__':
    init_db()
    logger.info(f"Database initialized at {os.path.abspath(DB_PATH)}")
