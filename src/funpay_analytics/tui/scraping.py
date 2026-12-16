import asyncio
import inspect
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from curl_cffi import requests
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from funpay_analytics.core import (
    atomic_write_json,
    extract_user_id,
    get_browser_for_proxy,
    get_user_agent_for_browser,
    load_proxies,
    sanitize_proxy_secrets,
)
from funpay_analytics.core.locks import interprocess_file_lock
from funpay_analytics.core.money import sum_review_prices_minor
from funpay_analytics.core.seller_report import seller_id_key
from funpay_analytics.scraper.client import FUNPAY_COOKIES, parse_profile
from funpay_analytics.tui.console import FP_BLUE, FP_WHITE, async_confirm, async_input, async_prompt, console
from funpay_analytics.tui.market_report import show_market_analytics


def _accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        return kwarg in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _accepts_base_dir(fn: Callable[..., Any]) -> bool:
    return _accepts_kwarg(fn, "base_dir")


def _write_seller_report_sync(
    target_dir: Path,
    out_file: Path,
    res: dict[str, Any],
    *,
    lock_path: Path | None = None,
) -> bool:
    if lock_path is not None:
        with interprocess_file_lock(lock_path):
            target_dir.mkdir(parents=True, exist_ok=True)
            return bool(atomic_write_json(str(out_file), res))
    target_dir.mkdir(parents=True, exist_ok=True)
    return bool(atomic_write_json(str(out_file), res))


def _count_queue_sellers_sync(queue_file: Path) -> int:
    if not queue_file.exists():
        return 0
    with open(queue_file, encoding="utf-8-sig") as f:
        count = 0
        for line in f:
            line_s = line.strip()
            if not line_s or line_s.startswith("#"):
                continue
            uid = seller_id_key(line_s.split(":")[0].strip())
            if uid is not None:
                count += 1
        return count


