"""Unit tests for funpay_parser.domain.time_utils."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from funpay_parser.domain.time_utils import (
    ensure_utc,
    parse_snapshot_time,
    snapshot_time_key,
    utc_now,
    utc_now_iso,
)


def test_utc_helpers_and_parsing() -> None:
    now = utc_now()
    assert now.tzinfo == timezone.utc
    assert parse_snapshot_time(utc_now_iso()) is not None

    naive = datetime(2026, 12, 1, 10, 0, 0)
    assert ensure_utc(naive) == datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

    msk = timezone(timedelta(hours=3))
    aware = datetime(2026, 12, 1, 13, 0, 0, tzinfo=msk)
    assert ensure_utc(aware) == datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)


def test_parse_snapshot_time_z_and_invalid() -> None:
    dt = parse_snapshot_time("2026-12-01T10:15:30Z")
    assert dt == datetime(2026, 12, 1, 10, 15, 30, tzinfo=timezone.utc)
    assert parse_snapshot_time("") is None
    assert parse_snapshot_time("not-a-date") is None
    assert parse_snapshot_time(123) is None


def test_snapshot_time_key_normalizes_offsets_for_sorting() -> None:
    k_utc = snapshot_time_key("2026-12-01T10:00:00Z")
    k_msk = snapshot_time_key("2026-12-01T13:00:00+03:00")
    assert k_utc is not None
    assert k_utc == k_msk
    assert k_utc.endswith("+00:00")
    assert snapshot_time_key("bad") is None
