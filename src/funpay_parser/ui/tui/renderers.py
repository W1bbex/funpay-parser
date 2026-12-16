"""Pure Rich renderers for domain DTOs (no user prompts, no I/O, no SQL)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from funpay_parser.collectors.protocols import ProxyPingResult
from funpay_parser.domain.models import (
    MarketAnalytics,
    ScrapeRunResult,
    SellerCard,
    SnapshotStatus,
)
from funpay_parser.domain.money import minor_to_major
from funpay_parser.ui.tui.console import FP_BLUE, FP_WHITE, console


def _format_local_dt(dt: datetime | None) -> str:
    if dt is None:
        return "н/д"
    return dt.astimezone().strftime("%d.%m.%Y %H:%M:%S")


def render_seller_card(card: SellerCard, *, target_console: Console | None = None) -> None:
    """Render a SellerCard DTO into Rich tables and panels."""
    out = console if target_console is None else target_console
    safe_name = escape(card.username)
    rating_str = f"{card.rating:.2f}" if card.rating is not None else "н/д"
    if not card.has_reviews_snapshot or card.completeness is None:
        status_label = "Нет снимков отзывов"
    else:
        status_label = {
            SnapshotStatus.SUCCESS: "Полный снимок",
            SnapshotStatus.PARTIAL: "Частичный снимок",
            SnapshotStatus.LIMITED: "Ограничен лимитом",
            SnapshotStatus.FAILED: "Ошибка сбора",
        }[card.completeness]

    out.print(
        Panel(
            f"[bold {FP_WHITE}]Продавец:[/bold {FP_WHITE}] {safe_name} [dim](ID: {card.seller_id})[/dim]\n"
            f"[bold {FP_WHITE}]Статус выборки:[/bold {FP_WHITE}] [{FP_BLUE}]{status_label}[/{FP_BLUE}] · "
            f"[bold {FP_WHITE}]Собран:[/bold {FP_WHITE}] {_format_local_dt(card.collected_at_utc)}\n"
            f"[bold {FP_WHITE}]Рейтинг:[/bold {FP_WHITE}] {rating_str} · "
            f"[bold {FP_WHITE}]Всего отзывов:[/bold {FP_WHITE}] {card.total_reviews:,}\n"
            f"[bold {FP_WHITE}]Оценённый оборот:[/bold {FP_WHITE}] "
            f"[bold {FP_BLUE}]{minor_to_major(card.total_turnover_minor):,.2f} {escape(card.currency)}[/bold {FP_BLUE}]",
            title=f"[bold {FP_WHITE}]Карточка продавца #{card.seller_id}[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
        )
    )

    if card.categories:
        table = Table(
            title=f"[bold {FP_WHITE}]Категории отзывов и лотов[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
            header_style=f"bold {FP_BLUE}",
        )
        table.add_column("Категория", style=f"bold {FP_WHITE}")
        table.add_column("Отзывы", justify="right", style=FP_BLUE)
        table.add_column("Лоты-кандидаты", justify="right")
        table.add_column(f"Оборот ({escape(card.currency)})", justify="right", style=f"bold {FP_BLUE}")
        for cat in card.categories:
            table.add_row(
                escape(cat.name),
                f"{cat.review_count:,}",
                f"{cat.lot_count:,}",
                f"{cat.total_major:,.2f}",
            )
        out.print(table)
    elif not card.has_reviews_snapshot:
        out.print(f"[{FP_BLUE}]Нет сохранённых снимков отзывов для продавца #{card.seller_id}.[/{FP_BLUE}]")

    if card.profile_lot_counts:
        lot_table = Table(
            title=f"[bold {FP_WHITE}]Активные лоты профиля (HTML)[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
            header_style=f"bold {FP_BLUE}",
        )
        lot_table.add_column("Раздел", style=FP_WHITE)
        lot_table.add_column("Лотов", justify="right", style=FP_BLUE)
        for section, count in card.profile_lot_counts:
            lot_table.add_row(escape(section), f"{count:,}")
        out.print(lot_table)


def render_market_analytics(
    analytics: MarketAnalytics,
    *,
    title: str,
    target_console: Console | None = None,
) -> None:
    """Render a MarketAnalytics DTO cleanly with freshness bounds."""
    out = console if target_console is None else target_console
    if (
        analytics.complete_sellers_count == 0
        and analytics.partial_sellers_count == 0
        and analytics.skipped_non_rub_sellers == 0
    ):
        out.print(Panel("В выбранном срезе пока нет данных о продавцах.", title=escape(title), border_style=FP_BLUE))
        return

    complete_major = minor_to_major(analytics.complete_turnover_minor)
    partial_major = minor_to_major(analytics.partial_turnover_minor)

    freshness_range = (
        f"{_format_local_dt(analytics.min_collected_at_utc)} — {_format_local_dt(analytics.max_collected_at_utc)}"
        if analytics.min_collected_at_utc is not None
        else "н/д"
    )
    run_line = (
        f"[bold {FP_WHITE}]Снимки запуска:[/bold {FP_WHITE}] "
        f"новых {analytics.new_snapshots_count} · переиспользовано {analytics.reused_snapshots_count}\n"
        if analytics.run_id is not None
        else ""
    )
    skipped_line = (
        f"\n[yellow]Пропущено продавцов с другой валютой (не {escape(analytics.currency)}): "
        f"{analytics.skipped_non_rub_sellers}[/yellow]"
        if analytics.skipped_non_rub_sellers > 0
        else ""
    )

    out.print(
        Panel(
            f"{run_line}"
            f"[bold {FP_WHITE}]Диапазон сбора:[/bold {FP_WHITE}] {freshness_range}\n"
            f"[bold {FP_WHITE}]Полные выборки:[/bold {FP_WHITE}] {analytics.complete_sellers_count:,} продавцов · "
            f"{analytics.complete_reviews_count:,} отзывов\n"
            f"[bold {FP_WHITE}]Оценённый оборот:[/bold {FP_WHITE}] "
            f"[bold {FP_BLUE}]{complete_major:,.2f} {escape(analytics.currency)}[/bold {FP_BLUE}]\n"
            f"[bold {FP_WHITE}]Неполные/лимит:[/bold {FP_WHITE}] {analytics.partial_sellers_count:,} продавцов · "
            f"{analytics.partial_reviews_count:,} отзывов · {partial_major:,.2f} {escape(analytics.currency)}"
            f"{skipped_line}",
            title=f"[bold {FP_WHITE}]{escape(title)}[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
        )
    )

    if analytics.categories:
        table = Table(
            title=f"[bold {FP_WHITE}]ТОП ниш рынка ({escape(analytics.currency)})[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
            header_style=f"bold {FP_BLUE}",
        )
        table.add_column("№", justify="right", style=FP_BLUE)
        table.add_column("Категория", style=f"bold {FP_WHITE}")
        table.add_column("Продавцов", justify="right")
        table.add_column("Отзывов", justify="right", style=FP_BLUE)
        table.add_column(f"Оборот ({escape(analytics.currency)})", justify="right", style=f"bold {FP_BLUE}")
        for idx, cat in enumerate(analytics.categories[:20], start=1):
            table.add_row(
                str(idx),
                escape(cat.name),
                f"{cat.seller_count:,}",
                f"{cat.review_count:,}",
                f"{cat.total_major:,.2f}",
            )
        out.print(table)


def render_run_result(result: ScrapeRunResult, *, target_console: Console | None = None) -> None:
    """Render typed ScrapeRunResult summary panel."""
    out = console if target_console is None else target_console
    elapsed_s = max(0.0, (result.finished_at_utc - result.started_at_utc).total_seconds())
    out.print(
        Panel(
            f"[bold {FP_WHITE}]Запуск #{result.run_id}:[/bold {FP_WHITE}] [{FP_BLUE}]{result.status.value}[/{FP_BLUE}] "
            f"({elapsed_s:.1f}с)\n"
            f"[bold {FP_WHITE}]Собрано полностью:[/bold {FP_WHITE}] {result.parsed_count} · "
            f"Переиспользовано свежих: {result.reused_count}\n"
            f"[bold {FP_WHITE}]Неполные/лимит:[/bold {FP_WHITE}] {result.partial_count + result.limited_count} · "
            f"404: {result.not_found_count} · Ошибки: {result.failed_count}\n"
            f"[bold {FP_WHITE}]Новых отзывов собрано:[/bold {FP_WHITE}] [bold {FP_BLUE}]{result.new_reviews_total:,}[/bold {FP_BLUE}]",
            title=f"[bold {FP_WHITE}]Итог скрапинга[/bold {FP_WHITE}]",
            border_style=FP_BLUE,
        )
    )


def render_proxy_results(results: Sequence[ProxyPingResult], *, target_console: Console | None = None) -> None:
    """Render latency check table for calibrated proxies."""
    out = console if target_console is None else target_console
    table = Table(
        title=f"[bold {FP_WHITE}]Калибровка прокси (SQLite proxy_health)[/bold {FP_WHITE}]",
        border_style=FP_BLUE,
        header_style=f"bold {FP_BLUE}",
    )
    table.add_column("№", justify="right", style=FP_BLUE)
    table.add_column("Узел", style=f"bold {FP_WHITE}")
    table.add_column("Статус", justify="center")
    table.add_column("Задержка", justify="right", style=FP_BLUE)
    for idx, res in enumerate(results, start=1):
        if res.succeeded and res.latency_ms is not None:
            status = "[green]OK[/green]"
            lat = f"{res.latency_ms:.0f} мс"
        else:
            status = "[red]FAIL[/red]"
            lat = escape(res.error_text or "ошибка")
        table.add_row(str(idx), escape(res.display_name), status, lat)
    out.print(table)


__all__ = [
    "render_market_analytics",
    "render_proxy_results",
    "render_run_result",
    "render_seller_card",
]
