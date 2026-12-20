"""Logging setup and proxy secret sanitization without import-time side effects."""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from funpay_parser.domain.parsing import split_four_part_proxy

LOGGER_NAME = "funpay_parser"
LOG_FORMAT = "%(asctime)s.%(msecs)03d | %(levelname)-8s | %(name)s:%(funcName)s:%(lineno)d - %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5

logger = logging.getLogger(LOGGER_NAME)

_CREDENTIALS_URL_RE = re.compile(r"([a-zA-Z0-9+.-]+://)([^:@/\s]+):([^@/\s]+)@")


def _resolve_log_level(level: str) -> int:
    value = logging.getLevelName(level.upper())
    if type(value) is not int:
        raise ValueError(f"Unsupported log level: {level!r}")
    return value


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
) -> list[logging.Handler]:
    """Explicitly configure stdlib console and rotating file handlers, returning added handlers."""
    level_value = _resolve_log_level(level)
    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    if reset_default_sink:
        for existing in list(logger.handlers):
            logger.removeHandler(existing)
            existing.close()

    logger.setLevel(level_value)
    logger.propagate = False

    handlers: list[logging.Handler] = []
    if enable_console:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(level_value)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
        handlers.append(console_handler)

    if enable_file and logs_dir is not None:
        resolved_dir = Path(logs_dir)
        resolved_dir.mkdir(parents=True, exist_ok=True)
        log_file = resolved_dir / "funpay_parser.log"
        file_handler = RotatingFileHandler(
            str(log_file),
            maxBytes=MAX_LOG_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(level_value)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        handlers.append(file_handler)

    return handlers


__all__ = [
    "LOGGER_NAME",
    "LOG_BACKUP_COUNT",
    "LOG_DATE_FORMAT",
    "LOG_FORMAT",
    "MAX_LOG_BYTES",
    "configure_logging",
    "hide_proxy_credentials",
    "logger",
    "sanitize_proxy_secrets",
]
