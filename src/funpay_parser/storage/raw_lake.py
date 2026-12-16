"""Gzipped content-addressed raw storage for imported HTML/MHTML captures."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import gzip
import hashlib
import os
from pathlib import Path
import re
import secrets
import zlib

from funpay_parser.storage.locks import interprocess_file_lock


def _sanitize_path_component(val: str, *, default: str = "unknown") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", val).strip("_")
    return cleaned if cleaned else default


def _sanitize_ext(val: str, *, default: str = "bin") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]", "", val.lstrip(".")).lower()
    return cleaned if cleaned else default


def _encode_content_bytes(content: str | bytes | bytearray) -> bytes:
    if isinstance(content, str):
        return content.encode("utf-8")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    raise TypeError(f"Unsupported raw snapshot content type: {type(content).__name__}")


def _is_valid_gzip_with_sha(file_path: Path, expected_sha256: str) -> bool:
    hasher = hashlib.sha256()
    try:
        with gzip.open(file_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest() == expected_sha256
    except (gzip.BadGzipFile, EOFError, zlib.error):
        return False


@dataclass(frozen=True, slots=True)
class RawBlob:
    """Descriptor of a persisted raw gzipped blob."""

    sha256: str
    path: Path
    relative_path: str
    created: bool


class RawLake:
    """Content-addressed raw HTML/MHTML storage rooted at an explicit directory."""

    def __init__(self, raw_dir: Path) -> None:
        self._raw_dir = Path(raw_dir).resolve()

    @property
    def raw_dir(self) -> Path:
        return self._raw_dir

    @staticmethod
    def compute_sha256(content: str | bytes | bytearray) -> str:
        """Compute canonical SHA-256 hex digest for raw snapshot bytes or UTF-8 string."""
        return hashlib.sha256(_encode_content_bytes(content)).hexdigest()

    def snapshot_path(self, source_type: str, content_sha256: str, extension: str) -> Path:
        """Compute the filesystem path for a raw snapshot blob."""
        safe_source = _sanitize_path_component(source_type, default="misc")
        safe_sha = _sanitize_path_component(content_sha256, default="unknown")
        safe_ext = _sanitize_ext(extension, default="bin")
        return self._raw_dir / safe_source / f"{safe_sha}.{safe_ext}.gz"

    def save(
        self,
        source_type: str,
        content: str | bytes | bytearray,
        *,
        extension: str,
    ) -> RawBlob:
        """Compress and atomically store a raw snapshot blob, repairing corrupt blobs."""
        content_bytes = _encode_content_bytes(content)
        safe_source = _sanitize_path_component(source_type, default="misc")
        safe_ext = _sanitize_ext(extension, default="bin")
        sha256 = hashlib.sha256(content_bytes).hexdigest()

        target_dir = self._raw_dir / safe_source
        target_dir.mkdir(parents=True, exist_ok=True)
        file_name = f"{sha256}.{safe_ext}.gz"
        file_path = target_dir / file_name
        relative_path = f"{safe_source}/{file_name}"

        created = False
        needs_repair = False
        if file_path.exists():
            try:
                needs_repair = not _is_valid_gzip_with_sha(file_path, sha256)
            except FileNotFoundError:
                needs_repair = False
        if not file_path.exists() or needs_repair:
            temp_path = file_path.with_name(f"{file_name}.tmp.{secrets.token_hex(4)}")
            try:
                with gzip.open(temp_path, "wb") as f:
                    f.write(content_bytes)
                if needs_repair:
                    os.replace(temp_path, file_path)
                    created = False
                else:
                    try:
                        os.link(temp_path, file_path)
                        created = True
                    except FileExistsError:
                        created = False
                    except OSError:
                        if not file_path.exists():
                            os.replace(temp_path, file_path)
                            created = True
            finally:
                if temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass

        return RawBlob(
            sha256=sha256,
            path=file_path,
            relative_path=relative_path,
            created=created,
        )

    @contextmanager
    def digest_lock(
        self,
        source_type: str,
        content_sha256: str,
        *,
        timeout: float = 60.0,
    ) -> Iterator[None]:
        """Serialize raw blob write, DB transaction, and rollback cleanup by digest."""
        safe_source = _sanitize_path_component(source_type, default="misc")
        safe_sha = _sanitize_path_component(content_sha256, default="unknown")
        lock_path = self._raw_dir / ".locks" / f"{safe_source}_{safe_sha}.lock"
        with interprocess_file_lock(lock_path, timeout=timeout):
            yield


__all__ = ["RawBlob", "RawLake"]
