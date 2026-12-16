from __future__ import annotations

import asyncio
import inspect
import json
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Any

from curl_cffi import requests

from funpay_analytics.core import (
    atomic_write_json,
    atomic_write_lines,
    get_browser_for_proxy,
    get_user_agent_for_browser,
    hide_proxy_credentials,
    load_proxies,
    logger,
    resolve_base_dir,
    sanitize_proxy_secrets,
)
from funpay_analytics.core.locks import interprocess_file_lock
from funpay_analytics.core.seller_report import report_completeness, seller_id_key
from funpay_analytics.scraper.client import (
    FUNPAY_COOKIES,
    ScraperNotFoundError,
    parse_profile as default_parse_profile,
)
from funpay_analytics.scraper.proxy_pool import ping_and_rank as default_ping_and_rank


DEFAULT_MAX_CONCURRENCY = 20

_LIBRARY_WRITE_LOCKS_GUARD = threading.Lock()
_LIBRARY_WRITE_LOCKS: dict[str, threading.Lock] = {}


def _get_library_write_lock(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _LIBRARY_WRITE_LOCKS_GUARD:
        lock = _LIBRARY_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LIBRARY_WRITE_LOCKS[key] = lock
        return lock


def _write_json_locked(
    target_path: str,
    data: Any,
    write_lock: threading.Lock,
    stop_event: threading.Event | None = None,
) -> bool:
    with write_lock:
        if stop_event is not None and stop_event.is_set():
            return True
        return bool(atomic_write_json(target_path, data))


def _write_worker_report_sync(
    reports_dir: str,
    user_id: str,
    res: dict[str, Any],
    library: dict[str, Any],
    atomic_writer: Any,
    cancel_event: threading.Event | None = None,
    io_tracker: tuple[threading.Condition, list[int]] | None = None,
) -> tuple[str, bool, bool]:
    """Resolves destination and atomically writes a worker report under per-seller interprocess lock."""
    canonical_path = os.path.join(reports_dir, f"seller_{user_id}.json")
    safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_id)) or "unknown"
    lock_path = Path(reports_dir) / ".locks" / f"seller_{safe_uid}.lock"
    if io_tracker is not None:
        cond, active_ref = io_tracker
        with cond:
            active_ref[0] += 1
    try:
        with interprocess_file_lock(lock_path):
            if cancel_event is not None and cancel_event.is_set():
                return canonical_path, True, False
            report_path, is_canonical_target = _resolve_worker_report_path(
                reports_dir, user_id, res, library
            )
            os.makedirs(os.path.dirname(report_path), exist_ok=True)
            if cancel_event is not None and cancel_event.is_set():
                return report_path, is_canonical_target, False
            written = bool(atomic_writer(report_path, res))
            return report_path, is_canonical_target, written
    finally:
        if io_tracker is not None:
            cond, active_ref = io_tracker
            with cond:
                active_ref[0] -= 1
                if active_ref[0] <= 0:
                    cond.notify_all()


def _wait_for_worker_io(io_tracker: tuple[threading.Condition, list[int]], timeout: float = 10.0) -> None:
    cond, active_ref = io_tracker
    deadline = time.monotonic() + timeout
    with cond:
        while active_ref[0] > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            cond.wait(timeout=remaining)


def _resolve_base_dir(base_dir: str | Path | None = None) -> str:
    return str(resolve_base_dir(base_dir))


def _resolve_max_concurrency(max_concurrency: int | None) -> int:
    effective_cap = DEFAULT_MAX_CONCURRENCY if max_concurrency is None else max_concurrency
    if isinstance(effective_cap, bool) or not isinstance(effective_cap, int) or effective_cap < 1:
        raise ValueError(f"max_concurrency must be an integer >= 1, got {max_concurrency!r}")
    return effective_cap


