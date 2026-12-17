"""Internal concurrent worker pool and abort/finalization executor for scrape runs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import threading
from typing import TypeVar

from funpay_parser.collectors.protocols import ProfileScraper
from funpay_parser.config import Settings
from funpay_parser.domain.errors import SellerNotFoundError
from funpay_parser.domain.models import (
    ProxyScope,
    RunItemStatus,
    ScrapeRunResult,
    ScrapeRunStatus,
    SnapshotStatus,
)
from funpay_parser.domain.time_utils import ensure_utc
from funpay_parser.logging import logger, sanitize_proxy_secrets
from funpay_parser.services.proxy_service import ProxyService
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


class RunExecutor:
    """Executes SQLite scrape_run_items across concurrent proxy workers."""

    def __init__(
        self,
        *,
        settings: Settings,
        runs_repo: RunsRepository,
        sellers_repo: SellersRepository,
        proxies_repo: ProxyHealthRepository,
        proxy_service: ProxyService,
        scraper: ProfileScraper,
        now_fn: Callable[[], datetime],
    ) -> None:
        self._settings = settings
        self._runs_repo = runs_repo
        self._sellers_repo = sellers_repo
        self._proxies_repo = proxies_repo
        self._proxy_service = proxy_service
        self._scraper = scraper
        self._now = now_fn

    @contextmanager
    def acquire_run_lock(self, run_id: int) -> Iterator[None]:
        """Acquire exclusive interprocess lock for a scrape run ID."""
        lock_path = self._settings.data_dir / ".locks" / f"run_{run_id}.lock"
        try:
            with interprocess_file_lock(lock_path, timeout=0.0):
                yield
        except TimeoutError as exc:
            raise RuntimeError(f"Запуск #{run_id} уже выполняется другим исполнителем") from exc

    async def _resolve_worker_proxies(
        self,
        run_id: int,
        *,
        eff_concurrency: int,
        allow_direct_fallback: bool,
    ) -> list[str | None]:
        configured_proxies = await asyncio.to_thread(self._proxy_service.load_configured_proxies)
        proxy_slots = await asyncio.to_thread(self._proxy_service.resolve_funpay_slots)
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
        except SellerNotFoundError as exc:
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
            logger.error(f"Не удалось завершить аварийную очистку запуска #{ctx.run_id}: {cleanup_exc}")
        logger.warning(log_message)

    async def _finish_run_after_early_abort(
        self,
        run_id: int,
        *,
        status: ScrapeRunStatus,
        in_thread: bool,
    ) -> None:
        try:
            finished_at = ensure_utc(self._now())
            if in_thread:
                await asyncio.to_thread(
                    self._runs_repo.finish_run,
                    run_id,
                    status=status,
                    finished_at_utc=finished_at,
                )
            else:
                self._runs_repo.finish_run(run_id, status=status, finished_at_utc=finished_at)
        except Exception as cleanup_exc:
            logger.error(f"Не удалось завершить аварийную очистку запуска #{run_id}: {cleanup_exc}")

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

    async def execute_run_locked(
        self,
        run_id: int,
        *,
        eff_concurrency: int,
        max_reviews: int | None = None,
        max_snapshot_age_seconds: float | None = None,
        allow_direct_fallback: bool = True,
        on_progress: Callable[[ScrapeProgressEvent], None] | None = None,
    ) -> ScrapeRunResult:
        """Execute all pending items for run_id under the caller's run lock."""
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
                await self._finish_run_after_early_abort(
                    run_id, status=ScrapeRunStatus.INTERRUPTED, in_thread=False
                )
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
                await self._finish_run_after_early_abort(
                    run_id, status=ScrapeRunStatus.FAILED, in_thread=True
                )
            raise


__all__ = ["RunExecutor", "ScrapeProgressEvent"]
