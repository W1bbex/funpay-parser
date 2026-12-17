"""Pure async FunPay seller profile and reviews collector."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
import random
import re
from typing import Protocol
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag
from funpayparsers.parsers.reviews_parser import ReviewsParser as DefaultReviewsParser

from funpay_parser.collectors.protocols import AsyncHttpClient, SessionFactory
from funpay_parser.collectors.proxies import (
    FUNPAY_COOKIES,
    default_curl_session_factory,
    extract_seller_id,
    get_browser_for_proxy,
    get_sec_ch_ua,
    get_user_agent_for_browser,
)
from funpay_parser.domain.errors import SellerNotFoundError
from funpay_parser.domain.lot_filter import match_and_filter_lots
from funpay_parser.domain.models import (
    ParsedLot,
    ParsedReview,
    ScrapedSeller,
    SnapshotStatus,
)
from funpay_parser.domain.money import (
    decimal_to_minor,
    extract_price_and_currency,
    normalize_currency,
    to_price_minor,
)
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


def _extract_positive_int(raw: object) -> int | None:
    if type(raw) is int:
        return raw if raw > 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.isascii() and cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
    return None


def _normalize_char_currency(char_attr: object) -> str | None:
    if not isinstance(char_attr, str) or not char_attr.strip():
        return None
    sym_map = {
        "₽": "RUB",
        "$": "USD",
        "€": "EUR",
        "£": "GBP",
        "₴": "UAH",
        "₸": "KZT",
    }
    stripped = char_attr.strip()
    if stripped in sym_map:
        return sym_map[stripped]
    return normalize_currency(stripped)


def _extract_review_price_minor(order_total: object) -> tuple[int, str | None, bool]:
    """Extract `(price_minor, currency, is_valid)` from a parsed review order_total."""
    if order_total is None:
        return 0, None, True

    raw_source = getattr(order_total, "raw_source", None)
    if isinstance(raw_source, str) and raw_source.strip():
        price, currency = extract_price_and_currency(raw_source)
        if currency is None and price == 0.0 and not raw_source.strip().startswith("0"):
            return 0, None, False
        try:
            minor = decimal_to_minor(Decimal(str(price)))
        except (InvalidOperation, ValueError):
            return 0, None, False
        return minor, currency, minor >= 0

    currency = _normalize_char_currency(getattr(order_total, "character", None))
    raw_val = getattr(order_total, "value", None)
    if isinstance(raw_val, (int, float, Decimal)) and not isinstance(raw_val, bool):
        try:
            minor = to_price_minor(raw_val, expected_currency=currency or "RUB")
        except ValueError:
            return 0, currency, False
        return minor, currency, True
    return 0, currency, True


def _extract_offer_category_id(title_div: Tag) -> str | None:
    title_link = title_div.find("a")
    if title_link is None:
        return None
    href_cat = str(title_link.get("href") or "")
    cat_match = re.search(r"/(?:lots|chips)/(\d+)/", href_cat)
    return cat_match.group(1) if cat_match else None


def _is_disabled_anchor(anchor: Tag) -> bool:
    raw_classes = anchor.get("class")
    if isinstance(raw_classes, list):
        return "warning" in raw_classes
    if isinstance(raw_classes, str):
        return "warning" in raw_classes.split()
    return False


def _parse_stock_text(amount_text: str) -> int | None:
    m_amount = re.search(r"\d[\d\s\xa0]*", amount_text)
    if not m_amount:
        return None
    amount_str = re.sub(r"[\s\xa0]+", "", m_amount.group(0))
    if amount_str.isascii() and amount_str.isdigit():
        return int(amount_str)
    return None


def _parse_lot_anchor(
    anchor: Tag,
    *,
    seller_id: int,
    section_name: str,
    category_id: str | None,
    seen_lot_ids: set[int],
) -> ParsedLot | None:
    href = str(anchor.get("href") or "")
    qs = parse_qs(urlparse(href).query)
    id_values = qs.get("id", [])
    raw_id = id_values[0].strip() if id_values else ""
    lot_id = _extract_positive_int(raw_id)
    if lot_id is None:
        logger.warning(f"[ID {seller_id}] Пропущен лот без корректного ID (href: {href})")
        return None
    if lot_id in seen_lot_ids:
        return None

    price_div = anchor.find("div", class_="tc-price")
    price_text = price_div.text if price_div is not None else ""
    price, currency = extract_price_and_currency(price_text)
    if currency is not None and currency != "RUB":
        logger.warning(
            f"[ID {seller_id}] Пропущен лот с неподдерживаемой валютой {currency} (ID: {lot_id})"
        )
        return None
    if price <= 0:
        logger.warning(f"[ID {seller_id}] Пропущен лот с некорректной ценой (ID: {lot_id})")
        return None

    try:
        price_minor = to_price_minor(price_text, expected_currency="RUB")
    except ValueError:
        price_minor = decimal_to_minor(Decimal(str(price)))

    seen_lot_ids.add(lot_id)
    data_s: str | None = None
    if price_div is not None:
        raw_ds = price_div.get("data-s")
        if isinstance(raw_ds, str) and raw_ds.strip():
            data_s = raw_ds.strip()

    title_elem = anchor.find("div", class_="tc-desc")
    title = title_elem.text.strip() if title_elem else "Лот"
    amount_div = anchor.find("div", class_="tc-amount")
    stock = _parse_stock_text(amount_div.text) if amount_div else None

    return ParsedLot(
        lot_id=lot_id,
        section_name=section_name,
        title=title,
        price_minor=price_minor,
        stock=stock,
        category_id=category_id,
        data_s_decimal=data_s,
        is_disabled=_is_disabled_anchor(anchor),
    )


def extract_profile_lots(soup: BeautifulSoup, seller_id: int) -> tuple[ParsedLot, ...]:
    """Extract active and disabled seller lots from a parsed FunPay profile HTML BeautifulSoup."""
    active_lots: list[ParsedLot] = []
    seen_lot_ids: set[int] = set()

    for offer in soup.select("div.mb20 div.offer"):
        title_div = offer.find("div", class_="offer-list-title")
        if title_div is None:
            continue
        section_name = title_div.text.strip().replace("\n", " ")
        category_id = _extract_offer_category_id(title_div)
        for anchor in offer.find_all("a", class_="tc-item"):
            parsed_lot = _parse_lot_anchor(
                anchor,
                seller_id=seller_id,
                section_name=section_name,
                category_id=category_id,
                seen_lot_ids=seen_lot_ids,
            )
            if parsed_lot is not None:
                active_lots.append(parsed_lot)

    return tuple(active_lots)


def _build_profile_headers(user_agent: str | None) -> dict[str, str]:
    effective_ua = user_agent or get_user_agent_for_browser("chrome120", platform="Windows")
    platform = '"macOS"' if ("Macintosh" in effective_ua or "Mac OS X" in effective_ua) else '"Windows"'
    return {
        "User-Agent": effective_ua,
        "X-Requested-With": "XMLHttpRequest",
        "Sec-Ch-Ua": get_sec_ch_ua(user_agent=effective_ua),
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": platform,
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    }


def _validate_and_extract_username(soup: BeautifulSoup, seller_id: int) -> str | None:
    canonical_link = soup.find("link", rel="canonical")
    if canonical_link is not None:
        href_val = canonical_link.get("href")
        if href_val:
            canonical_uid = extract_seller_id(str(href_val))
            if canonical_uid is not None and canonical_uid != seller_id:
                logger.error(f"[ID {seller_id}] Несоответствие canonical ID профиля: получен {canonical_uid}.")
                return None

    username_elem = soup.find("span", class_="mr4")
    if username_elem is None:
        logger.error(f"[ID {seller_id}] Ошибка парсинга: не удалось извлечь никнейм пользователя.")
        return None
    return str(username_elem.text).strip()


def _parse_single_review(review: object, *, seller_id: int) -> tuple[ParsedReview | None, bool]:
    """Parse one raw review object into `(ParsedReview, has_currency_or_price_error)`."""
    order_total = getattr(review, "order_total", None)
    price_minor, review_currency, price_valid = _extract_review_price_minor(order_total)
    if not price_valid or (review_currency is not None and review_currency != "RUB"):
        logger.warning(
            f"[ID {seller_id}] Неподдерживаемая валюта или некорректная цена в отзыве: "
            f"{getattr(order_total, 'raw_source', order_total)!r}"
        )
        return None, True

    raw_oid = getattr(review, "order_id", None)
    oid = raw_oid.strip() if isinstance(raw_oid, str) and raw_oid.strip() else None
    raw_date = getattr(review, "date_text", None)
    date_text = str(raw_date).strip() if isinstance(raw_date, str) else ""
    raw_cat = getattr(review, "category_str", None)
    category = str(raw_cat).strip() if isinstance(raw_cat, str) and raw_cat.strip() else "Неизвестно"
    raw_rating = getattr(review, "rating", None)
    rating = raw_rating if (type(raw_rating) is int) else None
    raw_text = getattr(review, "text", None)
    text_val = str(raw_text) if isinstance(raw_text, str) else ""
    raw_reply = getattr(review, "reply", None)
    reply_val = str(raw_reply) if isinstance(raw_reply, str) else None

    return (
        ParsedReview(
            category_name=category,
            price_minor=price_minor,
            rating=rating,
            text=text_val,
            date_text=date_text,
            reply=reply_val,
            order_id=oid,
        ),
        False,
    )


@dataclass(slots=True)
class _ReviewBatchCollector:
    """Accumulates deduplicated reviews across profile + pagination batches."""

    seller_id: int
    max_reviews: int | None
    total_reviews: int = 0
    limit_truncated: bool = False
    currency_mismatch: bool = False
    seen_order_ids: set[str] = field(default_factory=set)
    categories_reviews: dict[str, list[ParsedReview]] = field(default_factory=dict)

    def ingest_batch(self, batch_obj: object) -> int:
        batch_reviews = getattr(batch_obj, "reviews", None) or []
        added = 0
        for review in batch_reviews:
            if self.max_reviews is not None and self.total_reviews >= self.max_reviews:
                self.limit_truncated = True
                break

            parsed, bad_currency = _parse_single_review(review, seller_id=self.seller_id)
            if bad_currency or parsed is None:
                self.currency_mismatch = True
                return 0

            if parsed.order_id is not None:
                if parsed.order_id in self.seen_order_ids:
                    continue
                self.seen_order_ids.add(parsed.order_id)

            self.categories_reviews.setdefault(parsed.category_name, []).append(parsed)
            self.total_reviews += 1
            added += 1
        return added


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
                        f"[ID {seller_id}] Ошибка TLS (35): Соединение с FunPay сброшено: {safe_err}"
                    )
                    return None
                if isinstance(exc, ScraperNotFoundError) or status_code == 404:
                    logger.warning(f"[ID {seller_id}] Пользователь не найден (404).")
                    if raise_not_found:
                        raise ScraperNotFoundError() from exc
                    return None
                if attempt < 1:
                    delay = 5.0 if (isinstance(exc, ScraperRateLimitError) or status_code == 429) else 2.0
                    logger.warning(
                        f"[ID {seller_id}] Временная ошибка доступа ({safe_err}). Повтор через {delay:.0f}с..."
                    )
                    await self._sleep(delay)
                    continue
                logger.error(f"[ID {seller_id}] Ошибка доступа: {safe_err}")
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

        headers = _build_profile_headers(user_agent)
        masked_p = hide_proxy_credentials(proxy) if proxy else None
        proxy_info = f" (через прокси {masked_p})" if masked_p else " (напрямую без прокси)"
        logger.info(f"[ID {seller_id}] Начинаем парсинг{proxy_info}...")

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
        username = _validate_and_extract_username(soup, seller_id)
        if username is None:
            return None

        active_lots = extract_profile_lots(soup, seller_id)
        try:
            initial_batch = self._reviews_parser_cls(html_text).parse()
        except Exception as exc:
            logger.error(f"[ID {seller_id}] Ошибка разбора структуры профиля: {exc}")
            return None

        batch_uid = _extract_positive_int(getattr(initial_batch, "user_id", None))
        if batch_uid is not None and batch_uid != seller_id:
            logger.error(f"[ID {seller_id}] Несоответствие ID продавца в ответе: получен {batch_uid}.")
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

        if pagination_truncated:
            status = SnapshotStatus.PARTIAL
        elif limit_truncated:
            status = SnapshotStatus.LIMITED
        else:
            status = SnapshotStatus.SUCCESS

        logger.success(f"[ID {seller_id}] Готово! Собрано отзывов: {total_reviews}.")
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
                    logger.error(f"[ID {seller_id}] Ошибка TLS (35) при пагинации на стр {page}: {safe_err}")
                    return None
                if isinstance(exc, ScraperNotFoundError) or status_code == 404:
                    logger.warning(f"[ID {seller_id}] Страница отзывов вернула 404 на стр {page} пагинации.")
                    return None
                if attempt < 3:
                    delay = float(
                        (attempt + 1) * 15
                        if (isinstance(exc, ScraperRateLimitError) or status_code == 429)
                        else (attempt + 1) * 2
                    )
                    logger.warning(
                        f"[ID {seller_id}] Ошибка пагинации на стр {page} (попытка {attempt + 1}/4): {safe_err}"
                    )
                    await self._sleep(delay)
                else:
                    logger.error(
                        f"[ID {seller_id}] Исчерпаны попытки пагинации на стр {page}: {safe_err}"
                    )
        return None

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
        collector = _ReviewBatchCollector(seller_id=seller_id, max_reviews=max_reviews)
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
                    f"[ID {seller_id}] Обнаружен повторяющийся курсор пагинации {cursor_key!r}. Останавливаем сбор."
                )
                pagination_truncated = True
                break
            seen_cursors.add(cursor_key)

            if max_reviews is not None and collector.total_reviews >= max_reviews:
                collector.limit_truncated = True
                break

            html_text2 = await self._post_reviews_page(
                client,
                seller_id=seller_id,
                actual_user_id=actual_user_id,
                cursor_key=cursor_key,
                page=page,
                headers=headers,
                proxy=proxy,
            )
            if html_text2 is None:
                return None

            try:
                next_batch = self._reviews_parser_cls(html_text2).parse()
            except Exception as exc:
                logger.error(f"[ID {seller_id}] Ошибка разбора отзывов на стр {page}: {exc}")
                return None

            next_uid = _extract_positive_int(getattr(next_batch, "user_id", None))
            if next_uid is not None and next_uid != actual_user_id:
                logger.error(f"[ID {seller_id}] На стр {page} получен чужой профиль ID {next_uid}.")
                return None

            added = collector.ingest_batch(next_batch)
            if collector.currency_mismatch:
                return None

            next_cursor = getattr(next_batch, "next_review_id", None)
            if added == 0:
                if not (max_reviews is not None and collector.total_reviews >= max_reviews):
                    logger.warning(
                        f"[ID {seller_id}] Страница {page} пагинации вернула 0 новых отзывов; помечаем неполной."
                    )
                    pagination_truncated = True
                break

            if max_reviews is not None and collector.total_reviews >= max_reviews:
                if next_cursor:
                    collector.limit_truncated = True
                break

            next_id = next_cursor
            page += 1

        return (
            collector.categories_reviews,
            collector.total_reviews,
            pagination_truncated,
            collector.limit_truncated,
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
