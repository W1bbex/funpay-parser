"""Proxy normalization, browser fingerprint helpers, and async proxy ranker."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
import ipaddress
from pathlib import Path
import re
import time
from typing import Any, Literal, Protocol

from curl_cffi import requests as curl_requests

from funpay_parser.collectors.protocols import (
    AsyncHttpClient,
    HttpResponse,
    ProxyPingResult,
    SessionFactory,
)
from funpay_parser.logging import hide_proxy_credentials, sanitize_proxy_secrets

FUNPAY_COOKIES: dict[str, str] = {"cy": "rub", "locale": "ru"}

BrowserProfile = Literal["chrome110", "chrome116", "chrome120", "edge101", "chrome124"]
IMPERSONATES: tuple[BrowserProfile, ...] = ("chrome110", "chrome116", "chrome120", "edge101", "chrome124")

BROWSER_HEADERS_PROFILES: dict[str, dict[str, str]] = {
    "chrome110": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Chromium";v="110", "Not A(Brand";v="24", "Google Chrome";v="110"',
    },
    "chrome116": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Chromium";v="116", "Not)A;Brand";v="24", "Google Chrome";v="116"',
    },
    "chrome120": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Not.A/Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
    },
    "edge101": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.4951.64 Safari/537.36 Edg/101.0.1210.53"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.4951.64 Safari/537.36 Edg/101.0.1210.53"
        ),
        "sec_ch_ua": '" Not A;Brand";v="99", "Chromium";v="101", "Microsoft Edge";v="101"',
    },
    "chrome124": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    },
}

_HOSTNAME_RE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?")


def _is_valid_port(val: str) -> bool:
    return val.isascii() and val.isdigit() and 1 <= int(val) <= 65535


def _is_ipv4(val: str) -> bool:
    try:
        ipaddress.IPv4Address(val)
        return True
    except ValueError:
        return False


def _is_hostname(val: str) -> bool:
    if not val or val.isdigit() or len(val) > 253:
        return False
    return bool(_HOSTNAME_RE.fullmatch(val))


def _split_four_part_proxy(parts: list[str]) -> tuple[str, str, str, str]:
    """Disambiguate ip:port:user:pass vs user:pass:ip:port reliably."""
    p0, p1, p2, p3 = parts
    if _is_ipv4(p0) and _is_valid_port(p1):
        return p0, p1, p2, p3
    if _is_ipv4(p2) and _is_valid_port(p3):
        return p2, p3, p0, p1

    p0_host = "." in p0 and _is_hostname(p0) and _is_valid_port(p1)
    p2_host = "." in p2 and _is_hostname(p2) and _is_valid_port(p3)
    if p0_host and not p2_host:
        return p0, p1, p2, p3
    if p2_host and not p0_host:
        return p2, p3, p0, p1
    if _is_valid_port(p1) and not _is_valid_port(p3):
        return p0, p1, p2, p3
    if _is_valid_port(p3) and not _is_valid_port(p1):
        return p2, p3, p0, p1
    return p0, p1, p2, p3


def normalize_proxy(line: str) -> str:
    """Normalize a raw proxy entry into a standard URL string."""
    p = line.strip()
    if not p or p.startswith("#"):
        return ""

    proto = "socks5"
    clean = p
    if p.startswith(("http://", "https://", "socks5://", "socks4://")):
        proto, clean = p.split("://", 1)

    if "@" in clean:
        return f"{proto}://{clean}" if not p.startswith(("http://", "https://", "socks")) else p

    parts = clean.split(":")
    if len(parts) == 4:
        ip, port, user, pwd = _split_four_part_proxy(parts)
        return f"{proto}://{user}:{pwd}@{ip}:{port}"
    if len(parts) == 2 and not p.startswith(("http://", "https://", "socks")):
        return f"http://{p}"
    return p


def parse_proxies_text(text: str) -> list[str]:
    """Parse, normalize, and deduplicate proxies from text lines."""
    seen: set[str] = set()
    result: list[str] = []
    for line in text.splitlines():
        norm = normalize_proxy(line)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def load_proxies_file(proxies_file: Path) -> list[str]:
    """Read and normalize proxies from the user-configured proxies.txt file."""
    path = Path(proxies_file)
    if not path.is_file() or path.stat().st_size == 0:
        return []
    return parse_proxies_text(path.read_text(encoding="utf-8-sig"))


def get_browser_for_proxy(proxy_url: str | None) -> BrowserProfile:
    """Return deterministic browser impersonation profile for a proxy URL."""
    if not proxy_url:
        return "chrome120"
    hash_val = sum(ord(c) for c in proxy_url)
    return IMPERSONATES[hash_val % len(IMPERSONATES)]


def get_user_agent_for_browser(browser: str | None, platform: str = "Windows") -> str:
    """Return a User-Agent matching the selected browser impersonation profile."""
    profile = BROWSER_HEADERS_PROFILES.get(browser or "chrome120", BROWSER_HEADERS_PROFILES["chrome120"])
    key = "macos" if platform.lower().startswith("mac") else "windows"
    return profile[key]


def get_sec_ch_ua(user_agent: str | None = None, browser: str | None = None) -> str:
    """Return a Sec-Ch-Ua header consistent with the given User-Agent or browser profile."""
    if browser and browser in BROWSER_HEADERS_PROFILES and not user_agent:
        return BROWSER_HEADERS_PROFILES[browser]["sec_ch_ua"]
    if user_agent:
        edge_match = re.search(r"Edg/(\d+)", user_agent)
        if edge_match:
            ver = edge_match.group(1)
            return f'" Not A;Brand";v="99", "Chromium";v="{ver}", "Microsoft Edge";v="{ver}"'
        chrome_match = re.search(r"Chrome/(\d+)", user_agent)
        if chrome_match:
            ver = chrome_match.group(1)
            for prof in BROWSER_HEADERS_PROFILES.values():
                if f'v="{ver}"' in prof["sec_ch_ua"] and "Microsoft Edge" not in prof["sec_ch_ua"]:
                    return prof["sec_ch_ua"]
            return f'"Chromium";v="{ver}", "Google Chrome";v="{ver}", "Not-A.Brand";v="99"'
    return BROWSER_HEADERS_PROFILES["chrome120"]["sec_ch_ua"]


def extract_seller_id(val: str | None) -> int | None:
    """Extract a positive integer FunPay seller ID from string or profile URL."""
    if not val:
        return None
    clean = val.strip()
    if clean.isascii() and clean.isdigit():
        num = int(clean)
        return num if num > 0 else None
    match = re.search(r"users/(\d+)", clean)
    if match:
        num = int(match.group(1))
        return num if num > 0 else None
    return None


class _RawHttpResponse(Protocol):
    @property
    def status_code(self) -> int: ...

    @property
    def text(self) -> str: ...

    def raise_for_status(self) -> None: ...


class _RawCurlSession(Protocol):
    async def get(self, url: str, **kwargs: object) -> _RawHttpResponse: ...

    async def post(self, url: str, **kwargs: object) -> _RawHttpResponse: ...


class _CurlHttpResponse:
    def __init__(self, raw: _RawHttpResponse) -> None:
        self.status_code: int = int(raw.status_code)
        self.text: str = str(raw.text)
        self._raw = raw

    def raise_for_status(self) -> None:
        self._raw.raise_for_status()


class _CurlHttpClient:
    def __init__(self, session: _RawCurlSession) -> None:
        self._session = session

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse:
        kwargs: dict[str, object] = {}
        if headers is not None:
            kwargs["headers"] = headers
        if cookies is not None:
            kwargs["cookies"] = cookies
        resp = await self._session.get(url, **kwargs)
        return _CurlHttpResponse(resp)

    async def post(
        self,
        url: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse:
        kwargs: dict[str, object] = {}
        if data is not None:
            kwargs["data"] = data
        if headers is not None:
            kwargs["headers"] = headers
        if cookies is not None:
            kwargs["cookies"] = cookies
        resp = await self._session.post(url, **kwargs)
        return _CurlHttpResponse(resp)


@asynccontextmanager
async def default_curl_session_factory(
    *,
    proxy: str | None,
    impersonate: str,
    timeout_s: float,
) -> AsyncIterator[AsyncHttpClient]:
    """Open an async curl_cffi session wrapped in AsyncHttpClient."""
    proxies_arg: Any = {"http": proxy, "https": proxy} if proxy else None
    imp_arg: Any = impersonate
    async with curl_requests.AsyncSession(
        proxies=proxies_arg,
        impersonate=imp_arg,
        timeout=timeout_s,
    ) as session:
        yield _CurlHttpClient(session)


class CurlProxyRanker:
    """Async FunPay proxy latency probe and sorter (zero disk/DB side effects)."""

    def __init__(self, *, session_factory: SessionFactory | None = None) -> None:
        self._session_factory: SessionFactory = (
            default_curl_session_factory if session_factory is None else session_factory
        )

    async def ping_proxy(self, proxy_url: str, *, timeout_s: float = 10.0) -> ProxyPingResult:
        """Probe a single proxy against funpay.com and measure latency in milliseconds."""
        display_name = hide_proxy_credentials(proxy_url)
        browser = get_browser_for_proxy(proxy_url)
        started = time.monotonic()
        try:
            async with self._session_factory(
                proxy=proxy_url,
                impersonate=browser,
                timeout_s=timeout_s,
            ) as client:
                resp = await client.get("https://funpay.com", cookies=FUNPAY_COOKIES)
                elapsed_ms = (time.monotonic() - started) * 1000.0
                if resp.status_code == 200:
                    return ProxyPingResult(
                        proxy_url=proxy_url,
                        display_name=display_name,
                        latency_ms=elapsed_ms,
                        succeeded=True,
                        error_text=None,
                    )
                return ProxyPingResult(
                    proxy_url=proxy_url,
                    display_name=display_name,
                    latency_ms=None,
                    succeeded=False,
                    error_text=f"HTTP {resp.status_code}",
                )
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            return ProxyPingResult(
                proxy_url=proxy_url,
                display_name=display_name,
                latency_ms=None,
                succeeded=False,
                error_text=sanitize_proxy_secrets(str(exc), proxy_url),
            )

    async def rank_proxies(
        self,
        proxies: Sequence[str],
        *,
        timeout_s: float = 10.0,
        max_concurrency: int = 150,
    ) -> list[ProxyPingResult]:
        """Probe proxies concurrently and return healthy proxies sorted by latency."""
        if not proxies:
            return []
        if max_concurrency < 1:
            raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")

        sem = asyncio.Semaphore(max_concurrency)

        async def _probe(proxy_url: str) -> ProxyPingResult:
            async with sem:
                return await self.ping_proxy(proxy_url, timeout_s=timeout_s)

        tasks = [asyncio.create_task(_probe(p)) for p in proxies]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        return sorted(
            results,
            key=lambda r: (
                0 if (r.succeeded and r.latency_ms is not None and r.latency_ms <= timeout_s * 1000.0) else 1,
                r.latency_ms if r.latency_ms is not None else float("inf"),
                r.proxy_url,
            ),
        )


__all__ = [
    "BROWSER_HEADERS_PROFILES",
    "BrowserProfile",
    "CurlProxyRanker",
    "FUNPAY_COOKIES",
    "IMPERSONATES",
    "default_curl_session_factory",
    "extract_seller_id",
    "get_browser_for_proxy",
    "get_sec_ch_ua",
    "get_user_agent_for_browser",
    "load_proxies_file",
    "normalize_proxy",
    "parse_proxies_text",
]
