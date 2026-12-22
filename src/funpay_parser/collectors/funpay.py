"""Pure async FunPay seller profile and reviews collector."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Protocol

from bs4 import BeautifulSoup
from funpayparsers.parsers.reviews_parser import ReviewsParser as DefaultReviewsParser

from funpay_parser.collectors.funpay_parsing import (
    ReviewBatchCollector,
    build_profile_headers,
    extract_positive_int,
    extract_profile_lots,
    validate_and_extract_username,
)
from funpay_parser.collectors.protocols import AsyncHttpClient, SessionFactory
from funpay_parser.collectors.proxies import (
    FUNPAY_COOKIES,
    default_curl_session_factory,
    get_browser_for_proxy,
    get_user_agent_for_browser,
)
from funpay_parser.domain.errors import SellerNotFoundError
from funpay_parser.domain.lot_filter import match_and_filter_lots
from funpay_parser.domain.models import ParsedReview, ScrapedSeller, SnapshotStatus
from funpay_parser.domain.time_utils import utc_now
from funpay_parser.logging import hide_proxy_credentials, logger, sanitize_proxy_secrets


class ScraperError(Exception):
    """Base error for HTTP and transport failures in FunPay scraper."""


class ScraperHttpError(ScraperError):
    """HTTP error carrying an explicit status code."""

    def __init__(self, status_code: int, message: str = "") -> None:
        self.status_code = status_code
        super().__init__(message or f"HTTP {status_code}")


class ScraperRateLimitError(ScraperHttpError):
    """Raised on HTTP 429 rate-limit responses."""

    def __init__(self, message: str = "429 Too Many Requests") -> None:
        super().__init__(429, message)


class ScraperNotFoundError(ScraperHttpError, SellerNotFoundError):
    """Raised on HTTP 404 responses."""

    def __init__(self, message: str = "404 Not Found") -> None:
        super().__init__(404, message)


class ScraperTlsError(ScraperError):
    """Raised when TLS handshake is blocked or reset (curl code 35)."""


class ReviewsParserInstance(Protocol):
    """Minimal instance contract for a FunPay reviews parser."""

    def parse(self) -> object: ...


ReviewsParserFactory = Callable[[str], ReviewsParserInstance]


def get_smart_delay(is_proxy: bool = False) -> float:
    """Return randomized jitter delay between review pagination requests."""
    chance = random.random()
    if is_proxy:
        return random.uniform(1.5, 2.5) if chance < 0.1 else random.uniform(0.5, 1.5)
    return random.uniform(4.0, 6.0) if chance < 0.1 else random.uniform(2.0, 4.0)


def _extract_status_code(err: BaseException) -> int | None:
    if isinstance(err, ScraperHttpError):
        return err.status_code
    resp = getattr(err, "response", None)
    status = getattr(resp, "status_code", None)
    return int(status) if isinstance(status, int) and not isinstance(status, bool) else None


def _is_tls_error(err: BaseException) -> bool:
    if isinstance(err, ScraperTlsError):
        return True
    if getattr(err, "code", None) == 35:
        return True
    err_msg = str(err)
    return "curl: (35)" in err_msg or "TLS connect error" in err_msg


def _resolve_snapshot_status(*, pagination_truncated: bool, limit_truncated: bool) -> SnapshotStatus:
    if pagination_truncated:
        return SnapshotStatus.PARTIAL
    if limit_truncated:
        return SnapshotStatus.LIMITED
    return SnapshotStatus.SUCCESS


class FunPayScraper:
    """Async FunPay seller profile and reviews collector implementing ProfileScraper."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory | None = None,
        reviews_parser_cls: ReviewsParserFactory | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._session_factory: SessionFactory = (
            default_curl_session_factory if session_factory is None else session_factory
        )
        self._reviews_parser_cls: ReviewsParserFactory = (
            DefaultReviewsParser if reviews_parser_cls is None else reviews_parser_cls
        )
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep if sleep_fn is None else sleep_fn
        self._now: Callable[[], datetime] = utc_now if now_fn is None else now_fn
        self._timeout_s = float(timeout_s)

    async def scrape_seller(
        self,
        seller_id: int,
        *,
        proxy: str | None = None,
        max_reviews: int | None = None,
        raise_not_found: bool = True,
    ) -> ScrapedSeller | None:
        """Scrape seller profile, lots, and paginated reviews using a managed HTTP session."""
        if seller_id <= 0:
            raise ValueError(f"seller_id must be positive, got {seller_id}")
        browser = get_browser_for_proxy(proxy)
        user_agent = get_user_agent_for_browser(browser, platform="Windows")
        async with self._session_factory(
            proxy=proxy,
            impersonate=browser,
            timeout_s=self._timeout_s,
        ) as client:
            return await self.scrape_with_client(
                client,
                seller_id,
                proxy=proxy,
                user_agent=user_agent,
                max_reviews=max_reviews,
                raise_not_found=raise_not_found,
            )

    async def _fetch_profile_html(
        self,
        client: AsyncHttpClient,
        seller_id: int,
        *,
        headers: dict[str, str],
        proxy: str | None,
        raise_not_found: bool,
    ) -> str | None:
        url = f"https://funpay.com/users/{seller_id}/"
        for attempt in range(2):
            try:
                response = await client.get(url, headers=headers, cookies=FUNPAY_COOKIES)
                if response.status_code == 429:
                    raise ScraperRateLimitError()
                if response.status_code == 404:
                    raise ScraperNotFoundError()
                response.raise_for_status()
                return response.text or None
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as exc:
                status_code = _extract_status_code(exc)
                safe_err = sanitize_proxy_secrets(str(exc), proxy)
                if _is_tls_error(exc):
                    logger.error(
                        f"[ID {seller_id}] TLS error (35): connection to FunPay reset: {safe_err}"
                    )
                    return None
                if isinstance(exc, ScraperNotFoundError) or status_code == 404:
                    logger.warning(f"[ID {seller_id}] Seller profile not found (404).")
                    if raise_not_found:
                        raise ScraperNotFoundError() from exc
                    return None
                if attempt < 1:
                    delay = 5.0 if (isinstance(exc, ScraperRateLimitError) or status_code == 429) else 2.0
                    logger.warning(
                        f"[ID {seller_id}] Transient access error ({safe_err}); retrying in {delay:.0f}s."
                    )
                    await self._sleep(delay)
                    continue
                logger.error(f"[ID {seller_id}] Access error: {safe_err}")
                return None
        return None

    async def scrape_with_client(
        self,
        client: AsyncHttpClient,
        seller_id: int,
        *,
        proxy: str | None = None,
        user_agent: str | None = None,
        max_reviews: int | None = None,
        raise_not_found: bool = True,
    ) -> ScrapedSeller | None:
        """Scrape seller profile and reviews against an open AsyncHttpClient."""
        if seller_id <= 0:
            raise ValueError(f"seller_id must be positive, got {seller_id}")

        headers = build_profile_headers(user_agent)
        masked_p = hide_proxy_credentials(proxy) if proxy else None
        proxy_info = f" (via proxy {masked_p})" if masked_p else " (direct without proxy)"
        logger.info(f"[ID {seller_id}] Starting scrape{proxy_info}.")

        html_text = await self._fetch_profile_html(
            client,
            seller_id,
            headers=headers,
            proxy=proxy,
            raise_not_found=raise_not_found,
        )
        if not html_text:
            return None

        soup = BeautifulSoup(html_text, "html.parser")
        username = validate_and_extract_username(soup, seller_id)
        if username is None:
            return None

        active_lots = extract_profile_lots(soup, seller_id)
        try:
            initial_batch = self._reviews_parser_cls(html_text).parse()
        except Exception as exc:
            logger.error(f"[ID {seller_id}] Failed to parse profile structure: {exc}")
            return None

        batch_uid = extract_positive_int(getattr(initial_batch, "user_id", None))
        if batch_uid is not None and batch_uid != seller_id:
            logger.error(f"[ID {seller_id}] Seller ID mismatch in response: got {batch_uid}.")
            return None
        actual_user_id = batch_uid if batch_uid is not None else seller_id

        review_res = await self._fetch_reviews(
            client=client,
            seller_id=seller_id,
            actual_user_id=actual_user_id,
            initial_batch=initial_batch,
            headers=headers,
            proxy=proxy,
            max_reviews=max_reviews,
        )
        if review_res is None:
            return None

        reviews_by_category, total_reviews, pagination_truncated, limit_truncated = review_res
        categories = await asyncio.to_thread(match_and_filter_lots, active_lots, reviews_by_category)
        status = _resolve_snapshot_status(
            pagination_truncated=pagination_truncated,
            limit_truncated=limit_truncated,
        )

        logger.info(f"[ID {seller_id}] Scrape finished; reviews collected: {total_reviews}.")
        return ScrapedSeller(
            seller_id=seller_id,
            username=username,
            collected_at_utc=self._now(),
            currency="RUB",
            total_reviews=total_reviews,
            rating=None,
            status=status,
            categories=categories,
            active_lots=active_lots,
            max_reviews_limit=max_reviews if limit_truncated else None,
        )

    async def _post_reviews_page(
        self,
        client: AsyncHttpClient,
        *,
        seller_id: int,
        actual_user_id: int,
        cursor_key: str,
        page: int,
        headers: dict[str, str],
        proxy: str | None,
    ) -> str | None:
        post_data = {
            "user_id": str(actual_user_id),
            "continue": cursor_key,
            "filter": "",
        }
        post_headers = dict(headers)
        post_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"

        for attempt in range(4):
            await self._sleep(get_smart_delay(bool(proxy)))
            try:
                resp = await client.post(
                    "https://funpay.com/users/reviews",
                    data=post_data,
                    headers=post_headers,
                    cookies=FUNPAY_COOKIES,
                )
                if resp.status_code == 429:
                    raise ScraperRateLimitError()
                if resp.status_code == 404:
                    raise ScraperNotFoundError()
                resp.raise_for_status()
                return resp.text
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as exc:
                status_code = _extract_status_code(exc)
                safe_err = sanitize_proxy_secrets(str(exc), proxy)
                if _is_tls_error(exc):
                    logger.error(f"[ID {seller_id}] TLS error (35) while paginating page {page}: {safe_err}")
                    return None
                if isinstance(exc, ScraperNotFoundError) or status_code == 404:
                    logger.warning(f"[ID {seller_id}] Reviews endpoint returned 404 on page {page}.")
                    return None
                if attempt < 3:
                    delay = float(
                        (attempt + 1) * 15
                        if (isinstance(exc, ScraperRateLimitError) or status_code == 429)
                        else (attempt + 1) * 2
                    )
                    logger.warning(
                        f"[ID {seller_id}] Pagination error on page {page} (attempt {attempt + 1}/4): {safe_err}"
                    )
                    await self._sleep(delay)
                else:
                    logger.error(
                        f"[ID {seller_id}] Pagination retries exhausted on page {page}: {safe_err}"
                    )
        return None

    def _parse_and_verify_batch(
        self,
        html_text: str,
        *,
        seller_id: int,
        actual_user_id: int,
        page: int,
    ) -> object | None:
        try:
            next_batch = self._reviews_parser_cls(html_text).parse()
        except Exception as exc:
            logger.error(f"[ID {seller_id}] Failed to parse reviews on page {page}: {exc}")
            return None
        next_uid = extract_positive_int(getattr(next_batch, "user_id", None))
        if next_uid is not None and next_uid != actual_user_id:
            logger.error(f"[ID {seller_id}] Unexpected seller ID {next_uid} on reviews page {page}.")
            return None
        return next_batch

    def _should_stop_after_batch(
        self,
        *,
        seller_id: int,
        page: int,
        added: int,
        next_cursor: object,
        collector: ReviewBatchCollector,
        max_reviews: int | None,
    ) -> tuple[bool, bool]:
        """Return `(stop_loop, mark_pagination_truncated)` after ingesting one page."""
        limit_reached = max_reviews is not None and collector.total_reviews >= max_reviews
        if added == 0:
            if not limit_reached:
                logger.warning(
                    f"[ID {seller_id}] Reviews page {page} returned 0 new reviews; marking snapshot partial."
                )
                return True, True
            return True, False
        if limit_reached:
            collector.limit_truncated = collector.limit_truncated or bool(next_cursor)
            return True, False
        return False, False

    async def _fetch_and_ingest_page(
        self,
        client: AsyncHttpClient,
        *,
        seller_id: int,
        actual_user_id: int,
        cursor_key: str,
        page: int,
        headers: dict[str, str],
        proxy: str | None,
        collector: ReviewBatchCollector,
        max_reviews: int | None,
    ) -> tuple[bool, bool, object]:
        """Fetch one pagination page and return `(failed, stop, next_cursor_or_truncated)`."""
        html_text2 = await self._post_reviews_page(
            client, seller_id=seller_id, actual_user_id=actual_user_id,
            cursor_key=cursor_key, page=page, headers=headers, proxy=proxy,
        )
        if html_text2 is None:
            return True, True, None
        next_batch = self._parse_and_verify_batch(
            html_text2, seller_id=seller_id, actual_user_id=actual_user_id, page=page,
        )
        if next_batch is None:
            return True, True, None
        added = collector.ingest_batch(next_batch)
        if collector.currency_mismatch:
            return True, True, None
        next_cursor = getattr(next_batch, "next_review_id", None)
        stop, truncated = self._should_stop_after_batch(
            seller_id=seller_id, page=page, added=added, next_cursor=next_cursor,
            collector=collector, max_reviews=max_reviews,
        )
        return False, stop, (truncated if stop else next_cursor)

    async def _fetch_reviews(
        self,
        *,
        client: AsyncHttpClient,
        seller_id: int,
        actual_user_id: int,
        initial_batch: object,
        headers: dict[str, str],
        proxy: str | None,
        max_reviews: int | None,
    ) -> tuple[dict[str, list[ParsedReview]], int, bool, bool] | None:
        collector = ReviewBatchCollector(seller_id=seller_id, max_reviews=max_reviews)
        collector.ingest_batch(initial_batch)
        if collector.currency_mismatch:
            return None
        pagination_truncated = False
        next_id = getattr(initial_batch, "next_review_id", None)
        page = 2
        seen_cursors: set[str] = set()
        while next_id:
            cursor_key = str(next_id)
            if cursor_key in seen_cursors:
                logger.warning(
                    f"[ID {seller_id}] Repeated pagination cursor {cursor_key!r} detected; stopping review fetch."
                )
                pagination_truncated = True
                break
            seen_cursors.add(cursor_key)
            if max_reviews is not None and collector.total_reviews >= max_reviews:
                collector.limit_truncated = True
                break
            failed, stop, result = await self._fetch_and_ingest_page(
                client, seller_id=seller_id, actual_user_id=actual_user_id, cursor_key=cursor_key,
                page=page, headers=headers, proxy=proxy, collector=collector, max_reviews=max_reviews,
            )
            if failed:
                return None
            if stop:
                pagination_truncated = pagination_truncated or bool(result)
                break
            next_id = result
            page += 1
        return (
            collector.categories_reviews, collector.total_reviews,
            pagination_truncated, collector.limit_truncated,
        )


__all__ = [
    "FunPayScraper",
    "ReviewsParserFactory",
    "ScraperError",
    "ScraperHttpError",
    "ScraperNotFoundError",
    "ScraperRateLimitError",
    "ScraperTlsError",
    "extract_profile_lots",
    "get_smart_delay",
]
