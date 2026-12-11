import json
from pathlib import Path
from typing import Any

from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from funpay_analytics.core import parse_price
from funpay_analytics.core.money import sum_review_prices_minor
from funpay_analytics.core.seller_report import report_completeness, seller_id_key
from funpay_analytics.tui.console import FP_BLUE, FP_WHITE, console


def show_market_analytics(base_dir: Path) -> None:
    report_file = base_dir / "market_report_v2.json"
    if not report_file.exists():
        report_file = base_dir / "market_report.json"
    if not report_file.exists():
        report_file = base_dir / "examples" / "market_report.example.json"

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

    if not isinstance(data, list):
        console.print(f"[bold {FP_WHITE}]❌ Некорректный формат отчета (ожидается список продавцов)[/bold {FP_WHITE}]")
        input("\nНажмите Enter...")
        return

    sellers: dict[str, dict[str, Any]] = {}
    legacy_rows = []
    for row in data:
        if not isinstance(row, dict):
            continue
        uid = seller_id_key(row.get("seller_id"))
        if uid is None:
            legacy_rows.append(row)
        elif uid not in sellers or (
            report_completeness(sellers[uid]) != "complete" and report_completeness(row) == "complete"
        ):
            sellers[uid] = row
    if len(legacy_rows) + len(sellers) < sum(isinstance(row, dict) for row in data):
        console.print("В сводке пропущены дубли продавцов.")

    data = [*sellers.values(), *legacy_rows]
    total_sellers = len(data)
    total_reviews = sum((x.get("total_reviews") or 0) for x in data if isinstance(x, dict))

    categories = {}
    total_earned = 0.0
    for s in data:
        if not isinstance(s, dict):
            continue
        s_earned = s.get("total_earned")
        calc_s_earned = 0.0
        has_review_data = False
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
                has_review_data = True
                cnt = len(revs)
                ernd = sum_review_prices_minor(revs) / 100
            else:
                cnt = 0
                ernd = 0.0

            categories[cat]["count"] += cnt
            categories[cat]["earned"] += ernd
            calc_s_earned += ernd

        if s_earned is not None and not has_review_data:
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
        title=f"[bold {FP_WHITE}]🏆 Топ-12 категорий (оценка по отзывам)[/bold {FP_WHITE}]",
        border_style=FP_BLUE,
        header_style=f"bold {FP_BLUE}"
    )
    table.add_column("№", justify="right", style=FP_BLUE)
    table.add_column("Категория", style=f"bold {FP_WHITE}")
    table.add_column("Отзывов", justify="right", style=FP_WHITE)
    table.add_column("Оценка оборота (по отзывам)", justify="right", style=f"bold {FP_BLUE}")

    top_cats = sorted(categories.items(), key=lambda x: x[1]["earned"], reverse=True)[:12]
    for i, (c_name, c_stats) in enumerate(top_cats, 1):
        table.add_row(str(i), escape(str(c_name)), f"{c_stats['count']:,}", f"{c_stats['earned']:,.2f} RUB")

    console.print(table)
    input("\nНажмите Enter для возврата в меню...")
