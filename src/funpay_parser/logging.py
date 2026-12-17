"""Logging setup and proxy secret sanitization without import-time side effects."""

from __future__ import annotations

from pathlib import Path
import re
import sys

from loguru import logger

from funpay_parser.domain.parsing import split_four_part_proxy

LOG_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)

_CREDENTIALS_URL_RE = re.compile(r"([a-zA-Z0-9+.-]+://)([^:@/\s]+):([^@/\s]+)@")


def hide_proxy_credentials(url: str | None) -> str:
    """Strip scheme and credentials from a proxy string for safe diagnostic output."""
    if not url:
        return "None"
    clean = url.split("://")[-1]
    if "@" in clean:
        return clean.split("@")[-1]
    parts = clean.split(":")
    if len(parts) == 4:
        host, port, _, _ = split_four_part_proxy(parts)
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
