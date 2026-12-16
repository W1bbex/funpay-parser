"""SQLite WAL connection factory, schema migrator, and transaction helper."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
import re
import sqlite3
import threading
import time

from funpay_parser.config import Settings
from funpay_parser.domain.time_utils import snapshot_time_key
from funpay_parser.logging import logger
from funpay_parser.storage import migrations as migrations_pkg

_ADD_NULLABLE_COLUMN = re.compile(
    r"(?:\s|--[^\n]*\n|/\*.*?\*/)*"
    r"ALTER\s+TABLE\s+([a-z_][a-z_0-9]*)\s+ADD\s+COLUMN\s+([a-z_][a-z_0-9]*)\s+"
    r"(TEXT|INTEGER|REAL|BLOB|NUMERIC)\s*;?\s*",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)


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
        "WHERE name = ? COLLATE NOCASE",
        (table, column),
    ).fetchone()
    return existing is not None and (
        str(existing["type"]).upper() == declared_type.upper()
        and not existing["notnull"]
        and existing["dflt_value"] is None
        and not existing["pk"]
        and not existing["hidden"]
    )


def _enable_wal_with_retry(conn: sqlite3.Connection, *, timeout_ms: int, attempts: int = 8) -> None:
    conn.execute(f"PRAGMA busy_timeout = {timeout_ms};")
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


class Database:
    """Explicit SQLite WAL database handle bound to a Settings instance."""

    def __init__(self, settings: Settings) -> None:
        self._db_path = Path(settings.db_path).resolve()
        self._timeout_s = float(settings.sqlite_timeout_s)
        self._init_lock = threading.Lock()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    def connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        """Open a configured SQLite connection with foreign keys and helper functions."""
        if readonly:
            if not self._db_path.is_file():
                raise FileNotFoundError(f"Файл базы данных не найден: {self._db_path}")
            db_uri = f"{self._db_path.as_uri()}?mode=ro"
            conn = sqlite3.connect(db_uri, uri=True, timeout=self._timeout_s)
        else:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._db_path), timeout=self._timeout_s)

        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            busy_ms = max(1, int(self._timeout_s * 1000))
            conn.execute(f"PRAGMA busy_timeout = {busy_ms};")
            conn.create_function("snapshot_time_key", 1, snapshot_time_key, deterministic=True)
            return conn
        except Exception:
            conn.close()
            raise

    @contextmanager
    def connection(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        """Yield a managed SQLite connection and close it on exit."""
        conn = self.connect(readonly=readonly)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection wrapped in a BEGIN IMMEDIATE write transaction."""
        conn = self.connect(readonly=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
        finally:
            conn.close()

    def init_schema(self) -> list[int]:
        """Enable WAL mode and apply any pending embedded SQL migrations."""
        applied: list[int] = []
        busy_ms = max(1, int(self._timeout_s * 1000))

        with self._init_lock:
            with self.connection(readonly=False) as conn:
                _enable_wal_with_retry(conn, timeout_ms=busy_ms)
                cursor = conn.cursor()
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.commit()

                mig_root = files(migrations_pkg)
                migration_resources = sorted(
                    (entry for entry in mig_root.iterdir() if entry.name.endswith(".sql")),
                    key=lambda entry: int(entry.name.split("_", 1)[0]),
                )
                if not migration_resources:
                    raise RuntimeError("No SQL migration files found in funpay_parser.storage.migrations")

                for entry in migration_resources:
                    version = int(entry.name.split("_", 1)[0])
                    try:
                        cursor.execute("BEGIN IMMEDIATE")
                        cursor.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,))
                        if cursor.fetchone() is not None:
                            conn.rollback()
                            continue

                        logger.info(f"Applying migration: {entry.name}")
                        sql_script = entry.read_text(encoding="utf-8")
                        for stmt in _split_sql_statements(sql_script):
                            if not _column_already_added(cursor, stmt):
                                cursor.execute(stmt)
                        cursor.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
                        conn.commit()
                        applied.append(version)
                    except Exception as exc:
                        if conn.in_transaction:
                            conn.rollback()
                        raise RuntimeError(f"Migration failed {entry.name}: {exc}") from exc

        return applied


__all__ = ["Database"]
