"""Orchestration service for single-seller scrapes and SQLite-backed queue runs."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime

from funpay_parser.collectors.protocols import (
    ProfileScraper,
    ProxyPingResult,
    ProxyRanker,
    QueueSource,
    RmtHubFetchResult,
)
from funpay_parser.config import Settings
from funpay_parser.domain.models import (
    ProxyScope,
    ScrapedSeller,
    ScrapeRun,
    ScrapeRunResult,
    ScrapeRunStatus,
    SnapshotStatus,
)
from funpay_parser.domain.time_utils import ensure_utc, utc_now
from funpay_parser.logging import logger
from funpay_parser.services._run_executor import RunExecutor, ScrapeProgressEvent
from funpay_parser.services.proxy_service import ProxyService
from funpay_parser.storage.db import Database
from funpay_parser.storage.repositories import (
    ProxyHealthRepository,
    RunsRepository,
    SellersRepository,
)


class ScrapeService:
    """SQLite-first scraping orchestrator wiring Protocol collectors and repositories."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        runs_repo: RunsRepository,
        sellers_repo: SellersRepository,
        proxies_repo: ProxyHealthRepository,
        scraper: ProfileScraper,
        queue_source: QueueSource,
        proxy_ranker: ProxyRanker,
        proxy_service: ProxyService | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._runs_repo = runs_repo
        self._sellers_repo = sellers_repo
        self._proxies_repo = proxies_repo
        self._scraper = scraper
        self._queue_source = queue_source
        self._now: Callable[[], datetime] = utc_now if now_fn is None else now_fn
        self._proxy_service = (
            proxy_service
            if proxy_service is not None
            else ProxyService(
                settings=settings,
                db=db,
                proxies_repo=proxies_repo,
                proxy_ranker=proxy_ranker,
                now_fn=self._now,
            )
        )
        self._executor = RunExecutor(
            settings=settings,
            runs_repo=runs_repo,
            sellers_repo=sellers_repo,
            proxies_repo=proxies_repo,
            proxy_service=self._proxy_service,
            scraper=scraper,
            now_fn=self._now,
        )

    def get_latest_run(self) -> ScrapeRun | None:
        """Return the most recent persisted scrape run record."""
        return self._runs_repo.get_latest_run()

    def _resolve_concurrency(self, max_concurrency: int | None) -> int:
        eff = max_concurrency if max_concurrency is not None else self._settings.max_concurrency
        if isinstance(eff, bool) or eff < 1:
            raise ValueError(f"max_concurrency must be >= 1, got {eff}")
        return int(eff)

    def _validate_scrape_params(
        self,
        *,
        max_reviews: int | None = None,
        max_snapshot_age_seconds: float | None = None,
        target_count: int | None = None,
        max_concurrency: int | None = None,
    ) -> int:
        eff_concurrency = self._resolve_concurrency(max_concurrency)
        if max_reviews is not None and (isinstance(max_reviews, bool) or max_reviews < 1):
            raise ValueError(f"max_reviews must be >= 1, got {max_reviews}")
        if max_snapshot_age_seconds is not None and (
            isinstance(max_snapshot_age_seconds, bool)
            or not math.isfinite(max_snapshot_age_seconds)
            or max_snapshot_age_seconds < 0
        ):
            raise ValueError(
                f"max_snapshot_age_seconds must be finite and >= 0, got {max_snapshot_age_seconds}"
            )
        if target_count is not None and (isinstance(target_count, bool) or target_count < 1):
            raise ValueError(f"target_count must be >= 1, got {target_count}")
        return eff_concurrency

    def _resolve_funpay_proxy_slots(self) -> list[str]:
        return self._proxy_service.resolve_funpay_slots()

    async def calibrate_proxies(
        self,
        *,
        proxies: Sequence[str] | None = None,
        timeout_s: float = 10.0,
    ) -> list[ProxyPingResult]:
        """Measure proxy latency against FunPay and persist results into SQLite proxy_health."""
        return await self._proxy_service.calibrate_proxies(proxies=proxies, timeout_s=timeout_s)

    async def scrape_single_seller(
        self,
        seller_id: int,
        *,
        max_reviews: int | None = None,
        proxy: str | None = None,
        allow_direct_fallback: bool = True,
    ) -> ScrapedSeller | None:
        """Scrape a single seller profile/reviews and commit directly to SQLite."""
        if seller_id <= 0:
            raise ValueError(f"seller_id must be positive, got {seller_id}")
        self._validate_scrape_params(max_reviews=max_reviews)
        await asyncio.to_thread(self._db.init_schema)

        chosen_proxy = proxy
        if chosen_proxy is None:
            slots = await asyncio.to_thread(self._proxy_service.resolve_funpay_slots)
            if slots:
                chosen_proxy = slots[0]
            else:
                configured = await asyncio.to_thread(self._proxy_service.load_configured_proxies)
                if configured and not allow_direct_fallback:
                    raise RuntimeError("Все настроенные прокси для FunPay заблокированы (fail-closed)")

        scraped = await self._scraper.scrape_seller(
            seller_id,
            proxy=chosen_proxy,
            max_reviews=max_reviews,
            raise_not_found=True,
        )
        if scraped is None:
            if chosen_proxy is not None:
                await asyncio.to_thread(
                    self._proxies_repo.upsert_result,
                    proxy_url=chosen_proxy,
                    scope=ProxyScope.FUNPAY,
                    latency_ms=None,
                    succeeded=False,
                    error_text="Scrape returned None",
                    checked_at_utc=ensure_utc(self._now()),
                )
            return None

        if scraped.status is not SnapshotStatus.FAILED:
            snapshot_id = await asyncio.to_thread(
                self._sellers_repo.save_scraped_seller,
                scraped,
                ingested_at_utc=ensure_utc(self._now()),
            )
            scraped = replace(scraped, snapshot_id=snapshot_id)
        if chosen_proxy is not None:
            await asyncio.to_thread(
                self._proxies_repo.upsert_result,
                proxy_url=chosen_proxy,
                scope=ProxyScope.FUNPAY,
                latency_ms=None,
                succeeded=True,
                checked_at_utc=ensure_utc(self._now()),
            )
        return scraped

    async def run_rmthub_queue_scrape(
        self,
        *,
        target_count: int = 200,
        max_reviews: int | None = None,
        max_snapshot_age_seconds: float | None = None,
        allow_direct_fallback: bool = False,
        retry_run_id: int | None = None,
        max_concurrency: int | None = None,
        on_progress: Callable[[ScrapeProgressEvent], None] | None = None,
    ) -> ScrapeRunResult:
        """Fetch top-seller queue from RMTHub (or resume a run) and scrape sellers into SQLite."""
        eff_concurrency = self._validate_scrape_params(
            max_reviews=max_reviews,
            max_snapshot_age_seconds=max_snapshot_age_seconds,
            target_count=target_count if retry_run_id is None else None,
            max_concurrency=max_concurrency,
        )
        await asyncio.to_thread(self._db.init_schema)
        all_proxies, rmt_pool, preferred_rmt = await asyncio.to_thread(
            self._proxy_service.resolve_rmthub_pool
        )

        if retry_run_id is not None:
            existing_run = await asyncio.to_thread(self._runs_repo.get_run, retry_run_id)
            if existing_run is None:
                raise ValueError(f"Scrape run {retry_run_id} does not exist")
            run_record = existing_run
        else:
            run_record = await asyncio.to_thread(
                self._runs_repo.create_run,
                source="rmthub",
                target_count=target_count,
                started_at_utc=ensure_utc(self._now()),
            )
        run_id = run_record.run_id
        effective_target = run_record.target_count

        with self._executor.acquire_run_lock(run_id):
            if retry_run_id is not None:
                should_fetch_rmthub, pages_to_retry, existing_item_ids, remaining_cap = (
                    await self._prepare_rmthub_retry_plan(run_record, effective_target)
                )
            else:
                should_fetch_rmthub = True
                pages_to_retry = None
                existing_item_ids = set()
                remaining_cap = effective_target if effective_target > 0 else None

            if should_fetch_rmthub:
                await self._fetch_and_enqueue_rmthub_queue(
                    run_id,
                    target_count=effective_target,
                    existing_item_ids=existing_item_ids,
                    pages_to_retry=pages_to_retry,
                    remaining_cap=remaining_cap,
                    rmt_pool=rmt_pool,
                    preferred_rmt=preferred_rmt,
                    allow_direct_fallback=allow_direct_fallback,
                    all_proxies=all_proxies,
                )

            return await self._executor.execute_run_locked(
                run_id,
                eff_concurrency=eff_concurrency,
                max_reviews=max_reviews,
                max_snapshot_age_seconds=max_snapshot_age_seconds,
                allow_direct_fallback=allow_direct_fallback or not bool(all_proxies),
                on_progress=on_progress,
            )

    async def _prepare_rmthub_retry_plan(
        self,
        run_record: ScrapeRun,
        effective_target: int,
    ) -> tuple[bool, list[int] | None, set[int], int | None]:
        run_id = run_record.run_id
        now_ts = ensure_utc(self._now())
        await asyncio.to_thread(self._runs_repo.mark_run_running, run_id)
        await asyncio.to_thread(self._runs_repo.requeue_in_progress, run_id, updated_at_utc=now_ts)
        await asyncio.to_thread(self._runs_repo.requeue_failed_items, run_id, updated_at_utc=now_ts)
        existing_items = await asyncio.to_thread(self._runs_repo.list_items, run_id)
        existing_item_ids = {item.seller_id for item in existing_items}
        remaining_cap: int | None = effective_target if effective_target > 0 else None
        if remaining_cap is not None:
            remaining_cap = max(0, remaining_cap - len(existing_item_ids))
        failed_pages = await asyncio.to_thread(self._runs_repo.list_failed_pages, run_id)
        if failed_pages:
            return True, [fp.page_number for fp in failed_pages], existing_item_ids, remaining_cap
        should_fetch = not existing_items and run_record.source == "rmthub" and run_record.target_count > 0
        return should_fetch, None, existing_item_ids, remaining_cap

    def _record_rmt_fetch_result(
        self,
        run_id: int,
        fetch_res: RmtHubFetchResult,
        *,
        pages_to_retry: list[int] | None,
        existing_item_ids: set[int],
        remaining_cap: int | None,
        checked_at: datetime,
    ) -> None:
        for outcome in fetch_res.proxy_outcomes:
            self._proxies_repo.upsert_result(
                proxy_url=outcome.proxy_url,
                scope=ProxyScope.RMTHUB,
                latency_ms=outcome.latency_ms,
                succeeded=outcome.succeeded,
                banned=outcome.banned,
                error_text=outcome.error_text,
                checked_at_utc=checked_at,
            )
        if pages_to_retry is not None:
            resolved_pages = [p for p in pages_to_retry if p not in fetch_res.failed_pages]
            if resolved_pages:
                self._runs_repo.clear_failed_pages(run_id, resolved_pages)
        if fetch_res.failed_pages:
            self._runs_repo.save_failed_pages(run_id, fetch_res.failed_pages, updated_at_utc=checked_at)
        if fetch_res.sellers:
            candidates = [
                (sid, rev_cnt) for sid, rev_cnt in fetch_res.sellers if sid not in existing_item_ids
            ]
            if remaining_cap is not None:
                candidates = candidates[:remaining_cap]
            if candidates:
                self._runs_repo.enqueue_sellers(run_id, candidates, updated_at_utc=checked_at)

    async def _safe_finish_run(self, run_id: int, *, status: ScrapeRunStatus) -> None:
        finished_at = ensure_utc(self._now())
        try:
            await asyncio.shield(
                asyncio.to_thread(
                    self._runs_repo.finish_run,
                    run_id,
                    status=status,
                    finished_at_utc=finished_at,
                )
            )
        except Exception as cleanup_exc:
            logger.error("Failed to finalize scrape run #%s as %s: %s", run_id, status.value, cleanup_exc)

    async def _fetch_and_enqueue_rmthub_queue(
        self,
        run_id: int,
        *,
        target_count: int,
        existing_item_ids: set[int],
        pages_to_retry: list[int] | None,
        remaining_cap: int | None,
        rmt_pool: list[str],
        preferred_rmt: list[str],
        allow_direct_fallback: bool,
        all_proxies: list[str],
    ) -> None:
        if all_proxies and not rmt_pool and not allow_direct_fallback:
            await asyncio.to_thread(
                self._runs_repo.finish_run,
                run_id,
                status=ScrapeRunStatus.FAILED,
                finished_at_utc=ensure_utc(self._now()),
            )
            raise RuntimeError(
                "Все прокси из proxies.txt заблокированы для RMTHub (fail-closed)."
            )

        try:
            fetch_res = await self._queue_source.fetch_top_sellers(
                target_count=None if pages_to_retry is not None else target_count,
                pages=pages_to_retry,
                proxies=rmt_pool,
                preferred_proxies=preferred_rmt,
                allow_direct_fallback=allow_direct_fallback,
            )
        except (asyncio.CancelledError, KeyboardInterrupt):
            await self._safe_finish_run(run_id, status=ScrapeRunStatus.INTERRUPTED)
            raise
        except Exception:
            await self._safe_finish_run(run_id, status=ScrapeRunStatus.FAILED)
            raise

        checked_at = ensure_utc(self._now())
        await asyncio.to_thread(
            self._record_rmt_fetch_result,
            run_id,
            fetch_res,
            pages_to_retry=pages_to_retry,
            existing_item_ids=existing_item_ids,
            remaining_cap=remaining_cap,
            checked_at=checked_at,
        )

    async def run_sellers_scrape(
        self,
        seller_ids: Sequence[int],
        *,
        source: str = "manual",
        max_reviews: int | None = None,
        max_snapshot_age_seconds: float | None = None,
        allow_direct_fallback: bool = True,
        max_concurrency: int | None = None,
        on_progress: Callable[[ScrapeProgressEvent], None] | None = None,
    ) -> ScrapeRunResult:
        """Create a SQLite scrape run for an explicit list of seller IDs and execute it."""
        self._validate_scrape_params(
            max_reviews=max_reviews,
            max_snapshot_age_seconds=max_snapshot_age_seconds,
            max_concurrency=max_concurrency,
        )
        await asyncio.to_thread(self._db.init_schema)
        unique_ids = list(dict.fromkeys(sid for sid in seller_ids if sid > 0))
        started = ensure_utc(self._now())
        run = await asyncio.to_thread(
            self._runs_repo.create_run,
            source=source,
            target_count=len(unique_ids),
            started_at_utc=started,
        )
        if unique_ids:
            await asyncio.to_thread(
                self._runs_repo.enqueue_sellers,
                run.run_id,
                [(sid, None) for sid in unique_ids],
                updated_at_utc=started,
            )
        return await self.execute_run(
            run.run_id,
            max_reviews=max_reviews,
            max_snapshot_age_seconds=max_snapshot_age_seconds,
            allow_direct_fallback=allow_direct_fallback,
            max_concurrency=max_concurrency,
            on_progress=on_progress,
        )

    async def execute_run(
        self,
        run_id: int,
        *,
        max_reviews: int | None = None,
        max_snapshot_age_seconds: float | None = None,
        allow_direct_fallback: bool = True,
        max_concurrency: int | None = None,
        on_progress: Callable[[ScrapeProgressEvent], None] | None = None,
    ) -> ScrapeRunResult:
        """Acquire exclusive run lock and execute all pending items for run_id."""
        eff_concurrency = self._validate_scrape_params(
            max_reviews=max_reviews,
            max_snapshot_age_seconds=max_snapshot_age_seconds,
            max_concurrency=max_concurrency,
        )
        await asyncio.to_thread(self._db.init_schema)
        run = await asyncio.to_thread(self._runs_repo.get_run, run_id)
        if run is None:
            raise ValueError(f"Scrape run {run_id} does not exist")

        with self._executor.acquire_run_lock(run_id):
            return await self._executor.execute_run_locked(
                run_id,
                eff_concurrency=eff_concurrency,
                max_reviews=max_reviews,
                max_snapshot_age_seconds=max_snapshot_age_seconds,
                allow_direct_fallback=allow_direct_fallback,
                on_progress=on_progress,
            )


__all__ = ["ScrapeProgressEvent", "ScrapeService"]
