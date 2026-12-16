"""UTC timestamp parsing and normalization helpers (pure, no I/O)."""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return utc_now().isoformat()


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime instance to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_snapshot_time(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp into UTC datetime, returning None on invalid input."""
    if isinstance(value, datetime):
        return ensure_utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, OverflowError):
        return None
    return ensure_utc(parsed)


def snapshot_time_key(value: object) -> str | None:
    """Return a canonical lexicographically comparable UTC timestamp key."""
    parsed = parse_snapshot_time(value)
    return parsed.isoformat(timespec="microseconds") if parsed is not None else None


__all__ = [
    "ensure_utc",
    "parse_snapshot_time",
    "snapshot_time_key",
    "utc_now",
    "utc_now_iso",
]
