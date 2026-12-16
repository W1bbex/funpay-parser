from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import random
from typing import Any

from bs4 import BeautifulSoup
from curl_cffi import requests
from funpayparsers.parsers.reviews_parser import ReviewsParser as DefaultReviewsParser

from funpay_analytics.core import (
    extract_price_and_currency,
    extract_user_id,
    get_sec_ch_ua,
    get_user_agent_for_browser,
    hide_proxy_credentials,
    logger,
    sanitize_proxy_secrets,
)
from funpay_analytics.core.money import _normalize_currency_token
from funpay_analytics.core.seller_report import seller_id_key

from funpay_analytics.parser.lot_filter import extract_profile_lots, match_and_filter_lots

FUNPAY_COOKIES = {"cy": "rub", "locale": "ru"}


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


class ScraperNotFoundError(ScraperHttpError):
    """Raised on HTTP 404 responses."""

    def __init__(self, message: str = "404 Not Found") -> None:
        super().__init__(404, message)


class ScraperTlsError(ScraperError):
    """Raised when TLS handshake is blocked or reset (curl code 35)."""


def _extract_status_code(err: Exception) -> int | None:
    if isinstance(err, ScraperHttpError):
        return err.status_code
    resp = getattr(err, "response", None)
    status = getattr(resp, "status_code", None)
    return int(status) if isinstance(status, int) else None


def _is_tls_error(err: Exception) -> bool:
    if isinstance(err, ScraperTlsError):
        return True
    if getattr(err, "code", None) == 35:
        return True
    err_msg = str(err)
    return "curl: (35)" in err_msg or "TLS connect error" in err_msg


def get_smart_delay(is_proxy: bool = False) -> float:
    """Returns randomized jitter delay between scraping requests."""
    chance = random.random()
    if is_proxy:
        if chance < 0.1:
            return random.uniform(1.5, 2.5)
        else:
            return random.uniform(0.5, 1.5)
    else:
        if chance < 0.1:
            return random.uniform(4.0, 6.0)
        else:
            return random.uniform(2.0, 4.0)


def _extract_verified_batch_user_id(batch: Any) -> str | None:
    raw_uid = getattr(batch, "user_id", None)
    return seller_id_key(raw_uid)


def _extract_review_price_and_currency(order_total: Any) -> tuple[float, str | None, bool]:
    """Extracts `(price, currency, is_valid)` from a review `order_total` object."""
    if order_total is None:
        return 0.0, None, True
    raw_source = getattr(order_total, "raw_source", None)
    if isinstance(raw_source, str) and raw_source.strip():
        price, currency = extract_price_and_currency(raw_source)
        if currency is None and price == 0.0:
            raw_stripped = raw_source.strip()
            if not raw_stripped.startswith("0"):
                return 0.0, None, False
        return price, currency, True

    char_attr = getattr(order_total, "character", None)
    currency = _normalize_currency_token(char_attr) if isinstance(char_attr, str) else None
    raw_val = getattr(order_total, "value", None)
    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
        return float(raw_val), currency, True
    return 0.0, currency, True


