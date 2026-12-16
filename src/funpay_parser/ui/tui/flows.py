"""Interactive async TUI scenario flows invoking AppServices (zero SQL)."""

from __future__ import annotations

import asyncio
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import TextIO

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

from funpay_parser.collectors.funpay import ScraperNotFoundError
from funpay_parser.collectors.proxies import extract_seller_id, load_proxies_file
from funpay_parser.domain.models import ProxyScope
from funpay_parser.logging import sanitize_proxy_secrets
from funpay_parser.services.container import AppServices
from funpay_parser.services.scrape_service import ScrapeProgressEvent
from funpay_parser.ui.tui.console import FP_BLUE, FP_WHITE, async_input, async_prompt, console
from funpay_parser.ui.tui.renderers import (
    render_market_analytics,
    render_proxy_results,
    render_run_result,
    render_seller_card,
)


def _open_proxy_file_windows(proxy_file: Path) -> None:
    if sys.platform != "win32":
        return
    try:
        os.startfile(str(proxy_file))
    except Exception:
        subprocess.Popen(["notepad.exe", str(proxy_file)])


async def _prompt_positive_int(
    prompt_text: str,
    *,
    default: str,
    stream: TextIO | None,
    out: Console,
) -> int:
    while True:
        raw = await async_prompt(
            prompt_text,
            default=default,
            stream=stream,
            target_console=out,
        )
        cleaned = raw.strip()
        if cleaned.isascii() and cleaned.isdigit() and int(cleaned) >= 1:
            return int(cleaned)
        out.print("[red]Некорректное значение. Введите целое число >= 1.[/red]")


async def _prompt_optional_positive_int(
    prompt_text: str,
    *,
    default: str,
    stream: TextIO | None,
    out: Console,
) -> int | None:
    while True:
        raw = await async_prompt(
            prompt_text,
            default=default,
            stream=stream,
            target_console=out,
        )
        cleaned = raw.strip().lower()
        if cleaned in ("все", "all", "нет", "none"):
            return None
        if cleaned.isascii() and cleaned.isdigit() and int(cleaned) >= 1:
            return int(cleaned)
        out.print("[red]Некорректное значение. Введите целое число >= 1 или 'все'.[/red]")


async def _prompt_nonneg_float(
    prompt_text: str,
    *,
    default: str,
    stream: TextIO | None,
    out: Console,
) -> float:
    while True:
        raw = await async_prompt(
            prompt_text,
            default=default,
            stream=stream,
            target_console=out,
        )
        cleaned = raw.strip().replace(",", ".")
        try:
            val = float(cleaned)
        except ValueError:
            val = math.nan
        if math.isfinite(val) and val >= 0:
            return val
        out.print("[red]Некорректное значение. Введите конечное число >= 0.[/red]")


async def run_market_analytics_view(
    services: AppServices,
    *,
    target_console: Console | None = None,
    stream: TextIO | None = None,
) -> None:
    """Interactive market analytics screen with latest-run / global switch and export."""
    out = console if target_console is None else target_console
    latest_run = await asyncio.to_thread(services.runs_repo.get_latest_run)
    use_latest = latest_run is not None

    while True:
        run_id = latest_run.run_id if (use_latest and latest_run is not None) else None
        title = (
            f"Аналитика последнего запуска #{run_id}"
            if run_id is not None
            else "Глобальная аналитика (вся база SQLite)"
        )
        analytics = await asyncio.to_thread(services.analytics.get_market_analytics, run_id=run_id)
        render_market_analytics(analytics, title=title, target_console=out)

        out.print()
        if latest_run is not None:
            toggle_label = (
                "Переключиться на ВСЮ базу" if use_latest else f"Показать последний запуск #{latest_run.run_id}"
            )
            out.print(f"  [bold {FP_BLUE}]1.[/bold {FP_BLUE}] {toggle_label}")
        out.print(f"  [bold {FP_BLUE}]2.[/bold {FP_BLUE}] Экспортировать в JSON")
        out.print(f"  [bold {FP_BLUE}]3.[/bold {FP_BLUE}] Экспортировать в CSV")
        out.print(f"  [bold {FP_BLUE}]0.[/bold {FP_BLUE}] Назад в меню")

        valid_choices = ["0", "1", "2", "3"] if latest_run is not None else ["0", "2", "3"]
        choice = await async_prompt(
            f"[bold {FP_BLUE}]Выбор[/bold {FP_BLUE}]",
            choices=valid_choices,
            default="0",
            stream=stream,
            target_console=out,
        )
        if choice == "0":
            return
        if choice == "1" and latest_run is not None:
            use_latest = not use_latest
            continue
        if choice == "2":
            out_path = await asyncio.to_thread(
                services.export_service.export_market_json,
                services.settings.data_dir / "exports" / "market_analytics.json",
                run_id=run_id,
            )
            out.print(f"[green]JSON сохранён:[/green] {escape(str(out_path))}")
        elif choice == "3":
            out_path = await asyncio.to_thread(
                services.export_service.export_market_csv,
                services.settings.data_dir / "exports" / "market_analytics.csv",
                run_id=run_id,
            )
            out.print(f"[green]CSV сохранён:[/green] {escape(str(out_path))}")


