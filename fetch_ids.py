from __future__ import annotations

import asyncio
import json
import math
import os
import random
import re
import sys
import threading
from pathlib import Path
from typing import Any

_ROOT_DIR = Path(__file__).resolve().parent
_SRC_DIR = _ROOT_DIR / "src"
for _p in (str(_SRC_DIR), str(_ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from bs4 import BeautifulSoup
from curl_cffi import requests

from funpay_analytics.core import (
    atomic_write_json,
    atomic_write_lines,
    get_browser_for_proxy,
    load_proxies,
    logger,
    resolve_base_dir,
    sanitize_proxy_secrets,
)
from funpay_analytics.core.seller_report import seller_id_key

_PROXY_LOCK = threading.Lock()
_PROXY_DISK_LOCK = threading.Lock()


def _pick_proxy(pool: list[str], good_proxies: set[str]) -> str | None:
    with _PROXY_LOCK:
        if good_proxies:
            available_good = [p for p in good_proxies if p in pool]
            if available_good:
                return random.choice(available_good)
        if pool:
            return random.choice(pool)
        return None


def get_rmthub_proxies(all_proxies: list[str], base_dir: str) -> tuple[list[str], set[str], set[str]]:
    good_path = os.path.join(base_dir, "good_rmthub.txt")
    bad_path = os.path.join(base_dir, "bad_rmthub.txt")
    good_proxies: set[str] = set()
    bad_proxies: set[str] = set()

    if os.path.exists(good_path):
        with open(good_path, encoding="utf-8") as f:
            good_proxies.update(line.strip() for line in f if line.strip())
    if os.path.exists(bad_path):
        with open(bad_path, encoding="utf-8") as f:
            bad_proxies.update(line.strip() for line in f if line.strip())

    # Guarantee that banned proxies never linger in good_proxies
    good_proxies = {p for p in good_proxies if p in all_proxies and p not in bad_proxies}
    pool = [p for p in all_proxies if p not in bad_proxies]
    return pool, good_proxies, bad_proxies


def mark_proxy(
    proxy: str | None,
    status: str,
    base_dir: str,
    good_proxies: set[str],
    bad_proxies: set[str],
    pool: list[str],
    proxy_errors: dict[str, int] | None = None,
    permanent: bool = False,
) -> None:
    if not proxy:
        return

    bad_path = os.path.join(base_dir, "bad_rmthub.txt")
    good_path = os.path.join(base_dir, "good_rmthub.txt")

    with _PROXY_DISK_LOCK:
        if status == "good":
            with _PROXY_LOCK:
                was_bad = proxy in bad_proxies
                need_good = proxy not in good_proxies
                snap_bad = sorted(bad_proxies - {proxy}) if was_bad else None
                snap_good = sorted(good_proxies | {proxy}) if need_good else None
                if isinstance(proxy_errors, dict):
                    proxy_errors.pop(proxy, None)

            bad_ok = atomic_write_lines(bad_path, snap_bad) if snap_bad is not None else True
            good_ok = atomic_write_lines(good_path, snap_good) if snap_good is not None else True

            with _PROXY_LOCK:
                if snap_bad is not None and bad_ok:
                    bad_proxies.discard(proxy)
                if snap_good is not None and good_ok:
                    good_proxies.add(proxy)
        elif status == "bad":
            with _PROXY_LOCK:
                if isinstance(proxy_errors, dict):
                    err_count = proxy_errors.get(proxy, 0) + 1
                    proxy_errors[proxy] = err_count
                    should_ban = permanent or err_count >= 3
                else:
                    should_ban = True

                if not should_ban:
                    return

                was_good = proxy in good_proxies
                need_bad = proxy not in bad_proxies
                snap_good = sorted(good_proxies - {proxy}) if was_good else None
                snap_bad = sorted(bad_proxies | {proxy}) if need_bad else None
                if proxy in pool:
                    try:
                        pool.remove(proxy)
                    except ValueError:
                        pass

            good_ok = atomic_write_lines(good_path, snap_good) if snap_good is not None else True
            bad_ok = atomic_write_lines(bad_path, snap_bad) if snap_bad is not None else True

            with _PROXY_LOCK:
                if snap_good is not None:
                    if good_ok:
                        good_proxies.discard(proxy)
                else:
                    good_proxies.discard(proxy)
                if snap_bad is not None and bad_ok:
                    bad_proxies.add(proxy)


def _load_failed_pages_sync(failed_file: str) -> list[int]:
    if not os.path.exists(failed_file):
        return []
    with open(failed_file, encoding="utf-8-sig") as f:
        return [int(line.strip()) for line in f if line.strip().isascii() and line.strip().isdigit()]


def _load_queue_sync(queue_path: str) -> dict[str, int]:
    all_ids: dict[str, int] = {}
    if not os.path.exists(queue_path):
        return all_ids
    with open(queue_path, encoding="utf-8-sig") as f:
        for line in f:
            line_str = line.strip()
            if line_str and not line_str.startswith("#"):
                parts = line_str.split(":")
                uid = seller_id_key(parts[0].strip())
                if uid is not None:
                    c_raw = parts[1].strip() if len(parts) == 2 else ""
                    count = int(c_raw) if (c_raw.isascii() and c_raw.isdigit()) else 0
                    all_ids[uid] = count
    return all_ids


def _load_remaining_cap_sync(meta_file: str) -> int | None:
    if not os.path.exists(meta_file):
        return None
    try:
        with open(meta_file, encoding="utf-8-sig") as f:
            payload = json.load(f)
        if isinstance(payload, dict):
            cap = payload.get("remaining_cap")
            if type(cap) is int and cap >= 0:
                return cap
    except (OSError, ValueError):
        pass
    return None


def _remove_file_if_exists_sync(path: str) -> None:
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


async def _fetch_page_attempts(
    page: int,
    pool: list[str],
    good_proxies: set[str],
    bad_proxies: set[str],
    base_dir: str,
    proxy_errors: dict[str, int] | None,
    require_proxy: bool = False,
) -> list[tuple[str, int]]:
    url = f"https://rmthub.com/ru/funpay?category=top_sellers&filter=all_time&page={page}"

    for attempt in range(1, 4):
        proxy_url = await asyncio.to_thread(_pick_proxy, pool, good_proxies)
        if require_proxy and not proxy_url:
            logger.error(
                f"Страница {page}: все прокси исчерпаны, прямое подключение отключено (fail-closed)."
            )
            return []

        browser: Any = get_browser_for_proxy(proxy_url) if proxy_url else "chrome120"
        proxies_dict: Any = {"http": proxy_url, "https": proxy_url} if proxy_url else None

        try:
            async with requests.AsyncSession(proxies=proxies_dict, impersonate=browser, timeout=8.0) as session:
                resp = await session.get(url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    links = soup.find_all("a", href=re.compile(r"^/ru/funpay/\d+$"))
                    if not links:
                        logger.warning(
                            f"Страница {page} вернула 200 OK, но не содержит ссылок продавцов (капча/Cloudflare). "
                            f"Попытка {attempt}/3..."
                        )
                        if proxy_url:
                            await asyncio.to_thread(
                                mark_proxy,
                                proxy_url,
                                "bad",
                                base_dir,
                                good_proxies,
                                bad_proxies,
                                pool,
                                proxy_errors,
                                False,
                            )
                        await asyncio.sleep(0.5)
                        continue

                    if proxy_url:
                        await asyncio.to_thread(
                            mark_proxy,
                            proxy_url,
                            "good",
                            base_dir,
                            good_proxies,
                            bad_proxies,
                            pool,
                            proxy_errors,
                            False,
                        )

                    user_ids: list[tuple[str, int]] = []
                    for a in links:
                        href = a.get("href")
                        if not isinstance(href, str):
                            continue
                        uid = href.split("/")[-1]
                        chips = a.find_all("span", class_=re.compile(r"MuiChip-label"))
                        val = 0
                        if chips:
                            val_str = chips[-1].text
                            m_val = re.search(r"\d[\d\s\xa0]*", val_str)
                            if m_val:
                                val_clean = re.sub(r"[\s\xa0]+", "", m_val.group(0))
                                if val_clean.isascii() and val_clean.isdigit():
                                    val = int(val_clean)
                        user_ids.append((uid, val))

                    logger.info(f"Страница {page} успешно загружена (Найдено {len(user_ids)} чел)")
                    return user_ids
                elif resp.status_code == 403:
                    if proxy_url:
                        await asyncio.to_thread(
                            mark_proxy,
                            proxy_url,
                            "bad",
                            base_dir,
                            good_proxies,
                            bad_proxies,
                            pool,
                            proxy_errors,
                            True,
                        )
                    logger.warning(f"Страница {page} заблокирована {resp.status_code} (Попытка {attempt}/3)")
                elif resp.status_code == 429:
                    if proxy_url:
                        await asyncio.to_thread(
                            mark_proxy,
                            proxy_url,
                            "bad",
                            base_dir,
                            good_proxies,
                            bad_proxies,
                            pool,
                            proxy_errors,
                            False,
                        )
                    logger.warning(f"Страница {page} заблокирована 429 Too Many Requests (Попытка {attempt}/3)")
                else:
                    if proxy_url:
                        await asyncio.to_thread(
                            mark_proxy,
                            proxy_url,
                            "bad",
                            base_dir,
                            good_proxies,
                            bad_proxies,
                            pool,
                            proxy_errors,
                            False,
                        )
                    logger.warning(f"Страница {page} получила статус {resp.status_code} (Попытка {attempt}/3)")
        except Exception as e:
            if proxy_url:
                await asyncio.to_thread(
                    mark_proxy, proxy_url, "bad", base_dir, good_proxies, bad_proxies, pool, proxy_errors, False
                )
            safe_err = sanitize_proxy_secrets(str(e), proxy_url)
            logger.debug(f"Ошибка при загрузке страницы {page} (попытка {attempt}/3): {safe_err}")

        await asyncio.sleep(0.5)

    logger.error(f"❌ Страница {page} не загрузилась после 3 попыток.")
    return []


async def fetch_page(
    page: int,
    pool: list[str],
    good_proxies: set[str],
    bad_proxies: set[str],
    base_dir: str,
    sem: Any = None,
    proxy_errors: dict[str, int] | None = None,
    require_proxy: bool = False,
) -> list[tuple[str, int]]:
    if sem is not None:
        async with sem:
            return await _fetch_page_attempts(
                page, pool, good_proxies, bad_proxies, base_dir, proxy_errors, require_proxy=require_proxy
            )
    return await _fetch_page_attempts(
        page, pool, good_proxies, bad_proxies, base_dir, proxy_errors, require_proxy=require_proxy
    )


async def worker(
    queue: asyncio.Queue,
    pool: list[str],
    good_proxies: set[str],
    bad_proxies: set[str],
    base_dir: str,
    results: list[Any],
    failed_pages: list[int],
    proxy_errors: dict[str, int],
    results_by_page: dict[int, list[tuple[str, int]]] | None = None,
    require_proxy: bool = False,
) -> None:
    while True:
        try:
            page = queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        if require_proxy:
            ids = await fetch_page(
                page, pool, good_proxies, bad_proxies, base_dir, proxy_errors=proxy_errors, require_proxy=True
            )
        else:
            ids = await fetch_page(page, pool, good_proxies, bad_proxies, base_dir, proxy_errors=proxy_errors)
        if ids:
            results.append(ids)
            if results_by_page is not None:
                results_by_page[page] = ids
        else:
            failed_pages.append(page)

        queue.task_done()


async def main(
    target_count: int | None = None,
    use_failed_only: bool = False,
    reset_queue: bool = False,
    allow_direct_fallback: bool = False,
    base_dir: str | None = None,
) -> bool:
    logger.info("=== ЗАПУСК ПАРСИНГА ОЧЕРЕДИ С RMTHUB ===")
    effective_base_dir = str(resolve_base_dir(base_dir))
    failed_file = os.path.join(effective_base_dir, "failed_pages.txt")
    meta_file = os.path.join(effective_base_dir, ".fetch_queue_meta.json")

    pages_to_load: list[int] = []
    retry_cap: int | None = None

    if use_failed_only:
        saved_fails = await asyncio.to_thread(_load_failed_pages_sync, failed_file)
        if saved_fails:
            pages_to_load = saved_fails
            retry_cap = await asyncio.to_thread(_load_remaining_cap_sync, meta_file)
            logger.info(f"Будут перепаршены только пропущенные страницы: {pages_to_load}")

    effective_retry_mode = bool(use_failed_only and pages_to_load)
    if not pages_to_load:
        if target_count is None:
            try:
                ans = await asyncio.to_thread(
                    input, "Сколько топ-продавцов вы хотите собрать с RMTHub? (Например: 200): "
                )
                ans_clean = ans.strip()
                target_count = int(ans_clean) if (ans_clean.isascii() and ans_clean.isdigit()) else 200
            except Exception:
                target_count = 200

        pages_to_fetch = max(1, math.ceil(target_count / 20))
        pages_to_load = list(range(1, pages_to_fetch + 1))
        logger.info(f"Стягиваем {pages_to_fetch} страниц (Топ-{target_count}) в пуле воркеров...")

    all_proxies = await asyncio.to_thread(load_proxies, effective_base_dir)
    pool, good_proxies, bad_proxies = await asyncio.to_thread(get_rmthub_proxies, all_proxies, effective_base_dir)
    require_proxy = bool(all_proxies and not allow_direct_fallback)

    if require_proxy and not pool:
        logger.error(
            "Все прокси из proxies.txt заблокированы для RMTHub! "
            "Прямое подключение с локального IP отключено (fail-closed)."
        )
        return False

    if not pool:
        logger.warning("Внимание: рабочие прокси не найдены, используем локальный IP (1 воркер).")
    else:
        logger.info(
            f"Загружено {len(pool)} прокси ({len(good_proxies)} проверенных для RMTHub). Начинаем сбор..."
        )

    queue_path = os.path.join(effective_base_dir, "queue.txt")

    all_ids: dict[str, int] = {} if reset_queue else await asyncio.to_thread(_load_queue_sync, queue_path)

    queue: asyncio.Queue = asyncio.Queue()
    for page in pages_to_load:
        queue.put_nowait(page)

    results: list[Any] = []
    results_by_page: dict[int, list[tuple[str, int]]] = {}
    failed_pages: list[int] = []
    proxy_errors: dict[str, int] = {}

    num_workers = min(15, len(pool)) if pool else 1
    workers = [
        asyncio.create_task(
            worker(
                queue,
                pool,
                good_proxies,
                bad_proxies,
                effective_base_dir,
                results,
                failed_pages,
                proxy_errors,
                results_by_page=results_by_page,
                require_proxy=require_proxy,
            )
        )
        for _ in range(num_workers)
    ]

    try:
        await asyncio.gather(*workers)
    except BaseException:
        for w in workers:
            if not w.done():
                w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise

    new_ids: dict[str, int] = {}
    cap_limit = retry_cap if effective_retry_mode else (target_count if not use_failed_only else None)
    for page in sorted(results_by_page):
        for uid, count in results_by_page[page]:
            if uid in new_ids:
                new_ids[uid] = max(new_ids[uid], count)
                continue
            if effective_retry_mode and uid in all_ids:
                all_ids[uid] = max(all_ids[uid], count)
                continue
            if cap_limit is not None and len(new_ids) >= cap_limit:
                break
            new_ids[uid] = count
        if cap_limit is not None and len(new_ids) >= cap_limit:
            break

    for uid, count in new_ids.items():
        all_ids[uid] = count

    logger.info(f"Собрано уникальных продавцов в очереди: {len(all_ids)}")

    if not results and failed_pages:
        logger.warning(f"Неудачные страницы: {len(failed_pages)} шт.")
        await asyncio.to_thread(atomic_write_lines, failed_file, [str(p) for p in failed_pages])
        if cap_limit is not None:
            await asyncio.to_thread(
                atomic_write_json,
                meta_file,
                {"remaining_cap": max(0, cap_limit - len(new_ids))},
            )
        logger.error("Ни одна страница RMTHub не загружена! Существующий queue.txt сохранен без изменений.")
        return False

    lines_to_write = [
        f"{uid}:{count}" for uid, count in sorted(all_ids.items(), key=lambda x: x[1], reverse=True)
    ]
    queue_written = await asyncio.to_thread(atomic_write_lines, queue_path, lines_to_write)
    if not queue_written:
        logger.error(f"Не удалось сохранить очередь в {queue_path}!")
        if failed_pages:
            await asyncio.to_thread(atomic_write_lines, failed_file, [str(p) for p in failed_pages])
        return False

    if failed_pages:
        logger.warning(f"Неудачные страницы: {len(failed_pages)} шт.")
        failed_written = await asyncio.to_thread(atomic_write_lines, failed_file, [str(p) for p in failed_pages])
        if not failed_written:
            logger.error("Не удалось записать failed_pages.txt!")
            return False
        if cap_limit is not None:
            await asyncio.to_thread(
                atomic_write_json,
                meta_file,
                {"remaining_cap": max(0, cap_limit - len(new_ids))},
            )
        logger.warning(f"Очередь обновлена частично; не удалось загрузить {len(failed_pages)} страниц.")
        return False

    logger.success("Все запрошенные страницы успешно обработаны!")
    await asyncio.to_thread(_remove_file_if_exists_sync, failed_file)
    await asyncio.to_thread(_remove_file_if_exists_sync, meta_file)
    logger.success(f"Сохранено в queue.txt ({len(all_ids)} продавцов)!")
    return True


def cli_main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if not asyncio.run(main()):
        sys.exit(1)


if __name__ == "__main__":
    cli_main()
