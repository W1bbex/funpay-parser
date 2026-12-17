"""Interactive main TUI menu loop for funpay_parser."""

from __future__ import annotations

import asyncio
import sys
from typing import TextIO

from rich.console import Console
from rich.markup import escape

from funpay_parser.services.container import AppServices
from funpay_parser.ui.tui.console import FP_BLUE, FP_WHITE, async_input, async_prompt, console, show_banner
from funpay_parser.ui.tui.flows import (
    run_full_scrape_view,
    run_market_analytics_view,
    run_proxy_manager_view,
    run_single_seller_view,
)


async def _dispatch_menu_choice(
    choice: str,
    services: AppServices,
    *,
    out: Console,
    stream: TextIO | None,
) -> bool:
    """Execute one menu selection; return True when the user exits the menu."""
    if choice == "0":
        out.print(f"[{FP_BLUE}]Выход...[/{FP_BLUE}]")
        return True
    try:
        if choice == "1":
            await run_full_scrape_view(services, target_console=out, stream=stream)
        elif choice == "2":
            await run_market_analytics_view(services, target_console=out, stream=stream)
        elif choice == "3":
            await run_single_seller_view(services, target_console=out, stream=stream)
        elif choice == "4":
            await run_proxy_manager_view(services, target_console=out, stream=stream)
    except (KeyboardInterrupt, asyncio.CancelledError):
        out.print(f"\n[bold {FP_BLUE}][!] Действие прервано пользователем.[/bold {FP_BLUE}]")
        await async_input("\nНажмите Enter для возврата в меню...", stream=stream)
    return False


async def run_main_menu_async(
    services: AppServices,
    *,
    target_console: Console | None = None,
    stream: TextIO | None = None,
    clear_screen: bool = True,
) -> None:
    """Run the interactive async TUI menu loop over AppServices."""
    out = console if target_console is None else target_console

    while True:
        try:
            show_banner(target_console=out, clear_screen=clear_screen)
            seller_count = await asyncio.to_thread(services.analytics.count_sellers)
            out.print(
                f"[{FP_BLUE}]База данных:[/{FP_BLUE}] [bold {FP_WHITE}]{escape(services.settings.db_path.name)}[/bold {FP_WHITE}] · "
                f"[{FP_BLUE}]Продавцов:[/{FP_BLUE}] [bold {FP_WHITE}]{seller_count:,}[/bold {FP_WHITE}]\n"
            )
            out.print(f"[bold {FP_WHITE}]Выберите действие:[/bold {FP_WHITE}]\n")
            out.print(f"  [bold {FP_BLUE}]1.[/bold {FP_BLUE}] [bold {FP_WHITE}]Запуск полного сбора рынка (RMTHub -> FunPay -> SQLite)[/bold {FP_WHITE}]")
            out.print(f"  [bold {FP_BLUE}]2.[/bold {FP_BLUE}] [bold {FP_WHITE}]Аналитика рынка (последний запуск / вся база / экспорт)[/bold {FP_WHITE}]")
            out.print(f"  [bold {FP_BLUE}]3.[/bold {FP_BLUE}] [bold {FP_WHITE}]Быстрый парсинг / просмотр одного продавца по ID[/bold {FP_WHITE}]")
            out.print(f"  [bold {FP_BLUE}]4.[/bold {FP_BLUE}] [bold {FP_WHITE}]Прокси: калибровка и управление proxies.txt[/bold {FP_WHITE}]")
            out.print(f"  [bold {FP_BLUE}]0.[/bold {FP_BLUE}] [{FP_WHITE}]Выход[/{FP_WHITE}]\n")

            choice = await async_prompt(
                f"[bold {FP_BLUE}]Ввод[/bold {FP_BLUE}]",
                choices=["0", "1", "2", "3", "4"],
                default="1",
                stream=stream,
                target_console=out,
            )
            if await _dispatch_menu_choice(choice, services, out=out, stream=stream):
                return
        except (KeyboardInterrupt, asyncio.CancelledError, EOFError):
            out.print(f"\n[bold {FP_BLUE}]Выход из программы...[/bold {FP_BLUE}]")
            return
        except Exception as exc:
            out.print(f"\n[bold {FP_WHITE}]Ошибка выполнения: {escape(str(exc))}[/bold {FP_WHITE}]")
            try:
                await async_input("\nНажмите Enter для возврата в меню...", stream=stream)
            except EOFError:
                return


def run_main_menu(services: AppServices) -> None:
    """Synchronous entry wrapper launching the TUI event loop cleanly."""
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(run_main_menu_async(services))
    except (KeyboardInterrupt, SystemExit):
        return


__all__ = ["run_main_menu", "run_main_menu_async"]
