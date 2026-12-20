"""Execution context, progress events, and status mapping for RunExecutor."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeVar

from funpay_parser.domain.models import RunItemStatus, ScrapeRunStatus, SnapshotStatus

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


def map_snapshot_to_item_status(status: SnapshotStatus) -> RunItemStatus:
    """Map collector SnapshotStatus onto persisted RunItemStatus."""
    if status is SnapshotStatus.SUCCESS:
        return RunItemStatus.COMPLETED
    if status is SnapshotStatus.PARTIAL:
        return RunItemStatus.PARTIAL
    if status is SnapshotStatus.LIMITED:
        return RunItemStatus.LIMITED
    return RunItemStatus.FAILED


def compute_final_run_status(
    *,
    total_items: int,
    completed_count: int,
    partial_count: int,
    limited_count: int,
    not_found_count: int,
    failed_count: int,
    has_failed_pages: bool,
) -> ScrapeRunStatus:
    """Compute final ScrapeRunStatus from terminal item counts and queue failures."""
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
class RunExecutionContext:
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


__all__ = [
    "RunExecutionContext",
    "ScrapeProgressEvent",
    "compute_final_run_status",
    "map_snapshot_to_item_status",
]
