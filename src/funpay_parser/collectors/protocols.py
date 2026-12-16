"""Typed collector protocols and pure result contracts for funpay_parser."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from funpay_parser.domain.models import ParsedOwnOrder, ScrapedSeller


@dataclass(frozen=True, slots=True)
class ProxyOutcome:
    """Single upstream attempt telemetry record for a proxy URL."""

    proxy_url: str
    succeeded: bool
    latency_ms: float | None = None
    banned: bool = False
    error_text: str | None = None


@dataclass(frozen=True, slots=True)
class ProxyPingResult:
    """Latency probe result returned by ProxyRanker."""

    proxy_url: str
    display_name: str
    latency_ms: float | None
    succeeded: bool
    error_text: str | None = None


@dataclass(frozen=True, slots=True)
class RmtHubFetchResult:
    """Pure output of fetching seller queue pages from RMTHub."""

    sellers: tuple[tuple[int, int], ...]
    failed_pages: dict[int, str]
    proxy_outcomes: tuple[ProxyOutcome, ...]


@dataclass(frozen=True, slots=True)
class OwnOrdersParseResult:
    """Validated seller orders parsed from MHTML/HTML bytes."""

    orders: tuple[ParsedOwnOrder, ...]
    errors: tuple[str, ...]
    source_extension: str


@runtime_checkable
class HttpResponse(Protocol):
    """Minimal HTTP response surface used by async collectors."""

    @property
    def status_code(self) -> int: ...

    @property
    def text(self) -> str: ...

    def raise_for_status(self) -> None: ...


@runtime_checkable
class AsyncHttpClient(Protocol):
    """Minimal async HTTP client interface compatible with curl_cffi sessions and test fakes."""

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse: ...

    async def post(
        self,
        url: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse: ...


class SessionFactory(Protocol):
    """Callable producing an async context manager yielding an AsyncHttpClient."""

    def __call__(
        self,
        *,
        proxy: str | None,
        impersonate: str,
        timeout_s: float,
    ) -> AbstractAsyncContextManager[AsyncHttpClient]: ...


@runtime_checkable
class ProfileScraper(Protocol):
    """Async seller profile and reviews scraper interface."""

    async def scrape_seller(
        self,
        seller_id: int,
        *,
        proxy: str | None = None,
        max_reviews: int | None = None,
        raise_not_found: bool = True,
    ) -> ScrapedSeller | None: ...


@runtime_checkable
class QueueSource(Protocol):
    """Async top-seller queue collector interface (e.g. RMTHub)."""

    async def fetch_top_sellers(
        self,
        *,
        target_count: int | None = None,
        pages: Sequence[int] | None = None,
        proxies: Sequence[str] = (),
        preferred_proxies: Sequence[str] = (),
        allow_direct_fallback: bool = False,
    ) -> RmtHubFetchResult: ...


@runtime_checkable
class ProxyRanker(Protocol):
    """Async proxy connectivity and latency calibration interface."""

    async def rank_proxies(
        self,
        proxies: Sequence[str],
        *,
        timeout_s: float = 10.0,
        max_concurrency: int = 150,
    ) -> list[ProxyPingResult]: ...


__all__ = [
    "AsyncHttpClient",
    "HttpResponse",
    "OwnOrdersParseResult",
    "ProfileScraper",
    "ProxyOutcome",
    "ProxyPingResult",
    "ProxyRanker",
    "QueueSource",
    "RmtHubFetchResult",
    "SessionFactory",
]
