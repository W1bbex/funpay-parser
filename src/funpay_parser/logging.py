"""Logging setup and proxy secret sanitization without import-time side effects."""

from __future__ import annotations

import ipaddress
from pathlib import Path
import re
import sys

from loguru import logger

LOG_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)

_CREDENTIALS_URL_RE = re.compile(r"([a-zA-Z0-9+.-]+://)([^:@/\s]+):([^@/\s]+)@")
_HOSTNAME_RE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?")


def _is_valid_port(val: str) -> bool:
    return val.isascii() and val.isdigit() and 1 <= int(val) <= 65535


def _is_ipv4(val: str) -> bool:
    try:
        ipaddress.IPv4Address(val)
        return True
    except ValueError:
        return False


def _is_hostname(val: str) -> bool:
    if not val or val.isdigit() or len(val) > 253:
        return False
    return bool(_HOSTNAME_RE.fullmatch(val))


def _split_four_part_host_port(parts: list[str]) -> tuple[str, str]:
    """Extract (host, port) from either ip:port:user:pass or user:pass:ip:port."""
    p0, p1, p2, p3 = parts
    if _is_ipv4(p0) and _is_valid_port(p1):
        return p0, p1
    if _is_ipv4(p2) and _is_valid_port(p3):
        return p2, p3

    p0_host = "." in p0 and _is_hostname(p0) and _is_valid_port(p1)
    p2_host = "." in p2 and _is_hostname(p2) and _is_valid_port(p3)
    if p0_host and not p2_host:
        return p0, p1
    if p2_host and not p0_host:
        return p2, p3
    if _is_valid_port(p1) and not _is_valid_port(p3):
        return p0, p1
    if _is_valid_port(p3) and not _is_valid_port(p1):
        return p2, p3
    return p0, p1


def hide_proxy_credentials(url: str | None) -> str:
    """Strip scheme and credentials from a proxy string for safe diagnostic output."""
    if not url:
        return "None"
    clean = url.split("://")[-1]
    if "@" in clean:
        return clean.split("@")[-1]
    parts = clean.split(":")
    if len(parts) == 4:
        host, port = _split_four_part_host_port(parts)
        return f"{host}:{port}"
    return clean


def sanitize_proxy_secrets(text: str, proxy_url: str | None = None) -> str:
    """Redact proxy credentials from arbitrary log or exception text."""
    result = str(text)
    if proxy_url:
        masked = hide_proxy_credentials(proxy_url)
        if proxy_url in result:
            result = result.replace(proxy_url, masked)
    return _CREDENTIALS_URL_RE.sub(r"\1***:***@", result)


def configure_logging(
    *,
    logs_dir: Path | None = None,
    level: str = "INFO",
    enable_console: bool = True,
    enable_file: bool = True,
    reset_default_sink: bool = True,
) -> list[int]:
    """Explicitly configure Loguru console and rotating file sinks, returning added sink IDs."""
    if reset_default_sink:
        try:
            logger.remove(0)
        except ValueError:
            pass

    sink_ids: list[int] = []
    if enable_console:
        sink_ids.append(logger.add(sys.stdout, format=LOG_FORMAT, level=level))

    if enable_file and logs_dir is not None:
        resolved_dir = Path(logs_dir)
        resolved_dir.mkdir(parents=True, exist_ok=True)
        log_file = resolved_dir / "funpay_parser.log"
        sink_ids.append(
            logger.add(
                str(log_file),
                level=level,
                rotation="10 MB",
                retention="7 days",
                compression="zip",
                encoding="utf-8",
            )
        )

    return sink_ids


__all__ = [
    "LOG_FORMAT",
    "configure_logging",
    "hide_proxy_credentials",
    "logger",
    "sanitize_proxy_secrets",
]
