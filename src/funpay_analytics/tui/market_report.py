import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from funpay_analytics.core import parse_price
from funpay_analytics.core.money import sum_review_prices_minor
from funpay_analytics.core.seller_report import report_completeness, seller_id_key
from funpay_analytics.core.snapshot_time import parse_snapshot_time
from funpay_analytics.tui.console import FP_BLUE, FP_WHITE, console


def _extract_seller_row_id(row: dict[str, Any]) -> str | None:
    sid = seller_id_key(row.get("seller_id"))
    if sid is not None:
        return sid
    return seller_id_key(row.get("user_id"))


def _report_freshness_key(row: dict[str, Any]) -> tuple[int, datetime]:
    is_complete_rank = 1 if report_completeness(row) == "complete" else 0
    dt = parse_snapshot_time(row.get("collected_at"))
    if dt is None:
        dt = datetime.min.replace(tzinfo=timezone.utc)
    return is_complete_rank, dt


def show_market_analytics(base_dir: Path) -> None:
    report_file = base_dir / "market_report_v2.json"
    if not report_file.exists():
        report_file = base_dir / "market_report.json"
    if not report_file.exists():
        console.print(f"[bold {FP_WHITE}]❌ Файл отчета market_report.json / market_report_v2.json не найден![/bold {FP_WHITE}]")
        input("\nНажмите Enter для возврата в меню...")
        return

    try:
        with report_file.open(encoding="utf-8-sig") as file:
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
    legacy_rows: list[dict[str, Any]] = []
    skipped_unsupported_currency = 0
    skipped_invalid_rows = 0
    total_dict_rows = 0

    for row in data:
        if not isinstance(row, dict):
            skipped_invalid_rows += 1
            continue
        raw_curr = row.get("currency")
        if isinstance(raw_curr, str) and raw_curr.strip():
            norm_curr = raw_curr.strip().upper()
            if norm_curr == "RUR":
                norm_curr = "RUB"
            if norm_curr != "RUB":
                skipped_unsupported_currency += 1
                continue
        if row.get("categories") is not None and not isinstance(row.get("categories"), dict):
            skipped_invalid_rows += 1
            continue

        total_dict_rows += 1
        uid = _extract_seller_row_id(row)
        if uid is None:
            legacy_rows.append(row)
        elif uid not in sellers or _report_freshness_key(row) > _report_freshness_key(sellers[uid]):
            sellers[uid] = row

    if skipped_invalid_rows:
        console.print(f"[yellow]В сводке пропущено некорректных записей: {skipped_invalid_rows}.[/yellow]")
    if skipped_unsupported_currency:
        console.print(
            f"[yellow]Пропущено отчётов с неподдерживаемой валютой (не RUB): {skipped_unsupported_currency}.[/yellow]"
        )
    if len(legacy_rows) + len(sellers) < total_dict_rows:
        console.print("В сводке пропущены дубли продавцов.")

    complete: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for row in [*sellers.values(), *legacy_rows]:
        comp = report_completeness(row)
        if comp == "failed":
            continue
        (complete if comp == "complete" else partial).append(row)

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
        raw_cats = row.get("categories")
        cat_map = raw_cats if isinstance(raw_cats, dict) else {}
        calculated = 0.0
        row_cat_reviews = 0
        has_review_data = False
        for name, category in cat_map.items():
            if not isinstance(category, dict):
                continue
            raw_reviews_list = category.get("reviews")
            reviews_list = raw_reviews_list if isinstance(raw_reviews_list, list) else None

            raw_count = category.get("count")
            if type(raw_count) is int and raw_count >= 0:
                count = raw_count
            elif reviews_list is not None:
                count = len(reviews_list)
            else:
                count = 0

            has_explicit_earned = "earned" in category and category.get("earned") is not None
            if has_explicit_earned:
                earned = parse_price(category.get("earned"))
                has_review_data = True
            elif reviews_list is not None:
                earned = sum_review_prices_minor(reviews_list) / 100
                if len(reviews_list) > 0:
                    has_review_data = True
            else:
                earned = 0.0

            if not ("count" in category or "earned" in category or reviews_list is not None):
                continue

            stats = categories.setdefault(str(name), {"count": 0, "earned": 0.0})
            stats["count"] += count
            stats["earned"] += earned
            calculated += earned
            row_cat_reviews += count

        raw_total = row.get("total_reviews")
        if type(raw_total) is int and raw_total >= 0:
            total_reviews += raw_total
        else:
            total_reviews += row_cat_reviews

        stored_total = row.get("total_earned")
        total_earned += calculated if has_review_data or stored_total is None else parse_price(stored_total)
    return total_reviews, total_earned, categories
