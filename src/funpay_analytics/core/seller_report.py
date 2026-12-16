from typing import Any


_COMPLETE_STATUSES = frozenset({"success", "ok", "complete", "completed"})
_FAILED_STATUSES = frozenset({"failed", "error"})
_KNOWN_STATUSES = _COMPLETE_STATUSES | _FAILED_STATUSES | frozenset({"partial", "limited"})


def normalize_report_status(value: object) -> str | None:
    """Validates and normalizes an optional JSON report `status` field.

    Returns ``None`` when omitted, or one of the known lowercase status tokens.
    Raises ``ValueError`` for non-string, blank, or unknown status strings.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Некорректный статус отчёта: {value!r}")
    norm = value.strip().lower()
    if norm not in _KNOWN_STATUSES:
        raise ValueError(f"Неизвестный статус отчёта ({value!r}) не может быть принят")
    return norm


def report_completeness(payload: dict[str, Any]) -> str:
    try:
        status = normalize_report_status(payload.get("status"))
    except ValueError:
        return "failed"
    if status in _FAILED_STATUSES:
        return "failed"
    if payload.get("pagination_truncated") or status == "partial":
        return "partial"
    if payload.get("truncated_by_limit") or status == "limited":
        return "limited"
    return "complete"


def parse_nonneg_int(value: object) -> int | None:
    """Returns a non-negative int if value is strictly an int (not bool), else None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def seller_id_key(value: object) -> str | None:
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return value.lstrip("0") or None
    return None
