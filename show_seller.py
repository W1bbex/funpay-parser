import json
import re
import sys
import time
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

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.theme import Theme
from rich.markup import escape

BASE_DIR = Path(__file__).resolve().parent
SRC_DIR = BASE_DIR / "src"
for _p in (str(SRC_DIR), str(BASE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

FP_BLUE = "#2375B7"
FP_WHITE = "#FFFFFF"

funpay_theme = Theme({
    "prompt.choices": f"bold {FP_BLUE}",
    "prompt.default": f"bold {FP_WHITE}",
})

console = Console(theme=funpay_theme)

BANNER = f"""[bold {FP_BLUE}]╭──────────────────────────────────────────────────────────────────╮
│                            ▄█▄                                   │
│                          ▄█████▄                                 │
│                        ▄█████████▄                               │
│   ███████╗ ██╗   ██╗     ▀██████     ██████╗   █████╗  ██╗   ██╗ │
│   ██╔════╝ ██║   ██║       ▀████     ██╔══██╗ ██╔══██╗ ╚██╗ ██╔╝ │
│   █████╗   ██║   ██║     ▄   ▀██     ██████╔╝ ███████║  ╚████╔╝  │
│   ██╔══╝   ██║   ██║     ██▄   ▀     ██╔═══╝  ██╔══██║   ╚██╔╝   │
│   ██║      ╚██████╔╝     ████▄       ██║      ██║  ██║    ██║    │
│   ╚═╝       ╚═════╝      ██████▄     ╚═╝      ╚═╝  ╚═╝    ╚═╝    │
│                        ▀█████████▀                               │
│                          ▀█████▀                                 │
│                            ▀█▀                                   │
│     ANALYTICS & FULL MARKET SCRAPER PIPELINE (v0.2.0 by W1bbex)  │
╰──────────────────────────────────────────────────────────────────╯[/bold {FP_BLUE}]"""


def main() -> int:
    from utils import extract_user_id
    from funpay_analytics.core.seller_report import seller_id_key
    from funpay_analytics.models import SellerSummary
    from funpay_analytics.storage._env import load_env_paths

    load_env_paths(project_root=BASE_DIR)
    from funpay_analytics.storage.db import get_db

    console.print(BANNER)
    console.print(f"[bold {FP_BLUE}]═══ КАРТОЧКА ПРОДАВЦА ═══[/bold {FP_BLUE}]")

    raw_arg = sys.argv[1] if len(sys.argv) > 1 else None
    prefer_json = False
    seller_id: str | None

    if raw_arg is None:
        seller_id = "14273448"
        report_file = BASE_DIR / "reports_v2" / f"seller_{seller_id}.json"
    else:
        raw_stripped = raw_arg.strip()
        is_profile_url = bool(
            re.match(r"^https?://", raw_stripped, re.IGNORECASE)
            or re.search(r"funpay\.com/users/\d+", raw_stripped, re.IGNORECASE)
        )
        raw_path = Path(raw_stripped)
        is_json_path_arg = not is_profile_url and (
            raw_path.suffix.lower() == ".json" or "/" in raw_stripped or "\\" in raw_stripped
        )
        if is_json_path_arg:
            if not raw_path.is_file():
                console.print(f"[bold red]❌ Файл отчета {escape(str(raw_path))} не найден![/bold red]")
                return 1
            report_file = raw_path
            seller_id = extract_user_id(raw_stripped)
            prefer_json = True
        else:
            seller_id = seller_id_key(extract_user_id(raw_stripped))
            if not seller_id:
                console.print(
                    f"[bold red]❌ Некорректный аргумент {escape(raw_arg)}: укажите числовой ID продавца, URL профиля или путь к .json.[/bold red]"
                )
                return 1
            report_file = BASE_DIR / "reports_v2" / f"seller_{seller_id}.json"

    start_time = time.perf_counter()
    summary: SellerSummary | None = None
    db_error: str | None = None

    # 1. Если не передан явный .json-файл, сначала пробуем загрузить из SQLite (только чтение, без создания пустой БД)
    if not prefer_json and seller_id and seller_id.isascii() and seller_id.isdigit():
        try:
            numeric_id = int(seller_id)
            with get_db(readonly=True) as conn:
                summary = SellerSummary.from_db(conn, numeric_id)
        except FileNotFoundError:
            summary = None
        except Exception as exc:
            db_error = str(exc)
            summary = None

    if db_error:
        console.print(f"[bold yellow]⚠️ Ошибка чтения SQLite ({escape(db_error)}).[/bold yellow]")

    # 2. Загрузка из локального JSON отчета (прямой приоритет при .json-аргументе или фолбэк)
    if summary is None and report_file.exists():
        try:
            with open(report_file, encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                actual_id = data.get("seller_id")
                if not prefer_json and actual_id is not None and seller_id_key(actual_id) != seller_id:
                    console.print(f"[bold red]ID продавца не совпадает с именем файла {escape(report_file.name)}.[/bold red]")
                    return 1
                summary = SellerSummary.from_dict(data)
                if seller_id and seller_id.isascii() and seller_id.isdigit() and not summary.seller_id:
                    summary.seller_id = int(seller_id)
            else:
                console.print("[bold red]❌ Некорректный формат отчета (ожидается dict)[/bold red]")
                return 1
        except Exception as e:
            console.print(f"[bold red]❌ Ошибка чтения отчета {escape(report_file.name)}: {escape(str(e))}[/bold red]")
            return 1

    elapsed = time.perf_counter() - start_time

    if summary is None:
        if db_error:
            console.print(
                f"[bold red]Не удалось прочитать БД SQLite и файл отчета {escape(str(report_file))} не найден.[/bold red]"
            )
        else:
            console.print(
                f"[bold red]Файл отчета {escape(str(report_file))} не найден и продавец ID {escape(seller_id or 'Unknown')} отсутствует в БД![/bold red]"
            )
        return 1

    safe_username = escape(str(summary.username))
    safe_report_name = escape(report_file.name)
    safe_report_path = escape(str(report_file))
    total_reviews = summary.total_reviews
    categories = summary.categories
    sales_categories = sum(cat.review_count > 0 for cat in categories)
    if summary.source == "sqlite" and not summary.has_reviews_snapshot:
        review_label = "Отзывы (снимок отзывов не загружен)"
        sales_categories_display = "нет данных (только профиль)"
    else:
        review_label = {
            "partial": "Отзывов (неполный сбор)",
            "limited": "Отзывов (выборка по лимиту)",
            "failed": "Отзывов (ошибка сбора)",
        }.get(summary.completeness_status, "Всего отзывов")
        sales_categories_display = str(sales_categories)

    if summary.currency != "RUB":
        console.print(
            f"[bold yellow]⚠️ Отчёт в валюте {escape(summary.currency)} (основная аналитика поддерживает RUB).[/bold yellow]"
        )

    console.print(f"\n[bold {FP_BLUE}]✅ Данные загружены за {elapsed:.3f} сек![/bold {FP_BLUE}]")

    rating_str = f" ★ {summary.rating:.2f}" if summary.rating is not None else ""
    console.print(Panel(
        f"[{FP_BLUE}]Никнейм:[/{FP_BLUE}] [bold {FP_WHITE}]{safe_username}[/bold {FP_WHITE}] [{FP_BLUE}](ID: {summary.seller_id}){rating_str}[/{FP_BLUE}]\n"
        f"[{FP_BLUE}]{review_label}:[/{FP_BLUE}] [bold {FP_BLUE}]{total_reviews:,}[/bold {FP_BLUE}]\n"
        f"[{FP_BLUE}]Категорий с продажами:[/{FP_BLUE}] [bold {FP_BLUE}]{sales_categories_display}[/bold {FP_BLUE}]\n"
        f"[{FP_BLUE}]Источник данных:[/{FP_BLUE}] [bold {'#28A745' if summary.source == 'sqlite' else FP_BLUE}]{'SQLite (analytics.sqlite3)' if summary.source == 'sqlite' else safe_report_name}[/]",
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

    cur_label = escape(summary.currency)
    for cat in categories:
        table.add_row(escape(str(cat.name)), f"{cat.review_count:,}", f"{cat.total_rub:,.2f} {cur_label}", str(cat.lot_count))

    console.print(table)
    if summary.profile_lot_counts:
        profile = Table(title="Ассортимент HTML-профиля", border_style=FP_BLUE)
        profile.add_column("Раздел")
        profile.add_column("Лотов", justify="right")
        for section, count in sorted(summary.profile_lot_counts.items()):
            profile.add_row(escape(section), str(count))
        console.print(profile)
    if summary.source == "sqlite":
        console.print(f"[{FP_BLUE}]Данные получены напрямую из SQLite базы данных.[/{FP_BLUE}]\n")
    else:
        console.print(f"[{FP_BLUE}]Отчет загружен из {safe_report_path}[/{FP_BLUE}]\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
