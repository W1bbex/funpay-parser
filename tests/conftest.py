from __future__ import annotations

import os
from pathlib import Path
import secrets
import shutil

import pytest


_AUTO_BASETEMP_KEY = pytest.StashKey[Path]()


def pytest_configure(config: pytest.Config) -> None:
    """Assign an isolated per-process temporary directory unless overridden."""
    if config.option.basetemp is not None:
        return
    unique_dir = Path(config.rootpath) / ".cache" / "pytest_tmp" / f"run_{os.getpid()}_{secrets.token_hex(4)}"
    unique_dir.mkdir(parents=True, exist_ok=True)
    config.option.basetemp = str(unique_dir)
    factory = getattr(config, "_tmp_path_factory", None)
    if factory is not None and getattr(factory, "_given_basetemp", None) is None and getattr(factory, "_basetemp", None) is None:
        factory._given_basetemp = unique_dir
    config.stash[_AUTO_BASETEMP_KEY] = unique_dir


def pytest_unconfigure(config: pytest.Config) -> None:
    """Clean up the per-process temporary directory created in pytest_configure."""
    unique_dir = config.stash.get(_AUTO_BASETEMP_KEY, None)
    if isinstance(unique_dir, Path):
        shutil.rmtree(unique_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def block_live_network(monkeypatch):
    """Prevents accidental live HTTP requests during offline test runs."""
    from curl_cffi import requests as curl_requests

    async def _blocked(*args, **kwargs):
        raise AssertionError("Live HTTP requests are disabled during tests; mock the transport.")

    monkeypatch.setattr(curl_requests.AsyncSession, "request", _blocked)
    monkeypatch.setattr(curl_requests.AsyncSession, "get", _blocked)
    monkeypatch.setattr(curl_requests.AsyncSession, "post", _blocked)


@pytest.fixture(autouse=True)
def hermetic_fs(tmp_path_factory, monkeypatch):
    """Hermetic filesystem sandbox for all tests.

    Ensures that test execution does not touch production data/, logs/,
    or analytics.sqlite3 databases, while keeping test-specific tmp_path clean.
    """
    sandbox = tmp_path_factory.mktemp("hermetic_sandbox")
    data_dir = sandbox / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = sandbox / "analytics.sqlite3"

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "1")
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FUNPAY_DB_PATH", str(db_file))

    yield sandbox