async def parse_worker(
    worker_id: int,
    ip_name: str,
    proxy_url: str | None,
    queue: asyncio.Queue,
    results: list[Any],
    library: dict[str, Any],
    stats: dict[str, Any],
    retry_map: dict[str, int] | None = None,
    active_workers: list[int] | None = None,
    base_dir: str | None = None,
    profile_parser: Any = None,
    session_cls: Any = None,
    atomic_writer: Any = None,
    sleep_fn: Any = None,
    cancel_event: threading.Event | None = None,
    io_tracker: tuple[threading.Condition, list[int]] | None = None,
) -> None:
    """Async worker processing sellers from the queue with retry tracking and atomic storage.

    Requires single-event-loop execution: `active_workers`, `library`, `stats`, and `retry_map`
    are updated synchronously between `await` suspension points without a mutex.
    """
    effective_base_dir = _resolve_base_dir(base_dir)
    if retry_map is None:
        retry_map = {}
    if active_workers is None:
        active_workers = [0]
    if profile_parser is None:
        profile_parser = default_parse_profile
    if session_cls is None:
        session_cls = requests.AsyncSession
    if atomic_writer is None:
        atomic_writer = atomic_write_json
    if sleep_fn is None:
        sleep_fn = asyncio.sleep

    proxies: Any = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    consecutive_errors = 0
    browser: Any = get_browser_for_proxy(proxy_url) if proxy_url else "chrome120"
    platform_name = random.choice(("Windows", "macOS"))
    ua = get_user_agent_for_browser(browser, platform=platform_name)

    async with session_cls(proxies=proxies, impersonate=browser, timeout=25.0, cookies=FUNPAY_COOKIES) as client:
        while True:
            try:
                user_id = queue.get_nowait()
            except asyncio.QueueEmpty:
                if active_workers[0] == 0:
                    break
                try:
                    user_id = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    if active_workers[0] == 0 and queue.empty():
                        break
                    continue

            active_workers[0] += 1
            logger.debug(f"[Воркер {worker_id} | IP: {ip_name}] Взял в работу продавца {user_id}")
            start_time = time.time()
            try:
                not_found = False
                try:
                    call_kwargs: dict[str, Any] = {"proxy": proxy_url, "user_agent": ua}
                    try:
                        if "raise_not_found" in inspect.signature(profile_parser).parameters:
                            call_kwargs["raise_not_found"] = True
                    except (TypeError, ValueError):
                        pass
                    res = await profile_parser(client, user_id, **call_kwargs)
                except ScraperNotFoundError:
                    logger.warning(
                        f"[Воркер {worker_id} | IP: {ip_name}] Продавец {user_id} не найден (404). Пропускаем."
                    )
                    library[user_id] = {"status": "not_found", "error": "not_found_404"}
                    stats["not_found_count"] = stats.get("not_found_count", 0) + 1
                    consecutive_errors = 0
                    not_found = True
                    res = None
                except Exception as e:
                    safe_err = sanitize_proxy_secrets(str(e), proxy_url)
                    logger.error(
                        f"[Воркер {worker_id} | IP: {ip_name}] Неожиданная ошибка при парсинге {user_id}: {safe_err}"
                    )
                    res = None
                elapsed = time.time() - start_time

                written = False
                if res:
                    reviews = res.get("total_reviews", 0)
                    rps = reviews / elapsed if elapsed > 0 else 0
                    logger.info(f"[ID {user_id}] ⚡ Скорость: {rps:.1f} о/с (Всего: {elapsed:.1f} с)")

                    reports_dir = os.path.join(effective_base_dir, "reports_v2")
                    report_path, is_canonical_target, written = await asyncio.to_thread(
                        _write_worker_report_sync,
                        reports_dir,
                        user_id,
                        res,
                        library,
                        atomic_writer,
                        cancel_event,
                        io_tracker,
                    )
                    if written:
                        is_partial = bool(res.get("pagination_truncated") or res.get("status") == "partial")
                        if is_canonical_target:
                            lib_entry: dict[str, Any] = {
                                "status": "partial" if is_partial else "completed",
                                "reviews": reviews,
                            }
                            if res.get("truncated_by_limit"):
                                lib_entry["truncated_by_limit"] = True
                            library[user_id] = lib_entry
                        if is_partial:
                            stats["partial_count"] = stats.get("partial_count", 0) + 1
                        consecutive_errors = 0
                        stats["parsed_count"] = stats.get("parsed_count", 0) + 1
                        stats["total_reviews"] = stats.get("total_reviews", 0) + reviews
                        p_key = hide_proxy_credentials(proxy_url) if proxy_url else "Локальный IP"
                        proxy_success = stats.setdefault("proxy_success", {})
                        proxy_success[p_key] = proxy_success.get(p_key, 0) + 1
                    else:
                        logger.error(
                            f"[Воркер {worker_id} | IP: {ip_name}] Ошибка записи файла отчета {report_path}"
                        )

                if not not_found and (not res or not written):
                    consecutive_errors += 1
                    retries = retry_map.get(user_id, 0) + 1
                    retry_map[user_id] = retries
                    if retries < 3:
                        logger.warning(
                            f"[Воркер {worker_id} | IP: {ip_name}] Ошибка (попытка {retries}/3). "
                            f"Возвращаем продавца {user_id} в очередь."
                        )
                        queue.put_nowait(user_id)
                    else:
                        logger.error(
                            f"[Воркер {worker_id} | IP: {ip_name}] Продавец {user_id} превысил лимит попыток ({retries}). Пропускаем."
                        )
                        library[user_id] = {"status": "failed", "error": "max_retries_exceeded"}
                        stats["failed_count"] = stats.get("failed_count", 0) + 1
                    stats["errors"] = stats.get("errors", 0) + 1
            finally:
                active_workers[0] -= 1
                queue.task_done()

            if consecutive_errors >= 3:
                masked_proxy = hide_proxy_credentials(proxy_url) if proxy_url else "Direct"
                logger.error(
                    f"[Воркер {worker_id} | IP: {masked_proxy}] Слишком много ошибок подряд (3). "
                    f"Воркер отключается. (Осталось в очереди: {queue.qsize()})"
                )
                break

            if not queue.empty():
                if proxy_url:
                    await sleep_fn(random.uniform(1.0, 2.0))
                else:
                    await sleep_fn(random.uniform(3.0, 5.0))


