"""Pure async RMTHub top-sellers queue collector (no disk or DB I/O)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
import math
import random
import re
import time

from bs4 import BeautifulSoup

from funpay_parser.collectors.protocols import (
    ProxyOutcome,
    RmtHubFetchResult,
    SessionFactory,
)
from funpay_parser.collectors.proxies import (
    default_curl_session_factory,
    get_browser_for_proxy,
)
from funpay_parser.logging import logger, sanitize_proxy_secrets

_SELLER_HREF_RE = re.compile(r"^/ru/funpay/(\d+)$")
_CHIP_LABEL_RE = re.compile(r"MuiChip-label")


def parse_rmthub_page_html(html: str) -> list[tuple[int, int]]:
    """Extract `(seller_id, review_count)` pairs from an RMTHub leaderboard page."""
    soup = BeautifulSoup(html, "html.parser")
    links = soup.find_all("a", href=_SELLER_HREF_RE)
    sellers: list[tuple[int, int]] = []
    for anchor in links:
        href = anchor.get("href")
        if not isinstance(href, str):
            continue
        m_uid = _SELLER_HREF_RE.fullmatch(href.strip())
        if m_uid is None:
            continue
        seller_id = int(m_uid.group(1))
        if seller_id <= 0:
            continue

        chips = anchor.find_all("span", class_=_CHIP_LABEL_RE)
        review_count = 0
        if chips:
            val_str = chips[-1].text
            m_val = re.search(r"\d[\d\s\xa0]*", val_str)
            if m_val:
                val_clean = re.sub(r"[\s\xa0]+", "", m_val.group(0))
                if val_clean.isascii() and val_clean.isdigit():
                    review_count = int(val_clean)
        sellers.append((seller_id, review_count))
    return sellers


def _resolve_pages_to_load(target_count: int | None, pages: Sequence[int] | None) -> list[int]:
    if pages is not None:
        return [p for p in pages if p >= 1]
    effective_target = 200 if target_count is None else max(1, target_count)
    page_count = max(1, math.ceil(effective_target / 20))
    return list(range(1, page_count + 1))


def _merge_page_results(
    results_by_page: dict[int, list[tuple[int, int]]],
    *,
    cap_limit: int | None,
) -> tuple[tuple[int, int], ...]:
    merged: dict[int, int] = {}
    for page_num in sorted(results_by_page):
        for seller_id, count in results_by_page[page_num]:
            if seller_id in merged:
                merged[seller_id] = max(merged[seller_id], count)
                continue
            if cap_limit is not None and len(merged) >= cap_limit:
                return tuple(merged.items())
            merged[seller_id] = count
    return tuple(merged.items())


class _RmtProxyPool:
    """Async-safe proxy pool state tracking healthy, degraded, and banned proxies."""

    def __init__(
        self,
        *,
        proxies: Sequence[str],
        preferred_proxies: Sequence[str],
        allow_direct_fallback: bool,
        rng: random.Random,
    ) -> None:
        self._pool = list(dict.fromkeys(p for p in proxies if p))
        self._initial_size = len(self._pool)
        self._good_proxies = {p for p in preferred_proxies if p in self._pool}
        self._bad_proxies: set[str] = set()
        self._proxy_errors: dict[str, int] = {}
        self._outcomes: list[ProxyOutcome] = []
        self._lock = asyncio.Lock()
        self._rng = rng
        self.require_proxy = bool(self._pool and not allow_direct_fallback)

    @property
    def initial_size(self) -> int:
        return self._initial_size

    async def pick(self) -> str | None:
        """Select a proxy URL, preferring known good proxies."""
        async with self._lock:
            available_good = [
                p for p in self._good_proxies if p in self._pool and p not in self._bad_proxies
            ]
            if available_good:
                return self._rng.choice(available_good)
            available = [p for p in self._pool if p not in self._bad_proxies]
            if available:
                return self._rng.choice(available)
            return None

    async def record_good(self, proxy_url: str, latency_ms: float) -> None:
        """Record a successful proxy request."""
        async with self._lock:
            self._proxy_errors.pop(proxy_url, None)
            self._bad_proxies.discard(proxy_url)
            self._good_proxies.add(proxy_url)
            self._outcomes.append(
                ProxyOutcome(
                    proxy_url=proxy_url,
                    succeeded=True,
                    latency_ms=latency_ms,
                    banned=False,
                )
            )

    async def record_bad(self, proxy_url: str, *, permanent: bool, error_text: str) -> None:
        """Record a proxy failure and ban after threshold or HTTP 403."""
        async with self._lock:
            err_count = self._proxy_errors.get(proxy_url, 0) + 1
            self._proxy_errors[proxy_url] = err_count
            should_ban = permanent or err_count >= 3
            if should_ban:
                self._good_proxies.discard(proxy_url)
                self._bad_proxies.add(proxy_url)
                if proxy_url in self._pool:
                    self._pool.remove(proxy_url)
            self._outcomes.append(
                ProxyOutcome(
                    proxy_url=proxy_url,
                    succeeded=False,
                    latency_ms=None,
                    banned=should_ban,
                    error_text=error_text,
                )
            )

    def snapshot_outcomes(self) -> tuple[ProxyOutcome, ...]:
        """Return immutable tuple of recorded proxy outcomes."""
        return tuple(self._outcomes)


class RmtHubCollector:
    """Async RMTHub collector returning typed RmtHubFetchResult (implements QueueSource)."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
        max_workers: int = 15,
        timeout_s: float = 8.0,
        attempts_per_page: int = 3,
    ) -> None:
        self._session_factory: SessionFactory = (
            default_curl_session_factory if session_factory is None else session_factory
        )
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep if sleep_fn is None else sleep_fn
        self._rng = random.Random() if rng is None else rng
        self._max_workers = max(1, int(max_workers))
        self._timeout_s = float(timeout_s)
        self._attempts_per_page = max(1, int(attempts_per_page))

    async def _attempt_page_fetch(
        self,
        page: int,
        url: str,
        proxy_url: str | None,
        attempt: int,
        pool: _RmtProxyPool,
    ) -> tuple[list[tuple[int, int]] | None, str | None]:
        browser = get_browser_for_proxy(proxy_url) if proxy_url else "chrome120"
        started = time.monotonic()
        try:
            async with self._session_factory(
                proxy=proxy_url,
                impersonate=browser,
                timeout_s=self._timeout_s,
            ) as client:
                resp = await client.get(url)
                latency_ms = (time.monotonic() - started) * 1000.0
                if resp.status_code == 200:
                    parsed = parse_rmthub_page_html(resp.text)
                    if parsed:
                        if proxy_url:
                            await pool.record_good(proxy_url, latency_ms)
                        logger.info(f"Страница {page} RMTHub загружена (найдено {len(parsed)} продавцов)")
                        return parsed, None
                    err_msg = "200 OK без ссылок продавцов (капча/Cloudflare)"
                    permanent = False
                elif resp.status_code == 403:
                    err_msg = "HTTP 403 Forbidden"
                    permanent = True
                else:
                    err_msg = f"HTTP {resp.status_code}"
                    permanent = False

                logger.warning(f"Страница {page}: {err_msg} (попытка {attempt}/{self._attempts_per_page})")
                if proxy_url:
                    await pool.record_bad(proxy_url, permanent=permanent, error_text=err_msg)
                return None, err_msg
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            safe_err = sanitize_proxy_secrets(str(exc), proxy_url)
            if proxy_url:
                await pool.record_bad(proxy_url, permanent=False, error_text=safe_err)
            logger.debug(
                f"Ошибка при загрузке страницы {page} RMTHub (попытка {attempt}/{self._attempts_per_page}): {safe_err}"
            )
            return None, safe_err

    async def _fetch_single_page(
        self,
        page: int,
        pool: _RmtProxyPool,
    ) -> tuple[list[tuple[int, int]], str | None]:
        url = f"https://rmthub.com/ru/funpay?category=top_sellers&filter=all_time&page={page}"
        last_err = "Не удалось загрузить страницу RMTHub"

        for attempt in range(1, self._attempts_per_page + 1):
            proxy_url = await pool.pick()
            if pool.require_proxy and proxy_url is None:
                last_err = "Все прокси исчерпаны (fail-closed)"
                logger.error(f"Страница {page}: {last_err}")
                return [], last_err

            parsed, err = await self._attempt_page_fetch(page, url, proxy_url, attempt, pool)
            if parsed is not None:
                return parsed, None
            if err is not None:
                last_err = err
            if attempt < self._attempts_per_page:
                await self._sleep(0.5)

        return [], last_err

    async def _run_page_worker(
        self,
        page_queue: asyncio.Queue[int],
        pool: _RmtProxyPool,
        results_lock: asyncio.Lock,
        results_by_page: dict[int, list[tuple[int, int]]],
        failed_pages: dict[int, str],
    ) -> None:
        while True:
            try:
                page_num = page_queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                sellers_page, err = await self._fetch_single_page(page_num, pool)
                async with results_lock:
                    if sellers_page:
                        results_by_page[page_num] = sellers_page
                    else:
                        failed_pages[page_num] = err or "Unknown RMTHub error"
            finally:
                page_queue.task_done()

    async def fetch_top_sellers(
        self,
        *,
        target_count: int | None = None,
        pages: Sequence[int] | None = None,
        proxies: Sequence[str] = (),
        preferred_proxies: Sequence[str] = (),
        allow_direct_fallback: bool = False,
    ) -> RmtHubFetchResult:
        """Fetch top sellers across RMTHub leaderboard pages."""
        pages_to_load = _resolve_pages_to_load(target_count, pages)
        if not pages_to_load:
            return RmtHubFetchResult(sellers=(), failed_pages={}, proxy_outcomes=())

        pool = _RmtProxyPool(
            proxies=proxies,
            preferred_proxies=preferred_proxies,
            allow_direct_fallback=allow_direct_fallback,
            rng=self._rng,
        )
        page_queue: asyncio.Queue[int] = asyncio.Queue()
        for page_num in pages_to_load:
            page_queue.put_nowait(page_num)

        results_lock = asyncio.Lock()
        results_by_page: dict[int, list[tuple[int, int]]] = {}
        failed_pages: dict[int, str] = {}

        worker_count = min(self._max_workers, pool.initial_size) if pool.initial_size else 1
        worker_count = min(worker_count, len(pages_to_load))
        workers = [
            asyncio.create_task(
                self._run_page_worker(page_queue, pool, results_lock, results_by_page, failed_pages)
            )
            for _ in range(worker_count)
        ]
        try:
            await asyncio.gather(*workers)
        except BaseException:
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise

        cap_limit = target_count if (pages is None and target_count is not None) else None
        return RmtHubFetchResult(
            sellers=_merge_page_results(results_by_page, cap_limit=cap_limit),
            failed_pages=dict(sorted(failed_pages.items())),
            proxy_outcomes=pool.snapshot_outcomes(),
        )


__all__ = ["RmtHubCollector", "parse_rmthub_page_html"]
