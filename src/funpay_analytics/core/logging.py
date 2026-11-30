from __future__ import annotations

import os
import sys
from pathlib import Path
from loguru import logger

from funpay_analytics.core.fs import resolve_base_dir

# Format for console logging
LOG_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)

_CONSOLE_CONFIGURED = False
_CONFIGURED_LOG_DIRS: set[Path] = set()


def is_running_under_pytest() -> bool:
    """Detects whether code is executing in a pytest runner session."""
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or "pytest" in sys.modules
        or os.environ.get("PYTEST_VERSION")
    )


def _configure_console_logging() -> None:
    global _CONSOLE_CONFIGURED
    if _CONSOLE_CONFIGURED:
        return
    try:
        logger.remove(0)
    except ValueError:
        pass
    logger.add(sys.stdout, format=LOG_FORMAT)
    _CONSOLE_CONFIGURED = True


def setup_file_logging(log_dir: str | Path | None = None) -> None:
    """Configures file sink for Loguru with rotation and retention.

    Skipped automatically in hermetic test environments.
    """
    if is_running_under_pytest():
        return

    resolved_dir = (resolve_base_dir() / "logs") if log_dir is None else Path(log_dir)
    canonical_dir = resolved_dir.resolve()
    if canonical_dir in _CONFIGURED_LOG_DIRS:
        return

    try:
        resolved_dir.mkdir(parents=True, exist_ok=True)
        log_file = resolved_dir / "parser.log"
        logger.add(
            str(log_file),
            rotation="10 MB",
            retention="7 days",
            compression="zip",
            encoding="utf-8",
        )
        _CONFIGURED_LOG_DIRS.add(canonical_dir)
    except Exception as exc:
        sys.stderr.write(f"Warning: Failed to initialize file logger at {resolved_dir}: {exc}\n")


_configure_console_logging()

# Initialize file logging only when running outside of tests
if not is_running_under_pytest():
    setup_file_logging()

__all__ = ["logger", "setup_file_logging", "is_running_under_pytest"]
