"""End-to-end SQLite WAL orchestration tests for ScrapeService."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from funpay_parser.collectors.funpay import ScraperNotFoundError
from funpay_parser.collectors.protocols import (
    ProxyOutcome,
    ProxyPingResult,
    RmtHubFetchResult,
)
from funpay_parser.config import Settings
from funpay_parser.domain.models import (
    CategoryData,
    ParsedLot,
    ParsedReview,
    ProxyScope,
    RunItemStatus,
    ScrapedSeller,
    ScrapeRunStatus,
    SnapshotStatus,
)
from funpay_parser.services.scrape_service import ScrapeProgressEvent, ScrapeService
from funpay_parser.storage.db import Database
from funpay_parser.storage.raw_lake import RawLake
from funpay_parser.storage.repositories import (
    AnalyticsQueries,
    ProxyHealthRepository,
    RunsRepository,
    SellersRepository,
)


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "funpay_parser.sqlite3",
        raw_dir=data_dir / "raw",
        logs_dir=data_dir / "logs",
        proxies_file=tmp_path / "proxies.txt",
        max_concurrency=3,
    )


def _make_scraped(
    seller_id: int,
    *,
    collected_at: datetime,
    status: SnapshotStatus = SnapshotStatus.SUCCESS,
    price_minor: int = 10000,
) -> ScrapedSeller:
    lot = ParsedLot(lot_id=seller_id * 100 + 1, section_name="Steam", title="Topup", price_minor=price_minor)
    rev = ParsedReview(category_name="Steam", price_minor=price_minor, rating=5, text="ok", date_text="today")
    return ScrapedSeller(
        seller_id=seller_id,
        username=f"Seller_{seller_id}",
        collected_at_utc=collected_at,
        currency="RUB",
        total_reviews=1,
        rating=5.0,
        status=status,
        categories=(CategoryData(name="Steam", reviews=(rev,), candidate_lots=(lot,)),),
        active_lots=(lot,),
    )


class _FakeScraper:
    def __init__(self, handler: object) -> None:
        self._handler = handler
        self.calls: list[tuple[int, str | None]] = []

    async def scrape_seller(
        self,
        seller_id: int,
        *,
        proxy: str | None = None,
        max_reviews: int | None = None,
        raise_not_found: bool = True,
    ) -> ScrapedSeller | None:
        self.calls.append((seller_id, proxy))
        if callable(self._handler):
            res = self._handler(seller_id, proxy)
            if asyncio.iscoroutine(res):
                return await res  # type: ignore[no-any-return]
            return res  # type: ignore[no-any-return]
        return None


class _FakeQueueSource:
    def __init__(self, result: RmtHubFetchResult) -> None:
        self._result = result

    async def fetch_top_sellers(
        self,
        *,
        target_count: int | None = None,
        pages: Sequence[int] | None = None,
        proxies: Sequence[str] = (),
        preferred_proxies: Sequence[str] = (),
        allow_direct_fallback: bool = False,
    ) -> RmtHubFetchResult:
        return self._result


class _FakeRanker:
    def __init__(self, results: list[ProxyPingResult] | None = None) -> None:
        self._results = results or []

    async def rank_proxies(
        self,
        proxies: Sequence[str],
        *,
        timeout_s: float = 10.0,
        max_concurrency: int = 150,
    ) -> list[ProxyPingResult]:
        return list(self._results)


def _build_service(
    tmp_path: Path,
    *,
    scraper: _FakeScraper,
    queue_source: _FakeQueueSource | None = None,
    ranker: _FakeRanker | None = None,
    now_fn: object = None,
) -> tuple[ScrapeService, Settings, Database, RunsRepository, SellersRepository, ProxyHealthRepository, AnalyticsQueries]:
    settings = _make_settings(tmp_path)
    db = Database(settings)
    lake = RawLake(settings.raw_dir)
    runs_repo = RunsRepository(db)
    sellers_repo = SellersRepository(db, lake)
    proxies_repo = ProxyHealthRepository(db)
    analytics = AnalyticsQueries(db)
    service = ScrapeService(
        settings=settings,
        db=db,
        runs_repo=runs_repo,
        sellers_repo=sellers_repo,
        proxies_repo=proxies_repo,
        scraper=scraper,
        queue_source=queue_source or _FakeQueueSource(RmtHubFetchResult((), {}, ())),
        proxy_ranker=ranker or _FakeRanker(),
        now_fn=now_fn,  # type: ignore[arg-type]
    )
    return service, settings, db, runs_repo, sellers_repo, proxies_repo, analytics


def test_run_rmthub_queue_scrape_end_to_end_and_zero_json_files(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    queue_res = RmtHubFetchResult(
        sellers=((101, 5), (102, 2), (404, 1), (103, 3)),
        failed_pages={},
        proxy_outcomes=(ProxyOutcome(proxy_url="http://rmt:8080", succeeded=True, latency_ms=42.0),),
    )

    def _handle(sid: int, _proxy: str | None) -> ScrapedSeller | None:
        if sid == 404:
            raise ScraperNotFoundError()
        if sid == 102:
            return _make_scraped(sid, collected_at=t0, status=SnapshotStatus.PARTIAL, price_minor=5000)
        if sid == 103:
            return None
        return _make_scraped(sid, collected_at=t0, status=SnapshotStatus.SUCCESS, price_minor=20000)

    events: list[ScrapeProgressEvent] = []
    service, _, _, _, _, proxies_repo, analytics = _build_service(
        tmp_path,
        scraper=_FakeScraper(_handle),
        queue_source=_FakeQueueSource(queue_res),
        now_fn=lambda: t0,
    )

    res = asyncio.run(service.run_rmthub_queue_scrape(target_count=4, allow_direct_fallback=True, on_progress=events.append))

    assert res.status is ScrapeRunStatus.PARTIAL
    assert res.parsed_count == 1
    assert res.partial_count == 1
    assert res.not_found_count == 1
    assert res.failed_count == 1
    assert res.reused_count == 0
    assert res.new_reviews_total == 2
    assert len(events) == 4

    market = analytics.get_market_analytics(run_id=res.run_id)
    assert market.complete_sellers_count == 1
    assert market.complete_turnover_minor == 20000
    assert market.partial_sellers_count == 1
    assert market.partial_turnover_minor == 5000
    assert len(proxies_repo.list_healthy(ProxyScope.RMTHUB)) == 1

    # Ensure zero operational JSON/TXT files were created anywhere in tmp_path
    assert list(tmp_path.rglob("*.json")) == []
    assert list(tmp_path.rglob("queue.txt")) == []


def test_run_sellers_scrape_reuses_fresh_snapshots(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    scraper = _FakeScraper(lambda sid, _p: _make_scraped(sid, collected_at=t0, price_minor=15000))
    service, _, db, _, sellers_repo, _, analytics = _build_service(
        tmp_path,
        scraper=scraper,
        now_fn=lambda: t0 + timedelta(minutes=10),
    )
    db.init_schema()
    sellers_repo.save_scraped_seller(_make_scraped(1, collected_at=t0, price_minor=10000))

    res = asyncio.run(
        service.run_sellers_scrape(
            [1, 2],
            max_snapshot_age_seconds=3600.0,
        )
    )

    assert res.status is ScrapeRunStatus.COMPLETED
    assert res.reused_count == 1
    assert res.parsed_count == 1
    assert [sid for sid, _ in scraper.calls] == [2]

    market = analytics.get_market_analytics(run_id=res.run_id)
    assert market.new_snapshots_count == 1
    assert market.reused_snapshots_count == 1
    assert market.complete_turnover_minor == 25000


def test_execute_run_interrupt_preserves_progress_and_resumes_cleanly(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    started_second = asyncio.Event()

    async def _slow_on_second(sid: int, _proxy: str | None) -> ScrapedSeller:
        if sid == 2:
            started_second.set()
            await asyncio.sleep(10.0)
        return _make_scraped(sid, collected_at=t0, price_minor=10000)

    service, settings, db, runs_repo, _, _, _ = _build_service(
        tmp_path,
        scraper=_FakeScraper(_slow_on_second),
        now_fn=lambda: t0,
    )
    settings.proxies_file.write_text("", encoding="utf-8")
    db.init_schema()
    run = runs_repo.create_run(source="manual", target_count=2, started_at_utc=t0)
    runs_repo.enqueue_sellers(run.run_id, [(1, None), (2, None)])

    async def _run_and_cancel() -> None:
        task = asyncio.create_task(service.execute_run(run.run_id, max_concurrency=1))
        await started_second.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run_and_cancel())

    interrupted_run = runs_repo.get_run(run.run_id)
    assert interrupted_run is not None
    assert interrupted_run.status is ScrapeRunStatus.INTERRUPTED
    items = {it.seller_id: it for it in runs_repo.list_items(run.run_id)}
    assert items[1].status is RunItemStatus.COMPLETED
    assert items[2].status is RunItemStatus.PENDING  # requeued cleanly!

    # Resume using fast scraper -> finishes remaining item 2
    fast_service, _, _, _, _, _, _ = _build_service(
        tmp_path,
        scraper=_FakeScraper(lambda sid, _p: _make_scraped(sid, collected_at=t0, price_minor=12000)),
        now_fn=lambda: t0,
    )
    resumed = asyncio.run(fast_service.execute_run(run.run_id, max_concurrency=1))
    assert resumed.status is ScrapeRunStatus.COMPLETED
    assert resumed.parsed_count == 2


def test_calibrate_proxies_and_single_seller_scrape(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc)
    ranker = _FakeRanker(
        [
            ProxyPingResult(proxy_url="http://p1:8080", display_name="p1:8080", latency_ms=45.0, succeeded=True),
            ProxyPingResult(proxy_url="http://p2:8080", display_name="p2:8080", latency_ms=None, succeeded=False, error_text="timeout"),
        ]
    )
    service, settings, _, _, _, proxies_repo, analytics = _build_service(
        tmp_path,
        scraper=_FakeScraper(lambda sid, _p: _make_scraped(sid, collected_at=t0, price_minor=8000)),
        ranker=ranker,
        now_fn=lambda: t0,
    )
    settings.proxies_file.write_text("p1:8080\np2:8080\n", encoding="utf-8")

    ranked = asyncio.run(service.calibrate_proxies())
    assert len(ranked) == 2
    records = proxies_repo.list_healthy(ProxyScope.FUNPAY)
    assert [(r.proxy_url, r.fail_count, r.latency_ms) for r in records] == [
        ("http://p1:8080", 0, 45.0),
        ("http://p2:8080", 1, None),
    ]
    assert service._resolve_funpay_proxy_slots() == ["http://p1:8080"]

    scraped = asyncio.run(service.scrape_single_seller(555))
    assert scraped is not None
    card = analytics.get_seller_card(555)
    assert card is not None
    assert card.total_turnover_minor == 8000


def test_execute_run_rejects_concurrent_executor_on_same_run_id(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _blocking_scrape(sid: int, _p: str | None) -> ScrapedSeller:
        entered.set()
        await release.wait()
        return _make_scraped(sid, collected_at=t0, price_minor=10000)

    service, _, db, runs_repo, _, _, _ = _build_service(
        tmp_path,
        scraper=_FakeScraper(_blocking_scrape),
        now_fn=lambda: t0,
    )
    db.init_schema()
    run = runs_repo.create_run(source="manual", target_count=1, started_at_utc=t0)
    runs_repo.enqueue_sellers(run.run_id, [(1, None)])

    async def _race() -> None:
        first_task = asyncio.create_task(service.execute_run(run.run_id, max_concurrency=1))
        await entered.wait()
        with pytest.raises(RuntimeError, match="уже выполняется"):
            await service.execute_run(run.run_id, max_concurrency=1)
        release.set()
        res = await first_task
        assert res.status is ScrapeRunStatus.COMPLETED
        assert res.parsed_count == 1

    asyncio.run(_race())


def test_execute_run_cancellation_waits_for_inflight_db_thread_op(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    service, _, db, runs_repo, _, _, _ = _build_service(
        tmp_path,
        scraper=_FakeScraper(lambda sid, _p: _make_scraped(sid, collected_at=t0)),
        now_fn=lambda: t0,
    )
    db.init_schema()
    run = runs_repo.create_run(source="manual", target_count=1, started_at_utc=t0)
    runs_repo.enqueue_sellers(run.run_id, [(1, None)])

    orig_claim = runs_repo.claim_pending_items
    allow_claim_finish = threading.Event()
    claim_finished = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []
    claim_started_async: list[asyncio.Event] = []

    def _slow_claim(rid: int, *, limit: int = 100, updated_at_utc: datetime | None = None) -> list[object]:
        loop_holder[0].call_soon_threadsafe(claim_started_async[0].set)
        allow_claim_finish.wait(timeout=2.0)
        claim_finished.set()
        return list(orig_claim(rid, limit=limit, updated_at_utc=updated_at_utc))

    monkeypatch.setattr(runs_repo, "claim_pending_items", _slow_claim)

    async def _cancel_mid_claim() -> None:
        loop_holder.append(asyncio.get_running_loop())
        ev = asyncio.Event()
        claim_started_async.append(ev)
        task = asyncio.create_task(service.execute_run(run.run_id, max_concurrency=1))
        await ev.wait()
        task.cancel()
        await asyncio.sleep(0.03)
        stalled = claim_finished.is_set()
        allow_claim_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not stalled

    asyncio.run(_cancel_mid_claim())
    final_items = runs_repo.list_items(run.run_id)
    assert [it.status for it in final_items] == [RunItemStatus.PENDING]
    final_run = runs_repo.get_run(run.run_id)
    assert final_run is not None and final_run.status is ScrapeRunStatus.INTERRUPTED


def test_execute_run_isolates_save_error_to_single_seller(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    def _scrape_conflicting(sid: int, _p: str | None) -> ScrapedSeller:
        # Both sellers attempt to claim lot_id=99999 -> second saved seller triggers lot ownership conflict
        lot = ParsedLot(lot_id=99999, section_name="Steam", title="SharedLot", price_minor=10000)
        rev = ParsedReview(category_name="Steam", price_minor=10000, rating=5, text="ok", date_text="today")
        return ScrapedSeller(
            seller_id=sid,
            username=f"Seller_{sid}",
            collected_at_utc=t0,
            currency="RUB",
            total_reviews=1,
            rating=5.0,
            categories=(CategoryData(name="Steam", reviews=(rev,), candidate_lots=(lot,)),),
            active_lots=(lot,),
        )

    service, _, _, runs_repo, _, _, _ = _build_service(
        tmp_path,
        scraper=_FakeScraper(_scrape_conflicting),
        now_fn=lambda: t0,
    )
    res = asyncio.run(service.run_sellers_scrape([1, 2], max_concurrency=1))

    assert res.status is ScrapeRunStatus.PARTIAL
    assert res.parsed_count == 1
    assert res.failed_count == 1
    items = {it.seller_id: it for it in runs_repo.list_items(res.run_id)}
    assert items[1].status is RunItemStatus.COMPLETED
    assert items[2].status is RunItemStatus.FAILED
    assert items[2].error_text and "Конфликт владельца" in items[2].error_text


def test_retry_run_recovers_empty_rmthub_run_clears_failed_pages_respects_cap_and_retries_failed_items(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    # Case A: Previous RMTHub run crashed before saving any items/pages (0 items, 0 failed_pages)
    class _DynamicQueue:
        def __init__(self, responses: list[RmtHubFetchResult]) -> None:
            self._responses = list(responses)
            self.calls: list[tuple[int | None, Sequence[int] | None]] = []

        async def fetch_top_sellers(
            self,
            *,
            target_count: int | None = None,
            pages: Sequence[int] | None = None,
            proxies: Sequence[str] = (),
            preferred_proxies: Sequence[str] = (),
            allow_direct_fallback: bool = False,
        ) -> RmtHubFetchResult:
            self.calls.append((target_count, pages))
            return self._responses.pop(0)

    q_source = _DynamicQueue(
        [
            RmtHubFetchResult(sellers=((11, 5), (12, 4)), failed_pages={}, proxy_outcomes=()),
        ]
    )
    service_a, _, db, runs_repo, _, _, _ = _build_service(
        tmp_path / "case_a",
        scraper=_FakeScraper(lambda sid, _p: _make_scraped(sid, collected_at=t0, price_minor=10000)),
        queue_source=q_source,  # type: ignore[arg-type]
        now_fn=lambda: t0,
    )
    db.init_schema()
    crashed_run = runs_repo.create_run(source="rmthub", target_count=2, started_at_utc=t0)
    runs_repo.finish_run(crashed_run.run_id, status=ScrapeRunStatus.INTERRUPTED, finished_at_utc=t0)

    res_a = asyncio.run(
        service_a.run_rmthub_queue_scrape(retry_run_id=crashed_run.run_id, allow_direct_fallback=True)
    )
    assert q_source.calls == [(2, None)]
    assert res_a.status is ScrapeRunStatus.COMPLETED
    assert res_a.parsed_count == 2

    # Case B: target_count=1, page 1 fails initially, then succeeds returning 20 sellers; also seller failure is retried
    q_source_b = _DynamicQueue(
        [
            RmtHubFetchResult(sellers=(), failed_pages={1: "HTTP 503"}, proxy_outcomes=()),
            RmtHubFetchResult(
                sellers=tuple((sid, 100 - sid) for sid in range(1, 21)),
                failed_pages={},
                proxy_outcomes=(),
            ),
        ]
    )
    fail_first = True

    def _flaky_scrape(sid: int, _p: str | None) -> ScrapedSeller | None:
        nonlocal fail_first
        if fail_first:
            fail_first = False
            return None
        return _make_scraped(sid, collected_at=t0, price_minor=15000)

    service_b, _, _, runs_repo_b, _, _, _ = _build_service(
        tmp_path / "case_b",
        scraper=_FakeScraper(_flaky_scrape),
        queue_source=q_source_b,  # type: ignore[arg-type]
        now_fn=lambda: t0,
    )
    run1_res = asyncio.run(service_b.run_rmthub_queue_scrape(target_count=1, allow_direct_fallback=True))
    assert run1_res.status is ScrapeRunStatus.FAILED
    assert [fp.page_number for fp in runs_repo_b.list_failed_pages(run1_res.run_id)] == [1]

    # Second run clears failed_pages, enforces target_count=1 cap, and fails seller 1 on first scrape attempt
    run2_res = asyncio.run(
        service_b.run_rmthub_queue_scrape(retry_run_id=run1_res.run_id, allow_direct_fallback=True)
    )
    assert runs_repo_b.list_failed_pages(run1_res.run_id) == []
    assert [it.seller_id for it in runs_repo_b.list_items(run1_res.run_id)] == [1]
    assert run2_res.status is ScrapeRunStatus.FAILED
    assert run2_res.failed_count == 1

    # Third retry resets failed seller 1 -> PENDING and completes cleanly
    run3_res = asyncio.run(
        service_b.run_rmthub_queue_scrape(retry_run_id=run1_res.run_id, allow_direct_fallback=True)
    )
    assert run3_res.status is ScrapeRunStatus.COMPLETED
    assert run3_res.parsed_count == 1
    assert runs_repo_b.list_items(run1_res.run_id)[0].attempts == 2


def test_execute_run_aborts_siblings_and_marks_failed_on_progress_and_db_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    t0 = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)

    # Case A: on_progress callback fails in one worker while sibling worker is blocked in scrape_seller
    async def _run_case_a() -> None:
        sibling_started = asyncio.Event()
        sibling_cancelled = False

        class _SlowSecondScraper:
            async def scrape_seller(
                self,
                seller_id: int,
                *,
                proxy: str | None = None,
                max_reviews: int | None = None,
                raise_not_found: bool = True,
            ) -> ScrapedSeller | None:
                nonlocal sibling_cancelled
                if seller_id == 101:
                    await sibling_started.wait()
                    return _make_scraped(seller_id, collected_at=t0, price_minor=10000)
                sibling_started.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    sibling_cancelled = True
                    raise
                return _make_scraped(seller_id, collected_at=t0, price_minor=10000)

        service_a, settings_a, db_a, runs_a, _, _, _ = _build_service(
            tmp_path / "case_a_progress_err",
            scraper=_SlowSecondScraper(),
            now_fn=lambda: t0,
        )
        settings_a.proxies_file.parent.mkdir(parents=True, exist_ok=True)
        settings_a.proxies_file.write_text("10.0.0.1:8080\n10.0.0.2:8080\n", encoding="utf-8")
        db_a.init_schema()
        run_a = runs_a.create_run(source="manual", target_count=2, started_at_utc=t0)
        runs_a.enqueue_sellers(run_a.run_id, [(101, 1), (102, 1)], updated_at_utc=t0)

        def _failing_progress(_event: object) -> None:
            raise RuntimeError("ui callback boom")

        with pytest.raises(RuntimeError, match="ui callback boom"):
            await service_a.execute_run(run_a.run_id, max_concurrency=2, on_progress=_failing_progress)

        assert sibling_cancelled is True
        finished_a = runs_a.get_run(run_a.run_id)
        assert finished_a is not None
        assert finished_a.status is ScrapeRunStatus.FAILED
        statuses_a = {it.seller_id: it.status for it in runs_a.list_items(run_a.run_id)}
        assert statuses_a[102] is RunItemStatus.PENDING

    asyncio.run(_run_case_a())

    # Case B: claim_pending_items raises sqlite3.OperationalError in second worker while sibling is in flight
    async def _run_case_b() -> None:
        sibling_entered = asyncio.Event()
        sibling_cancelled = False

        class _BlockingSiblingScraper:
            async def scrape_seller(
                self,
                seller_id: int,
                *,
                proxy: str | None = None,
                max_reviews: int | None = None,
                raise_not_found: bool = True,
            ) -> ScrapedSeller | None:
                nonlocal sibling_cancelled
                sibling_entered.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    sibling_cancelled = True
                    raise
                return _make_scraped(seller_id, collected_at=t0, price_minor=10000)

        service_b, settings_b, db_b, runs_b, _, _, _ = _build_service(
            tmp_path / "case_b_db_err",
            scraper=_BlockingSiblingScraper(),
            now_fn=lambda: t0,
        )
        settings_b.proxies_file.parent.mkdir(parents=True, exist_ok=True)
        settings_b.proxies_file.write_text("10.0.0.1:8080\n10.0.0.2:8080\n", encoding="utf-8")
        db_b.init_schema()
        run_b = runs_b.create_run(source="manual", target_count=2, started_at_utc=t0)
        runs_b.enqueue_sellers(run_b.run_id, [(201, 1), (202, 1)], updated_at_utc=t0)

        orig_claim = runs_b.claim_pending_items
        claim_calls = 0

        def _flaky_claim(run_id: int, *, limit: int = 1, updated_at_utc: datetime | None = None) -> list[object]:
            nonlocal claim_calls
            claim_calls += 1
            if claim_calls == 1:
                return list(orig_claim(run_id, limit=limit, updated_at_utc=updated_at_utc))
            import time

            deadline = time.monotonic() + 2.0
            while not sibling_entered.is_set() and time.monotonic() < deadline:
                time.sleep(0.005)
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(runs_b, "claim_pending_items", _flaky_claim)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            await service_b.execute_run(run_b.run_id, max_concurrency=2)

        assert sibling_entered.is_set()
        assert sibling_cancelled is True
        finished_b = runs_b.get_run(run_b.run_id)
        assert finished_b is not None
        assert finished_b.status is ScrapeRunStatus.FAILED
        statuses_b = {it.seller_id: it.status for it in runs_b.list_items(run_b.run_id)}
        assert statuses_b == {201: RunItemStatus.PENDING, 202: RunItemStatus.PENDING}

    asyncio.run(_run_case_b())

def test_progress_timeout_is_not_run_contention(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    service, _, _, runs, _, _, _ = _build_service(
        tmp_path, scraper=_FakeScraper(lambda sid, _: _make_scraped(sid, collected_at=now)), now_fn=lambda: now
    )

    def timeout(_: ScrapeProgressEvent) -> None:
        raise TimeoutError("progress unavailable")

    with pytest.raises(TimeoutError, match="progress unavailable"):
        asyncio.run(service.run_sellers_scrape([1], on_progress=timeout))
    latest = runs.get_latest_run()
    assert latest is not None and latest.status is ScrapeRunStatus.FAILED


def test_rmthub_fetch_errors_and_cancel_offload_finish_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    import threading

    t0 = datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc)

    class _ErrorQueueSource:
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        async def fetch_top_sellers(
            self,
            *,
            target_count: int | None = None,
            pages: Sequence[int] | None = None,
            proxies: Sequence[str] = (),
            preferred_proxies: Sequence[str] = (),
            allow_direct_fallback: bool = False,
        ) -> RmtHubFetchResult:
            raise self._exc

    async def _run_case(name: str, exc: BaseException, expected_status: ScrapeRunStatus) -> None:
        service, _, _, runs, _, _, _ = _build_service(
            tmp_path / name,
            scraper=_FakeScraper(lambda sid, _: _make_scraped(sid, collected_at=t0)),
            queue_source=_ErrorQueueSource(exc),  # type: ignore[arg-type]
            now_fn=lambda: t0,
        )
        loop_thread_id = threading.get_ident()
        finish_threads: list[int] = []
        orig_finish = runs.finish_run

        def _spy_finish(
            run_id: int,
            *,
            status: ScrapeRunStatus,
            finished_at_utc: datetime | None = None,
        ) -> object:
            finish_threads.append(threading.get_ident())
            return orig_finish(run_id, status=status, finished_at_utc=finished_at_utc)

        monkeypatch.setattr(runs, "finish_run", _spy_finish)
        with pytest.raises(type(exc)):
            await service.run_rmthub_queue_scrape(target_count=1, allow_direct_fallback=True)

        assert finish_threads, "finish_run must be invoked on error/cancel"
        assert all(tid != loop_thread_id for tid in finish_threads), "finish_run must run off the event loop"
        latest = runs.get_latest_run()
        assert latest is not None and latest.status is expected_status

    asyncio.run(_run_case("boom", RuntimeError("rmthub down"), ScrapeRunStatus.FAILED))
    asyncio.run(_run_case("cancel", asyncio.CancelledError(), ScrapeRunStatus.INTERRUPTED))

    # Cleanup error inside _safe_finish_run is logged without masking the original exception
    service_c, _, _, runs_c, _, _, _ = _build_service(
        tmp_path / "cleanup_err",
        scraper=_FakeScraper(lambda sid, _: _make_scraped(sid, collected_at=t0)),
        queue_source=_ErrorQueueSource(RuntimeError("primary failure")),  # type: ignore[arg-type]
        now_fn=lambda: t0,
    )

    def _broken_finish(
        run_id: int,
        *,
        status: ScrapeRunStatus,
        finished_at_utc: datetime | None = None,
    ) -> object:
        raise OSError("disk full")

    monkeypatch.setattr(runs_c, "finish_run", _broken_finish)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="primary failure"):
            asyncio.run(service_c.run_rmthub_queue_scrape(target_count=1, allow_direct_fallback=True))
    assert any("Failed to finalize scrape run" in rec.message for rec in caplog.records)


def test_scrape_service_validation_fail_closed_and_single_seller_none(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    service, settings, db, runs, _, proxies_repo, _ = _build_service(
        tmp_path,
        scraper=_FakeScraper(lambda sid, _: None),
        now_fn=lambda: t0,
    )
    db.init_schema()
    settings.proxies_file.parent.mkdir(parents=True, exist_ok=True)
    settings.proxies_file.write_text("http://10.0.0.1:8080\n", encoding="utf-8")

    # Parameter validation branches
    with pytest.raises(ValueError, match="seller_id"):
        asyncio.run(service.scrape_single_seller(0))
    with pytest.raises(ValueError, match="max_concurrency"):
        asyncio.run(service.run_sellers_scrape([1], max_concurrency=0))
    with pytest.raises(ValueError, match="max_reviews"):
        asyncio.run(service.run_sellers_scrape([1], max_reviews=False))
    with pytest.raises(ValueError, match="max_snapshot_age_seconds"):
        asyncio.run(service.run_sellers_scrape([1], max_snapshot_age_seconds=float("nan")))
    with pytest.raises(ValueError, match="target_count"):
        asyncio.run(service.run_rmthub_queue_scrape(target_count=0))
    with pytest.raises(ValueError, match="does not exist"):
        asyncio.run(service.run_rmthub_queue_scrape(retry_run_id=999))
    with pytest.raises(ValueError, match="does not exist"):
        asyncio.run(service.execute_run(999))

    # Empty seller_ids completes cleanly with 0 parsed
    empty_res = asyncio.run(service.run_sellers_scrape([]))
    assert empty_res.parsed_count == 0

    # single seller returning None records failure on proxy_health
    assert asyncio.run(service.scrape_single_seller(777, proxy="http://10.0.0.1:8080")) is None
    records = proxies_repo.list_healthy(ProxyScope.FUNPAY)
    assert len(records) == 1
    assert records[0].fail_count == 1
    assert records[0].last_error == "Scrape returned None"

    # Ban proxy for both scopes and verify fail-closed errors
    for scope in (ProxyScope.FUNPAY, ProxyScope.RMTHUB):
        proxies_repo.upsert_result(
            proxy_url="http://10.0.0.1:8080",
            scope=scope,
            latency_ms=None,
            succeeded=False,
            banned=True,
            checked_at_utc=t0,
        )
    with pytest.raises(RuntimeError, match="fail-closed"):
        asyncio.run(service.scrape_single_seller(777, allow_direct_fallback=False))
    with pytest.raises(RuntimeError, match="fail-closed"):
        asyncio.run(service.run_rmthub_queue_scrape(target_count=1, allow_direct_fallback=False))
    latest = runs.get_latest_run()
    assert latest is not None and latest.status is ScrapeRunStatus.FAILED