async def fetch_seller_reviews(
    client: requests.AsyncSession,
    user_id: str,
    actual_user_id: str,
    initial_batch: Any,
    headers: dict[str, str],
    proxy: str | None = None,
    max_reviews: int | None = None,
    reviews_parser_cls: Any = None,
    raise_not_found: bool = False,
    truncation_meta: dict[str, bool] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], int, bool] | None:
    """Performs pagination and collects reviews for the target seller."""
    if reviews_parser_cls is None:
        reviews_parser_cls = DefaultReviewsParser
    total_reviews = 0
    categories_reviews: dict[str, list[dict[str, Any]]] = {}
    pagination_truncated = False
    limit_truncated = False
    seen_order_ids: set[str] = set()
    currency_mismatch = False
    expected_uid = seller_id_key(actual_user_id) or seller_id_key(user_id)

    def process_batch(batch_reviews: list[Any]) -> int:
        nonlocal total_reviews, limit_truncated, currency_mismatch
        count = 0
        for review in batch_reviews:
            if max_reviews is not None and total_reviews >= max_reviews:
                limit_truncated = True
                break
            raw_oid = getattr(review, "order_id", None)
            oid = raw_oid.strip() if isinstance(raw_oid, str) and raw_oid.strip() else None
            if oid is not None:
                if oid in seen_order_ids:
                    continue
                seen_order_ids.add(oid)

            date = (review.date_text or "").strip()
            category = review.category_str or "Неизвестно"
            price_val, review_currency, price_valid = _extract_review_price_and_currency(review.order_total)
            if not price_valid or (review_currency is not None and review_currency != "RUB"):
                logger.warning(
                    f"[ID {user_id}] Неподдерживаемая валюта или некорректная цена в отзыве: "
                    f"{getattr(review.order_total, 'raw_source', review.order_total)!r}"
                )
                currency_mismatch = True
                return 0

            if category not in categories_reviews:
                categories_reviews[category] = []

            review_entry: dict[str, Any] = {
                "price": price_val,
                "rating": review.rating,
                "text": review.text or "",
                "reply": review.reply,
                "date": date,
            }
            if oid is not None:
                review_entry["order_id"] = oid
            categories_reviews[category].append(review_entry)
            total_reviews += 1
            count += 1
        return count

    process_batch(initial_batch.reviews)
    if currency_mismatch:
        return None
    next_id = initial_batch.next_review_id
    page = 2
    seen_cursors: set[str] = set()

    while next_id:
        cursor_key = str(next_id)
        if cursor_key in seen_cursors:
            logger.warning(f"[ID {user_id}] Обнаружен повторяющийся курсор пагинации {cursor_key!r}. Останавливаем сбор.")
            pagination_truncated = True
            break
        seen_cursors.add(cursor_key)

        if max_reviews is not None and total_reviews >= max_reviews:
            logger.info(f"[ID {user_id}] Достигнут запрошенный лимит {max_reviews:,} отзывов. Завершаем сбор.")
            limit_truncated = True
            break

        post_data = {
            "user_id": actual_user_id,
            "continue": next_id,
            "filter": "",
        }

        post_headers = headers.copy()
        post_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"

        success = False
        for attempt in range(4):
            await asyncio.sleep(get_smart_delay(bool(proxy)))
            try:
                r2 = await client.post(
                    "https://funpay.com/users/reviews",
                    data=post_data,
                    headers=post_headers,
                    cookies=FUNPAY_COOKIES,
                )
                if r2.status_code == 429:
                    raise ScraperRateLimitError()
                if r2.status_code == 404:
                    raise ScraperNotFoundError()
                r2.raise_for_status()
                html_text2 = r2.text
                success = True
                break
            except Exception as e:
                status_code = _extract_status_code(e)
                safe_err = sanitize_proxy_secrets(str(e), proxy)
                if _is_tls_error(e):
                    logger.error(
                        f"[ID {user_id}] Ошибка TLS (35) при пагинации на стр {page}: {safe_err}. "
                        "Требуется рабочий прокси."
                    )
                    return None
                if isinstance(e, ScraperNotFoundError) or status_code == 404:
                    logger.warning(
                        f"[ID {user_id}] Страница отзывов вернула 404 на стр {page} пагинации; прерываем сбор."
                    )
                    return None
                if isinstance(e, ScraperRateLimitError) or status_code == 429:
                    if attempt < 3:
                        delay = (attempt + 1) * 15
                        logger.warning(f"[ID {user_id}] Блок 429 на стр {page}. Ждем {delay}с (Попытка {attempt+1}/4)...")
                        await asyncio.sleep(delay)
                    else:
                        logger.error(f"[ID {user_id}] Исчерпаны попытки пагинации на стр {page} (429): {safe_err}")
                        break
                else:
                    if attempt < 3:
                        delay = (attempt + 1) * 2
                        logger.warning(
                            f"[ID {user_id}] Временная ошибка пагинации на стр {page} (попытка {attempt+1}/4): {safe_err}. Повтор через {delay}с..."
                        )
                        await asyncio.sleep(delay)
                    else:
                        logger.error(f"[ID {user_id}] Исчерпаны попытки пагинации на стр {page}: {safe_err}")
                        break

        if not success:
            logger.error(f"[ID {user_id}] Не удалось пройти страницу {page} после 4 попыток. Отменяем.")
            return None

        try:
            next_batch = reviews_parser_cls(html_text2).parse()
        except Exception as e:
            logger.error(f"[ID {user_id}] Ошибка разбора структуры отзывов на стр {page}: {e}")
            return None
        next_batch_uid = _extract_verified_batch_user_id(next_batch)
        if next_batch_uid is not None and expected_uid is not None and next_batch_uid != expected_uid:
            logger.error(
                f"[ID {user_id}] На стр {page} пагинации получен чужой профиль ID {next_batch_uid}."
            )
            return None

        added = process_batch(next_batch.reviews)
        if currency_mismatch:
            return None

        if page % 5 == 0 or (max_reviews is not None and total_reviews >= max_reviews):
            logger.info(f"[ID {user_id}] Собрано {total_reviews:,} отзывов (страница {page})...")

        if added == 0:
            if not (max_reviews is not None and total_reviews >= max_reviews):
                logger.warning(
                    f"[ID {user_id}] Страница {page} пагинации вернула 0 новых отзывов "
                    f"(курсор={next_batch.next_review_id!r}); помечаем сбор неполным."
                )
                pagination_truncated = True
            break
        if max_reviews is not None and total_reviews >= max_reviews:
            if next_batch.next_review_id:
                limit_truncated = True
            break

        next_id = next_batch.next_review_id
        page += 1

    if truncation_meta is not None:
        truncation_meta["truncated_by_limit"] = limit_truncated

    return categories_reviews, total_reviews, pagination_truncated