async def background_library_saver(
    library: dict[str, Any],
    lock: asyncio.Lock | None = None,
    base_dir: str | None = None,
    write_lock: threading.Lock | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Background task periodically saving library_v2.json to disk."""
    effective_base_dir = _resolve_base_dir(base_dir)
    target_path = os.path.join(effective_base_dir, "library_v2.json")
    active_lock = write_lock if write_lock is not None else _get_library_write_lock(target_path)
    while True:
        await asyncio.sleep(30)
        if lock:
            async with lock:
                lib_copy = library.copy()
        else:
            lib_copy = library.copy()
        saved = await asyncio.to_thread(_write_json_locked, target_path, lib_copy, active_lock, stop_event)
        if saved:
            logger.debug("Фоновое сохранение library_v2.json выполнено.")
        else:
            logger.warning("Фоновое сохранение library_v2.json не удалось.")


def _read_seller_report(report_path: Path, uid: str) -> dict[str, Any]:
    payload = json.loads(report_path.read_text(encoding="utf-8-sig"))
    expected_id = seller_id_key(uid)
    if expected_id is None or not isinstance(payload, dict) or seller_id_key(payload.get("seller_id")) != expected_id:
        raise ValueError(f"В отчёте {report_path.name} ожидался ID продавца {uid}")
    if report_completeness(payload) == "failed":
        raise ValueError(f"Отчёт {report_path.name} имеет статус ошибки")
    if not isinstance(payload.get("categories"), dict):
        raise ValueError(f"В отчёте {report_path.name} отсутствует объект categories")
    total_reviews = payload.get("total_reviews")
    if total_reviews is not None and (type(total_reviews) is not int or total_reviews < 0):
        raise ValueError(f"В отчёте {report_path.name} некорректное число отзывов")
    return payload


def _has_complete_seller_report(reports_dir: str, uid: str) -> bool:
    try:
        payload = _read_seller_report(Path(reports_dir) / f"seller_{uid}.json", uid)
    except (OSError, ValueError):
        return False
    return report_completeness(payload) == "complete"


def _resolve_worker_report_path(
    reports_dir: str,
    user_id: str,
    res: dict[str, Any],
    library: dict[str, Any],
) -> tuple[str, bool]:
    """Selects target path for a worker report without overwriting an existing full report."""
    canonical_path = os.path.join(reports_dir, f"seller_{user_id}.json")
    is_partial = bool(res.get("pagination_truncated") or res.get("status") == "partial")
    is_limited = bool(res.get("truncated_by_limit"))

    if not is_partial and not is_limited:
        return canonical_path, True

    existing_full = _has_complete_seller_report(reports_dir, user_id)

    if existing_full:
        subdir = "samples" if is_limited else "partial"
        return os.path.join(reports_dir, subdir, f"seller_{user_id}.json"), False

    return canonical_path, True


def _load_and_dedup_queue_sync(queue_path: str) -> tuple[list[dict[str, Any]], bool]:
    all_sellers_dict: dict[str, int] = {}
    non_empty_lines = 0
    invalid_lines = 0
    with open(queue_path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            non_empty_lines += 1
            parts = line.split(":")
            uid = seller_id_key(parts[0].strip())
            if uid is None:
                invalid_lines += 1
                continue
            c_raw = parts[1].strip() if len(parts) > 1 else ""
            count = int(c_raw) if (c_raw.isascii() and c_raw.isdigit()) else 0
            all_sellers_dict[uid] = count

    if invalid_lines > 0:
        logger.warning(f"В очереди {queue_path} пропущено {invalid_lines} некорректных строк.")

    if non_empty_lines > 0 and not all_sellers_dict:
        logger.error(f"Файл очереди {queue_path} не содержит ни одного валидного ID продавца и не будет перезаписан.")
        return [], False

    all_sellers = [{"uid": u, "count": c} for u, c in all_sellers_dict.items()]
    write_ok = atomic_write_lines(queue_path, [f"{s['uid']}:{s['count']}" for s in all_sellers])
    return all_sellers, write_ok


def _next_backup_path(base_path: str) -> str:
    candidate = f"{base_path}.bak"
    if not os.path.exists(candidate):
        return candidate
    idx = 1
    while os.path.exists(f"{base_path}.bak.{idx}"):
        idx += 1
    return f"{base_path}.bak.{idx}"


def _load_library_sync(library_path: str) -> tuple[dict[str, Any], bool]:
    if not os.path.exists(library_path):
        return {}, True
    try:
        with open(library_path, encoding="utf-8-sig") as f:
            loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError(f"Ожидается словарь (dict), получен {type(loaded).__name__}")
            sanitized: dict[str, Any] = {}
            bad_entries = 0
            for k, v in loaded.items():
                if isinstance(v, dict):
                    sanitized[str(k)] = v
                else:
                    bad_entries += 1
            if bad_entries:
                logger.warning(f"В {library_path} проигнорировано {bad_entries} поврежденных записей.")
            return sanitized, True
    except json.decoder.JSONDecodeError as e:
        backup_path = _next_backup_path(library_path)
        logger.error(f"Ошибка загрузки library_v2.json: {e}. Создается бэкап {backup_path} и начинается новая база.")
        os.replace(library_path, backup_path)
        return {}, True
    except Exception as e:
        logger.error(f"Не удалось безопасно прочитать {library_path}: {e}. Операция остановлена во избежание потери данных.")
        return {}, False


def _collect_market_summary_sync(reports_dir: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    cat_counts: dict[str, int] = {}
    summary: list[dict[str, Any]] = []
    if not os.path.exists(reports_dir):
        return summary, cat_counts
    for path in sorted(Path(reports_dir).iterdir()):
        if path.suffix != ".json":
            continue
        uid = seller_id_key(path.stem.removeprefix("seller_"))
        if uid is None or path.name != f"seller_{uid}.json":
            logger.warning(f"Пропущен неканонический файл отчёта {path.name}")
            continue
        try:
            res = _read_seller_report(path, uid)
        except (OSError, ValueError) as exc:
            logger.warning(f"Пропущен отчёт {path.name}: {exc}")
            continue
        summary.append(res)
        if report_completeness(res) != "complete":
            continue
        for cat, data in res["categories"].items():
            reviews = data.get("reviews") if isinstance(data, dict) else None
            if isinstance(reviews, list):
                cat_counts[cat] = cat_counts.get(cat, 0) + len(reviews)
    summary.sort(key=lambda x: (x.get("total_reviews") or 0), reverse=True)
    return summary, cat_counts


async def mass_parse(
    library: dict[str, Any],
    stats: dict[str, Any],
    base_dir: str | None = None,
    worker_fn: Any = None,
    ranker: Any = None,
    proxy_loader: Any = None,
    max_concurrency: int | None = None,
) -> list[Any] | None:
    """Orchestrates pool of async workers to drain queue.txt."""
    effective_cap = _resolve_max_concurrency(max_concurrency)
    effective_base_dir = _resolve_base_dir(base_dir)
    queue_path = os.path.join(effective_base_dir, "queue.txt")
    if not await asyncio.to_thread(os.path.exists, queue_path):
        logger.error("Файл queue.txt не найден! Сначала запустите fetch_ids.py")
        stats["missing_queue"] = True
        return None

    if worker_fn is None:
        worker_fn = parse_worker
    if ranker is None:
        ranker = default_ping_and_rank
    if proxy_loader is None:
        proxy_loader = load_proxies

    all_sellers, queue_saved = await asyncio.to_thread(_load_and_dedup_queue_sync, queue_path)
    if not all_sellers and not queue_saved:
        stats["invalid_queue"] = True
        return None
    if not queue_saved:
        logger.warning(f"Не удалось перезаписать дедуплицированный {queue_path}.")

    logger.info(f"Загружено {len(all_sellers)} продавцов из очереди.")
    reports_dir = os.path.join(effective_base_dir, "reports_v2")

    def _should_skip_seller(uid: str) -> bool:
        entry = library.get(uid)
        if not isinstance(entry, dict):
            return False
        status = entry.get("status")
        if status == "not_found":
            return True
        if status == "completed":
            if entry.get("truncated_by_limit"):
                return False
            if _has_complete_seller_report(reports_dir, uid):
                return True
            logger.warning(
                f"Продавец {uid} отмечен completed в библиотеке, но полный отчёт отсутствует или не прошёл проверку. Перепарсим."
            )
            return False
        return False

    top_ids = await asyncio.to_thread(
        lambda: [s for s in all_sellers if not _should_skip_seller(str(s["uid"]))]
    )
    logger.info(f"К парсингу (осталось): {len(top_ids)} чел.")

    if not top_ids:
        logger.info("Все продавцы из очереди уже успешно спарсены!")
        return []

    top_ids.sort(key=lambda x: int(str(x["count"])), reverse=True)
    logger.info("Топ 10 следующих к парсингу:")
    for s in top_ids[:10]:
        logger.info(f"  ID {s['uid']} - {s['count']} отзывов")

    loader_accepts_base_dir = False
    try:
        loader_params = inspect.signature(proxy_loader).parameters
        loader_accepts_base_dir = "base_dir" in loader_params or any(
            p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            )
            for p in loader_params.values()
        )
    except (TypeError, ValueError):
        loader_accepts_base_dir = False

    if loader_accepts_base_dir:
        proxy_list = await asyncio.to_thread(proxy_loader, effective_base_dir)
    else:
        proxy_list = await asyncio.to_thread(proxy_loader)

    available_ips = await ranker(proxy_list)

    logger.info("[Этап 2] Умное распределение задач...")
    queue: asyncio.Queue = asyncio.Queue()
    for s in top_ids:
        queue.put_nowait(s["uid"])

    library_path = os.path.join(effective_base_dir, "library_v2.json")
    lib_write_lock = _get_library_write_lock(library_path)
    saver_stop_event = threading.Event()
    saver_task = asyncio.create_task(
        background_library_saver(
            library,
            base_dir=effective_base_dir,
            write_lock=lib_write_lock,
            stop_event=saver_stop_event,
        )
    )

    retry_map: dict[str, int] = {}
    active_workers = [0]
    workers = []

    worker_cancel_event = threading.Event()
    worker_io_tracker: tuple[threading.Condition, list[int]] = (threading.Condition(), [0])
    try:
        worker_sig_params = set(inspect.signature(worker_fn).parameters)
    except (TypeError, ValueError):
        worker_sig_params = set()

    for i, ip_info in enumerate(available_ips[:effective_cap]):
        if queue.empty():
            break

        extra_worker_kwargs: dict[str, Any] = {}
        if "cancel_event" in worker_sig_params:
            extra_worker_kwargs["cancel_event"] = worker_cancel_event
        if "io_tracker" in worker_sig_params:
            extra_worker_kwargs["io_tracker"] = worker_io_tracker

        worker_task = asyncio.create_task(
            worker_fn(
                i + 1,
                ip_info["name"],
                ip_info["url"],
                queue,
                [],
                library,
                stats,
                retry_map,
                active_workers,
                effective_base_dir,
                **extra_worker_kwargs,
            )
        )
        workers.append(worker_task)

    try:
        await asyncio.gather(*workers)
    except BaseException:
        worker_cancel_event.set()
        for w in workers:
            if not w.done():
                w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await asyncio.to_thread(_wait_for_worker_io, worker_io_tracker)
        raise
    finally:
        await asyncio.to_thread(_wait_for_worker_io, worker_io_tracker)
        saver_stop_event.set()
        saver_task.cancel()
        try:
            await saver_task
        except asyncio.CancelledError:
            pass
        lib_final = library.copy()
        saved_lib = await asyncio.to_thread(
            _write_json_locked, library_path, lib_final, lib_write_lock
        )
        if not saved_lib:
            logger.error("Не удалось сохранить итоговый library_v2.json!")
            stats["library_save_failed"] = True

    if not queue.empty():
        unprocessed = queue.qsize()
        stats["unprocessed_count"] = unprocessed
        logger.error(
            f"[ОШИБКА ОЧЕРЕДИ] Все воркеры отключились из-за ошибок, в очереди осталось {unprocessed} "
            "необработанных задач! Парсинг не завершён."
        )
    else:
        stats["unprocessed_count"] = 0

    return []


async def run_pipeline(
    base_dir: str | None = None,
    mass_parser: Any = None,
    max_concurrency: int | None = None,
) -> bool:
    """Main execution pipeline: loads library, runs mass_parse, and generates market summaries."""
    if max_concurrency is not None:
        _resolve_max_concurrency(max_concurrency)
    effective_base_dir = _resolve_base_dir(base_dir)
    if mass_parser is None:
        mass_parser = mass_parse

    logger.info("=== ЗАПУСК МАССОВОГО ПАРСЕРА ===")

    library_path = os.path.join(effective_base_dir, "library_v2.json")
    library, loaded_ok = await asyncio.to_thread(_load_library_sync, library_path)
    if not loaded_ok:
        return False

    stats: dict[str, Any] = {
        "parsed_count": 0,
        "total_reviews": 0,
        "errors": 0,
        "failed_count": 0,
        "proxy_success": {},
    }
    global_start = time.time()
    interrupted = False
    missing_input = False
    report_save_failed = False

    try:
        mass_kwargs: dict[str, Any] = {"base_dir": effective_base_dir}
        if max_concurrency is not None:
            try:
                if "max_concurrency" in inspect.signature(mass_parser).parameters:
                    mass_kwargs["max_concurrency"] = max_concurrency
            except (TypeError, ValueError):
                pass
        mass_res = await mass_parser(library, stats, **mass_kwargs)
        if mass_res is None or stats.get("missing_queue"):
            missing_input = True
    except (KeyboardInterrupt, asyncio.CancelledError):
        interrupted = True
        saved_on_interrupt = await asyncio.to_thread(
            _write_json_locked, library_path, library.copy(), _get_library_write_lock(library_path)
        )
        if saved_on_interrupt:
            logger.warning("Парсинг прерван пользователем (Ctrl+C). Прогресс сохранен.")
        else:
            logger.error("Парсинг прерван пользователем (Ctrl+C), но не удалось сохранить library_v2.json!")
            report_save_failed = True
    finally:
        global_elapsed = time.time() - global_start
        cat_counts: dict[str, int] = {}

        reports_dir = os.path.join(effective_base_dir, "reports_v2")
        if not missing_input and await asyncio.to_thread(os.path.exists, reports_dir):
            summary, cat_counts = await asyncio.to_thread(_collect_market_summary_sync, reports_dir)
            saved_v1 = await asyncio.to_thread(
                atomic_write_json, os.path.join(effective_base_dir, "market_report.json"), summary
            )
            saved_v2 = await asyncio.to_thread(
                atomic_write_json, os.path.join(effective_base_dir, "market_report_v2.json"), summary
            )
            if not saved_v2 or not saved_v1:
                failed_names = [
                    name
                    for name, ok in (("market_report_v2.json", saved_v2), ("market_report.json", saved_v1))
                    if not ok
                ]
                logger.error(f"Ошибка сохранения итоговых файлов отчета: {', '.join(failed_names)}!")
                report_save_failed = True

        mins = int(global_elapsed // 60)
        secs = int(global_elapsed % 60)
        avg_speed = stats["total_reviews"] / global_elapsed if global_elapsed > 0 else 0

        best_proxy = "Нет данных"
        if stats.get("proxy_success"):
            best_proxy = max(stats["proxy_success"].items(), key=lambda x: x[1])[0]

        best_cat_count = "Нет данных"
        if cat_counts:
            b_cat_c = max(cat_counts.items(), key=lambda x: x[1])
            best_cat_count = f"{b_cat_c[0]} ({b_cat_c[1]} отз.)"

        logger.info("========================================")
        logger.info("=== ИТОГОВАЯ СТАТИСТИКА ПАРСИНГА ===")
        logger.info("========================================")
        logger.info(f"Время сессии:                  {mins}м {secs}с")
        logger.info(f"Пропарсено продавцов:          {stats['parsed_count']}")
        logger.info(f"Собрано отзывов:               {stats['total_reviews']}")
        logger.info(f"Количество ошибок:             {stats['errors']}")
        logger.info(f"Средняя скорость:              {avg_speed:.1f} о/с")
        logger.info(f"Самая отзывчивая категория:    {best_cat_count}")
        logger.info(f"Самый стабильный прокси:       {hide_proxy_credentials(best_proxy)}")
        if stats.get("failed_count", 0) > 0:
            logger.warning(f"Неудачных продавцов (превышен лимит попыток): {stats['failed_count']}")
        if stats.get("unprocessed_count", 0) > 0:
            logger.error(f"Необработанных продавцов (сбой воркеров): {stats['unprocessed_count']}")
        if stats.get("partial_count", 0) > 0:
            logger.warning(f"Частично собранных продавцов: {stats['partial_count']}")
        logger.info("========================================")

    if interrupted or missing_input or report_save_failed or stats.get("library_save_failed"):
        return False
    if stats.get("unprocessed_count", 0) > 0:
        return False
    if stats.get("failed_count", 0) > 0:
        return False
    if stats.get("partial_count", 0) > 0:
        return False
    return True
