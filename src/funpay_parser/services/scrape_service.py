"""Orchestration service for proxy calibration, single-seller scrapes, and SQLite-backed runs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
import math
import threading
from typing import TypeVar

from funpay_parser.collectors.funpay import ScraperNotFoundError
from funpay_parser.collectors.protocols import (
    ProfileScraper,
    ProxyPingResult,
    ProxyRanker,
    QueueSource,
)
from funpay_parser.collectors.proxies import load_proxies_file
from funpay_parser.config import Settings
from funpay_parser.domain.models import (
    ProxyScope,
    RunItemStatus,
    ScrapedSeller,
    ScrapeRunResult,
    ScrapeRunStatus,
    SnapshotStatus,
)
from funpay_parser.domain.time_utils import ensure_utc, utc_now
from funpay_parser.logging import logger, sanitize_proxy_secrets
from funpay_parser.storage.db import Database
from funpay_parser.storage.locks import interprocess_file_lock
from funpay_parser.storage.repositories import (
    ProxyHealthRepository,
    RunsRepository,
    SellersRepository,
)

_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class ScrapeProgressEvent:
    """Progress notification emitted as sellers finish inside an orchestrated run."""

    run_id: int
    seller_id: int
    status: RunItemStatus
    completed_so_far: int
    total_items: int
    reused: bool = False
    reviews_collected: int = 0


def _map_snapshot_to_item_status(status: SnapshotStatus) -> RunItemStatus:
    if status is SnapshotStatus.SUCCESS:
        return RunItemStatus.COMPLETED
    if status is SnapshotStatus.PARTIAL:
        return RunItemStatus.PARTIAL
    if status is SnapshotStatus.LIMITED:
        return RunItemStatus.LIMITED
    return RunItemStatus.FAILED


def _compute_final_run_status(
    *,
    total_items: int,
    completed_count: int,
    partial_count: int,
    limited_count: int,
    not_found_count: int,
    failed_count: int,
    has_failed_pages: bool,
) -> ScrapeRunStatus:
    if total_items == 0:
        return ScrapeRunStatus.FAILED if has_failed_pages else ScrapeRunStatus.COMPLETED
    if completed_count == total_items and not has_failed_pages:
        return ScrapeRunStatus.COMPLETED
    if completed_count + partial_count + limited_count + not_found_count > 0:
        return ScrapeRunStatus.PARTIAL
    if failed_count > 0 or has_failed_pages:
        return ScrapeRunStatus.FAILED
    return ScrapeRunStatus.COMPLETED


@dataclass(slots=True)
class _RunExecutionContext:
    """Mutable per-run synchronization, progress, and cancellation state."""

    run_id: int
    total_items: int
    max_reviews: int | None
    max_snapshot_age_seconds: float | None
    on_progress: Callable[[ScrapeProgressEvent], None] | None
    completed_so_far: int = 0
    new_reviews_total: int = 0
    progress_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    db_op_lock: threading.Lock = field(default_factory=threading.Lock)

    async def run_db_op(self, fn: Callable[[], _T]) -> tuple[bool, _T | None]:
        """Execute fn under db_op_lock, skipping execution once cancelled."""
        def _guarded() -> tuple[bool, _T | None]:
            with self.db_op_lock:
                if self.cancel_event.is_set():
                    return False, None
                return True, fn()

        return await asyncio.to_thread(_guarded)

    async def emit(
        self,
        seller_id: int,
        status: RunItemStatus,
        *,
        reused: bool = False,
        reviews_collected: int = 0,
    ) -> None:
        """Advance counters safely and dispatch an optional progress event."""
        async with self.progress_lock:
            self.completed_so_far += 1
            self.new_reviews_total += reviews_collected
            snapshot_completed = self.completed_so_far
        if self.on_progress is not None:
            self.on_progress(
                ScrapeProgressEvent(
                    run_id=self.run_id,
                    seller_id=seller_id,
                    status=status,
                    completed_so_far=snapshot_completed,
                    total_items=self.total_items,
                    reused=reused,
                    reviews_collected=reviews_collected,
                )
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
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._runs_repo = runs_repo
        self._sellers_repo = sellers_repo
        self._proxies_repo = proxies_repo
        self._scraper = scraper
        self._queue_source = queue_source
        self._proxy_ranker = proxy_ranker
        self._now: Callable[[], datetime] = utc_now if now_fn is None else now_fn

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
    ) -> None:
        self._resolve_concurrency(max_concurrency)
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

    @contextmanager
    def _acquire_run_lock(self, run_id: int) -> Iterator[None]:
        lock_path = self._settings.data_dir / ".locks" / f"run_{run_id}.lock"
        try:
            with interprocess_file_lock(lock_path, timeout=0.0):
                yield
        except TimeoutError as exc:
            raise RuntimeError(f"Запуск #{run_id} уже выполняется другим исполнителем") from exc

    async def calibrate_proxies(
        self,
        *,
        proxies: Sequence[str] | None = None,
        timeout_s: float = 10.0,
    ) -> list[ProxyPingResult]:
        """Measure proxy latency against FunPay and persist results into SQLite proxy_health."""
        await asyncio.to_thread(self._db.init_schema)
        proxy_list = (
            list(proxies)
            if proxies is not None
            else await asyncio.to_thread(load_proxies_file, self._settings.proxies_file)
        )
        if not proxy_list:
            return []

        results = await self._proxy_ranker.rank_proxies(proxy_list, timeout_s=timeout_s)
        checked_at = ensure_utc(self._now())

        def _persist() -> None:
            for item in results:
                self._proxies_repo.upsert_result(
                    proxy_url=item.proxy_url,
                    scope=ProxyScope.FUNPAY,
                    latency_ms=item.latency_ms if item.succeeded else None,
                    succeeded=item.succeeded,
                    banned=False,
                    error_text=item.error_text,
                    checked_at_utc=checked_at,
                )

        await asyncio.to_thread(_persist)
        return results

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
            slots = await asyncio.to_thread(self._resolve_funpay_proxy_slots)
            if slots:
                chosen_proxy = slots[0]
            else:
                configured = await asyncio.to_thread(load_proxies_file, self._settings.proxies_file)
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
        self._validate_scrape_params(
            max_reviews=max_reviews,
            max_snapshot_age_seconds=max_snapshot_age_seconds,
            target_count=target_count if retry_run_id is None else None,
            max_concurrency=max_concurrency,
        )

        await asyncio.to_thread(self._db.init_schema)
        all_proxies = await asyncio.to_thread(load_proxies_file, self._settings.proxies_file)

        banned_rmt = await asyncio.to_thread(self._proxies_repo.list_banned, ProxyScope.RMTHUB)
        healthy_rmt_records = await asyncio.to_thread(
            self._proxies_repo.list_healthy,
            ProxyScope.RMTHUB,
            allowed_proxies=all_proxies,
        )
        rmt_pool = [p for p in all_proxies if p not in banned_rmt]
        preferred_rmt = [r.proxy_url for r in healthy_rmt_records if r.proxy_url in rmt_pool]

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

        with self._acquire_run_lock(run_id):
            pages_to_retry: list[int] | None = None
            existing_item_ids: set[int] = set()
            remaining_cap: int | None = effective_target if effective_target > 0 else None

            if retry_run_id is not None:
                now_ts = ensure_utc(self._now())
                await asyncio.to_thread(self._runs_repo.mark_run_running, run_id)
                await asyncio.to_thread(self._runs_repo.requeue_in_progress, run_id, updated_at_utc=now_ts)
                await asyncio.to_thread(self._runs_repo.requeue_failed_items, run_id, updated_at_utc=now_ts)
                existing_items = await asyncio.to_thread(self._runs_repo.list_items, run_id)
                existing_item_ids = {item.seller_id for item in existing_items}
                if remaining_cap is not None:
                    remaining_cap = max(0, remaining_cap - len(existing_item_ids))
                failed_pages = await asyncio.to_thread(self._runs_repo.list_failed_pages, run_id)
                if failed_pages:
                    pages_to_retry = [fp.page_number for fp in failed_pages]
                    should_fetch_rmthub = True
                elif not existing_items and run_record.source == "rmthub" and run_record.target_count > 0:
                    should_fetch_rmthub = True
                else:
                    should_fetch_rmthub = False
            else:
                should_fetch_rmthub = True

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

            return await self._execute_run_locked(
                run_id,
                max_reviews=max_reviews,
                max_snapshot_age_seconds=max_snapshot_age_seconds,
                allow_direct_fallback=allow_direct_fallback or not bool(all_proxies),
                max_concurrency=max_concurrency,
                on_progress=on_progress,
            )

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
            self._runs_repo.finish_run(
                run_id,
                status=ScrapeRunStatus.INTERRUPTED,
                finished_at_utc=ensure_utc(self._now()),
            )
            raise
        except Exception:
            self._runs_repo.finish_run(
                run_id,
                status=ScrapeRunStatus.FAILED,
                finished_at_utc=ensure_utc(self._now()),
            )
            raise

        checked_at = ensure_utc(self._now())

        def _record_rmt_results() -> None:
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
                self._runs_repo.save_failed_pages(
                    run_id,
                    fetch_res.failed_pages,
                    updated_at_utc=checked_at,
                )
            if fetch_res.sellers:
                candidates = [
                    (sid, rev_cnt)
                    for sid, rev_cnt in fetch_res.sellers
                    if sid not in existing_item_ids
                ]
                if remaining_cap is not None:
                    candidates = candidates[:remaining_cap]
                if candidates:
                    self._runs_repo.enqueue_sellers(
                        run_id,
                        candidates,
                        updated_at_utc=checked_at,
                    )

        await asyncio.to_thread(_record_rmt_results)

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

    def _resolve_funpay_proxy_slots(self) -> list[str]:
        all_proxies = load_proxies_file(self._settings.proxies_file)
        if not all_proxies:
            return []
        banned = self._proxies_repo.list_banned(ProxyScope.FUNPAY)
        healthy_records = self._proxies_repo.list_healthy(
            ProxyScope.FUNPAY,
            allowed_proxies=all_proxies,
        )
        healthy_urls = [
            rec.proxy_url
            for rec in healthy_records
            if rec.proxy_url not in banned and rec.fail_count == 0
        ]
        degraded_urls = [
            rec.proxy_url
            for rec in healthy_records
            if rec.proxy_url not in banned and rec.fail_count > 0
        ]
        known_set = set(healthy_urls) | set(degraded_urls)
        untested = [p for p in all_proxies if p not in banned and p not in known_set]
        preferred = [*healthy_urls, *untested]
        return preferred if preferred else degraded_urls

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
        self._validate_scrape_params(
            max_reviews=max_reviews,
            max_snapshot_age_seconds=max_snapshot_age_seconds,
            max_concurrency=max_concurrency,
        )
        await asyncio.to_thread(self._db.init_schema)
        run = await asyncio.to_thread(self._runs_repo.get_run, run_id)
        if run is None:
            raise ValueError(f"Scrape run {run_id} does not exist")

        with self._acquire_run_lock(run_id):
            return await self._execute_run_locked(
                run_id,
                max_reviews=max_reviews,
                max_snapshot_age_seconds=max_snapshot_age_seconds,
                allow_direct_fallback=allow_direct_fallback,
                max_concurrency=max_concurrency,
                on_progress=on_progress,
            )

    async def _resolve_worker_proxies(
        self,
        run_id: int,
        *,
        eff_concurrency: int,
        allow_direct_fallback: bool,
    ) -> list[str | None]:
        configured_proxies = await asyncio.to_thread(load_proxies_file, self._settings.proxies_file)
        proxy_slots = await asyncio.to_thread(self._resolve_funpay_proxy_slots)
        if proxy_slots:
            return [p for p in proxy_slots[:eff_concurrency]]
        if configured_proxies and not allow_direct_fallback:
            await asyncio.to_thread(
                self._runs_repo.finish_run,
                run_id,
                status=ScrapeRunStatus.FAILED,
                finished_at_utc=ensure_utc(self._now()),
            )
            raise RuntimeError("Нет доступных прокси для FunPay (fail-closed)")
        return [None]

    async def _try_reuse_fresh_snapshot(
        self,
        ctx: _RunExecutionContext,
        seller_id: int,
    ) -> tuple[bool, bool]:
        if ctx.max_snapshot_age_seconds is None:
            return True, False
        ok_fresh, fresh_snap_id = await ctx.run_db_op(
            partial(
                self._sellers_repo.get_latest_complete_snapshot_id,
                seller_id,
                max_age_seconds=ctx.max_snapshot_age_seconds,
                now_utc=ensure_utc(self._now()),
            )
        )
        if not ok_fresh:
            return False, False
        if fresh_snap_id is None:
            return True, False
        ok_mark, _ = await ctx.run_db_op(
            partial(
                self._runs_repo.mark_item_result,
                ctx.run_id,
                seller_id,
                status=RunItemStatus.COMPLETED,
                raw_snapshot_id=fresh_snap_id,
                reused_snapshot=True,
                updated_at_utc=ensure_utc(self._now()),
            )
        )
        if not ok_mark:
            return False, False
        await ctx.emit(
            seller_id,
            RunItemStatus.COMPLETED,
            reused=True,
            reviews_collected=0,
        )
        return True, True

    async def _mark_proxy_outcome(
        self,
        ctx: _RunExecutionContext,
        *,
        worker_proxy: str | None,
        succeeded: bool,
        error_text: str | None = None,
        checked_at: datetime | None = None,
    ) -> bool:
        if worker_proxy is None:
            return True
        ok, _ = await ctx.run_db_op(
            partial(
                self._proxies_repo.upsert_result,
                proxy_url=worker_proxy,
                scope=ProxyScope.FUNPAY,
                latency_ms=None,
                succeeded=succeeded,
                error_text=error_text,
                checked_at_utc=checked_at if checked_at is not None else ensure_utc(self._now()),
            )
        )
        return ok

    async def _mark_item_failed(
        self,
        ctx: _RunExecutionContext,
        seller_id: int,
        *,
        error_text: str,
        status: RunItemStatus = RunItemStatus.FAILED,
    ) -> bool:
        ok_mark, _ = await ctx.run_db_op(
            partial(
                self._runs_repo.mark_item_result,
                ctx.run_id,
                seller_id,
                status=status,
                error_text=error_text,
                updated_at_utc=ensure_utc(self._now()),
            )
        )
        if not ok_mark:
            return False
        await ctx.emit(seller_id, status)
        return True

    async def _process_claimed_item(
        self,
        ctx: _RunExecutionContext,
        seller_id: int,
        worker_proxy: str | None,
    ) -> bool:
        keep_running, reused = await self._try_reuse_fresh_snapshot(ctx, seller_id)
        if not keep_running:
            return False
        if reused:
            return True

        try:
            scraped = await self._scraper.scrape_seller(
                seller_id,
                proxy=worker_proxy,
                max_reviews=ctx.max_reviews,
                raise_not_found=True,
            )
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except ScraperNotFoundError as exc:
            return await self._mark_item_failed(
                ctx,
                seller_id,
                status=RunItemStatus.NOT_FOUND,
                error_text=str(exc),
            )
        except Exception as exc:
            safe_err = sanitize_proxy_secrets(str(exc), worker_proxy)
            await self._mark_proxy_outcome(ctx, worker_proxy=worker_proxy, succeeded=False, error_text=safe_err)
            return await self._mark_item_failed(ctx, seller_id, error_text=safe_err)

        if scraped is None or scraped.status is SnapshotStatus.FAILED:
            await self._mark_proxy_outcome(
                ctx,
                worker_proxy=worker_proxy,
                succeeded=False,
                error_text="Scrape failed",
            )
            return await self._mark_item_failed(ctx, seller_id, error_text="Не удалось собрать профиль")

        now_ts = ensure_utc(self._now())
        try:
            ok_save, snap_id = await ctx.run_db_op(
                partial(
                    self._sellers_repo.save_scraped_seller,
                    scraped,
                    ingested_at_utc=now_ts,
                )
            )
            if not ok_save or snap_id is None:
                return False
            item_status = _map_snapshot_to_item_status(scraped.status)
            ok_mark, _ = await ctx.run_db_op(
                partial(
                    self._runs_repo.mark_item_result,
                    ctx.run_id,
                    seller_id,
                    status=item_status,
                    raw_snapshot_id=snap_id,
                    reused_snapshot=False,
                    updated_at_utc=now_ts,
                )
            )
            if not ok_mark:
                return False
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            safe_err = sanitize_proxy_secrets(str(exc), worker_proxy)
            logger.warning(f"[Запуск #{ctx.run_id}] Ошибка сохранения продавца #{seller_id}: {safe_err}")
            return await self._mark_item_failed(ctx, seller_id, error_text=safe_err)

        if not await self._mark_proxy_outcome(
            ctx,
            worker_proxy=worker_proxy,
            succeeded=True,
            checked_at=now_ts,
        ):
            return False
        await ctx.emit(
            seller_id,
            item_status,
            reused=False,
            reviews_collected=scraped.total_reviews,
        )
        return True

    async def _abort_run(
        self,
        ctx: _RunExecutionContext,
        workers: Sequence[asyncio.Task[None]],
        *,
        status: ScrapeRunStatus,
        log_message: str,
    ) -> None:
        ctx.cancel_event.set()
        for task in workers:
            if not task.done():
                task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        # Drain any single in-flight DB thread call inside db_op_lock before resetting status.
        try:
            with ctx.db_op_lock:
                now_ts = ensure_utc(self._now())
                self._runs_repo.requeue_in_progress(ctx.run_id, updated_at_utc=now_ts)
                self._runs_repo.finish_run(
                    ctx.run_id,
                    status=status,
                    finished_at_utc=now_ts,
                )
        except Exception as cleanup_exc:
            logger.error(
                f"Не удалось завершить аварийную очистку запуска #{ctx.run_id}: {cleanup_exc}"
            )
        logger.warning(log_message)

    async def _finalize_run(self, ctx: _RunExecutionContext) -> ScrapeRunResult:
        final_items = await asyncio.to_thread(self._runs_repo.list_items, ctx.run_id)
        failed_pages = await asyncio.to_thread(self._runs_repo.list_failed_pages, ctx.run_id)

        parsed_count = sum(
            1 for it in final_items if it.status is RunItemStatus.COMPLETED and not it.reused_snapshot
        )
        reused_count = sum(1 for it in final_items if it.reused_snapshot)
        completed_total = sum(1 for it in final_items if it.status is RunItemStatus.COMPLETED)
        partial_count = sum(1 for it in final_items if it.status is RunItemStatus.PARTIAL)
        limited_count = sum(1 for it in final_items if it.status is RunItemStatus.LIMITED)
        not_found_count = sum(1 for it in final_items if it.status is RunItemStatus.NOT_FOUND)
        failed_count = sum(1 for it in final_items if it.status is RunItemStatus.FAILED)

        final_status = _compute_final_run_status(
            total_items=len(final_items),
            completed_count=completed_total,
            partial_count=partial_count,
            limited_count=limited_count,
            not_found_count=not_found_count,
            failed_count=failed_count,
            has_failed_pages=bool(failed_pages),
        )
        finished_run = await asyncio.to_thread(
            self._runs_repo.finish_run,
            ctx.run_id,
            status=final_status,
            finished_at_utc=ensure_utc(self._now()),
        )
        finished_at = finished_run.finished_at_utc or ensure_utc(self._now())

        return ScrapeRunResult(
            run_id=ctx.run_id,
            status=finished_run.status,
            parsed_count=parsed_count,
            partial_count=partial_count,
            limited_count=limited_count,
            not_found_count=not_found_count,
            failed_count=failed_count,
            reused_count=reused_count,
            new_reviews_total=ctx.new_reviews_total,
            started_at_utc=finished_run.started_at_utc,
            finished_at_utc=finished_at,
        )

    async def _execute_run_locked(
        self,
        run_id: int,
        *,
        max_reviews: int | None = None,
        max_snapshot_age_seconds: float | None = None,
        allow_direct_fallback: bool = True,
        max_concurrency: int | None = None,
        on_progress: Callable[[ScrapeProgressEvent], None] | None = None,
    ) -> ScrapeRunResult:
        eff_concurrency = self._resolve_concurrency(max_concurrency)
        await asyncio.to_thread(self._runs_repo.mark_run_running, run_id)

        ctx: _RunExecutionContext | None = None
        workers: list[asyncio.Task[None]] = []

        async def _worker(worker_proxy: str | None) -> None:
            assert ctx is not None
            while not ctx.cancel_event.is_set():
                ok_claim, claimed = await ctx.run_db_op(
                    lambda: self._runs_repo.claim_pending_items(
                        run_id,
                        limit=1,
                        updated_at_utc=ensure_utc(self._now()),
                    )
                )
                if not ok_claim or not claimed:
                    return
                if not await self._process_claimed_item(ctx, claimed[0].seller_id, worker_proxy):
                    return

        try:
            await asyncio.to_thread(self._runs_repo.requeue_in_progress, run_id)
            all_items = await asyncio.to_thread(self._runs_repo.list_items, run_id)
            worker_proxies = await self._resolve_worker_proxies(
                run_id,
                eff_concurrency=eff_concurrency,
                allow_direct_fallback=allow_direct_fallback,
            )
            ctx = _RunExecutionContext(
                run_id=run_id,
                total_items=len(all_items),
                max_reviews=max_reviews,
                max_snapshot_age_seconds=max_snapshot_age_seconds,
                on_progress=on_progress,
                completed_so_far=sum(1 for it in all_items if it.status is not RunItemStatus.PENDING),
            )
            workers = [asyncio.create_task(_worker(p)) for p in worker_proxies]
            await asyncio.gather(*workers)
            return await self._finalize_run(ctx)
        except (asyncio.CancelledError, KeyboardInterrupt):
            if ctx is not None:
                await self._abort_run(
                    ctx,
                    workers,
                    status=ScrapeRunStatus.INTERRUPTED,
                    log_message=f"Запуск #{run_id} прерван пользователем; прогресс сохранён в SQLite.",
                )
            else:
                try:
                    self._runs_repo.finish_run(
                        run_id,
                        status=ScrapeRunStatus.INTERRUPTED,
                        finished_at_utc=ensure_utc(self._now()),
                    )
                except Exception as cleanup_exc:
                    logger.error(f"Не удалось завершить аварийную очистку запуска #{run_id}: {cleanup_exc}")
            raise
        except Exception as exc:
            if ctx is not None:
                await self._abort_run(
                    ctx,
                    workers,
                    status=ScrapeRunStatus.FAILED,
                    log_message=f"Запуск #{run_id} аварийно остановлен из-за ошибки: {sanitize_proxy_secrets(str(exc))}",
                )
            else:
                try:
                    await asyncio.to_thread(
                        self._runs_repo.finish_run,
                        run_id,
                        status=ScrapeRunStatus.FAILED,
                        finished_at_utc=ensure_utc(self._now()),
                    )
                except Exception as cleanup_exc:
                    logger.error(f"Не удалось завершить аварийную очистку запуска #{run_id}: {cleanup_exc}")
            raise


__all__ = ["ScrapeProgressEvent", "ScrapeService"]