async def parse_profile(
    client: requests.AsyncSession,
    user_id: str,
    proxy: str | None = None,
    user_agent: str | None = None,
    max_reviews: int | None = None,
    reviews_parser_cls: Any = None,
    raise_not_found: bool = False,
) -> dict[str, Any] | None:
    """Parses full seller profile and associates candidate lots with reviews."""
    if reviews_parser_cls is None:
        reviews_parser_cls = DefaultReviewsParser
    if not user_agent:
        user_agent = get_user_agent_for_browser("chrome120", platform="Windows")
    url = f"https://funpay.com/users/{user_id}/"
    platform = '"macOS"' if ("Macintosh" in user_agent or "Mac OS X" in user_agent) else '"Windows"'
    headers = {
        "User-Agent": user_agent,
        "X-Requested-With": "XMLHttpRequest",
        "Sec-Ch-Ua": get_sec_ch_ua(user_agent=user_agent),
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": platform,
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    }

    masked_p = hide_proxy_credentials(proxy) if proxy else None
    proxy_info = f" (через прокси {masked_p})" if masked_p else " (напрямую без прокси)"
    logger.info(f"[ID {user_id}] Начинаем парсинг{proxy_info}...")

    html_text = None
    for attempt in range(2):
        try:
            response = await client.get(url, headers=headers, cookies=FUNPAY_COOKIES)
            if response.status_code == 429:
                raise ScraperRateLimitError()
            if response.status_code == 404:
                raise ScraperNotFoundError()
            response.raise_for_status()
            html_text = response.text
            break
        except Exception as e:
            status_code = _extract_status_code(e)
            safe_err = sanitize_proxy_secrets(str(e), proxy)
            if _is_tls_error(e):
                logger.error(
                    f"[ID {user_id}] Ошибка TLS (35): Соединение с FunPay сброшено/заблокировано (ТСПУ / Cloudflare): {safe_err}. "
                    "Требуется рабочий прокси."
                )
                return None
            if isinstance(e, ScraperNotFoundError) or status_code == 404:
                logger.warning(f"[ID {user_id}] Пользователь не найден (404).")
                if raise_not_found:
                    raise ScraperNotFoundError() from e
                return None
            if attempt < 1:
                if isinstance(e, ScraperRateLimitError) or status_code == 429:
                    logger.warning(f"[ID {user_id}] Блок 429 на профиле. Пауза 5с перед повтором...")
                    await asyncio.sleep(5.0)
                else:
                    logger.warning(f"[ID {user_id}] Временная ошибка доступа ({safe_err}). Повтор через 2с...")
                    await asyncio.sleep(2.0)
                continue
            logger.error(f"[ID {user_id}] Ошибка доступа: {safe_err}")
            return None

    if not html_text:
        return None

    soup = BeautifulSoup(html_text, "html.parser")
    expected_uid = seller_id_key(user_id)
    canonical_link = soup.find("link", rel="canonical")
    if canonical_link and canonical_link.get("href"):
        canonical_uid = seller_id_key(extract_user_id(str(canonical_link["href"])))
        if canonical_uid is not None and expected_uid is not None and canonical_uid != expected_uid:
            logger.error(f"[ID {user_id}] Несоответствие canonical ID профиля: получен {canonical_uid}.")
            return None

    username_elem = soup.find("span", class_="mr4")
    if not username_elem:
        logger.error(f"[ID {user_id}] Ошибка парсинга: не удалось извлечь никнейм пользователя.")
        return None
    username = username_elem.text.strip()

    all_active_lots = extract_profile_lots(soup, user_id)
    try:
        batch = reviews_parser_cls(html_text).parse()
    except Exception as e:
        logger.error(f"[ID {user_id}] Ошибка разбора структуры профиля: {e}")
        return None
    batch_uid = _extract_verified_batch_user_id(batch)
    if batch_uid is not None and expected_uid is not None and batch_uid != expected_uid:
        logger.error(f"[ID {user_id}] Несоответствие ID продавца в ответе: получен {batch_uid}.")
        return None
    actual_user_id = batch_uid or expected_uid or str(user_id)

    truncation_meta: dict[str, bool] = {}
    review_res = await fetch_seller_reviews(
        client,
        user_id,
        actual_user_id,
        batch,
        headers,
        proxy=proxy,
        max_reviews=max_reviews,
        reviews_parser_cls=reviews_parser_cls,
        raise_not_found=raise_not_found,
        truncation_meta=truncation_meta,
    )
    if review_res is None:
        return None
    if len(review_res) == 3:
        categories_reviews, total_reviews, pagination_truncated = review_res
    else:
        categories_reviews, total_reviews = review_res
        pagination_truncated = False

    categories = await asyncio.to_thread(match_and_filter_lots, all_active_lots, categories_reviews)

    logger.success(f"[ID {user_id}] Готово! Собрано отзывов: {total_reviews}.")

    result: dict[str, Any] = {
        "schema_version": 2,
        "seller_id": user_id,
        "username": username,
        "currency": "RUB",
        "total_reviews": total_reviews,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "categories": categories,
    }
    if pagination_truncated:
        result["status"] = "partial"
        result["pagination_truncated"] = True
    if truncation_meta.get("truncated_by_limit"):
        result["truncated_by_limit"] = True
        result["max_reviews"] = max_reviews
    return result