async def run_full_scrape_view(
    services: AppServices,
    *,
    target_console: Console | None = None,
    stream: TextIO | None = None,
) -> None:
    """Interactive screen to run RMTHub -> FunPay -> SQLite market scrape."""
    out = console if target_console is None else target_console
    target_count = await _prompt_positive_int(
        f"[bold {FP_BLUE}]Сколько топ-продавцов собрать с RMTHub?[/bold {FP_BLUE}]",
        default="200",
        stream=stream,
        out=out,
    )
    max_reviews = await _prompt_optional_positive_int(
        f"[bold {FP_BLUE}]Лимит отзывов на продавца ('все' или число)[/bold {FP_BLUE}]",
        default="все",
        stream=stream,
        out=out,
    )
    max_age_hours = await _prompt_nonneg_float(
        f"[bold {FP_BLUE}]Переиспользовать свежие снимки (часов, 0 = качать заново)[/bold {FP_BLUE}]",
        default="24",
        stream=stream,
        out=out,
    )
    max_age_seconds = max_age_hours * 3600.0 if max_age_hours > 0 else None

    with Progress(
        SpinnerColumn(style=FP_BLUE),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=out,
        transient=True,
    ) as progress:
        task_id = progress.add_task("Запуск скрапинга...", total=target_count)

        def _on_progress(event: ScrapeProgressEvent) -> None:
            progress.update(
                task_id,
                total=max(1, event.total_items),
                completed=event.completed_so_far,
                description=f"ID {event.seller_id}: {event.status.value}",
            )

        result = await services.scrape_service.run_rmthub_queue_scrape(
            target_count=target_count,
            max_reviews=max_reviews,
            max_snapshot_age_seconds=max_age_seconds,
            allow_direct_fallback=True,
            on_progress=_on_progress,
        )

    render_run_result(result, target_console=out)
    run_analytics = await asyncio.to_thread(services.analytics.get_market_analytics, run_id=result.run_id)
    render_market_analytics(
        run_analytics,
        title=f"Сводка запуска #{result.run_id}",
        target_console=out,
    )
    await async_input("\nНажмите Enter для возврата в меню...", stream=stream)


async def run_single_seller_view(
    services: AppServices,
    *,
    target_console: Console | None = None,
    stream: TextIO | None = None,
) -> None:
    """Interactive screen to inspect or scrape a single FunPay seller."""
    out = console if target_console is None else target_console
    raw_input = await async_prompt(
        f"[bold {FP_BLUE}]Введите ID или ссылку на профиль продавца FunPay[/bold {FP_BLUE}]",
        stream=stream,
        target_console=out,
    )
    seller_id = extract_seller_id(raw_input)
    if seller_id is None:
        out.print("[red]Некорректный ID или ссылка продавца.[/red]")
        await async_input("\nНажмите Enter для возврата в меню...", stream=stream)
        return

    cached = await asyncio.to_thread(services.analytics.get_seller_card, seller_id)
    if cached is not None:
        mode = await async_prompt(
            f"[bold {FP_BLUE}]Продавец #{seller_id} есть в базе. 1 — показать из SQLite, 2 — переспарсить[/bold {FP_BLUE}]",
            choices=["1", "2"],
            default="1",
            stream=stream,
            target_console=out,
        )
        if mode == "1":
            render_seller_card(cached, target_console=out)
            await async_input("\nНажмите Enter для возврата в меню...", stream=stream)
            return

    max_reviews = await _prompt_optional_positive_int(
        f"[bold {FP_BLUE}]Лимит отзывов ('все' или число)[/bold {FP_BLUE}]",
        default="все",
        stream=stream,
        out=out,
    )

    try:
        scraped = await services.scrape_service.scrape_single_seller(
            seller_id,
            max_reviews=max_reviews,
            allow_direct_fallback=True,
        )
    except ScraperNotFoundError:
        out.print(f"[yellow]Продавец #{seller_id} не найден на FunPay (404).[/yellow]")
        await async_input("\nНажмите Enter для возврата в меню...", stream=stream)
        return
    except Exception as exc:
        safe = escape(sanitize_proxy_secrets(str(exc)))
        out.print(f"[red]Ошибка парсинга продавца #{seller_id}: {safe}[/red]")
        await async_input("\nНажмите Enter для возврата в меню...", stream=stream)
        return

    if scraped is None:
        out.print(f"[red]Не удалось собрать профиль продавца #{seller_id}.[/red]")
    else:
        card = await asyncio.to_thread(
            services.analytics.get_seller_card,
            seller_id,
            snapshot_id=scraped.snapshot_id,
        )
        if card is not None:
            render_seller_card(card, target_console=out)

    await async_input("\nНажмите Enter для возврата в меню...", stream=stream)


