from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import gzip
import hashlib
import os
import re
import secrets
import zlib
from pathlib import Path
from typing import Any

from funpay_analytics.core.locks import interprocess_file_lock
from funpay_analytics.storage._env import load_env_paths

load_env_paths(project_root=Path(__file__).resolve().parents[3])


def get_data_dir() -> Path:
    data_dir_env = os.environ.get("FUNPAY_DATA_DIR")
    if isinstance(data_dir_env, str) and data_dir_env.strip():
        return Path(data_dir_env.strip()).resolve()
    # Resolve relative to project root (funpay-parser/data)
    return Path(__file__).resolve().parents[3] / "data"


def _sanitize_path_component(val: Any, default: str = "unknown") -> str:
    """Sanitizes directory names to prevent path traversal attacks."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", str(val)).strip("_")
    return cleaned if cleaned else default


def _sanitize_ext(val: Any, default: str = "bin") -> str:
    """Sanitizes file extension."""
    cleaned = re.sub(r"[^a-zA-Z0-9]", "", str(val).lstrip(".")).lower()
    return cleaned if cleaned else default


def _encode_content_bytes(content: str | bytes | bytearray) -> bytes:
    """Encodes raw snapshot payload into bytes."""
    if isinstance(content, str):
        return content.encode("utf-8")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    raise TypeError(f"Unsupported raw snapshot content type: {type(content).__name__}")


def save_raw_snapshot(
    source_type: str,
    content: str | bytes | bytearray,
    extension: str = "json",
) -> tuple[str, str]:
    """Saves raw snapshot compressed with gzip and addressed by SHA-256."""
    content_sha256, compressed_path_relative, _ = save_raw_snapshot_with_status(
        source_type, content, extension=extension
    )
    return content_sha256, compressed_path_relative


def _is_valid_gzip_with_sha(file_path: Path, expected_sha256: str) -> bool:
    """Verifies that an existing .gz blob decompresses cleanly and matches expected SHA-256."""
    hasher = hashlib.sha256()
    try:
        with gzip.open(file_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest() == expected_sha256
    except (OSError, EOFError, zlib.error):
        return False


def save_raw_snapshot_with_status(
    source_type: str,
    content: str | bytes | bytearray,
    extension: str = "json",
) -> tuple[str, str, bool]:
    """Saves raw snapshot compressed with gzip and returns (sha256, relative_path, created_by_caller)."""
    content_bytes = _encode_content_bytes(content)

    safe_source = _sanitize_path_component(source_type, default="misc")
    safe_ext = _sanitize_ext(extension, default="bin")

    content_sha256 = hashlib.sha256(content_bytes).hexdigest()
    data_dir = get_data_dir()
    raw_dir = data_dir / "raw" / safe_source
    raw_dir.mkdir(parents=True, exist_ok=True)

    file_name = f"{content_sha256}.{safe_ext}.gz"
    file_path = raw_dir / file_name

    data_dir_env = os.environ.get("FUNPAY_DATA_DIR")
    if isinstance(data_dir_env, str) and data_dir_env.strip():
        compressed_path_relative = str(file_path.resolve()).replace("\\", "/")
    else:
        compressed_path_relative = f"data/raw/{safe_source}/{file_name}"

    created_by_caller = False
    needs_repair = file_path.exists() and not _is_valid_gzip_with_sha(file_path, content_sha256)
    if not file_path.exists() or needs_repair:
        temp_path = file_path.with_name(f"{file_name}.tmp.{secrets.token_hex(4)}")
        try:
            with gzip.open(temp_path, "wb") as f:
                f.write(content_bytes)
            if needs_repair:
                os.replace(temp_path, file_path)
                created_by_caller = False
            else:
                try:
                    os.link(temp_path, file_path)
                    created_by_caller = True
                except FileExistsError:
                    created_by_caller = False
                except OSError:
                    if not file_path.exists():
                        os.replace(temp_path, file_path)
                        created_by_caller = True
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    return content_sha256, compressed_path_relative, created_by_caller


def get_raw_snapshot_path(source_type: str, content: str | bytes | bytearray, extension: str = "json") -> Path:
    """Computes the deterministic raw snapshot path for given source_type, content, and extension."""
    content_bytes = _encode_content_bytes(content)
    safe_source = _sanitize_path_component(source_type, default="misc")
    safe_ext = _sanitize_ext(extension, default="bin")
    content_sha256 = hashlib.sha256(content_bytes).hexdigest()
    return get_data_dir() / "raw" / safe_source / f"{content_sha256}.{safe_ext}.gz"


def compute_content_sha256(content: str | bytes | bytearray) -> str:
    """Computes SHA-256 hex digest for raw snapshot payload."""
    return hashlib.sha256(_encode_content_bytes(content)).hexdigest()


@contextmanager
def raw_snapshot_digest_lock(
    source_type: str,
    content_sha256: str,
    *,
    timeout: float = 60.0,
) -> Iterator[None]:
    """Serializes publication, DB commit, and rollback cleanup for the same raw digest across processes."""
    safe_source = _sanitize_path_component(source_type, default="misc")
    safe_sha = _sanitize_path_component(content_sha256, default="unknown")
    lock_path = get_data_dir() / "raw" / ".locks" / f"{safe_source}_{safe_sha}.lock"
    with interprocess_file_lock(lock_path, timeout=timeout):
        yield


__all__ = [
    "compute_content_sha256",
    "get_data_dir",
    "get_raw_snapshot_path",
    "raw_snapshot_digest_lock",
    "save_raw_snapshot",
    "save_raw_snapshot_with_status",
]
