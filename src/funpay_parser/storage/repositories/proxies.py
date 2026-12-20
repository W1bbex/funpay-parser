"""Repository for SQLite-backed proxy health, latency ranking, and ban tracking."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Sequence
from datetime import datetime

from funpay_parser.domain.models import ProxyHealthRecord, ProxyScope
from funpay_parser.domain.time_utils import ensure_utc, parse_snapshot_time, utc_now
from funpay_parser.storage.db import Database


def _row_to_record(row: sqlite3.Row) -> ProxyHealthRecord:
    raw_latency = row["latency_ms"]
    raw_error = row["last_error"]
    parsed_dt = parse_snapshot_time(row["last_checked_utc"])
    if parsed_dt is None:
        raise ValueError(f"Corrupt last_checked_utc in proxy_health: {row['last_checked_utc']!r}")
    return ProxyHealthRecord(
        proxy_url=str(row["proxy_url"]),
        scope=ProxyScope(str(row["scope"])),
        latency_ms=float(raw_latency) if raw_latency is not None else None,
        fail_count=int(row["fail_count"]),
        is_banned=bool(int(row["is_banned"])),
        last_checked_utc=parsed_dt,
        last_error=str(raw_error) if raw_error is not None else None,
    )


class ProxyHealthRepository:
    """Stores per-scope proxy latency, failure counters, and temporary ban flags."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def upsert_result(
        self,
        *,
        proxy_url: str,
        scope: ProxyScope,
        latency_ms: float | None,
        succeeded: bool,
        banned: bool = False,
        error_text: str | None = None,
        checked_at_utc: datetime | None = None,
    ) -> None:
        if not proxy_url:
            raise ValueError("proxy_url must not be empty")
        cleaned_latency: float | None = None
        if latency_ms is not None:
            if not math.isfinite(latency_ms) or latency_ms < 0:
                raise ValueError(f"latency_ms must be finite and >= 0, got {latency_ms!r}")
            cleaned_latency = float(latency_ms)

        checked_iso = (ensure_utc(checked_at_utc) if checked_at_utc is not None else utc_now()).isoformat()
        ban_flag = 1 if banned else 0

        with self._db.transaction() as conn:
            if succeeded:
                conn.execute(
                    """
                    INSERT INTO proxy_health (
                        proxy_url, scope, latency_ms, fail_count, is_banned, last_checked_utc, last_error
                    ) VALUES (?, ?, ?, 0, ?, ?, NULL)
                    ON CONFLICT(proxy_url, scope) DO UPDATE SET
                        latency_ms = excluded.latency_ms,
                        fail_count = 0,
                        is_banned = excluded.is_banned,
                        last_checked_utc = excluded.last_checked_utc,
                        last_error = NULL
                    """,
                    (proxy_url, scope.value, cleaned_latency, ban_flag, checked_iso),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO proxy_health (
                        proxy_url, scope, latency_ms, fail_count, is_banned, last_checked_utc, last_error
                    ) VALUES (?, ?, NULL, 1, ?, ?, ?)
                    ON CONFLICT(proxy_url, scope) DO UPDATE SET
                        latency_ms = NULL,
                        fail_count = proxy_health.fail_count + 1,
                        is_banned = CASE
                            WHEN excluded.is_banned = 1 THEN 1
                            ELSE proxy_health.is_banned
                        END,
                        last_checked_utc = excluded.last_checked_utc,
                        last_error = excluded.last_error
                    """,
                    (proxy_url, scope.value, ban_flag, checked_iso, error_text),
                )

    def list_healthy(
        self,
        scope: ProxyScope,
        *,
        allowed_proxies: Sequence[str] | None = None,
    ) -> list[ProxyHealthRecord]:
        if not self._db.db_path.is_file():
            return []
        allowed_set = set(allowed_proxies) if allowed_proxies is not None else None
        if allowed_set is not None and not allowed_set:
            return []

        with self._db.connection(readonly=True) as conn:
            rows = conn.execute(
                """
                SELECT proxy_url, scope, latency_ms, fail_count, is_banned, last_checked_utc, last_error
                FROM proxy_health
                WHERE scope = ? AND is_banned = 0
                ORDER BY (latency_ms IS NULL) ASC, latency_ms ASC, fail_count ASC, proxy_url ASC
                """,
                (scope.value,),
            ).fetchall()
            records = [_row_to_record(row) for row in rows]
            if allowed_set is None:
                return records
            return [rec for rec in records if rec.proxy_url in allowed_set]

    def list_banned(self, scope: ProxyScope) -> set[str]:
        if not self._db.db_path.is_file():
            return set()
        with self._db.connection(readonly=True) as conn:
            rows = conn.execute(
                "SELECT proxy_url FROM proxy_health WHERE scope = ? AND is_banned = 1",
                (scope.value,),
            ).fetchall()
            return {str(row["proxy_url"]) for row in rows}

    def clear_scope(self, scope: ProxyScope) -> int:
        if not self._db.db_path.is_file():
            return 0
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM proxy_health WHERE scope = ?", (scope.value,))
            return cursor.rowcount


__all__ = ["ProxyHealthRepository"]