async def run_proxy_manager_view(
    services: AppServices,
    *,
    target_console: Console | None = None,
    stream: TextIO | None = None,
) -> None:
    """Interactive proxy manager backed by user proxies.txt + SQLite proxy_health."""
    out = console if target_console is None else target_console
    proxy_file = services.settings.proxies_file

    def _ensure_proxy_file() -> list[str]:
        if not proxy_file.exists():
            proxy_file.parent.mkdir(parents=True, exist_ok=True)
            proxy_file.write_text(
                "# Формат: ip:port:user:pass ИЛИ ip:port ИЛИ socks5://user:pass@ip:port\n",
                encoding="utf-8",
            )
        return load_proxies_file(proxy_file)

    proxies = await asyncio.to_thread(_ensure_proxy_file)
    await asyncio.to_thread(services.db.init_schema)
    healthy = await asyncio.to_thread(
        services.proxies_repo.list_healthy,
        ProxyScope.FUNPAY,
        allowed_proxies=proxies,
    )
    banned = await asyncio.to_thread(services.proxies_repo.list_banned, ProxyScope.FUNPAY)

    out.print(
        Panel(
            f"[{FP_BLUE}]Файл прокси:[/{FP_BLUE}] [bold {FP_WHITE}]{escape(str(proxy_file))}[/bold {FP_WHITE}]\n"
            f"[{FP_BLUE}]Загружено:[/{FP_BLUE}] [bold {FP_WHITE}]{len(proxies)}[/bold {FP_WHITE}] · "
            f"Рабочих в SQLite: {sum(1 for r in healthy if r.fail_count == 0)} · Забанено: {len(banned)}",
            title=f"[bold {FP_WHITE}]Управление прокси-серверами[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
        )
    )
    out.print(f"  [bold {FP_BLUE}]1.[/bold {FP_BLUE}] Калибровать пинг прокси и сохранить в SQLite")
    out.print(f"  [bold {FP_BLUE}]2.[/bold {FP_BLUE}] Открыть proxies.txt для редактирования")
    out.print(f"  [bold {FP_BLUE}]3.[/bold {FP_BLUE}] Сбросить кэш банов прокси в SQLite")
    out.print(f"  [bold {FP_BLUE}]0.[/bold {FP_BLUE}] Назад в меню\n")

    choice = await async_prompt(
        f"[bold {FP_BLUE}]Ввод[/bold {FP_BLUE}]",
        choices=["0", "1", "2", "3"],
        default="1",
        stream=stream,
        target_console=out,
    )
    if choice == "0":
        return
    if choice == "2":
        if sys.platform == "win32":
            await asyncio.to_thread(_open_proxy_file_windows, proxy_file)
        else:
            out.print(f"Откройте файл: {escape(str(proxy_file))}")
        await async_input("\nНажмите Enter после сохранения...", stream=stream)
        return
    if choice == "3":
        cleared = await asyncio.to_thread(services.proxies_repo.clear_scope, ProxyScope.FUNPAY)
        cleared += await asyncio.to_thread(services.proxies_repo.clear_scope, ProxyScope.RMTHUB)
        out.print(f"[green]Очищено записей прокси в SQLite: {cleared}[/green]")
        await async_input("\nНажмите Enter для возврата в меню...", stream=stream)
        return

    with Progress(
        SpinnerColumn(style=FP_BLUE),
        TextColumn(f"[bold {FP_WHITE}]Проверка прокси...[/bold {FP_WHITE}]"),
        transient=True,
        console=out,
    ) as progress:
        progress.add_task("ping", total=None)
        results = await services.scrape_service.calibrate_proxies(proxies=proxies)

    if results:
        render_proxy_results(results, target_console=out)
    else:
        out.print(f"[{FP_BLUE}]Список прокси пуст — парсер будет использовать прямой IP.[/{FP_BLUE}]")
    await async_input("\nНажмите Enter для возврата в меню...", stream=stream)


__all__ = [
    "run_full_scrape_view",
    "run_market_analytics_view",
    "run_proxy_manager_view",
    "run_single_seller_view",
]
