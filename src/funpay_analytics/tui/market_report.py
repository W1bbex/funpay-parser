import json
import os
from datetime import datetime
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
        console.print(f"[bold {FP_WHITE}]❌ Файл отчета market_report.json / market_report_v2.json не найден![/bold {FP_WHITE}]")
        input("\nНажмите Enter для возврата в меню...")
        return

    try:
        with report_file.open(encoding="utf-8") as file:
            data = json.load(file)
            saved_at = datetime.fromtimestamp(os.fstat(file.fileno()).st_mtime).strftime("%d.%m.%Y %H:%M:%S")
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

    complete: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for row in [*sellers.values(), *legacy_rows]:
        (complete if report_completeness(row) == "complete" else partial).append(row)

    reviews, turnover, categories = _aggregate_rows(complete)
    partial_reviews, partial_turnover, _ = _aggregate_rows(partial)
    console.print(Panel(
        f"Файл: {report_file.name} · Обновлён: {saved_at}\n"
        f"Полные выборки: {len(complete)} продавцов · {reviews:,} отзывов\n"
        f"Оцененный суммарный оборот: {turnover:,.2f} RUB\n"
        f"Неполные выборки: {len(partial)} продавцов · {partial_reviews:,} отзывов · {partial_turnover:,.2f} RUB",
        title=f"[bold {FP_WHITE}]📊 Глобальная сводка маркетплейса[/bold {FP_WHITE}]",
        border_style=FP_BLUE
    ))

    table = Table(
        title=f"[bold {FP_WHITE}]🏆 Топ-12 категорий по полным выборкам[/bold {FP_WHITE}]",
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



def _aggregate_rows(rows: list[dict[str, Any]]) -> tuple[int, float, dict[str, dict[str, Any]]]:
    categories: dict[str, dict[str, Any]] = {}
    total_reviews = 0
    total_earned = 0.0
    for row in rows:
        total_reviews += row.get("total_reviews") or 0
        calculated = 0.0
        has_review_data = False
        for name, category in (row.get("categories") or {}).items():
            if not isinstance(category, dict):
                continue
            if "count" in category or "earned" in category:
                count = category.get("count") or 0
                earned = parse_price(category.get("earned", 0.0))
            elif "reviews" in category:
                reviews = category.get("reviews")
                reviews = reviews if isinstance(reviews, list) else []
                has_review_data = True
                count = len(reviews)
                earned = sum_review_prices_minor(reviews) / 100
            else:
                continue
            stats = categories.setdefault(name, {"count": 0, "earned": 0.0})
            stats["count"] += count
            stats["earned"] += earned
            calculated += earned

        stored_total = row.get("total_earned")
        total_earned += calculated if has_review_data or stored_total is None else parse_price(stored_total)
    return total_reviews, total_earned, categories
