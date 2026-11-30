import os
import sys
import time
import json
import asyncio
import subprocess
from pathlib import Path

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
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

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.prompt import Prompt, Confirm
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.theme import Theme
from rich.markup import escape
from dotenv import load_dotenv

load_dotenv()

from curl_cffi import requests
from funpay_analytics.core import get_user_agent_for_browser
from utils import atomic_write_json, atomic_write_lines, get_browser_for_proxy, extract_user_id, parse_price, load_proxies
from parser import parse_profile, ping_and_rank, FUNPAY_COOKIES
import fetch_ids

FP_BLUE = "#2375B7"
FP_WHITE = "#FFFFFF"

funpay_theme = Theme({
    "prompt.choices": f"bold {FP_BLUE}",
    "prompt.default": f"bold {FP_WHITE}",
})
console = Console(
    highlight=False,
    theme=funpay_theme,
    color_system="truecolor",
    legacy_windows=False
)


async def async_input(prompt_text: str = "") -> str:
    """Non-blocking input wrapper for asyncio event loop."""
    return await asyncio.to_thread(input, prompt_text)


async def async_prompt(prompt_text: str, **kwargs) -> str:
    """Non-blocking Rich Prompt.ask wrapper for asyncio event loop."""
    return await asyncio.to_thread(Prompt.ask, prompt_text, **kwargs)


async def async_confirm(prompt_text: str, **kwargs) -> bool:
    """Non-blocking Rich Confirm.ask wrapper for asyncio event loop."""
    return await asyncio.to_thread(Confirm.ask, prompt_text, **kwargs)


def show_banner():
    print("\033[2J\033[H", end="", flush=True)
    f_u = [
        "  ███████╗ ██╗   ██╗",
        "  ██╔════╝ ██║   ██║",
        "  █████╗   ██║   ██║",
        "  ██╔══╝   ██║   ██║",
        "  ██║      ╚██████╔╝",
        "  ╚═╝       ╚═════╝ "
    ]
    arr = [
        "    ▄█▄    ",
        "  ▄█████▄  ",
        "▄█████████▄",
        "  ▀██████  ",
        "    ▀████  ",
        "  ▄   ▀██  ",
        "  ██▄   ▀  ",
        "  ████▄    ",
        "  ██████▄  ",
        "▀█████████▀",
        "  ▀█████▀  ",
        "    ▀█▀    "
    ]
    p_a_y = [
        "██████╗   █████╗  ██╗   ██╗",
        "██╔══██╗ ██╔══██╗ ╚██╗ ██╔╝",
        "██████╔╝ ███████║  ╚████╔╝ ",
        "██╔═══╝  ██╔══██║   ╚██╔╝  ",
        "██║      ██║  ██║    ██║   ",
        "╚═╝      ╚═╝  ╚═╝    ╚═╝   "
    ]
    indent = " " * 23
    lines = [
        f"{indent}[bold {FP_BLUE}]{arr[0]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[1]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[2]}[/bold {FP_BLUE}]"
    ]
    for i in range(6):
        lines.append(
            f"[bold {FP_WHITE}]{f_u[i]}[/bold {FP_WHITE}]   "
            f"[bold {FP_BLUE}]{arr[i+3]}[/bold {FP_BLUE}]   "
            f"[bold {FP_BLUE}]{p_a_y[i]}[/bold {FP_BLUE}]"
        )
    lines.extend([
        f"{indent}[bold {FP_BLUE}]{arr[9]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[10]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[11]}[/bold {FP_BLUE}]",
        f"    [bold {FP_WHITE}]ANALYTICS & FULL MARKET SCRAPER PIPELINE[/bold {FP_WHITE}] [{FP_BLUE}](v0.2.0)[/{FP_BLUE}]"
    ])
    banner_text = "\n".join(lines)
    console.print(Panel(banner_text, border_style=FP_BLUE, expand=False))

