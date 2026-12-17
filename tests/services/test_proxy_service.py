"""Unit tests for ProxyService proxies.txt handling, SQLite health, and calibration."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import pytest

from funpay_parser.config import Settings
from funpay_parser.domain.models import ProxyPingResult, ProxyScope
from funpay_parser.services.proxy_service import ProxyService
from funpay_parser.storage.db import Database
from funpay_parser.storage.repositories import ProxyHealthRepository


class _FakeRanker:
    def __init__(self, results: Sequence[ProxyPingResult] = ()) -> None:
        self._results = list(results)
        self.calls: list[tuple[list[str], float]] = []

    async def rank_proxies(
        self,
        proxies: Sequence[str],
        *,
        timeout_s: float = 10.0,
        max_concurrency: int = 150,
    ) -> list[ProxyPingResult]:
        self.calls.append((list(proxies), timeout_s))
        return list(self._results)


def _make_proxy_service(
    tmp_path: Path,
    *,
    ranker: _FakeRanker | None = None,
    now_dt: datetime | None = None,
) -> tuple[ProxyService, Settings, ProxyHealthRepository, _FakeRanker]:
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        db_path=data_dir / "funpay_parser.sqlite3",
        raw_dir=data_dir / "raw",
        logs_dir=data_dir / "logs",
        proxies_file=tmp_path / "proxies.txt",
    )
    db = Database(settings)
    repo = ProxyHealthRepository(db)
    used_ranker = ranker or _FakeRanker()
    t0 = now_dt or datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
    service = ProxyService(
        settings=settings,
        db=db,
        proxies_repo=repo,
        proxy_ranker=used_ranker,
        now_fn=lambda: t0,
    )
    return service, settings, repo, used_ranker


def test_proxy_service_ensure_status_and_reset_bans(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
    service, settings, repo, _ = _make_proxy_service(tmp_path, now_dt=t0)

    assert not settings.proxies_file.exists()
    summary = service.get_status_summary(ensure_file=True)
    assert settings.proxies_file.is_file()
    assert summary.configured_proxies == ()
    assert summary.healthy_count == 0
    assert summary.banned_count == 0

    settings.proxies_file.write_text("10.0.0.1:8080\n10.0.0.2:8080\n", encoding="utf-8")
    repo.upsert_result(
        proxy_url="http://10.0.0.1:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=40.0,
        succeeded=True,
        checked_at_utc=t0,
    )
    repo.upsert_result(
        proxy_url="http://10.0.0.2:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=None,
        succeeded=False,
        banned=True,
        error_text="403",
        checked_at_utc=t0,
    )
    repo.upsert_result(
        proxy_url="http://10.0.0.2:8080",
        scope=ProxyScope.RMTHUB,
        latency_ms=None,
        succeeded=False,
        banned=True,
        error_text="403",
        checked_at_utc=t0,
    )

    updated = service.get_status_summary()
    assert updated.configured_proxies == ("http://10.0.0.1:8080", "http://10.0.0.2:8080")
    assert updated.healthy_count == 1
    assert updated.banned_count == 1

    cleared = service.reset_all_bans()
    assert cleared == 3
    after_reset = service.get_status_summary()
    assert after_reset.healthy_count == 0
    assert after_reset.banned_count == 0


def test_proxy_service_slots_pool_and_calibration(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
    ping_results = [
        ProxyPingResult("http://10.0.0.1:8080", "10.0.0.1:8080", 15.0, True),
        ProxyPingResult("http://10.0.0.3:8080", "10.0.0.3:8080", None, False, "timeout"),
    ]
    service, settings, repo, ranker = _make_proxy_service(
        tmp_path,
        ranker=_FakeRanker(ping_results),
        now_dt=t0,
    )
    settings.proxies_file.write_text(
        "10.0.0.1:8080\n10.0.0.2:8080\n10.0.0.3:8080\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="timeout_s"):
        asyncio.run(service.calibrate_proxies(timeout_s=float("nan")))
    with pytest.raises(ValueError, match="timeout_s"):
        asyncio.run(service.calibrate_proxies(timeout_s=0.0))

    ranked = asyncio.run(service.calibrate_proxies(timeout_s=5.0))
    assert len(ranked) == 2
    assert ranker.calls == [
        (["http://10.0.0.1:8080", "http://10.0.0.2:8080", "http://10.0.0.3:8080"], 5.0)
    ]

    # Healthy (0 fails) + untested come before degraded; banned excluded.
    repo.upsert_result(
        proxy_url="http://10.0.0.3:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=None,
        succeeded=False,
        banned=True,
        error_text="403",
        checked_at_utc=t0,
    )
    assert service.resolve_funpay_slots() == ["http://10.0.0.1:8080", "http://10.0.0.2:8080"]

    repo.upsert_result(
        proxy_url="http://10.0.0.2:8080",
        scope=ProxyScope.RMTHUB,
        latency_ms=25.0,
        succeeded=True,
        checked_at_utc=t0,
    )
    repo.upsert_result(
        proxy_url="http://10.0.0.3:8080",
        scope=ProxyScope.RMTHUB,
        latency_ms=None,
        succeeded=False,
        banned=True,
        checked_at_utc=t0,
    )
    all_p, rmt_pool, preferred_rmt = service.resolve_rmthub_pool()
    assert len(all_p) == 3
    assert rmt_pool == ["http://10.0.0.1:8080", "http://10.0.0.2:8080"]
    assert preferred_rmt == ["http://10.0.0.2:8080"]
