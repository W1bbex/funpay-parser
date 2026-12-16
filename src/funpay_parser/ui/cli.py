"""Unified CLI entrypoint for funpay_parser (`funpay-parser` command)."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Coroutine, Sequence
import math
import sys
from typing import TypeVar

from rich.console import Console
from rich.markup import escape

from funpay_parser.collectors.proxies import extract_seller_id, load_proxies_file
from funpay_parser.config import Settings
from funpay_parser.domain.models import ProxyScope, ScrapeRunStatus
from funpay_parser.logging import configure_logging
from funpay_parser.services.container import AppServices
from funpay_parser.ui.tui.console import configure_windows_console, console
from funpay_parser.ui.tui.menu import run_main_menu
from funpay_parser.ui.tui.renderers import (
    render_market_analytics,
    render_proxy_results,
    render_run_result,
    render_seller_card,
)

_T = TypeVar("_T")


def _run_async(coro: Coroutine[object, object, _T]) -> _T:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for funpay-parser."""
    parser = argparse.ArgumentParser(
        prog="funpay-parser",
        description="FunPay seller scraper and SQLite-first market analytics CLI",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("menu", help="Запустить интерактивное TUI-меню (по умолчанию)")
    sub.add_parser("init-db", help="Инициализировать схему и миграции SQLite")

    p_scrape = sub.add_parser("scrape", help="Собрать продавцов (вручную или из очереди RMTHub)")
    p_scrape.add_argument(
        "--seller",
        action="append",
        default=[],
        help="ID или ссылка на продавца FunPay (можно указать несколько раз)",
    )
    p_scrape.add_argument("--rmthub", action="store_true", help="Собрать очередь с RMTHub")
    p_scrape.add_argument(
        "--target",
        type=int,
        default=None,
        help="Сколько топ-продавцов загрузить с RMTHub (по умолчанию 200)",
    )
    p_scrape.add_argument("--retry-run", type=int, default=None, help="Дозапустить существующий run_id")
    p_scrape.add_argument("--max-reviews", type=int, default=None, help="Максимум отзывов на продавца")
    p_scrape.add_argument(
        "--max-age-hours",
        type=float,
        default=None,
        help="Переиспользовать полные снимки моложе N часов",
    )
    p_scrape.add_argument("--concurrency", type=int, default=None, help="Число параллельных воркеров")
    p_scrape.add_argument(
        "--allow-direct",
        action="store_true",
        help="Разрешить прямой IP, если прокси не настроены или заблокированы",
    )

    p_seller = sub.add_parser("seller", help="Показать карточку продавца из SQLite или спарсить заново")
    p_seller.add_argument("target", help="ID или ссылка на профиль продавца FunPay")
    p_seller.add_argument("--fresh", action="store_true", help="Принудительно спарсить продавца с FunPay")
    p_seller.add_argument("--max-reviews", type=int, default=None, help="Лимит отзывов при --fresh")

    p_market = sub.add_parser("market", help="Показать аналитику рынка из SQLite")
    p_market.add_argument("--run-id", type=int, default=None, help="Фильтр по конкретному run_id")
    p_market.add_argument("--latest-run", action="store_true", help="Показать сводку последнего запуска")
    p_market.add_argument("--currency", default="RUB", help="Целевая валюта отчёта (по умолчанию RUB)")

    p_orders = sub.add_parser("import-orders", help="Импортировать собственные заказы из MHTML/HTML")
    p_orders.add_argument("--file", required=True, help="Путь к .mhtml/.html файлу заказов")
    p_orders.add_argument(
        "--allow-partial",
        action="store_true",
        help="Пропускать некорректные строки вместо отмены импорта",
    )

    p_prof = sub.add_parser("import-profile", help="Импортировать сохранённую HTML-страницу профиля")
    p_prof.add_argument("--file", required=True, help="Путь к .html файлу профиля")
    p_prof.add_argument("--observed-at", default=None, help="ISO-8601 дата наблюдения снимка")

    p_export = sub.add_parser("export", help="Экспортировать аналитику из SQLite в JSON/CSV")
    p_export.add_argument("--type", required=True, choices=["market", "seller"], help="Тип выгрузки")
    p_export.add_argument("--format", default="json", choices=["json", "csv"], help="Формат файла")
    p_export.add_argument("--out", required=True, help="Путь к выходному файлу")
    p_export.add_argument("--run-id", type=int, default=None, help="run_id для --type market")
    p_export.add_argument("--seller-id", default=None, help="ID или ссылка продавца для --type seller")
    p_export.add_argument("--currency", default="RUB", help="Валюта для --type market")

    p_proxies = sub.add_parser("proxies", help="Проверить и откалибровать прокси")
    p_proxies.add_argument("--calibrate", action="store_true", help="Замерить пинг прокси и обновить proxy_health")
    p_proxies.add_argument("--reset-bans", action="store_true", help="Очистить кэш банов прокси в SQLite")
    p_proxies.add_argument("--timeout-s", type=float, default=10.0, help="Таймаут пинга в секундах")

    return parser


def _handle_scrape(args: argparse.Namespace, services: AppServices, out: Console) -> int:
    raw_sellers: list[str] = list(args.seller or [])
    if raw_sellers and args.rmthub:
        out.print("[red]Конфликт флагов: --seller нельзя использовать вместе с --rmthub.[/red]")
        return 1
    if raw_sellers and args.retry_run is not None:
        out.print("[red]Конфликт флагов: --seller нельзя использовать вместе с --retry-run.[/red]")
        return 1
    if raw_sellers and args.target is not None:
        out.print("[red]Конфликт флагов: --seller нельзя использовать вместе с --target.[/red]")
        return 1
    if args.retry_run is not None and args.target is not None:
        out.print("[red]Конфликт флагов: --retry-run нельзя использовать вместе с --target.[/red]")
        return 1
    if args.max_age_hours is not None and (not math.isfinite(args.max_age_hours) or args.max_age_hours < 0):
        out.print("[red]--max-age-hours должен быть конечным числом >= 0.[/red]")
        return 1
    if args.concurrency is not None and args.concurrency < 1:
        out.print("[red]--concurrency должен быть >= 1.[/red]")
        return 1
    if args.max_reviews is not None and args.max_reviews < 1:
        out.print("[red]--max-reviews должен быть >= 1.[/red]")
        return 1
    if args.target is not None and args.target < 1:
        out.print("[red]--target должен быть >= 1.[/red]")
        return 1
    if args.retry_run is not None and args.retry_run < 1:
        out.print("[red]--retry-run должен быть >= 1.[/red]")
        return 1

    max_age_seconds = args.max_age_hours * 3600.0 if args.max_age_hours is not None else None
    if raw_sellers:
        seller_ids: list[int] = []
        for raw_val in raw_sellers:
            sid = extract_seller_id(raw_val)
            if sid is None:
                out.print(f"[red]Некорректный ID/URL продавца: {escape(raw_val)}[/red]")
                return 1
            seller_ids.append(sid)
        result = _run_async(
            services.scrape_service.run_sellers_scrape(
                seller_ids,
                source="cli",
                max_reviews=args.max_reviews,
                max_snapshot_age_seconds=max_age_seconds,
                allow_direct_fallback=bool(args.allow_direct),
                max_concurrency=args.concurrency,
            )
        )
    else:
        target_count = 200 if args.target is None else int(args.target)
        result = _run_async(
            services.scrape_service.run_rmthub_queue_scrape(
                target_count=target_count,
                max_reviews=args.max_reviews,
                max_snapshot_age_seconds=max_age_seconds,
                allow_direct_fallback=bool(args.allow_direct),
                retry_run_id=args.retry_run,
                max_concurrency=args.concurrency,
            )
        )

    render_run_result(result, target_console=out)
    market = services.analytics.get_market_analytics(run_id=result.run_id)
    render_market_analytics(market, title=f"Сводка запуска #{result.run_id}", target_console=out)
    return 1 if result.status is ScrapeRunStatus.FAILED else 0


def _handle_seller(args: argparse.Namespace, services: AppServices, out: Console) -> int:
    if args.max_reviews is not None and not args.fresh:
        out.print("[red]--max-reviews для команды seller можно использовать только вместе с --fresh.[/red]")
        return 1
    if args.max_reviews is not None and args.max_reviews < 1:
        out.print("[red]--max-reviews должен быть >= 1.[/red]")
        return 1

    seller_id = extract_seller_id(str(args.target))
    if seller_id is None:
        out.print(f"[red]Некорректный ID или ссылка продавца: {escape(str(args.target))}[/red]")
        return 1

    snapshot_id: int | None = None
    if args.fresh:
        scraped = _run_async(
            services.scrape_service.scrape_single_seller(
                seller_id,
                max_reviews=args.max_reviews,
                allow_direct_fallback=True,
            )
        )
        if scraped is None:
            out.print(f"[red]Не удалось спарсить продавца #{seller_id}.[/red]")
            return 1
        snapshot_id = scraped.snapshot_id

    card = services.analytics.get_seller_card(seller_id, snapshot_id=snapshot_id)
    if card is None:
        out.print(f"[yellow]Продавец #{seller_id} не найден в базе данных.[/yellow]")
        return 1

    render_seller_card(card, target_console=out)
    return 0


def _handle_market(args: argparse.Namespace, services: AppServices, out: Console) -> int:
    if args.run_id is not None and args.latest_run:
        out.print("[red]Конфликт флагов: --run-id нельзя использовать вместе с --latest-run.[/red]")
        return 1
    if args.run_id is not None and args.run_id < 1:
        out.print("[red]--run-id должен быть >= 1.[/red]")
        return 1

    run_id: int | None = args.run_id
    if args.latest_run:
        latest = services.runs_repo.get_latest_run()
        if latest is None:
            out.print("[yellow]В базе данных ещё нет запусков скрапинга.[/yellow]")
            return 1
        run_id = latest.run_id
    elif run_id is not None and not services.analytics.run_exists(run_id):
        out.print(f"[red]Запуск #{run_id} не найден в базе данных.[/red]")
        return 1

    title = (
        f"Аналитика запуска #{run_id}"
        if run_id is not None
        else "Глобальная аналитика рынка (SQLite)"
    )
    analytics = services.analytics.get_market_analytics(run_id=run_id, currency=str(args.currency))
    render_market_analytics(analytics, title=title, target_console=out)
    return 0


def _handle_export(args: argparse.Namespace, services: AppServices, out: Console) -> int:
    export_type = str(args.type)
    fmt = str(args.format)
    out_path = str(args.out)

    if export_type == "market":
        if args.seller_id is not None:
            out.print("[red]Конфликт флагов: --seller-id нельзя использовать с --type market.[/red]")
            return 1
        if args.run_id is not None and args.run_id < 1:
            out.print("[red]--run-id должен быть >= 1.[/red]")
            return 1
        written = (
            services.export_service.export_market_json(
                out_path, run_id=args.run_id, currency=str(args.currency)
            )
            if fmt == "json"
            else services.export_service.export_market_csv(
                out_path, run_id=args.run_id, currency=str(args.currency)
            )
        )
        out.print(f"[green]Отчёт рынка экспортирован:[/green] {escape(str(written))}")
        return 0

    if args.run_id is not None:
        out.print("[red]Конфликт флагов: --run-id нельзя использовать с --type seller.[/red]")
        return 1

    if fmt != "json":
        out.print("[red]Для экспорта карточки продавца поддерживается только формат json.[/red]")
        return 1
    if not args.seller_id:
        out.print("[red]Для --type seller необходимо указать --seller-id.[/red]")
        return 1
    seller_id = extract_seller_id(str(args.seller_id))
    if seller_id is None:
        out.print(f"[red]Некорректный --seller-id: {escape(str(args.seller_id))}[/red]")
        return 1
    written = services.export_service.export_seller_json(seller_id, out_path)
    out.print(f"[green]Карточка продавца экспортирована:[/green] {escape(str(written))}")
    return 0


def _handle_proxies(args: argparse.Namespace, services: AppServices, out: Console) -> int:
    if not math.isfinite(float(args.timeout_s)) or float(args.timeout_s) <= 0:
        out.print("[red]--timeout-s должен быть конечным числом > 0.[/red]")
        return 1
    services.db.init_schema()
    if args.reset_bans:
        cleared = services.proxies_repo.clear_scope(ProxyScope.FUNPAY)
        cleared += services.proxies_repo.clear_scope(ProxyScope.RMTHUB)
        out.print(f"[green]Очищено записей в proxy_health: {cleared}[/green]")

    proxies = load_proxies_file(services.settings.proxies_file)
    if args.calibrate:
        results = _run_async(
            services.scrape_service.calibrate_proxies(proxies=proxies, timeout_s=float(args.timeout_s))
        )
        if results:
            render_proxy_results(results, target_console=out)
        else:
            out.print("[yellow]Список прокси пуст (proxies.txt отсутствует или пуст).[/yellow]")
        return 0

    if not args.reset_bans:
        healthy = services.proxies_repo.list_healthy(ProxyScope.FUNPAY, allowed_proxies=proxies)
        banned = services.proxies_repo.list_banned(ProxyScope.FUNPAY)
        out.print(
            f"Файл прокси: {escape(str(services.settings.proxies_file))} · "
            f"всего {len(proxies)}, рабочих в SQLite {sum(1 for h in healthy if h.fail_count == 0)}, "
            f"забанено {len(banned)}"
        )
    return 0


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    services: AppServices | None = None,
    target_console: Console | None = None,
) -> int:
    """Parse CLI arguments and dispatch to AppServices / TUI, returning exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    out = console if target_console is None else target_console

    active_services = services
    if active_services is None:
        settings = Settings.from_env()
        active_services = AppServices.from_settings(settings)

    command = args.command or "menu"
    if command == "menu":
        run_main_menu(active_services)
        return 0

    try:
        if command == "init-db":
            applied = active_services.db.init_schema()
            out.print(
                f"[green]База данных инициализирована:[/green] {escape(str(active_services.db.db_path))} "
                f"(применено миграций: {len(applied)})"
            )
            return 0
        if command == "scrape":
            return _handle_scrape(args, active_services, out)
        if command == "seller":
            return _handle_seller(args, active_services, out)
        if command == "market":
            return _handle_market(args, active_services, out)
        if command == "import-orders":
            res = active_services.import_service.import_own_orders_file(
                args.file,
                allow_partial=bool(args.allow_partial),
            )
            out.print(f"[green]Импортировано заказов: {res.accepted}[/green]")
            if res.errors:
                out.print(f"[yellow]Отклонено строк: {len(res.errors)}[/yellow]")
                for err in res.errors[:10]:
                    out.print(f"  • {escape(err)}")
            return 1 if (res.errors and res.accepted == 0) else 0
        if command == "import-profile":
            prof_res = active_services.import_service.import_profile_html_file(
                args.file,
                observed_at=args.observed_at,
            )
            out.print(
                f"[green]Профиль #{prof_res.seller_id} импортирован[/green] "
                f"(снимок #{prof_res.snapshot_id}, лотов: {prof_res.lots_count})"
            )
            return 0
        if command == "export":
            return _handle_export(args, active_services, out)
        if command == "proxies":
            return _handle_proxies(args, active_services, out)
    except Exception as exc:
        out.print(f"[red]Ошибка выполнения ({escape(command)}): {escape(str(exc))}[/red]")
        return 1

    return 0


def main(argv: Sequence[str] | None = None) -> None:
    """Process entrypoint wired to pyproject.toml `[project.scripts]` and root main.py."""
    configure_windows_console()
    build_parser().parse_args(list(argv) if argv is not None else None)
    settings = Settings.from_env()
    configure_logging(logs_dir=settings.logs_dir)
    services = AppServices.from_settings(settings)
    code = run_cli(argv, services=services)
    raise SystemExit(code)


__all__ = ["build_parser", "main", "run_cli"]