def show_market_analytics():
    report_file = BASE_DIR / "market_report_v2.json"
    if not report_file.exists():
        report_file = BASE_DIR / "market_report.json"
    if not report_file.exists():
        report_file = BASE_DIR / "examples" / "market_report.example.json"

    if not report_file.exists():
        console.print(f"[bold {FP_WHITE}]❌ Файл отчета market_report.json / market_report_v2.json не найден![/bold {FP_WHITE}]")
        input("\nНажмите Enter для возврата в меню...")
        return

    try:
        data = json.loads(report_file.read_text(encoding="utf-8"))
    except Exception as e:
        console.print(f"[bold {FP_WHITE}]❌ Ошибка чтения отчета {escape(report_file.name)}: {escape(str(e))}[/bold {FP_WHITE}]")
        input("\nНажмите Enter...")
        return

    total_sellers = len(data) if isinstance(data, list) else 0
    if not isinstance(data, list):
        console.print(f"[bold {FP_WHITE}]❌ Некорректный формат отчета (ожидается список продавцов)[/bold {FP_WHITE}]")
        input("\nНажмите Enter...")
        return

    total_reviews = sum((x.get("total_reviews") or 0) for x in data if isinstance(x, dict))

    categories = {}
    total_earned = 0.0
    for s in data:
        if not isinstance(s, dict):
            continue
        s_earned = s.get("total_earned")
        calc_s_earned = 0.0
        for cat, c_data in (s.get("categories") or {}).items():
            if not isinstance(c_data, dict):
                continue
            if cat not in categories:
                categories[cat] = {"count": 0, "earned": 0.0}

            # v1 schema: {"count": ..., "earned": ...}
            if "count" in c_data or "earned" in c_data:
                cnt = c_data.get("count") or 0
                ernd = parse_price(c_data.get("earned", 0.0))
            # v2 schema: {"reviews": [...], "candidate_lots": [...]}
            elif "reviews" in c_data:
                revs = c_data.get("reviews") or []
                cnt = len(revs)
                ernd = sum(parse_price(r.get("price")) for r in revs if isinstance(r, dict))
            else:
                cnt = 0
                ernd = 0.0

            categories[cat]["count"] += cnt
            categories[cat]["earned"] += ernd
            calc_s_earned += ernd

        if s_earned is not None:
            total_earned += parse_price(s_earned)
        else:
            total_earned += calc_s_earned

    console.print(Panel(
        f"[{FP_BLUE}]Всего продавцов в базе:[/{FP_BLUE}] [bold {FP_WHITE}]{total_sellers}[/bold {FP_WHITE}]\n"
        f"[{FP_BLUE}]Собрано и обработано отзывов:[/{FP_BLUE}] [bold {FP_WHITE}]{total_reviews:,}[/bold {FP_WHITE}]\n"
        f"[{FP_BLUE}]Оцененный суммарный оборот:[/{FP_BLUE}] [bold {FP_BLUE}]{total_earned:,.2f} RUB[/bold {FP_BLUE}]",
        title=f"[bold {FP_WHITE}]📊 Глобальная сводка маркетплейса[/bold {FP_WHITE}]",
        border_style=FP_BLUE
    ))

    table = Table(
        title=f"[bold {FP_WHITE}]🏆 Топ-12 категорий по обороту[/bold {FP_WHITE}]",
        border_style=FP_BLUE,
        header_style=f"bold {FP_BLUE}"
    )
    table.add_column("№", justify="right", style=FP_BLUE)
    table.add_column("Категория", style=f"bold {FP_WHITE}")
    table.add_column("Отзывов", justify="right", style=FP_WHITE)
    table.add_column("Оборот (выручка)", justify="right", style=f"bold {FP_BLUE}")

    top_cats = sorted(categories.items(), key=lambda x: x[1]["earned"], reverse=True)[:12]
    for i, (c_name, c_stats) in enumerate(top_cats, 1):
        table.add_row(str(i), escape(str(c_name)), f"{c_stats['count']:,}", f"{c_stats['earned']:,.2f} RUB")

    console.print(table)
    input("\nНажмите Enter для возврата в меню...")

def _count_queue_sellers_sync(queue_file: Path) -> int:
    if not queue_file.exists():
        return 0
    with open(queue_file, encoding="utf-8") as f:
        return len([line for line in f if line.strip() and not line.strip().startswith('#')])


