"""Pure unit tests for funpay_parser.collectors.funpay."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from bs4 import BeautifulSoup

from funpay_parser.collectors.funpay import (
    FunPayScraper,
    ScraperNotFoundError,
    ScraperTlsError,
    extract_profile_lots,
)
from funpay_parser.collectors.protocols import AsyncHttpClient, HttpResponse
from funpay_parser.domain.models import LotFilterStatus, SnapshotStatus


@dataclass
class _FakeOrderTotal:
    raw_source: str | None = None
    character: str | None = None
    value: float | None = None


@dataclass
class _FakeParsedReview:
    category_str: str
    order_total: _FakeOrderTotal | None
    rating: int | None
    text: str
    date_text: str
    reply: str | None = None
    order_id: str | None = None


@dataclass
class _FakeBatch:
    user_id: int | None
    reviews: list[_FakeParsedReview]
    next_review_id: str | None = None


@dataclass
class _FakeHttpResponse:
    status_code: int
    text: str

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeFunPayClient:
    def __init__(
        self,
        *,
        get_handler: object,
        post_handler: object = None,
    ) -> None:
        self._get_handler = get_handler
        self._post_handler = post_handler

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse:
        if callable(self._get_handler):
            return self._get_handler(url)  # type: ignore[no-any-return]
        raise AssertionError("No GET handler")

    async def post(
        self,
        url: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> HttpResponse:
        if callable(self._post_handler):
            return self._post_handler(url, data or {})  # type: ignore[no-any-return]
        raise AssertionError("Unexpected POST call")


def _profile_html(seller_id: int, username: str = "SellerOne", *, include_lots: bool = True) -> str:
    lots_block = ""
    if include_lots:
        lots_block = """
        <div class="mb20">
          <div class="offer">
            <div class="offer-list-title"><a href="https://funpay.com/lots/10/">Steam</a></div>
            <a class="tc-item" href="https://funpay.com/lots/offer?id=501">
              <div class="tc-desc">Steam Exact 50</div>
              <div class="tc-price" data-s="50.00">50 ₽</div>
              <div class="tc-amount">1 200 шт.</div>
            </a>
            <a class="tc-item" href="https://funpay.com/lots/offer?id=502">
              <div class="tc-desc">USD Lot</div>
              <div class="tc-price">10 $</div>
            </a>
          </div>
        </div>
        """
    return f"""
    <html>
      <head><link rel="canonical" href="https://funpay.com/users/{seller_id}/" /></head>
      <body>
        <span class="mr4">{username}</span>
        {lots_block}
      </body>
    </html>
    """


async def _noop_sleep(_delay: float) -> None:
    return None


def test_extract_profile_lots_parses_rub_skips_usd_and_invalid() -> None:
    html = _profile_html(100)
    soup = BeautifulSoup(html, "html.parser")
    lots = extract_profile_lots(soup, 100)

    assert len(lots) == 1
    assert lots[0].lot_id == 501
    assert lots[0].price_minor == 5000
    assert lots[0].stock == 1200
    assert lots[0].category_id == "10"
    assert lots[0].data_s_decimal == "50.00"


def test_funpay_scraper_full_pagination_dedupe_and_filter() -> None:
    fixed_now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    pages_parsed = {
        "PAGE1": _FakeBatch(
            user_id=100,
            reviews=[
                _FakeParsedReview("Steam", _FakeOrderTotal("150 ₽"), 5, "Great", "today", order_id="O1"),
                _FakeParsedReview("Steam", _FakeOrderTotal("150 ₽"), 5, "Dup", "today", order_id="O1"),
            ],
            next_review_id="CUR2",
        ),
        "PAGE2": _FakeBatch(
            user_id=100,
            reviews=[
                _FakeParsedReview("Steam", _FakeOrderTotal("100 ₽"), 5, "Page2", "yesterday", order_id="O2"),
            ],
            next_review_id=None,
        ),
    }

    class _FakeParser:
        def __init__(self, html: str) -> None:
            self._key = "PAGE2" if html == "PAGE2" else "PAGE1"

        def parse(self) -> _FakeBatch:
            return pages_parsed[self._key]

    client = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100)),
        post_handler=lambda url, data: _FakeHttpResponse(200, "PAGE2" if data["continue"] == "CUR2" else ""),
    )

    scraper = FunPayScraper(reviews_parser_cls=_FakeParser, sleep_fn=_noop_sleep, now_fn=lambda: fixed_now)
    result = asyncio.run(scraper.scrape_with_client(client, 100))

    assert result is not None
    assert result.seller_id == 100
    assert result.username == "SellerOne"
    assert result.total_reviews == 2
    assert result.status is SnapshotStatus.SUCCESS
    assert result.collected_at_utc == fixed_now
    assert len(result.categories) == 1
    assert result.categories[0].lot_filter_status is LotFilterStatus.FILTERED_MIXED
    assert [lot.lot_id for lot in result.categories[0].candidate_lots] == [501]


def test_funpay_scraper_not_found_and_tls_error() -> None:
    scraper = FunPayScraper(sleep_fn=_noop_sleep)

    client_404 = _FakeFunPayClient(get_handler=lambda url: _FakeHttpResponse(404, "missing"))
    with pytest.raises(ScraperNotFoundError):
        asyncio.run(scraper.scrape_with_client(client_404, 404, raise_not_found=True))
    assert asyncio.run(scraper.scrape_with_client(client_404, 404, raise_not_found=False)) is None

    def _raise_tls(_url: str) -> HttpResponse:
        raise ScraperTlsError("curl: (35) TLS connect error")

    client_tls = _FakeFunPayClient(get_handler=_raise_tls)
    assert asyncio.run(scraper.scrape_with_client(client_tls, 100)) is None


def test_funpay_scraper_cursor_loop_and_max_reviews_and_mismatch() -> None:
    fixed_now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    class _LoopParser:
        def __init__(self, html: str) -> None:
            self._html = html

        def parse(self) -> _FakeBatch:
            return _FakeBatch(
                user_id=100,
                reviews=[_FakeParsedReview("Steam", _FakeOrderTotal("100 ₽"), 5, "ok", "today", order_id=self._html[:5])],
                next_review_id="SAME",
            )

    client_loop = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)),
        post_handler=lambda url, data: _FakeHttpResponse(200, "NEXT_HTML"),
    )
    scraper_loop = FunPayScraper(reviews_parser_cls=_LoopParser, sleep_fn=_noop_sleep, now_fn=lambda: fixed_now)
    partial_res = asyncio.run(scraper_loop.scrape_with_client(client_loop, 100))
    assert partial_res is not None
    assert partial_res.status is SnapshotStatus.PARTIAL

    # max_reviews truncates -> LIMITED
    @asynccontextmanager
    async def _factory(*, proxy: str | None, impersonate: str, timeout_s: float) -> AsyncIterator[AsyncHttpClient]:
        yield client_loop

    scraper_limited = FunPayScraper(
        session_factory=_factory,
        reviews_parser_cls=_LoopParser,
        sleep_fn=_noop_sleep,
        now_fn=lambda: fixed_now,
    )
    limited_res = asyncio.run(scraper_limited.scrape_seller(100, max_reviews=1))
    assert limited_res is not None
    assert limited_res.status is SnapshotStatus.LIMITED
    assert limited_res.total_reviews == 1

    # Non-RUB review fails scrape -> None
    class _UsdParser:
        def __init__(self, _html: str) -> None:
            pass

        def parse(self) -> _FakeBatch:
            return _FakeBatch(
                user_id=100,
                reviews=[_FakeParsedReview("Steam", _FakeOrderTotal("50 $"), 5, "usd", "today")],
                next_review_id=None,
            )

    scraper_usd = FunPayScraper(reviews_parser_cls=_UsdParser, sleep_fn=_noop_sleep)
    assert asyncio.run(scraper_usd.scrape_with_client(client_loop, 100)) is None


def test_extract_profile_lots_detects_warning_disabled_and_filter_excludes_them() -> None:
    html = """
    <html>
      <head><link rel="canonical" href="https://funpay.com/users/77/" /></head>
      <body>
        <span class="mr4">Seller77</span>
        <div class="mb20">
          <div class="offer">
            <div class="offer-list-title"><a href="https://funpay.com/lots/10/">Steam</a></div>
            <a class="tc-item" href="https://funpay.com/lots/offer?id=601">
              <div class="tc-desc">Active 100</div>
              <div class="tc-price" data-s="100.00">100 ₽</div>
            </a>
            <a class="tc-item warning" href="https://funpay.com/lots/offer?id=602">
              <div class="tc-desc">Disabled 100</div>
              <div class="tc-price" data-s="100.00">100 ₽</div>
            </a>
          </div>
        </div>
      </body>
    </html>
    """
    from funpay_parser.domain.lot_filter import match_and_filter_lots
    from funpay_parser.domain.models import ParsedReview

    lots = extract_profile_lots(BeautifulSoup(html, "html.parser"), 77)
    by_id = {lot.lot_id: lot for lot in lots}
    assert by_id[601].is_disabled is False
    assert by_id[602].is_disabled is True

    cats = match_and_filter_lots(
        lots,
        {"Steam": [ParsedReview(category_name="Steam", price_minor=10000, rating=5, text="ok", date_text="today")]},
    )
    assert len(cats) == 1
    assert [lot.lot_id for lot in cats[0].candidate_lots] == [601]


def test_funpay_scraper_error_paths_retries_and_pagination_failures() -> None:
    fixed_now = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)

    # seller_id <= 0 rejected
    scraper_val = FunPayScraper(sleep_fn=_noop_sleep, now_fn=lambda: fixed_now)
    empty_client = _FakeFunPayClient(get_handler=lambda url: _FakeHttpResponse(200, ""))
    with pytest.raises(ValueError, match="seller_id"):
        asyncio.run(scraper_val.scrape_with_client(empty_client, 0))

    # 404 with raise_not_found=False returns None
    c_404 = _FakeFunPayClient(get_handler=lambda url: _FakeHttpResponse(404, "not found"))
    assert asyncio.run(scraper_val.scrape_with_client(c_404, 10, raise_not_found=False)) is None

    # 429 on first attempt retries and succeeds on second attempt
    attempts = {"get": 0}

    def _get_429_then_ok(_url: str) -> _FakeHttpResponse:
        attempts["get"] += 1
        if attempts["get"] == 1:
            return _FakeHttpResponse(429, "rate limit")
        return _FakeHttpResponse(200, _profile_html(100, include_lots=False))

    class _OkParser:
        def __init__(self, _html: str) -> None:
            pass

        def parse(self) -> _FakeBatch:
            return _FakeBatch(user_id=100, reviews=[], next_review_id=None)

    scraper_ok = FunPayScraper(reviews_parser_cls=_OkParser, sleep_fn=_noop_sleep, now_fn=lambda: fixed_now)
    c_retry = _FakeFunPayClient(get_handler=_get_429_then_ok)
    res_retry = asyncio.run(scraper_ok.scrape_with_client(c_retry, 100))
    assert res_retry is not None and attempts["get"] == 2

    # Persistent non-404 error exhausts retries -> None
    c_500 = _FakeFunPayClient(get_handler=lambda url: _FakeHttpResponse(500, "err"))
    assert asyncio.run(scraper_ok.scrape_with_client(c_500, 100)) is None

    # Initial batch parse error and user_id mismatch -> None
    class _BoomParser:
        def __init__(self, _html: str) -> None:
            pass

        def parse(self) -> _FakeBatch:
            raise RuntimeError("broken html")

    c_ok = _FakeFunPayClient(get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)))
    assert asyncio.run(FunPayScraper(reviews_parser_cls=_BoomParser, sleep_fn=_noop_sleep).scrape_with_client(c_ok, 100)) is None

    class _MismatchParser:
        def __init__(self, _html: str) -> None:
            pass

        def parse(self) -> _FakeBatch:
            return _FakeBatch(user_id=999, reviews=[], next_review_id=None)

    assert asyncio.run(FunPayScraper(reviews_parser_cls=_MismatchParser, sleep_fn=_noop_sleep).scrape_with_client(c_ok, 100)) is None

    # Pagination 404, 429->exhaust, parse error, empty page -> PARTIAL
    class _PagedParser:
        def __init__(self, html: str) -> None:
            self._html = html

        def parse(self) -> _FakeBatch:
            if "BAD_PARSE" in self._html:
                raise RuntimeError("bad page")
            if "WRONG_UID" in self._html:
                return _FakeBatch(user_id=999, reviews=[], next_review_id=None)
            if "EMPTY_NEXT" in self._html:
                return _FakeBatch(user_id=100, reviews=[], next_review_id="NEXT2")
            return _FakeBatch(
                user_id=100,
                reviews=[_FakeParsedReview("Steam", _FakeOrderTotal("100 ₽"), 5, "ok", "today", order_id="o1")],
                next_review_id="CUR1",
            )

    scraper_paged = FunPayScraper(reviews_parser_cls=_PagedParser, sleep_fn=_noop_sleep, now_fn=lambda: fixed_now)

    c_post_404 = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)),
        post_handler=lambda url, data: _FakeHttpResponse(404, "missing"),
    )
    assert asyncio.run(scraper_paged.scrape_with_client(c_post_404, 100)) is None

    c_post_429 = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)),
        post_handler=lambda url, data: _FakeHttpResponse(429, "limit"),
    )
    assert asyncio.run(scraper_paged.scrape_with_client(c_post_429, 100)) is None

    c_post_bad = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)),
        post_handler=lambda url, data: _FakeHttpResponse(200, "BAD_PARSE"),
    )
    assert asyncio.run(scraper_paged.scrape_with_client(c_post_bad, 100)) is None

    c_post_wrong_uid = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)),
        post_handler=lambda url, data: _FakeHttpResponse(200, "WRONG_UID"),
    )
    assert asyncio.run(scraper_paged.scrape_with_client(c_post_wrong_uid, 100)) is None

    c_post_empty = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)),
        post_handler=lambda url, data: _FakeHttpResponse(200, "EMPTY_NEXT"),
    )
    empty_res = asyncio.run(scraper_paged.scrape_with_client(c_post_empty, 100))
    assert empty_res is not None and empty_res.status is SnapshotStatus.PARTIAL

    # TLS error on pagination returns None
    def _post_tls(_url: str, _data: dict[str, str]) -> _FakeHttpResponse:
        raise RuntimeError("curl: (35) SSL connect error")

    c_post_tls = _FakeFunPayClient(
        get_handler=lambda url: _FakeHttpResponse(200, _profile_html(100, include_lots=False)),
        post_handler=_post_tls,
    )
    assert asyncio.run(scraper_paged.scrape_with_client(c_post_tls, 100)) is None
