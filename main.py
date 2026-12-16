import sys
import asyncio
from pathlib import Path

if sys.platform == "win32":
    try:
        for _stream in (sys.stdout, sys.stderr):
            _reconf = getattr(_stream, "reconfigure", None)
            if callable(_reconf):
                _reconf(encoding="utf-8")
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL
        invalid_handle = wintypes.HANDLE(-1).value
        for std_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
            handle = kernel32.GetStdHandle(wintypes.DWORD(std_id & 0xFFFFFFFF))
            if handle and handle != invalid_handle:
                mode = wintypes.DWORD()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(handle, wintypes.DWORD(mode.value | 0x0004))
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
SRC_DIR = BASE_DIR / "src"
for _p in (str(SRC_DIR), str(BASE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


from rich.markup import escape
from rich.prompt import Prompt

from funpay_analytics.storage._env import load_env_paths

load_env_paths(project_root=BASE_DIR)

from fetch_ids import main as collect_sellers
from funpay_analytics.tui.console import FP_BLUE, FP_WHITE, console, show_banner
from funpay_analytics.tui.market_report import show_market_analytics
from funpay_analytics.tui.proxies import run_proxy_manager
from funpay_analytics.tui.scraping import run_full_pipeline, run_single_seller_parse
from parser import main_async as parse_market


def main_menu(base_dir: Path = BASE_DIR) -> None:
    while True:
        try:
            show_banner()
            console.print(f"[bold {FP_WHITE}]Выберите действие:[/bold {FP_WHITE}]\n")
            console.print(f"  [bold {FP_BLUE}]1.[/bold {FP_BLUE}] 🚀 [bold {FP_WHITE}]ЗАПУСК ПОЛНОГО СБОРА РЫНКА[/bold {FP_WHITE}] [{FP_BLUE}](RMTHub Топ ➔ FunPay Отзывы ➔ Отчет)[/{FP_BLUE}]")
            console.print(f"  [bold {FP_BLUE}]2.[/bold {FP_BLUE}] 📊 [bold {FP_WHITE}]Глобальная аналитика рынка[/bold {FP_WHITE}] [{FP_BLUE}](обороты, топ ниши, сводка отзывов)[/{FP_BLUE}]")
            console.print(f"  [bold {FP_BLUE}]3.[/bold {FP_BLUE}] 🔍 [bold {FP_WHITE}]Быстрый парсинг одного продавца по ID[/bold {FP_WHITE}]")
            console.print(f"  [bold {FP_BLUE}]4.[/bold {FP_BLUE}] 🌐 [bold {FP_WHITE}]Прокси: добавить, открыть файл, проверить пинг[/bold {FP_WHITE}]")
            console.print(f"  [bold {FP_BLUE}]0.[/bold {FP_BLUE}] 🚪 [{FP_WHITE}]Выход[/{FP_WHITE}]\n")

            choice = Prompt.ask(f"[bold {FP_BLUE}]Ввод[/bold {FP_BLUE}]", choices=["0", "1", "2", "3", "4"], default="1")

            try:
                if choice == "1":
                    asyncio.run(run_full_pipeline(base_dir, collect_sellers=collect_sellers, parse_market=parse_market))
                elif choice == "2":
                    show_market_analytics(base_dir)
                elif choice == "3":
                    asyncio.run(run_single_seller_parse(base_dir))
                elif choice == "4":
                    asyncio.run(run_proxy_manager(base_dir))
                elif choice == "0":
                    console.print(f"[{FP_BLUE}]Выход...[/{FP_BLUE}]")
                    break
            except KeyboardInterrupt:
                console.print(f"\n[bold {FP_BLUE}][!] Действие прервано пользователем (Ctrl+C).[/bold {FP_BLUE}]")
                input("\nНажмите Enter для возврата в меню...")
        except (KeyboardInterrupt, EOFError):
            console.print(f"\n[bold {FP_BLUE}]Выход из программы...[/bold {FP_BLUE}]")
            break
        except Exception as e:
            console.print(f"\n[bold {FP_WHITE}]Ошибка выполнения: {escape(str(e))}[/bold {FP_WHITE}]")
            input("\nНажмите Enter для возврата в меню...")

if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        main_menu()
    except (KeyboardInterrupt, SystemExit):
        sys.exit(0)