async def run_full_pipeline():
    try:
        console.print(f"\n[bold {FP_BLUE}]═══ ПОЛНЫЙ ЦИКЛ ПАРСИНГА РЫНКА (RMTHub ➔ FunPay ➔ Отчет) ═══[/bold {FP_BLUE}]\n")

        queue_file = BASE_DIR / "queue.txt"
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
            failed_file = BASE_DIR / "failed_pages.txt"
            use_failed = False
            if failed_file.exists() and failed_file.stat().st_size > 0:
                use_failed = await async_confirm(f"[{FP_WHITE}]Найден файл failed_pages.txt. Перепарсить только упавшие страницы?[/{FP_WHITE}]", default=True)

            if use_failed:
                fetch_ok = await fetch_ids.main(use_failed_only=True)
            else:
                console.print(f"\n[bold {FP_BLUE}]1. Сбор топа продавцов с RMTHub...[/bold {FP_BLUE}]")
                target = await async_prompt(f"[{FP_WHITE}]Сколько топ-продавцов собрать с RMTHub?[/{FP_WHITE}]", default="100")
                target_clean = target.strip()
                if target_clean.isascii() and target_clean.isdigit():
                    target_count = int(target_clean)
                    if target_count <= 0:
                        target_count = 100
                else:
                    target_count = 100

                pages = max(1, (target_count + 19) // 20)
                console.print(f"[{FP_BLUE}]Стягиваем {pages} страниц с rmthub.com...[/{FP_BLUE}]")
                fetch_ok = await fetch_ids.main(target_count=target_count, reset_queue=reset_queue)

            if fetch_ok is False:
                console.print("\n[bold red]❌ Сбор очереди с RMTHub завершился с ошибкой. Массовый парсинг отменен.[/bold red]")
                await async_input("\nНажмите Enter для возврата в меню...")
                return

        console.print(f"\n[bold {FP_BLUE}]2. Запуск массового параллельного парсера FunPay...[/bold {FP_BLUE}]")
        from parser import main_async as run_mass_parser_async
        success = await run_mass_parser_async()
        if success is False:
            console.print("\n[bold red][!] Внимание: Парсинг завершился с ошибками: не все задачи в очереди были обработаны![/bold red]")
        else:
            console.print(f"\n[bold {FP_BLUE}]✅ Массовый парсинг завершен! Отчет обновлен в market_report_v2.json[/bold {FP_BLUE}]")
        await async_input("\nНажмите Enter для просмотра аналитики...")
        await asyncio.to_thread(show_market_analytics)
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print(f"\n[bold {FP_BLUE}][!] Сбор рынка прерван пользователем.[/bold {FP_BLUE}]")
        raise

async def run_single_seller_parse():
    try:
        console.print(f"\n[bold {FP_BLUE}]═══ ПАРСИНГ ОДНОГО ПРОДАВЦА ПО ID ═══[/bold {FP_BLUE}]")
        user_input = await async_prompt(
            f"[bold {FP_WHITE}]Введите ID пользователя FunPay или ссылку на профиль[/bold {FP_WHITE}]",
            default="1804150"
        )

        user_id = extract_user_id(user_input)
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
        max_reviews = int(limit_clean) if (limit_clean.isascii() and limit_clean.isdigit()) else None

        proxies = await asyncio.to_thread(load_proxies)
        good_path = BASE_DIR / "good_proxies.txt"
        has_good = good_path.exists() and good_path.stat().st_size > 0
        if not has_good:
            console.print(f"[bold {FP_BLUE}][!] Внимание: good_proxies.txt пуст. Запустите калибровку (пункт 2) или будет произведена попытка прямого соединения / доступных прокси.[/bold {FP_BLUE}]")

        if not proxies:
            proxy_candidates = [None]
        else:
            console.print(f"[{FP_BLUE}]Найдено {len(proxies)} прокси. Используем доступные узлы...[/{FP_BLUE}]")
            proxy_candidates = list(proxies[:5])
            if None not in proxy_candidates:
                proxy_candidates.append(None)

        res = None
        start_time = time.time()
        for idx, proxy in enumerate(proxy_candidates):
            browser = get_browser_for_proxy(proxy) if proxy else "chrome120"
            proxy_dict = {"http": proxy, "https": proxy} if proxy else None
            headers = {
                "User-Agent": get_user_agent_for_browser(browser)
            }
            if idx > 0:
                console.print(f"[{FP_BLUE}]Повтор с резервным прокси ({idx + 1}/{len(proxy_candidates)})...[/{FP_BLUE}]")

            try:
                async with requests.AsyncSession(impersonate=browser, proxies=proxy_dict, timeout=30.0, cookies=FUNPAY_COOKIES) as client:
                    with Progress(SpinnerColumn(style=FP_BLUE), TextColumn(f"[bold {FP_WHITE}]Сбор профиля, активных лотов и отзывов..."), transient=True) as progress:
                        progress.add_task("parse", total=None)
                        res = await parse_profile(client, user_id, proxy=proxy, user_agent=headers['User-Agent'], max_reviews=max_reviews)
                if res:
                    break
            except Exception as e:
                console.print(f"[{FP_BLUE}]Сбой узла: {escape(str(e))}[/{FP_BLUE}]")

        elapsed = time.time() - start_time

        if not res:
            console.print(f"[bold {FP_WHITE}]❌ Не удалось спарсить пользователя {escape(str(user_id))}. Проверьте доступность профиля.[/bold {FP_WHITE}]")
            await async_input("\nНажмите Enter...")
            return

        username = res.get("username", "Неизвестно")
        safe_username = escape(str(username))
        total_reviews = res.get("total_reviews", 0)
        categories = res.get("categories", {})

        console.print(f"\n[bold {FP_BLUE}]✅ Успешно обработан за {elapsed:.2f} сек![/bold {FP_BLUE}]")

        console.print(Panel(
            f"[{FP_BLUE}]Никнейм:[/{FP_BLUE}] [bold {FP_WHITE}]{safe_username}[/bold {FP_WHITE}] [{FP_BLUE}](ID: {user_id})[/{FP_BLUE}]\n"
            f"[{FP_BLUE}]Всего отзывов:[/{FP_BLUE}] [bold {FP_BLUE}]{total_reviews:,}[/bold {FP_BLUE}]\n"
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
            total_sum = sum(parse_price(r.get("price")) for r in revs if isinstance(r, dict))
            table.add_row(escape(str(cat_name)), str(len(revs)), f"{total_sum:,.2f} RUB", str(len(lots)))

        console.print(table)

        reports_dir = BASE_DIR / "reports_v2"
        reports_dir.mkdir(parents=True, exist_ok=True)
        out_file = str(reports_dir / f"seller_{user_id}.json")
        safe_out_file = escape(out_file)
        if await asyncio.to_thread(atomic_write_json, out_file, res):
            console.print(f"[{FP_BLUE}]Отчет сохранен в {safe_out_file}[/{FP_BLUE}]")
        else:
            console.print(f"[bold red]❌ Не удалось сохранить отчет в {safe_out_file}[/bold red]")
        await async_input("\nНажмите Enter для возврата в меню...")
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print(f"\n[bold {FP_BLUE}][!] Парсинг продавца прерван пользователем.[/bold {FP_BLUE}]")
        raise

async def run_proxy_manager():
    proxy_file = BASE_DIR / "proxies.txt"
    if not proxy_file.exists():
        await asyncio.to_thread(
            proxy_file.write_text,
            "# Формат: ip:port:user:pass ИЛИ ip:port ИЛИ http://user:pass@ip:port\n",
            encoding="utf-8",
        )

    proxies = await asyncio.to_thread(load_proxies)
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
            try:
                os.startfile(str(proxy_file))
            except Exception:
                subprocess.Popen(["notepad.exe", str(proxy_file)])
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
        good_file = BASE_DIR / "good_proxies.txt"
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

def main_menu():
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
                    asyncio.run(run_full_pipeline())
                elif choice == "2":
                    show_market_analytics()
                elif choice == "3":
                    asyncio.run(run_single_seller_parse())
                elif choice == "4":
                    asyncio.run(run_proxy_manager())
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
    if os.name == 'nt':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        main_menu()
    except (KeyboardInterrupt, SystemExit):
        sys.exit(0)