def _report_revision(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


async def run_full_pipeline(
    base_dir: Path,
    *,
    collect_sellers: Callable[..., Awaitable[bool]],
    parse_market: Callable[..., Awaitable[bool]],
) -> None:
    try:
        console.print(f"\n[bold {FP_BLUE}]═══ ПОЛНЫЙ ЦИКЛ ПАРСИНГА РЫНКА (RMTHub ➔ FunPay ➔ Отчет) ═══[/bold {FP_BLUE}]\n")

        queue_file = base_dir / "queue.txt"
        q_count = await asyncio.to_thread(_count_queue_sellers_sync, queue_file)
        has_queue = q_count > 0
        refetch = True

        if has_queue:
            console.print(f"[{FP_BLUE}]Найдена готовая очередь:[/{FP_BLUE}] [bold {FP_WHITE}]{q_count}[/bold {FP_WHITE}] [{FP_BLUE}]продавцов в queue.txt[/{FP_BLUE}]")
            use_existing = await async_confirm(f"[{FP_WHITE}]Использовать текущую очередь продавцов?[/{FP_WHITE}]", default=True)
            refetch = not use_existing
            reset_queue = not use_existing
        else:
            reset_queue = False

        if refetch:
            failed_file = base_dir / "failed_pages.txt"
            use_failed = False
            if failed_file.exists() and failed_file.stat().st_size > 0:
                use_failed = await async_confirm(f"[{FP_WHITE}]Найден файл failed_pages.txt. Перепарсить только упавшие страницы?[/{FP_WHITE}]", default=True)

            if use_failed:
                collect_kwargs: dict[str, Any] = {"use_failed_only": True}
                if _accepts_base_dir(collect_sellers):
                    collect_kwargs["base_dir"] = str(base_dir)
                fetch_ok = await collect_sellers(**collect_kwargs)
            else:
                console.print(f"\n[bold {FP_BLUE}]1. Сбор топа продавцов с RMTHub...[/bold {FP_BLUE}]")
                target = await async_prompt(f"[{FP_WHITE}]Сколько топ-продавцов собрать с RMTHub?[/{FP_WHITE}]", default="100")
                target_clean = target.strip()
                if not target_clean:
                    target_count = 100
                elif target_clean.isascii() and target_clean.isdigit() and int(target_clean) > 0:
                    target_count = int(target_clean)
                else:
                    console.print(
                        f"\n[bold red]❌ Некорректное количество продавцов: '{escape(target_clean)}'. "
                        "Введите положительное целое число.[/bold red]"
                    )
                    await async_input("\nНажмите Enter для возврата в меню...")
                    return

                pages = max(1, (target_count + 19) // 20)
                console.print(f"[{FP_BLUE}]Стягиваем {pages} страниц с rmthub.com...[/{FP_BLUE}]")
                collect_kwargs = {"target_count": target_count, "reset_queue": reset_queue}
                if _accepts_base_dir(collect_sellers):
                    collect_kwargs["base_dir"] = str(base_dir)
                fetch_ok = await collect_sellers(**collect_kwargs)

            if fetch_ok is False:
                console.print("\n[bold red]❌ Сбор очереди с RMTHub завершился с ошибкой. Массовый парсинг отменен.[/bold red]")
                await async_input("\nНажмите Enter для возврата в меню...")
                return

        console.print(f"\n[bold {FP_BLUE}]2. Запуск массового параллельного парсера FunPay...[/bold {FP_BLUE}]")
        report_v2_path = base_dir / "market_report_v2.json"
        report_v1_path = base_dir / "market_report.json"
        prev_v2 = await asyncio.to_thread(_report_revision, report_v2_path)
        prev_v1 = await asyncio.to_thread(_report_revision, report_v1_path)
        success = await parse_market(base_dir=str(base_dir)) if _accepts_base_dir(parse_market) else await parse_market()
        curr_v2 = await asyncio.to_thread(_report_revision, report_v2_path)
        curr_v1 = await asyncio.to_thread(_report_revision, report_v1_path)
        v2_updated = curr_v2 is not None and curr_v2 != prev_v2
        v1_updated = curr_v1 is not None and curr_v1 != prev_v1
        updated_path: Path | None = report_v2_path if v2_updated else (report_v1_path if v1_updated else None)
        if success is False:
            console.print(
                "\n[bold red][!] Внимание: Парсинг завершился с ошибками: часть задач не удалось обработать или сохранить![/bold red]"
            )
            if updated_path is not None:
                console.print(f"[bold {FP_BLUE}]Отчет обновлен в {updated_path.name}[/bold {FP_BLUE}]")
        elif updated_path is not None:
            console.print(f"\n[bold {FP_BLUE}]✅ Массовый парсинг завершен! Отчет обновлен в {updated_path.name}[/bold {FP_BLUE}]")
        else:
            console.print(f"\n[bold {FP_BLUE}]Массовый парсинг завершен. Новый отчёт не записан.[/bold {FP_BLUE}]")
        if updated_path is None and (curr_v2 is not None or curr_v1 is not None):
            console.print("Будет показана предыдущая сводка.")
        await async_input("\nНажмите Enter для просмотра аналитики...")
        if updated_path is not None and _accepts_kwarg(show_market_analytics, "report_file"):
            await asyncio.to_thread(show_market_analytics, base_dir, report_file=updated_path)
        else:
            await asyncio.to_thread(show_market_analytics, base_dir)
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print(f"\n[bold {FP_BLUE}][!] Сбор рынка прерван пользователем.[/bold {FP_BLUE}]")
        raise

async def run_single_seller_parse(base_dir: Path) -> None:
    try:
        console.print(f"\n[bold {FP_BLUE}]═══ ПАРСИНГ ОДНОГО ПРОДАВЦА ПО ID ═══[/bold {FP_BLUE}]")
        user_input = await async_prompt(
            f"[bold {FP_WHITE}]Введите ID пользователя FunPay или ссылку на профиль[/bold {FP_WHITE}]",
            default="1804150"
        )

        user_id = seller_id_key(extract_user_id(user_input))
        if not user_id:
            safe_input = escape(user_input.strip())
            console.print(f"\n[bold {FP_WHITE}]❌ '{safe_input}' — это текстовый никнейм, а не ID![/bold {FP_WHITE}]")
            console.print(f"[{FP_BLUE}]На FunPay профили адресуются только по числовому ID пользователя или ссылке.[/{FP_BLUE}]")
            console.print(f"[{FP_BLUE}]Пример: 14273448 или https://funpay.com/users/14273448/[/{FP_BLUE}]")
            await async_input("\nНажмите Enter для возврата в меню...")
            return

        limit_raw = await async_prompt(
            f"[bold {FP_WHITE}]Сколько последних отзывов собрать? ([bold {FP_BLUE}]Enter[/bold {FP_BLUE}] = все, или число, напр. 500)[/bold {FP_WHITE}]",
            default="все"
        )
        limit_clean = limit_raw.strip()
        if not limit_clean or limit_clean.casefold() in ("все", "all"):
            max_reviews = None
        elif limit_clean.isascii() and limit_clean.isdigit() and int(limit_clean) > 0:
            max_reviews = int(limit_clean)
        else:
            console.print(
                f"\n[bold red]❌ Некорректный лимит отзывов: '{escape(limit_clean)}'. "
                "Укажите 'все' или положительное целое число.[/bold red]"
            )
            await async_input("\nНажмите Enter для возврата в меню...")
            return

        proxies = await asyncio.to_thread(load_proxies, base_dir)
        good_path = base_dir / "good_proxies.txt"
        has_good = good_path.exists() and good_path.stat().st_size > 0
        if not has_good:
            console.print(f"[bold {FP_BLUE}][!] Внимание: good_proxies.txt пуст. Запустите калибровку (пункт 2) или будет произведена попытка прямого соединения / доступных прокси.[/bold {FP_BLUE}]")

        if not proxies:
            proxy_candidates: list[str | None] = [None]
        else:
            console.print(f"[{FP_BLUE}]Найдено {len(proxies)} прокси. Используем доступные узлы...[/{FP_BLUE}]")
            proxy_candidates = list(proxies[:5])
            if None not in proxy_candidates:
                proxy_candidates.append(None)

        res = None
        start_time = time.time()
        for idx, proxy in enumerate(proxy_candidates):
            browser = get_browser_for_proxy(proxy)
            headers = {
                "User-Agent": get_user_agent_for_browser(browser)
            }
            if idx > 0:
                console.print(f"[{FP_BLUE}]Повтор с резервным прокси ({idx + 1}/{len(proxy_candidates)})...[/{FP_BLUE}]")

            try:
                async with requests.AsyncSession(
                    impersonate=browser,
                    proxies={"http": proxy, "https": proxy} if proxy else None,
                    timeout=30.0,
                    cookies=FUNPAY_COOKIES,
                ) as client:
                    with Progress(SpinnerColumn(style=FP_BLUE), TextColumn(f"[bold {FP_WHITE}]Сбор профиля, активных лотов и отзывов..."), transient=True) as progress:
                        progress.add_task("parse", total=None)
                        res = await parse_profile(client, user_id, proxy=proxy, user_agent=headers['User-Agent'], max_reviews=max_reviews)
                if res:
                    break
            except Exception as e:
                safe_err = sanitize_proxy_secrets(str(e), proxy)
                console.print(f"[{FP_BLUE}]Сбой узла: {escape(safe_err)}[/{FP_BLUE}]")

        elapsed = time.time() - start_time

        if not res:
            console.print(f"[bold {FP_WHITE}]❌ Не удалось спарсить пользователя {escape(str(user_id))}. Проверьте доступность профиля.[/bold {FP_WHITE}]")
            await async_input("\nНажмите Enter...")
            return

        username = res.get("username", "Неизвестно")
        safe_username = escape(str(username))
        total_reviews = res.get("total_reviews", 0)
        categories = res.get("categories", {})
        is_limited = bool(res.get("truncated_by_limit"))
        is_partial = bool(res.get("pagination_truncated") or res.get("status") == "partial")

        if is_partial:
            status_banner = f"⚠️ Сбор завершен частично (неполная пагинация) за {elapsed:.2f} сек!"
            reviews_label = "Собрано отзывов (неполный сбор):"
        elif is_limited:
            status_banner = f"⚠️ Выборка по лимиту завершена за {elapsed:.2f} сек!"
            reviews_label = "Собрано отзывов (выборка по лимиту):"
        else:
            status_banner = f"✅ Успешно обработан за {elapsed:.2f} сек!"
            reviews_label = "Всего отзывов:"

        console.print(f"\n[bold {FP_BLUE}]{status_banner}[/bold {FP_BLUE}]")

        console.print(Panel(
            f"[{FP_BLUE}]Никнейм:[/{FP_BLUE}] [bold {FP_WHITE}]{safe_username}[/bold {FP_WHITE}] [{FP_BLUE}](ID: {user_id})[/{FP_BLUE}]\n"
            f"[{FP_BLUE}]{reviews_label}[/{FP_BLUE}] [bold {FP_BLUE}]{total_reviews:,}[/bold {FP_BLUE}]\n"
            f"[{FP_BLUE}]Скорость сбора:[/{FP_BLUE}] [bold {FP_WHITE}]{total_reviews / elapsed if elapsed > 0 else 0:.1f} отз/сек[/bold {FP_WHITE}]\n"
            f"[{FP_BLUE}]Категорий с продажами:[/{FP_BLUE}] [bold {FP_BLUE}]{len(categories)}[/bold {FP_BLUE}]",
            title=f"[bold {FP_WHITE}]👤 Профиль: {safe_username}[/bold {FP_WHITE}]",
            border_style=FP_BLUE
        ))

        table = Table(
            title=f"[bold {FP_WHITE}]Категории и объемы продаж[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
            header_style=f"bold {FP_BLUE}"
        )
        table.add_column("Категория", style=f"bold {FP_WHITE}")
        table.add_column("Отзывов", justify="right", style=FP_WHITE)
        table.add_column("Сумма по отзывам", justify="right", style=f"bold {FP_BLUE}")
        table.add_column("Кандидатов лотов", justify="right", style=f"bold {FP_BLUE}")

        for cat_name, cat_data in categories.items():
            revs = (cat_data.get("reviews") or []) if isinstance(cat_data, dict) else []
            lots = (cat_data.get("candidate_lots") or []) if isinstance(cat_data, dict) else []
            total_sum = sum_review_prices_minor(revs) / 100
            table.add_row(escape(str(cat_name)), str(len(revs)), f"{total_sum:,.2f} RUB", str(len(lots)))

        console.print(table)

        reports_dir = base_dir / "reports_v2"
        lock_path: Path | None = None
        if is_limited:
            limit_tag = res.get("max_reviews") if res.get("max_reviews") is not None else "limited"
            target_dir = reports_dir / "samples"
            out_path = target_dir / f"seller_{user_id}_limit_{limit_tag}.json"
        elif is_partial:
            target_dir = reports_dir / "partial"
            out_path = target_dir / f"seller_{user_id}.json"
        else:
            target_dir = reports_dir
            out_path = target_dir / f"seller_{user_id}.json"
            safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_id)) or "unknown"
            lock_path = reports_dir / ".locks" / f"seller_{safe_uid}.lock"

        out_file = str(out_path)
        safe_out_file = escape(out_file)
        if await asyncio.to_thread(_write_seller_report_sync, target_dir, out_path, res, lock_path=lock_path):
            if is_limited or is_partial:
                console.print(
                    f"[{FP_BLUE}]Неполный/ограниченный снимок сохранен отдельно в {safe_out_file} "
                    f"(основной полный отчет не перезаписан)[/{FP_BLUE}]"
                )
            else:
                console.print(f"[{FP_BLUE}]Отчет сохранен в {safe_out_file}[/{FP_BLUE}]")
        else:
            console.print(f"[bold red]❌ Не удалось сохранить отчет в {safe_out_file}[/bold red]")
        await async_input("\nНажмите Enter для возврата в меню...")
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print(f"\n[bold {FP_BLUE}][!] Парсинг продавца прерван пользователем.[/bold {FP_BLUE}]")
        raise
