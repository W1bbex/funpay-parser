"""Pure network and HTML/MHTML collectors (no SQLite or disk writes)."""

from __future__ import annotations

from funpay_parser.collectors.funpay import (
    FunPayScraper,
    ScraperError,
    ScraperHttpError,
    ScraperNotFoundError,
    ScraperRateLimitError,
    ScraperTlsError,
    extract_profile_lots,
    get_smart_delay,
)
from funpay_parser.collectors.funpay_profile_html import parse_profile_html
from funpay_parser.collectors.own_orders import (
    extract_html_from_capture,
    parse_own_orders_bytes,
)
from funpay_parser.collectors.protocols import (
    AsyncHttpClient,
    HttpResponse,
    OwnOrdersParseResult,
    ProfileScraper,
    ProxyOutcome,
    ProxyPingResult,
    ProxyRanker,
    QueueSource,
    RmtHubFetchResult,
    SessionFactory,
)
from funpay_parser.collectors.proxies import (
    BROWSER_HEADERS_PROFILES,
    FUNPAY_COOKIES,
    IMPERSONATES,
    BrowserProfile,
    CurlProxyRanker,
    default_curl_session_factory,
    extract_seller_id,
    get_browser_for_proxy,
    get_sec_ch_ua,
    get_user_agent_for_browser,
    load_proxies_file,
    normalize_proxy,
    parse_proxies_text,
)
from funpay_parser.collectors.rmthub import RmtHubCollector, parse_rmthub_page_html

__all__ = [
    "AsyncHttpClient",
    "BROWSER_HEADERS_PROFILES",
    "BrowserProfile",
    "CurlProxyRanker",
    "FUNPAY_COOKIES",
    "FunPayScraper",
    "HttpResponse",
    "IMPERSONATES",
    "OwnOrdersParseResult",
    "ProfileScraper",
    "ProxyOutcome",
    "ProxyPingResult",
    "ProxyRanker",
    "QueueSource",
    "RmtHubCollector",
    "RmtHubFetchResult",
    "ScraperError",
    "ScraperHttpError",
    "ScraperNotFoundError",
    "ScraperRateLimitError",
    "ScraperTlsError",
    "SessionFactory",
    "default_curl_session_factory",
    "extract_html_from_capture",
    "extract_profile_lots",
    "extract_seller_id",
    "get_browser_for_proxy",
    "get_sec_ch_ua",
    "get_smart_delay",
    "get_user_agent_for_browser",
    "load_proxies_file",
    "normalize_proxy",
    "parse_own_orders_bytes",
    "parse_profile_html",
    "parse_proxies_text",
    "parse_rmthub_page_html",
]
