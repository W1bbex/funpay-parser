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
        if pages is not None:
            pages_to_load = [p for p in pages if p >= 1]
        else:
            effective_target = 200 if target_count is None else max(1, target_count)
            page_count = max(1, math.ceil(effective_target / 20))
            pages_to_load = list(range(1, page_count + 1))

        if not pages_to_load:
            return RmtHubFetchResult(sellers=(), failed_pages={}, proxy_outcomes=())

        pool = list(dict.fromkeys(p for p in proxies if p))
        good_proxies = set(p for p in preferred_proxies if p in pool)
        bad_proxies: set[str] = set()
        require_proxy = bool(pool and not allow_direct_fallback)

        if require_proxy and not pool:
            return RmtHubFetchResult(
                sellers=(),
                failed_pages={p: "Нет доступных прокси для RMTHub (fail-closed)" for p in pages_to_load},
                proxy_outcomes=(),
            )

        state_lock = asyncio.Lock()
        proxy_errors: dict[str, int] = {}
        outcomes: list[ProxyOutcome] = []
        results_by_page: dict[int, list[tuple[int, int]]] = {}
        failed_pages: dict[int, str] = {}

        async def _pick_proxy() -> str | None:
            async with state_lock:
                available_good = [p for p in good_proxies if p in pool and p not in bad_proxies]
                if available_good:
                    return self._rng.choice(available_good)
                available = [p for p in pool if p not in bad_proxies]
                if available:
                    return self._rng.choice(available)
                return None

        async def _record_good(proxy_url: str, latency_ms: float) -> None:
            async with state_lock:
                proxy_errors.pop(proxy_url, None)
                bad_proxies.discard(proxy_url)
                good_proxies.add(proxy_url)
                outcomes.append(
                    ProxyOutcome(
                        proxy_url=proxy_url,
                        succeeded=True,
                        latency_ms=latency_ms,
                        banned=False,
                    )
                )

        async def _record_bad(proxy_url: str, *, permanent: bool, error_text: str) -> None:
            async with state_lock:
                err_count = proxy_errors.get(proxy_url, 0) + 1
                proxy_errors[proxy_url] = err_count
                should_ban = permanent or err_count >= 3
                if should_ban:
                    good_proxies.discard(proxy_url)
                    bad_proxies.add(proxy_url)
                    if proxy_url in pool:
                        pool.remove(proxy_url)
                outcomes.append(
                    ProxyOutcome(
                        proxy_url=proxy_url,
                        succeeded=False,
                        latency_ms=None,
                        banned=should_ban,
                        error_text=error_text,
                    )
                )

        async def _fetch_single_page(page: int) -> tuple[list[tuple[int, int]], str | None]:
            url = f"https://rmthub.com/ru/funpay?category=top_sellers&filter=all_time&page={page}"
            last_err = "Не удалось загрузить страницу RMTHub"

            for attempt in range(1, self._attempts_per_page + 1):
                proxy_url = await _pick_proxy()
                if require_proxy and proxy_url is None:
                    last_err = "Все прокси исчерпаны (fail-closed)"
                    logger.error(f"Страница {page}: {last_err}")
                    return [], last_err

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
                                    await _record_good(proxy_url, latency_ms)
                                logger.info(
                                    f"Страница {page} RMTHub загружена (найдено {len(parsed)} продавцов)"
                                )
                                return parsed, None

                            last_err = "200 OK без ссылок продавцов (капча/Cloudflare)"
                            logger.warning(
                                f"Страница {page}: {last_err} (попытка {attempt}/{self._attempts_per_page})"
                            )
                            if proxy_url:
                                await _record_bad(proxy_url, permanent=False, error_text=last_err)
                        elif resp.status_code == 403:
                            last_err = "HTTP 403 Forbidden"
                            logger.warning(
                                f"Страница {page}: {last_err} (попытка {attempt}/{self._attempts_per_page})"
                            )
                            if proxy_url:
                                await _record_bad(proxy_url, permanent=True, error_text=last_err)
                        else:
                            last_err = f"HTTP {resp.status_code}"
                            logger.warning(
                                f"Страница {page}: {last_err} (попытка {attempt}/{self._attempts_per_page})"
                            )
                            if proxy_url:
                                await _record_bad(proxy_url, permanent=False, error_text=last_err)
                except (asyncio.CancelledError, KeyboardInterrupt):
                    raise
                except Exception as exc:
                    safe_err = sanitize_proxy_secrets(str(exc), proxy_url)
                    last_err = safe_err
                    if proxy_url:
                        await _record_bad(proxy_url, permanent=False, error_text=safe_err)
                    logger.debug(
                        f"Ошибка при загрузке страницы {page} RMTHub (попытка {attempt}/{self._attempts_per_page}): {safe_err}"
                    )

                if attempt < self._attempts_per_page:
                    await self._sleep(0.5)

            return [], last_err

        page_queue: asyncio.Queue[int] = asyncio.Queue()
        for page_num in pages_to_load:
            page_queue.put_nowait(page_num)

        async def _worker() -> None:
            while True:
                try:
                    page_num = page_queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    sellers_page, err = await _fetch_single_page(page_num)
                    async with state_lock:
                        if sellers_page:
                            results_by_page[page_num] = sellers_page
                        else:
                            failed_pages[page_num] = err or "Unknown RMTHub error"
                finally:
                    page_queue.task_done()

        worker_count = min(self._max_workers, len(pool)) if pool else 1
        worker_count = min(worker_count, len(pages_to_load))
        workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]

        try:
            await asyncio.gather(*workers)
        except BaseException:
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise

        merged: dict[int, int] = {}
        cap_limit = target_count if (pages is None and target_count is not None) else None
        for page_num in sorted(results_by_page):
            for seller_id, count in results_by_page[page_num]:
                if seller_id in merged:
                    merged[seller_id] = max(merged[seller_id], count)
                    continue
                if cap_limit is not None and len(merged) >= cap_limit:
                    break
                merged[seller_id] = count
            if cap_limit is not None and len(merged) >= cap_limit:
                break

        return RmtHubFetchResult(
            sellers=tuple(merged.items()),
            failed_pages=dict(sorted(failed_pages.items())),
            proxy_outcomes=tuple(outcomes),
        )


__all__ = ["RmtHubCollector", "parse_rmthub_page_html"]
