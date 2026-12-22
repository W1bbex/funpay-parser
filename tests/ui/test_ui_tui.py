"""TUI banner, cancellable async input, view renderers, and menu dispatch tests."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from funpay_parser.collectors.protocols import ProxyPingResult
from funpay_parser.config import Settings
from funpay_parser.domain.models import (
    CategoryBreakdown,
    MarketAnalytics,
    ScrapeRunResult,
    ScrapeRunStatus,
    SellerCard,
    SnapshotStatus,
)
from funpay_parser.services.container import AppServices
from funpay_parser.ui.tui import menu as tui_menu
from funpay_parser.ui.tui import views as tui_views
from funpay_parser.ui.tui.console import async_confirm, async_input, async_prompt, show_banner


def test_show_banner_preserves_aligned_two_arrow_logo_and_v1_subtitle() -> None:
    output = StringIO()
    con = Console(
        file=output,
        width=80,
        force_terminal=True,
        color_system="truecolor",
        legacy_windows=False,
        no_color=False,
    )
    show_banner(target_console=con, clear_screen=False)

    rendered = output.getvalue()
    assert "\x1b[1;38;2;35;117;183m██████╗" in rendered
    assert "SQLITE-FIRST MARKET SCRAPER & ANALYTICS" in rendered
    assert "v1.0.0" in rendered
    assert "═══" in rendered
    assert len(rendered.splitlines()) == 15

    plain = re.sub(r"\x1b\[[0-9;]*m", "", rendered).splitlines()
    icon_column = plain[1].index("█") - 6
    pixels: set[tuple[int, int]] = set()
    for row, line in enumerate(plain[1:13]):
        for column, char in enumerate(line[icon_column : icon_column + 13]):
            if char in "█▀":
                pixels.add((column, row * 2))
            if char in "█▄":
                pixels.add((column, row * 2 + 1))

    components: list[set[tuple[int, int]]] = []
    while pixels:
        pending = [pixels.pop()]
        component = set(pending)
        while pending:
            x, y = pending.pop()
            for point in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if point in pixels:
                    pixels.remove(point)
                    component.add(point)
                    pending.append(point)
        components.append(component)
    assert len(components) == 2
    assert all(len(c) > 40 for c in components)


def test_async_prompt_confirm_and_cancel_without_stalling() -> None:
    out_buf = StringIO()
    con = Console(file=out_buf, force_terminal=False, width=100)

    assert asyncio.run(async_input(stream=StringIO("hello\n"))) == "hello"
    assert asyncio.run(
        async_prompt("Choose", choices=["1", "2"], default="1", stream=StringIO("\n"), target_console=con)
    ) == "1"
    assert asyncio.run(
        async_confirm("Proceed?", default=False, stream=StringIO("y\n"), target_console=con)
    ) is True

    release = threading.Event()

    class _BlockedStream:
        def readline(self) -> str:
            release.wait(timeout=5.0)
            return "\n"

    async def _cancel_prompt() -> None:
        task = asyncio.create_task(async_input("Wait: ", stream=_BlockedStream()))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    started = time.monotonic()
    try:
        asyncio.run(_cancel_prompt())
    finally:
        release.set()
    assert time.monotonic() - started < 1.5


def test_renderers_and_menu_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=140)

    card = SellerCard(
        seller_id=10,
        username="RenderSeller",
        total_reviews=3,
        rating=4.95,
        currency="RUB",
        completeness=SnapshotStatus.SUCCESS,
        collected_at_utc=t0,
        has_reviews_snapshot=True,
        categories=(CategoryBreakdown("Steam", review_count=3, total_minor=35000, lot_count=2, seller_count=1),),
        profile_lot_counts=(("Steam", 4),),
    )
    tui_views.render_seller_card(card, target_console=con)
    assert "RenderSeller" in buf.getvalue()
    assert "350.00" in buf.getvalue()

    market = MarketAnalytics(
        run_id=7,
        currency="RUB",
        complete_sellers_count=1,
        complete_reviews_count=3,
        complete_turnover_minor=35000,
        partial_sellers_count=0,
        partial_reviews_count=0,
        partial_turnover_minor=0,
        new_snapshots_count=1,
        reused_snapshots_count=0,
        min_collected_at_utc=t0,
        max_collected_at_utc=t0,
        categories=(CategoryBreakdown("Steam", review_count=3, total_minor=35000, lot_count=0, seller_count=1),),
    )
    tui_views.render_market_analytics(market, title="Отчёт #7", target_console=con)
    assert "Отчёт #7" in buf.getvalue()

    tui_views.render_run_result(
        ScrapeRunResult(
            run_id=7,
            status=ScrapeRunStatus.COMPLETED,
            parsed_count=1,
            partial_count=0,
            limited_count=0,
            not_found_count=0,
            failed_count=0,
            reused_count=0,
            new_reviews_total=3,
            started_at_utc=t0,
            finished_at_utc=t0,
        ),
        target_console=con,
    )
    tui_views.render_proxy_results(
        [ProxyPingResult("http://1.1.1.1:8080", "1.1.1.1:8080", 30.0, True)],
        target_console=con,
    )

    services = AppServices.from_settings(
        Settings(
            data_dir=tmp_path / "data",
            db_path=tmp_path / "data" / "funpay_parser.sqlite3",
            raw_dir=tmp_path / "data" / "raw",
            logs_dir=tmp_path / "data" / "logs",
            proxies_file=tmp_path / "proxies.txt",
        )
    )
    services.db.init_schema()

    calls: list[str] = []

    def _make_view(name: str) -> object:
        async def _view(*_args: object, **_kwargs: object) -> None:
            calls.append(name)

        return _view

    monkeypatch.setattr(tui_menu, "run_full_scrape_view", _make_view("full"))
    monkeypatch.setattr(tui_menu, "run_market_analytics_view", _make_view("market"))
    monkeypatch.setattr(tui_menu, "run_single_seller_view", _make_view("seller"))
    monkeypatch.setattr(tui_menu, "run_proxy_manager_view", _make_view("proxy"))

    choices = iter(["1", "2", "3", "4", "0"])

    async def _fake_prompt(*_args: object, **_kwargs: object) -> str:
        return next(choices)

    monkeypatch.setattr(tui_menu, "async_prompt", _fake_prompt)
    asyncio.run(tui_menu.run_main_menu_async(services, target_console=con, clear_screen=False))

    assert calls == ["full", "market", "seller", "proxy"]


def test_tui_no_reviews_snapshot_status_and_strict_reprompt_and_fresh_limited_card(tmp_path: Path) -> None:
    from funpay_parser.collectors.protocols import RmtHubFetchResult
    from funpay_parser.domain.models import CategoryData, ParsedReview, ScrapedSeller
    from funpay_parser.services.export_service import ExportService
    from funpay_parser.services.import_service import ImportService
    from funpay_parser.services.proxy_service import ProxyService
    from funpay_parser.services.scrape_service import ScrapeService
    from funpay_parser.storage.db import Database
    from funpay_parser.storage.raw_lake import RawLake
    from funpay_parser.storage.repositories import (
        AnalyticsQueries,
        OrdersRepository,
        ProxyHealthRepository,
        RunsRepository,
        SellersRepository,
    )

    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=140)
    profile_only_card = SellerCard(
        seller_id=88,
        username="NoReviewsSeller",
        total_reviews=12,
        rating=5.0,
        currency="RUB",
        completeness=None,
        collected_at_utc=None,
        has_reviews_snapshot=False,
        categories=(),
        profile_lot_counts=(("Steam", 2),),
    )
    assert profile_only_card.is_complete is False
    tui_views.render_seller_card(profile_only_card, target_console=con)
    assert "Нет снимков отзывов" in buf.getvalue()

    t_old = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    recorded_limits: list[int | None] = []

    class _FreshLimitedScraper:
        async def scrape_seller(
            self,
            seller_id: int,
            *,
            proxy: str | None = None,
            max_reviews: int | None = None,
            raise_not_found: bool = True,
        ) -> ScrapedSeller | None:
            recorded_limits.append(max_reviews)
            return ScrapedSeller(
                seller_id=seller_id,
                username="FreshTui",
                collected_at_utc=t_new,
                currency="RUB",
                total_reviews=1,
                status=SnapshotStatus.LIMITED if max_reviews else SnapshotStatus.SUCCESS,
                categories=(CategoryData(name="Steam", reviews=(ParsedReview("Steam", 25000, 5, "ok", "now"),)),),
                max_reviews_limit=max_reviews,
            )

    class _NoopQueue:
        async def fetch_top_sellers(self, **kwargs: object) -> RmtHubFetchResult:
            return RmtHubFetchResult((), {}, ())

    class _NoopRanker:
        async def rank_proxies(self, proxies: list[str], **kwargs: object) -> list[ProxyPingResult]:
            return []

    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "funpay_parser.sqlite3",
        raw_dir=tmp_path / "data" / "raw",
        logs_dir=tmp_path / "data" / "logs",
        proxies_file=tmp_path / "proxies.txt",
    )
    db = Database(settings)
    db.init_schema()
    lake = RawLake(settings.raw_dir)
    sellers_repo = SellersRepository(db, lake)
    runs_repo = RunsRepository(db)
    orders_repo = OrdersRepository(db, lake)
    proxies_repo = ProxyHealthRepository(db)
    analytics = AnalyticsQueries(db)
    sellers_repo.save_scraped_seller(
        ScrapedSeller(
            seller_id=89,
            username="FreshTui",
            collected_at_utc=t_old,
            currency="RUB",
            total_reviews=1,
            status=SnapshotStatus.SUCCESS,
            categories=(CategoryData(name="Steam", reviews=(ParsedReview("Steam", 10000, 5, "old", "old"),)),),
        )
    )
    proxy_service = ProxyService(
        settings=settings,
        db=db,
        proxies_repo=proxies_repo,
        proxy_ranker=_NoopRanker(),  # type: ignore[arg-type]
    )
    services = AppServices(
        settings=settings,
        db=db,
        raw_lake=lake,
        runs_repo=runs_repo,
        sellers_repo=sellers_repo,
        orders_repo=orders_repo,
        proxies_repo=proxies_repo,
        analytics=analytics,
        scrape_service=ScrapeService(
            settings=settings,
            db=db,
            runs_repo=runs_repo,
            sellers_repo=sellers_repo,
            proxies_repo=proxies_repo,
            scraper=_FreshLimitedScraper(),  # type: ignore[arg-type]
            queue_source=_NoopQueue(),
            proxy_ranker=_NoopRanker(),  # type: ignore[arg-type]
            proxy_service=proxy_service,
        ),
        import_service=ImportService(db=db, sellers_repo=sellers_repo, orders_repo=orders_repo),
        export_service=ExportService(analytics=analytics),
        proxy_service=proxy_service,
    )

    buf.truncate(0)
    buf.seek(0)
    # Input: seller 89 -> mode 2 (rescrape) -> typo "10o" (re-prompt!) -> "2" -> Return
    stream = StringIO("89\n2\n10o\n2\n\n")
    asyncio.run(tui_views.run_single_seller_view(services, target_console=con, stream=stream))
    assert recorded_limits == [2]
    out_text = buf.getvalue()
    assert "Некорректное значение" in out_text
    assert "250.00" in out_text
    assert "Ограничен лимитом" in out_text


def test_tui_renderers_and_flows_modules_are_decoupled_and_reexported() -> None:
    import ast

    from funpay_parser.ui.tui import flows as tui_flows
    from funpay_parser.ui.tui import renderers as tui_renderers

    for name in (
        "render_market_analytics",
        "render_proxy_results",
        "render_run_result",
        "render_seller_card",
    ):
        assert getattr(tui_views, name) is getattr(tui_renderers, name)

    for name in (
        "run_full_scrape_view",
        "run_market_analytics_view",
        "run_proxy_manager_view",
        "run_single_seller_view",
    ):
        assert getattr(tui_views, name) is getattr(tui_flows, name)

    renderers_path = Path(tui_renderers.__file__)
    tree = ast.parse(renderers_path.read_text(encoding="utf-8"), filename=str(renderers_path))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
    assert "funpay_parser.services.container" not in imported_modules
    assert "funpay_parser.ui.tui.flows" not in imported_modules


def test_tui_proxy_manager_and_single_seller_not_found(tmp_path: Path) -> None:
    from funpay_parser.collectors.funpay import ScraperNotFoundError
    from funpay_parser.collectors.protocols import RmtHubFetchResult
    from funpay_parser.domain.models import ProxyScope
    from funpay_parser.services.export_service import ExportService
    from funpay_parser.services.import_service import ImportService
    from funpay_parser.services.proxy_service import ProxyService
    from funpay_parser.services.scrape_service import ScrapeService
    from funpay_parser.storage.db import Database
    from funpay_parser.storage.raw_lake import RawLake
    from funpay_parser.storage.repositories import (
        AnalyticsQueries,
        OrdersRepository,
        ProxyHealthRepository,
        RunsRepository,
        SellersRepository,
    )

    class _MissingScraper:
        async def scrape_seller(self, seller_id: int, **kwargs: object) -> None:
            raise ScraperNotFoundError()

    class _NoopQueue:
        async def fetch_top_sellers(self, **kwargs: object) -> RmtHubFetchResult:
            return RmtHubFetchResult((), {}, ())

    class _NoopRanker:
        async def rank_proxies(self, proxies: list[str], **kwargs: object) -> list[ProxyPingResult]:
            return []

    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "funpay_parser.sqlite3",
        raw_dir=tmp_path / "data" / "raw",
        logs_dir=tmp_path / "data" / "logs",
        proxies_file=tmp_path / "proxies.txt",
    )
    db = Database(settings)
    db.init_schema()
    lake = RawLake(settings.raw_dir)
    proxies_repo = ProxyHealthRepository(db)
    runs_repo = RunsRepository(db)
    sellers_repo = SellersRepository(db, lake)
    orders_repo = OrdersRepository(db, lake)
    analytics = AnalyticsQueries(db)
    proxy_service = ProxyService(
        settings=settings,
        db=db,
        proxies_repo=proxies_repo,
        proxy_ranker=_NoopRanker(),  # type: ignore[arg-type]
    )
    services = AppServices(
        settings=settings,
        db=db,
        raw_lake=lake,
        runs_repo=runs_repo,
        sellers_repo=sellers_repo,
        orders_repo=orders_repo,
        proxies_repo=proxies_repo,
        analytics=analytics,
        scrape_service=ScrapeService(
            settings=settings,
            db=db,
            runs_repo=runs_repo,
            sellers_repo=sellers_repo,
            proxies_repo=proxies_repo,
            scraper=_MissingScraper(),  # type: ignore[arg-type]
            queue_source=_NoopQueue(),
            proxy_ranker=_NoopRanker(),  # type: ignore[arg-type]
            proxy_service=proxy_service,
        ),
        import_service=ImportService(db=db, sellers_repo=sellers_repo, orders_repo=orders_repo),
        export_service=ExportService(analytics=analytics),
        proxy_service=proxy_service,
    )

    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=140)
    proxies_repo.upsert_result(
        proxy_url="http://10.0.0.1:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=None,
        succeeded=False,
        banned=True,
        checked_at_utc=datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc),
    )

    # Create proxies.txt and choose "3" (reset bans) + Return
    asyncio.run(tui_views.run_proxy_manager_view(services, target_console=con, stream=StringIO("3\n\n")))
    assert settings.proxies_file.is_file()
    assert "Очищено записей прокси" in buf.getvalue()
    assert proxies_repo.list_banned(ProxyScope.FUNPAY) == set()

    # Single seller 404 via SellerNotFoundError
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_views.run_single_seller_view(services, target_console=con, stream=StringIO("404\nвсе\n\n")))
    assert "не найден на FunPay (404)" in buf.getvalue()


def _make_tui_services(tmp_path: Path) -> AppServices:
    from funpay_parser.services.export_service import ExportService
    from funpay_parser.services.import_service import ImportService
    from funpay_parser.services.proxy_service import ProxyService
    from funpay_parser.services.scrape_service import ScrapeService
    from funpay_parser.storage.db import Database
    from funpay_parser.storage.raw_lake import RawLake
    from funpay_parser.storage.repositories import (
        AnalyticsQueries,
        OrdersRepository,
        ProxyHealthRepository,
        RunsRepository,
        SellersRepository,
    )

    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "funpay_parser.sqlite3",
        raw_dir=tmp_path / "data" / "raw",
        logs_dir=tmp_path / "data" / "logs",
        proxies_file=tmp_path / "proxies.txt",
    )
    db = Database(settings)
    db.init_schema()
    lake = RawLake(settings.raw_dir)
    runs_repo = RunsRepository(db)
    sellers_repo = SellersRepository(db, lake)
    orders_repo = OrdersRepository(db, lake)
    proxies_repo = ProxyHealthRepository(db)
    analytics = AnalyticsQueries(db)
    proxy_service = ProxyService(settings=settings, db=db, proxies_repo=proxies_repo, proxy_ranker=object())  # type: ignore[arg-type]
    return AppServices(
        settings=settings,
        db=db,
        raw_lake=lake,
        runs_repo=runs_repo,
        sellers_repo=sellers_repo,
        orders_repo=orders_repo,
        proxies_repo=proxies_repo,
        analytics=analytics,
        scrape_service=ScrapeService(
            settings=settings,
            db=db,
            runs_repo=runs_repo,
            sellers_repo=sellers_repo,
            proxies_repo=proxies_repo,
            scraper=object(),  # type: ignore[arg-type]
            queue_source=object(),  # type: ignore[arg-type]
            proxy_ranker=object(),  # type: ignore[arg-type]
            proxy_service=proxy_service,
        ),
        import_service=ImportService(db=db, sellers_repo=sellers_repo, orders_repo=orders_repo),
        export_service=ExportService(analytics=analytics),
        proxy_service=proxy_service,
    )


def test_tui_flows_analytics_scrape_single_seller_and_proxy_calibration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from funpay_parser.domain.models import (
        CategoryData,
        LotFilterStatus,
        ParsedLot,
        ParsedReview,
        ProxyScope,
        RunItemStatus,
        ScrapedSeller,
    )
    from funpay_parser.services.scrape_service import ScrapeProgressEvent
    from funpay_parser.ui.tui import flows as tui_flows

    services = _make_tui_services(tmp_path)
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    run = services.runs_repo.create_run(source="rmthub", target_count=1, started_at_utc=t0)
    services.runs_repo.enqueue_sellers(run.run_id, [(77, 1)], updated_at_utc=t0)
    lot = ParsedLot(lot_id=501, section_name="Steam", title="Key", price_minor=10000)
    review = ParsedReview(
        category_name="Steam",
        price_minor=10000,
        rating=5,
        text="ok",
        date_text="today",
        order_id="ORD-77",
    )
    scraped = ScrapedSeller(
        seller_id=77,
        username="FlowSeller",
        collected_at_utc=t0,
        currency="RUB",
        total_reviews=1,
        rating=5.0,
        status=SnapshotStatus.SUCCESS,
        categories=(
            CategoryData(
                name="Steam",
                reviews=(review,),
                candidate_lots=(lot,),
                lot_filter_status=LotFilterStatus.FILTERED_EXACT,
            ),
        ),
        active_lots=(lot,),
    )
    snapshot_id = services.sellers_repo.save_scraped_seller(scraped, ingested_at_utc=t0)
    services.runs_repo.mark_item_result(
        run.run_id,
        77,
        status=RunItemStatus.COMPLETED,
        raw_snapshot_id=snapshot_id,
        reused_snapshot=False,
        updated_at_utc=t0,
    )
    services.runs_repo.finish_run(run.run_id, status=ScrapeRunStatus.COMPLETED, finished_at_utc=t0)

    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=140)

    # Market analytics: toggle latest/global, export JSON, export CSV, exit
    asyncio.run(tui_flows.run_market_analytics_view(services, target_console=con, stream=StringIO("1\n2\n3\n0\n")))
    assert (services.settings.data_dir / "exports" / "market_analytics.json").is_file()
    assert (services.settings.data_dir / "exports" / "market_analytics.csv").is_file()
    assert "JSON сохранён" in buf.getvalue()
    assert "CSV сохранён" in buf.getvalue()

    # Full scrape flow with invalid-then-valid prompts and progress callback
    run_res = ScrapeRunResult(
        run_id=run.run_id,
        status=ScrapeRunStatus.COMPLETED,
        parsed_count=1,
        partial_count=0,
        limited_count=0,
        not_found_count=0,
        failed_count=0,
        reused_count=0,
        new_reviews_total=1,
        started_at_utc=t0,
        finished_at_utc=t0,
    )

    async def _stub_scrape(**kwargs: object) -> ScrapeRunResult:
        cb = kwargs.get("on_progress")
        if callable(cb):
            cb(
                ScrapeProgressEvent(
                    run_id=run.run_id,
                    seller_id=77,
                    status=RunItemStatus.COMPLETED,
                    completed_so_far=1,
                    total_items=1,
                )
            )
        return run_res

    monkeypatch.setattr(services.scrape_service, "run_rmthub_queue_scrape", _stub_scrape)
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(
        tui_flows.run_full_scrape_view(
            services,
            target_console=con,
            stream=StringIO("0\n1\nbad\nвсе\n-1\n1,5\n\n"),
        )
    )
    assert "Некорректное значение" in buf.getvalue()
    assert f"Сводка запуска #{run.run_id}" in buf.getvalue()

    # Single seller: invalid input, cached SQLite view, None result, error result
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_flows.run_single_seller_view(services, target_console=con, stream=StringIO("not-an-id\n\n")))
    assert "Некорректный ID" in buf.getvalue()

    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_flows.run_single_seller_view(services, target_console=con, stream=StringIO("77\n1\n\n")))
    assert "FlowSeller" in buf.getvalue()

    async def _scrape_none(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(services.scrape_service, "scrape_single_seller", _scrape_none)
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_flows.run_single_seller_view(services, target_console=con, stream=StringIO("888\nвсе\n\n")))
    assert "Не удалось собрать профиль" in buf.getvalue()

    async def _scrape_boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom via http://user:secret@10.0.0.1:8080")

    monkeypatch.setattr(services.scrape_service, "scrape_single_seller", _scrape_boom)
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_flows.run_single_seller_view(services, target_console=con, stream=StringIO("889\nвсе\n\n")))
    assert "secret" not in buf.getvalue()
    assert "Ошибка парсинга" in buf.getvalue()

    # Proxy manager: exit, non-win32 open notice, empty calibrate
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_flows.run_proxy_manager_view(services, target_console=con, stream=StringIO("0\n")))

    monkeypatch.setattr(sys, "platform", "linux")
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_flows.run_proxy_manager_view(services, target_console=con, stream=StringIO("2\n\n")))
    assert "Откройте файл" in buf.getvalue()

    async def _empty_calibrate(**kwargs: object) -> list[ProxyPingResult]:
        return []

    monkeypatch.setattr(services.proxy_service, "calibrate_proxies", _empty_calibrate)
    services.settings.proxies_file.write_text("", encoding="utf-8")
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_flows.run_proxy_manager_view(services, target_console=con, stream=StringIO("1\n\n")))
    assert "Список прокси пуст" in buf.getvalue()
    assert services.proxies_repo.list_banned(ProxyScope.FUNPAY) == set()


def test_tui_menu_interrupt_exception_eof_and_console_eof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _make_tui_services(tmp_path)
    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=120)

    # EOFError from async_input exits menu cleanly
    with pytest.raises(EOFError):
        asyncio.run(async_input(stream=StringIO("")))
    asyncio.run(tui_menu.run_main_menu_async(services, target_console=con, stream=StringIO(""), clear_screen=False))
    assert "Выход из программы" in buf.getvalue()

    # Invalid prompt choice retries until valid
    buf.truncate(0)
    buf.seek(0)
    chosen = asyncio.run(
        async_prompt("Pick", choices=["1", "2"], stream=StringIO("9\n2\n"), target_console=con)
    )
    assert chosen == "2"

    # Generic error inside menu loop prints error and returns on EOF
    def _boom_count() -> int:
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(services.analytics, "count_sellers", _boom_count)
    buf.truncate(0)
    buf.seek(0)
    asyncio.run(tui_menu.run_main_menu_async(services, target_console=con, stream=StringIO(""), clear_screen=False))
    assert "Ошибка выполнения" in buf.getvalue()
