"""Cross-platform intra-process and cross-process exclusive file locking."""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _acquire_os_lock(fd: int, path: Path, *, deadline: float, poll_interval: float) -> None:
    if sys.platform == "win32":
        import msvcrt

        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for lock: {path}") from exc
                time.sleep(poll_interval)
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for lock: {path}") from exc
                time.sleep(poll_interval)


def _release_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def interprocess_file_lock(
    lock_path: str | Path,
    *,
    timeout: float = 30.0,
    poll_interval: float = 0.02,
) -> Iterator[None]:
    """Acquire an intra-process and cross-process exclusive lock on ``lock_path``."""
    path = Path(lock_path)
    thread_lock = _get_thread_lock(path)
    deadline = time.monotonic() + timeout

    if not thread_lock.acquire(timeout=max(0.0, timeout)):
        raise TimeoutError(f"Timed out waiting for lock: {path}")

    fd: int | None = None
    locked = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        _acquire_os_lock(fd, path, deadline=deadline, poll_interval=poll_interval)
        locked = True
        yield
    finally:
        if fd is not None:
            try:
                if locked:
                    _release_os_lock(fd)
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
        thread_lock.release()


__all__ = ["interprocess_file_lock"]
