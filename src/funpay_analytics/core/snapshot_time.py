from datetime import datetime, timezone


def parse_snapshot_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def snapshot_time_key(value: object) -> str | None:
    dt = parse_snapshot_time(value)
    return dt.isoformat(timespec="microseconds") if dt is not None else None
