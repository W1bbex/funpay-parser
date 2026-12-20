"""Runtime configuration and OS-aware path resolution for funpay_parser."""

from __future__ import annotations

import logging
import math
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

_APP_DIR_NAME = "funpay-parser"


def _detect_repo_root(package_root: Path | None = None) -> Path | None:
    """Return the repository root when running from a source checkout, else None."""
    anchor = Path(__file__).resolve().parents[2] if package_root is None else Path(package_root).resolve()
    if (anchor / "pyproject.toml").is_file() and (anchor / "src" / "funpay_parser").is_dir():
        return anchor
    return None


def _default_user_data_dir(
    *,
    env: Mapping[str, str],
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the OS-specific per-user data directory for non-editable wheel installs."""
    plat = sys.platform if platform is None else platform
    user_home = Path.home() if home is None else Path(home)

    if plat == "win32":
        base = (env.get("LOCALAPPDATA") or env.get("APPDATA") or "").strip()
        base_dir = Path(base) if base else user_home / "AppData" / "Local"
        return base_dir / _APP_DIR_NAME

    if plat == "darwin":
        return user_home / "Library" / "Application Support" / _APP_DIR_NAME

    xdg = (env.get("XDG_DATA_HOME") or "").strip()
    base_dir = Path(xdg).expanduser() if xdg else user_home / ".local" / "share"
    return base_dir / _APP_DIR_NAME


def _discover_dotenv(
    *,
    dotenv_path: Path | None,
    resolved_cwd: Path,
    repo_root: Path | None,
) -> Path | None:
    """Locate the .env file without mutating os.environ."""
    if dotenv_path is not None:
        candidate = Path(dotenv_path)
        return candidate.resolve() if candidate.is_file() else None

    cwd_env = resolved_cwd / ".env"
    if cwd_env.is_file():
        return cwd_env.resolve()

    if repo_root is not None:
        repo_env = repo_root / ".env"
        if repo_env.is_file():
            return repo_env.resolve()

    return None


def _read_setting(
    key: str,
    *,
    env: Mapping[str, str],
    dotenv_values_map: Mapping[str, str | None],
) -> tuple[str | None, str | None]:
    """Return (cleaned_value, source) where source is 'env' or 'dotenv'."""
    raw_env = env.get(key)
    if isinstance(raw_env, str) and raw_env.strip():
        return raw_env.strip(), "env"

    raw_dotenv = dotenv_values_map.get(key)
    if isinstance(raw_dotenv, str) and raw_dotenv.strip():
        return raw_dotenv.strip(), "dotenv"

    return None, None


def _resolve_path_setting(
    raw_value: str,
    *,
    source: str,
    resolved_cwd: Path,
    dotenv_dir: Path | None,
) -> Path:
    """Resolve an overridden filesystem path relative to its origin directory."""
    expanded = Path(raw_value).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    base_dir = dotenv_dir if (source == "dotenv" and dotenv_dir is not None) else resolved_cwd
    return (base_dir / expanded).resolve()


def _parse_positive_int(raw_value: str, *, key: str) -> int:
    try:
        parsed = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer >= 1, got {raw_value!r}") from exc
    if parsed < 1:
        raise ValueError(f"{key} must be >= 1, got {parsed}")
    return parsed


def _parse_positive_float(raw_value: str, *, key: str) -> float:
    try:
        parsed = float(raw_value)
    except ValueError as exc:
        raise ValueError(f"{key} must be a finite number > 0, got {raw_value!r}") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{key} must be a finite number > 0, got {raw_value!r}")
    return parsed


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable application paths and runtime limits."""

    data_dir: Path
    db_path: Path
    raw_dir: Path
    logs_dir: Path
    proxies_file: Path
    max_concurrency: int = 10
    sqlite_timeout_s: float = 30.0

    def __post_init__(self) -> None:
        if isinstance(self.max_concurrency, bool) or self.max_concurrency < 1:
            raise ValueError(f"max_concurrency must be an integer >= 1, got {self.max_concurrency!r}")
        if (
            isinstance(self.sqlite_timeout_s, bool)
            or not math.isfinite(self.sqlite_timeout_s)
            or self.sqlite_timeout_s <= 0
        ):
            raise ValueError(f"sqlite_timeout_s must be a finite number > 0, got {self.sqlite_timeout_s!r}")

    @classmethod
    def from_env(
        cls,
        *,
        cwd: Path | None = None,
        dotenv_path: Path | None = None,
        env: Mapping[str, str] | None = None,
        package_root: Path | None = None,
        platform: str | None = None,
        home: Path | None = None,
    ) -> Settings:
        """Build Settings from environment variables and optional .env without side effects."""
        active_env: Mapping[str, str] = os.environ if env is None else env
        resolved_cwd = (Path.cwd() if cwd is None else Path(cwd)).resolve()
        repo_root = _detect_repo_root(package_root)

        resolved_dotenv = _discover_dotenv(
            dotenv_path=dotenv_path,
            resolved_cwd=resolved_cwd,
            repo_root=repo_root,
        )
        dotenv_values_map: Mapping[str, str | None] = (
            dotenv_values(resolved_dotenv) if resolved_dotenv is not None else {}
        )
        dotenv_dir = resolved_dotenv.parent if resolved_dotenv is not None else None

        data_dir_raw, data_dir_src = _read_setting(
            "FUNPAY_DATA_DIR", env=active_env, dotenv_values_map=dotenv_values_map
        )
        if data_dir_raw is not None and data_dir_src is not None:
            data_dir = _resolve_path_setting(
                data_dir_raw, source=data_dir_src, resolved_cwd=resolved_cwd, dotenv_dir=dotenv_dir
            )
        elif repo_root is not None:
            data_dir = (repo_root / "data").resolve()
        else:
            data_dir = _default_user_data_dir(env=active_env, platform=platform, home=home).resolve()

        db_path_raw, db_path_src = _read_setting(
            "FUNPAY_DB_PATH", env=active_env, dotenv_values_map=dotenv_values_map
        )
        if db_path_raw is not None and db_path_src is not None:
            db_path = _resolve_path_setting(
                db_path_raw, source=db_path_src, resolved_cwd=resolved_cwd, dotenv_dir=dotenv_dir
            )
        else:
            default_db = (data_dir / "funpay_parser.sqlite3").resolve()
            legacy_db = (data_dir / "analytics.sqlite3").resolve()
            if not default_db.exists() and legacy_db.exists():
                logging.getLogger(__name__).warning(
                    "Using legacy SQLite database %s because %s does not exist.",
                    legacy_db,
                    default_db,
                )
                db_path = legacy_db
            else:
                db_path = default_db

        proxies_raw, proxies_src = _read_setting(
            "FUNPAY_PROXIES_FILE", env=active_env, dotenv_values_map=dotenv_values_map
        )
        if proxies_raw is not None and proxies_src is not None:
            proxies_file = _resolve_path_setting(
                proxies_raw, source=proxies_src, resolved_cwd=resolved_cwd, dotenv_dir=dotenv_dir
            )
        elif repo_root is not None:
            proxies_file = (repo_root / "proxies.txt").resolve()
        else:
            proxies_file = (data_dir / "proxies.txt").resolve()

        concurrency_raw, _ = _read_setting(
            "FUNPAY_MAX_CONCURRENCY", env=active_env, dotenv_values_map=dotenv_values_map
        )
        max_concurrency = (
            _parse_positive_int(concurrency_raw, key="FUNPAY_MAX_CONCURRENCY")
            if concurrency_raw is not None
            else 10
        )

        timeout_raw, _ = _read_setting(
            "FUNPAY_SQLITE_TIMEOUT_S", env=active_env, dotenv_values_map=dotenv_values_map
        )
        sqlite_timeout_s = (
            _parse_positive_float(timeout_raw, key="FUNPAY_SQLITE_TIMEOUT_S")
            if timeout_raw is not None
            else 30.0
        )

        return cls(
            data_dir=data_dir,
            db_path=db_path,
            raw_dir=(data_dir / "raw").resolve(),
            logs_dir=(data_dir / "logs").resolve(),
            proxies_file=proxies_file,
            max_concurrency=max_concurrency,
            sqlite_timeout_s=sqlite_timeout_s,
        )


__all__ = ["Settings"]
