"""Pure unit tests for funpay_parser.collectors.rmthub."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from funpay_parser.collectors.protocols import AsyncHttpClient, HttpResponse
from funpay_parser.collectors.rmthub import RmtHubCollector, parse_rmthub_page_html


@dataclass
class _RmtResponse:
    status_code: int
    text: str

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _rmthub_html(items: list[tuple[int, int]]) -> str:
    anchors = "".join(
        f'<a href="/ru/funpay/{sid}">Seller {sid}<span class="MuiChip-label">{cnt}</span></a>'
        for sid, cnt in items
    )
    return f"<html><body>{anchors}</body></html>"


async def _noop_sleep(_delay: float) -> None:
    return None


def test_parse_rmthub_page_html_extracts_ids_and_counts() -> None:
    html = _rmthub_html([(101, 1500), (102, 240)])
    assert parse_rmthub_page_html(html) == [(101, 1500), (102, 240)]


def test_rmthub_collector_merges_pages_and_handles_403_bans() -> None:
    p_bad = "http://banned-proxy:8080"
    p_good = "http://good-proxy:8080"

    @asynccontextmanager
    async def _factory(*, proxy: str | None, impersonate: str, timeout_s: float) -> AsyncIterator[AsyncHttpClient]:
        class _Client:
            async def get(
                self,
                url: str,
                *,
                headers: dict[str, str] | None = None,
                cookies: dict[str, str] | None = None,
            ) -> HttpResponse:
                if proxy == p_bad:
                    return _RmtResponse(403, "Forbidden")
                if "page=1" in url:
                    return _RmtResponse(200, _rmthub_html([(1, 100), (2, 80)]))
                if "page=2" in url:
                    return _RmtResponse(200, _rmthub_html([(2, 95), (3, 70)]))
                return _RmtResponse(200, "<html>captcha</html>")

            async def post(
                self,
                url: str,
                *,
                data: dict[str, str] | None = None,
                headers: dict[str, str] | None = None,
                cookies: dict[str, str] | None = None,
            ) -> HttpResponse:
                raise AssertionError("No POST expected")

        yield _Client()

    collector = RmtHubCollector(session_factory=_factory, sleep_fn=_noop_sleep, max_workers=2, attempts_per_page=3)
    res = asyncio.run(
        collector.fetch_top_sellers(
            pages=[1, 2, 3],
            proxies=[p_bad, p_good],
            preferred_proxies=[p_bad],
            allow_direct_fallback=False,
        )
    )

    assert res.sellers == ((1, 100), (2, 95), (3, 70))
    assert 3 in res.failed_pages
    assert any(o.proxy_url == p_bad and o.banned is True for o in res.proxy_outcomes)
    assert any(o.proxy_url == p_good and o.succeeded is True for o in res.proxy_outcomes)


def test_rmthub_collector_fail_closed_when_all_proxies_banned() -> None:
    @asynccontextmanager
    async def _factory(*, proxy: str | None, impersonate: str, timeout_s: float) -> AsyncIterator[AsyncHttpClient]:
        class _Client:
            async def get(
                self,
                url: str,
                *,
                headers: dict[str, str] | None = None,
                cookies: dict[str, str] | None = None,
            ) -> HttpResponse:
                assert proxy is not None
                return _RmtResponse(403, "Forbidden")

            async def post(
                self,
                url: str,
                *,
                data: dict[str, str] | None = None,
                headers: dict[str, str] | None = None,
                cookies: dict[str, str] | None = None,
            ) -> HttpResponse:
                raise AssertionError("No POST expected")

        yield _Client()

    collector = RmtHubCollector(session_factory=_factory, sleep_fn=_noop_sleep, attempts_per_page=3)
    res = asyncio.run(
        collector.fetch_top_sellers(
            target_count=20,
            proxies=["http://only-bad:8080"],
            allow_direct_fallback=False,
        )
    )
    assert res.sellers == ()
    assert 1 in res.failed_pages


def test_rmthub_collector_respects_target_count_cap() -> None:
    @asynccontextmanager
    async def _factory(*, proxy: str | None, impersonate: str, timeout_s: float) -> AsyncIterator[AsyncHttpClient]:
        class _Client:
            async def get(
                self,
                url: str,
                *,
                headers: dict[str, str] | None = None,
                cookies: dict[str, str] | None = None,
            ) -> HttpResponse:
                return _RmtResponse(200, _rmthub_html([(i, 100 - i) for i in range(1, 21)]))

            async def post(
                self,
                url: str,
                *,
                data: dict[str, str] | None = None,
                headers: dict[str, str] | None = None,
                cookies: dict[str, str] | None = None,
            ) -> HttpResponse:
                raise AssertionError("No POST expected")

        yield _Client()

    collector = RmtHubCollector(session_factory=_factory, sleep_fn=_noop_sleep)
    res = asyncio.run(collector.fetch_top_sellers(target_count=5, allow_direct_fallback=True))
    assert len(res.sellers) == 5
