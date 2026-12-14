from typing import Any


def report_completeness(payload: dict[str, Any]) -> str:
    status = str(payload.get("status") or "").strip().lower()
    if status in ("failed", "error"):
        return "failed"
    if payload.get("pagination_truncated") or status == "partial":
        return "partial"
    if payload.get("truncated_by_limit") or status == "limited":
        return "limited"
    return "complete"


def seller_id_key(value: object) -> str | None:
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return value.lstrip("0") or None
    return None
