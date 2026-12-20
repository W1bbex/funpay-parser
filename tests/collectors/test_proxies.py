"""Pure unit tests for funpay_parser.collectors.proxies."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from funpay_parser.collectors.protocols import AsyncHttpClient, HttpResponse
from funpay_parser.collectors.proxies import (
    CurlProxyRanker,
    extract_seller_id,
    get_browser_for_proxy,
    get_sec_ch_ua,
    get_user_agent_for_browser,
    load_proxies_file,
    normalize_proxy,
    parse_proxies_text,
)


@dataclass
class _FakeResponse:
    status_code: int
    text: str = ""

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeClient:
    def __init__(self, proxy: str | None, behavior: dict[str, object]) -> None:
        self._proxy = proxy
        self._behavior = behavior

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse:
        outcome = self._behavior[self._proxy or ""]
        if isinstance(outcome, Exception):
            raise outcome
        delay_s, status = outcome  # type: ignore[misc]
        await asyncio.sleep(float(delay_s))
        return _FakeResponse(status_code=int(status))

    async def post(
        self,
        url: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse:
        return _FakeResponse(status_code=200)


def test_proxy_normalization_and_fingerprint_helpers() -> None:
    assert normalize_proxy("# comment") == ""
    assert normalize_proxy("185.10.20.30:8080") == "http://185.10.20.30:8080"
    assert normalize_proxy("185.10.20.30:8000:user1:pass1") == "socks5://user1:pass1@185.10.20.30:8000"
    assert normalize_proxy("user1:pass1:185.10.20.30:8000") == "socks5://user1:pass1@185.10.20.30:8000"
    assert normalize_proxy("http://185.10.20.30:8000:u:p") == "http://u:p@185.10.20.30:8000"

    parsed = parse_proxies_text("1.2.3.4:8080\n# skip\nhttp://1.2.3.4:8080\n5.6.7.8:9000:u:p\n")
    assert parsed == ["http://1.2.3.4:8080", "socks5://u:p@5.6.7.8:9000"]

    assert extract_seller_id("12345") == 12345
    assert extract_seller_id("https://funpay.com/users/98765/") == 98765
    assert extract_seller_id("0") is None
    assert extract_seller_id("abc") is None

    browser = get_browser_for_proxy("http://1.2.3.4:8080")
    ua = get_user_agent_for_browser(browser, platform="Windows")
    assert "Chrome/" in ua or "Edg/" in ua
    assert get_sec_ch_ua(user_agent=ua)


def test_curl_proxy_ranker_sorts_and_sanitizes_errors() -> None:
    p_fast = "http://secretuser:secretpass@10.0.0.1:8080"
    p_slow = "http://10.0.0.2:8080"
    p_fail = "http://alice:pw123@10.0.0.3:8080"

    behavior: dict[str, object] = {
        p_fast: (0.005, 200),
        p_slow: (0.03, 200),
        p_fail: RuntimeError(f"connect failed via {p_fail}"),
    }

    @asynccontextmanager
    async def _factory(*, proxy: str | None, impersonate: str, timeout_s: float) -> AsyncIterator[AsyncHttpClient]:
        yield _FakeClient(proxy, behavior)

    ranker = CurlProxyRanker(session_factory=_factory)
    results = asyncio.run(ranker.rank_proxies([p_slow, p_fail, p_fast], timeout_s=2.0, max_concurrency=2))

    assert [r.proxy_url for r in results] == [p_fast, p_slow, p_fail]
    assert results[0].succeeded is True and results[0].latency_ms is not None
    assert results[1].succeeded is True and results[1].latency_ms is not None
    assert results[2].succeeded is False
    assert results[2].error_text is not None
    assert "secret" not in results[2].error_text
    assert "pw123" not in results[2].error_text
    assert "10.0.0.3:8080" in results[2].error_text


def test_curl_proxy_ranker_validates_concurrency() -> None:
    ranker = CurlProxyRanker()
    with pytest.raises(ValueError, match="max_concurrency"):
        asyncio.run(ranker.rank_proxies(["http://1.2.3.4:8080"], max_concurrency=0))


def test_load_proxies_file_and_sec_ch_ua_variants(tmp_path: Path) -> None:
    missing = tmp_path / "missing.txt"
    assert load_proxies_file(missing) == []

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert load_proxies_file(empty) == []

    valid = tmp_path / "proxies.txt"
    valid.write_text("# header\n1.2.3.4:8080\n5.6.7.8:9000:u:p\n", encoding="utf-8-sig")
    assert load_proxies_file(valid) == ["http://1.2.3.4:8080", "socks5://u:p@5.6.7.8:9000"]

    assert get_browser_for_proxy(None) == "chrome120"
    assert "Chromium" in get_sec_ch_ua(browser="chrome124")
    assert "Microsoft Edge" in get_sec_ch_ua(user_agent="Mozilla/5.0 Edg/122.0")
    assert 'v="199"' in get_sec_ch_ua(user_agent="Mozilla/5.0 Chrome/199.0")
    assert get_sec_ch_ua()


def test_curl_proxy_ranker_empty_non_200_and_cancel() -> None:
    behavior: dict[str, object] = {
        "http://10.0.0.9:8080": (0.0, 503),
        "http://10.0.0.10:8080": (5.0, 200),
    }

    @asynccontextmanager
    async def _factory(*, proxy: str | None, impersonate: str, timeout_s: float) -> AsyncIterator[AsyncHttpClient]:
        yield _FakeClient(proxy, behavior)

    ranker = CurlProxyRanker(session_factory=_factory)
    assert asyncio.run(ranker.rank_proxies([])) == []

    non_200 = asyncio.run(ranker.ping_proxy("http://10.0.0.9:8080", timeout_s=1.0))
    assert non_200.succeeded is False
    assert non_200.error_text == "HTTP 503"
    assert non_200.latency_ms is None

    async def _cancel_rank() -> None:
        task = asyncio.create_task(ranker.rank_proxies(["http://10.0.0.10:8080"], timeout_s=5.0))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_cancel_rank())
