from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values, find_dotenv

_PATH_ENV_KEYS = ("FUNPAY_DB_PATH", "FUNPAY_DATA_DIR")


def load_env_paths(
    project_root: Path | None = None,
    dotenv_path: str | Path | None = None,
) -> Path | None:
    """Loads .env without overriding os.environ, resolving relative path keys against the .env directory."""
    resolved_dotenv: Path | None = None
    if dotenv_path is not None:
        candidate = Path(dotenv_path)
        if candidate.is_file():
            resolved_dotenv = candidate.resolve()
    else:
        found = find_dotenv(usecwd=True)
        if found:
            resolved_dotenv = Path(found).resolve()
        elif project_root is not None:
            candidate = Path(project_root) / ".env"
            if candidate.is_file():
                resolved_dotenv = candidate.resolve()

    if resolved_dotenv is None:
        return None

    env_dir = resolved_dotenv.parent
    raw_values = dotenv_values(resolved_dotenv)
    for key, val in raw_values.items():
        if val is None or key in os.environ:
            continue
        cleaned = val.strip()
        if key in _PATH_ENV_KEYS and cleaned:
            p = Path(cleaned)
            if not p.is_absolute():
                os.environ[key] = str((env_dir / p).resolve())
                continue
        os.environ[key] = val

    return resolved_dotenv
