import asyncio
import os
import subprocess
import sys
from pathlib import Path

from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from funpay_analytics.core import atomic_write_lines, load_proxies
from funpay_analytics.scraper.proxy_pool import ping_and_rank
from funpay_analytics.tui.console import FP_BLUE, FP_WHITE, async_input, async_prompt, console


def _open_proxy_file_windows(proxy_file: Path) -> None:
    if sys.platform != "win32":
        return
    try:
        os.startfile(str(proxy_file))
    except Exception:
        subprocess.Popen(["notepad.exe", str(proxy_file)])


async def run_proxy_manager(base_dir: Path) -> None:
    proxy_file = base_dir / "proxies.txt"
    if not proxy_file.exists():
        await asyncio.to_thread(
            proxy_file.write_text,
            "# Формат: ip:port:user:pass ИЛИ ip:port ИЛИ http://user:pass@ip:port\n",
            encoding="utf-8",
        )

    proxies = await asyncio.to_thread(load_proxies, base_dir)
    safe_proxy_file = escape(str(proxy_file))

    console.print(Panel(
        f"[{FP_BLUE}]Файл с прокси:[/{FP_BLUE}] [bold {FP_WHITE}]{safe_proxy_file}[/bold {FP_WHITE}]\n"
        f"[{FP_BLUE}]Загружено в память:[/{FP_BLUE}] [bold {FP_BLUE}]{len(proxies)}[/bold {FP_BLUE}] [{FP_WHITE}]прокси[/{FP_WHITE}]\n\n"
        f"[bold {FP_WHITE}]Поддерживаемые форматы (вставляйте построчно):[/bold {FP_WHITE}]\n"
        f"  [{FP_BLUE}]•[/{FP_BLUE}] [{FP_WHITE}]ip:port:user:pass[/{FP_WHITE}]  [{FP_BLUE}](например: 185.220.101.5:8000:user123:pass123)[/{FP_BLUE}]\n"
        f"  [{FP_BLUE}]•[/{FP_BLUE}] [{FP_WHITE}]ip:port[/{FP_WHITE}]            [{FP_BLUE}](например: 185.220.101.5:8080)[/{FP_BLUE}]\n"
        f"  [{FP_BLUE}]•[/{FP_BLUE}] [{FP_WHITE}]socks5://user:pass@ip:port[/{FP_WHITE}]\n"
        f"  [{FP_BLUE}]•[/{FP_BLUE}] [{FP_WHITE}]http://user:pass@ip:port[/{FP_WHITE}]",
        title=f"[bold {FP_WHITE}]🌐 Управление прокси-серверами[/bold {FP_WHITE}]",
        border_style=FP_BLUE
    ))

    console.print(f"  [bold {FP_BLUE}]1.[/bold {FP_BLUE}] [bold {FP_WHITE}]⚡ Запустить проверку и калибровку пинга[/bold {FP_WHITE}]")
    console.print(f"  [bold {FP_BLUE}]2.[/bold {FP_BLUE}] [bold {FP_WHITE}]📝 Открыть proxies.txt в Блокноте для редактирования[/bold {FP_WHITE}]")
    console.print(f"  [bold {FP_BLUE}]0.[/bold {FP_BLUE}] [{FP_WHITE}]↩ Назад в меню[/{FP_WHITE}]\n")

    choice = await async_prompt(f"[bold {FP_BLUE}]Ввод[/bold {FP_BLUE}]", choices=["0", "1", "2"], default="1")

    if choice == "2":
        if sys.platform == "win32":
            await asyncio.to_thread(_open_proxy_file_windows, proxy_file)
            console.print(f"[bold {FP_BLUE}]Блокнот открыт! Сохраните файл после добавления прокси.[/bold {FP_BLUE}]")
        else:
            console.print(f"[{FP_WHITE}]Откройте файл: {safe_proxy_file}[/{FP_WHITE}]")
        await async_input("\nНажмите Enter после сохранения...")
    elif choice == "1":
        try:
            with Progress(SpinnerColumn(style=FP_BLUE), TextColumn(f"[bold {FP_WHITE}]Калибровка и проверка задержки прокси..."), transient=True) as progress:
                progress.add_task("ping", total=None)
                valid = await ping_and_rank(proxies)
        except (KeyboardInterrupt, asyncio.CancelledError):
            console.print(f"\n[bold {FP_BLUE}][!] Калибровка прокси отменена пользователем.[/bold {FP_BLUE}]")
            raise

        good_urls = [v['url'] for v in valid if v.get('url')]
        good_file = base_dir / "good_proxies.txt"
        saved_good = await asyncio.to_thread(atomic_write_lines, str(good_file), good_urls)
        if not saved_good:
            console.print("[bold red]❌ Не удалось записать good_proxies.txt![/bold red]")
        elif good_urls:
            console.print(f"\n[bold {FP_BLUE}]✅ Сохранено [bold {FP_WHITE}]{len(good_urls)}[/bold {FP_WHITE}] рабочих прокси в good_proxies.txt[/bold {FP_BLUE}]\n")
        else:
            console.print(f"\n[bold {FP_BLUE}][!] Ни один прокси не ответил. good_proxies.txt очищен.[/bold {FP_BLUE}]\n")

        table = Table(
            title=f"[bold {FP_WHITE}]Статус прокси-серверов[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
            header_style=f"bold {FP_BLUE}"
        )
        table.add_column("№", justify="right", style=FP_BLUE)
        table.add_column("Прокси / Узел", style=f"bold {FP_WHITE}")
        table.add_column("Задержка (Пинг)", justify="right", style=f"bold {FP_BLUE}")

        for i, v in enumerate(valid, 1):
            ping_str = f"{v['ping']:.2f}с" if v['ping'] < 900 else "Локальный IP"
            table.add_row(str(i), escape(str(v['name'])), ping_str)

        console.print(table)
        await async_input("\nНажмите Enter для возврата в меню...")
