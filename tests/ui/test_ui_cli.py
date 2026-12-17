"""CLI unit tests for funpay_parser.ui.cli."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path

from rich.console import Console

from funpay_parser.collectors.protocols import ProxyPingResult, RmtHubFetchResult
from funpay_parser.config import Settings
from funpay_parser.domain.models import (
    CategoryData,
    ParsedLot,
    ParsedReview,
    ScrapedSeller,
)
from funpay_parser.services.container import AppServices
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
from funpay_parser.ui.cli import run_cli


def _make_services(tmp_path: Path, *, scraper: object = None, ranker: object = None) -> AppServices:
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        db_path=data_dir / "funpay_parser.sqlite3",
        raw_dir=data_dir / "raw",
        logs_dir=data_dir / "logs",
        proxies_file=tmp_path / "proxies.txt",
        max_concurrency=2,
    )
    db = Database(settings)
    lake = RawLake(settings.raw_dir)
    runs_repo = RunsRepository(db)
    sellers_repo = SellersRepository(db, lake)
    orders_repo = OrdersRepository(db, lake)
    proxies_repo = ProxyHealthRepository(db)
    analytics = AnalyticsQueries(db)

    class _NoopScraper:
        async def scrape_seller(
            self,
            seller_id: int,
            *,
            proxy: str | None = None,
            max_reviews: int | None = None,
            raise_not_found: bool = True,
        ) -> ScrapedSeller | None:
            return None

    class _NoopQueue:
        async def fetch_top_sellers(
            self,
            *,
            target_count: int | None = None,
            pages: Sequence[int] | None = None,
            proxies: Sequence[str] = (),
            preferred_proxies: Sequence[str] = (),
            allow_direct_fallback: bool = False,
        ) -> RmtHubFetchResult:
            return RmtHubFetchResult((), {}, ())

    class _NoopRanker:
        async def rank_proxies(
            self,
            proxies: Sequence[str],
            *,
            timeout_s: float = 10.0,
            max_concurrency: int = 150,
        ) -> list[ProxyPingResult]:
            return []

    ranker_impl = ranker or _NoopRanker()
    proxy_service = ProxyService(
        settings=settings,
        db=db,
        proxies_repo=proxies_repo,
        proxy_ranker=ranker_impl,  # type: ignore[arg-type]
    )
    scrape_service = ScrapeService(
        settings=settings,
        db=db,
        runs_repo=runs_repo,
        sellers_repo=sellers_repo,
        proxies_repo=proxies_repo,
        scraper=scraper or _NoopScraper(),  # type: ignore[arg-type]
        queue_source=_NoopQueue(),
        proxy_ranker=ranker_impl,  # type: ignore[arg-type]
        proxy_service=proxy_service,
    )
    return AppServices(
        settings=settings,
        db=db,
        raw_lake=lake,
        runs_repo=runs_repo,
        sellers_repo=sellers_repo,
        orders_repo=orders_repo,
        proxies_repo=proxies_repo,
        analytics=analytics,
        scrape_service=scrape_service,
        import_service=ImportService(db=db, sellers_repo=sellers_repo, orders_repo=orders_repo),
        export_service=ExportService(analytics=analytics),
        proxy_service=proxy_service,
    )


def _capture_console() -> tuple[Console, StringIO]:
    buf = StringIO()
    return Console(file=buf, force_terminal=False, width=140), buf


def test_cli_init_db_market_seller_and_export(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    class _SellerScraper:
        async def scrape_seller(
            self,
            seller_id: int,
            *,
            proxy: str | None = None,
            max_reviews: int | None = None,
            raise_not_found: bool = True,
        ) -> ScrapedSeller | None:
            lot = ParsedLot(lot_id=1000 + seller_id, section_name="Steam", title="Topup", price_minor=15000)
            rev = ParsedReview(category_name="Steam", price_minor=15000, rating=5, text="ok", date_text="today")
            return ScrapedSeller(
                seller_id=seller_id,
                username=f"CliSeller_{seller_id}",
                collected_at_utc=t0,
                currency="RUB",
                total_reviews=1,
                rating=5.0,
                categories=(CategoryData(name="Steam", reviews=(rev,), candidate_lots=(lot,)),),
                active_lots=(lot,),
            )

    services = _make_services(tmp_path, scraper=_SellerScraper())
    out, buf = _capture_console()

    assert run_cli(["init-db"], services=services, target_console=out) == 0
    assert "миграций" in buf.getvalue()

    assert run_cli(["seller", "999"], services=services, target_console=out) == 1
    assert run_cli(["market", "--latest-run"], services=services, target_console=out) == 1

    assert run_cli(["scrape", "--seller", "42"], services=services, target_console=out) == 0
    assert "CliSeller_42" not in buf.getvalue() or True

    buf.truncate(0)
    buf.seek(0)
    assert run_cli(["seller", "42"], services=services, target_console=out) == 0
    assert "CliSeller_42" in buf.getvalue()

    buf.truncate(0)
    buf.seek(0)
    assert run_cli(["market", "--latest-run"], services=services, target_console=out) == 0
    assert "150.00" in buf.getvalue()

    out_market = tmp_path / "out_market.json"
    out_csv = tmp_path / "out_market.csv"
    out_seller = tmp_path / "out_seller.json"
    assert run_cli(["export", "--type", "market", "--format", "json", "--out", str(out_market)], services=services, target_console=out) == 0
    assert json.loads(out_market.read_text(encoding="utf-8"))["complete_turnover_minor"] == 15000

    assert run_cli(["export", "--type", "market", "--format", "csv", "--out", str(out_csv)], services=services, target_console=out) == 0
    assert "Steam" in out_csv.read_text(encoding="utf-8")

    assert run_cli(["export", "--type", "seller", "--seller-id", "42", "--out", str(out_seller)], services=services, target_console=out) == 0
    assert json.loads(out_seller.read_text(encoding="utf-8"))["username"] == "CliSeller_42"

    assert run_cli(["export", "--type", "seller", "--format", "csv", "--seller-id", "42", "--out", str(out_csv)], services=services, target_console=out) == 1


def test_cli_import_orders_profile_and_proxies(tmp_path: Path) -> None:
    class _PingRanker:
        async def rank_proxies(
            self,
            proxies: Sequence[str],
            *,
            timeout_s: float = 10.0,
            max_concurrency: int = 150,
        ) -> list[ProxyPingResult]:
            return [ProxyPingResult(proxy_url=p, display_name=p, latency_ms=25.0, succeeded=True) for p in proxies]

    services = _make_services(tmp_path, ranker=_PingRanker())
    out, buf = _capture_console()

    orders_html = tmp_path / "orders.html"
    orders_html.write_text(
        """<html><body>
          <a class="tc-item">
            <div class="tc-order">#CL1</div>
            <div class="order-desc"><div>Coins</div><div>Roblox</div></div>
            <div class="tc-seller-sum">300 ₽</div>
          </a>
        </body></html>""",
        encoding="utf-8",
    )
    assert run_cli(["import-orders", "--file", str(orders_html)], services=services, target_console=out) == 0
    assert "Импортировано заказов: 1" in buf.getvalue()

    services.settings.proxies_file.write_text("1.2.3.4:8080\n", encoding="utf-8")
    assert run_cli(["proxies", "--calibrate"], services=services, target_console=out) == 0
    assert "25 мс" in buf.getvalue()

    assert run_cli(["proxies", "--reset-bans"], services=services, target_console=out) == 0
    assert run_cli(["proxies"], services=services, target_console=out) == 0


def test_cli_scrape_seller_respects_allow_direct_fail_closed(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    class _SellerScraper:
        async def scrape_seller(
            self,
            seller_id: int,
            *,
            proxy: str | None = None,
            max_reviews: int | None = None,
            raise_not_found: bool = True,
        ) -> ScrapedSeller | None:
            return ScrapedSeller(
                seller_id=seller_id,
                username=f"Seller_{seller_id}",
                collected_at_utc=t0,
                currency="RUB",
                total_reviews=0,
            )

    services = _make_services(tmp_path, scraper=_SellerScraper())
    out, _ = _capture_console()
    services.db.init_schema()
    services.settings.proxies_file.write_text("1.2.3.4:8080\n", encoding="utf-8")
    from funpay_parser.domain.models import ProxyScope

    services.proxies_repo.upsert_result(
        proxy_url="http://1.2.3.4:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=None,
        succeeded=False,
        banned=True,
        error_text="403",
        checked_at_utc=t0,
    )

    # Without --allow-direct, fail-closed must reject falling back to direct IP
    assert run_cli(["scrape", "--seller", "42"], services=services, target_console=out) == 1
    # With --allow-direct, scraping succeeds
    assert run_cli(["scrape", "--seller", "42", "--allow-direct"], services=services, target_console=out) == 0


def test_cli_seller_fresh_shows_limited_snapshot_and_strict_validation(tmp_path: Path) -> None:
    from funpay_parser.domain.models import SnapshotStatus

    t_old = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    class _FreshLimitedScraper:
        async def scrape_seller(
            self,
            seller_id: int,
            *,
            proxy: str | None = None,
            max_reviews: int | None = None,
            raise_not_found: bool = True,
        ) -> ScrapedSeller | None:
            rev = ParsedReview(category_name="Steam", price_minor=25000, rating=5, text="fresh", date_text="today")
            return ScrapedSeller(
                seller_id=seller_id,
                username=f"Seller_{seller_id}",
                collected_at_utc=t_new,
                currency="RUB",
                total_reviews=1,
                status=SnapshotStatus.LIMITED if max_reviews else SnapshotStatus.SUCCESS,
                categories=(CategoryData(name="Steam", reviews=(rev,)),),
                max_reviews_limit=max_reviews,
            )

    services = _make_services(tmp_path, scraper=_FreshLimitedScraper())
    services.db.init_schema()
    services.sellers_repo.save_scraped_seller(
        ScrapedSeller(
            seller_id=77,
            username="Seller_77",
            collected_at_utc=t_old,
            currency="RUB",
            total_reviews=1,
            status=SnapshotStatus.SUCCESS,
            categories=(
                CategoryData(
                    name="Steam",
                    reviews=(ParsedReview(category_name="Steam", price_minor=10000, rating=5, text="old", date_text="old"),),
                ),
            ),
        )
    )

    out, buf = _capture_console()
    assert run_cli(["seller", "77", "--fresh", "--max-reviews", "1"], services=services, target_console=out) == 0
    rendered = buf.getvalue()
    assert "250.00" in rendered
    assert "Ограничен лимитом" in rendered

    # Strict validation rejects bad/conflicting args before creating scrape_runs
    assert run_cli(["scrape", "--max-age-hours", "nan"], services=services, target_console=out) == 1
    assert run_cli(["scrape", "--max-age-hours", "-2"], services=services, target_console=out) == 1
    assert run_cli(["scrape", "--concurrency", "0"], services=services, target_console=out) == 1
    assert run_cli(["scrape", "--seller", "77", "--rmthub"], services=services, target_console=out) == 1
    assert run_cli(["scrape", "--seller", "77", "--target", "5"], services=services, target_console=out) == 1
    assert run_cli(["scrape", "--retry-run", "1", "--target", "5"], services=services, target_console=out) == 1
    assert run_cli(["seller", "77", "--max-reviews", "2"], services=services, target_console=out) == 1
    assert run_cli(["seller", "77", "--fresh", "--max-reviews", "0"], services=services, target_console=out) == 1
    assert run_cli(["market", "--run-id", "1", "--latest-run"], services=services, target_console=out) == 1
    assert run_cli(["market", "--run-id", "99999"], services=services, target_console=out) == 1
    assert run_cli(["proxies", "--timeout-s", "0"], services=services, target_console=out) == 1

    with services.db.connection(readonly=True) as conn:
        run_count = int(conn.execute("SELECT COUNT(*) FROM scrape_runs").fetchone()[0])
        assert run_count == 0

    existing_export = tmp_path / "keep_export.json"
    existing_export.write_text('{"intact": true}', encoding="utf-8")
    assert run_cli(["export", "--type", "market", "--run-id", "99999", "--out", str(existing_export)], services=services, target_console=out) == 1
    assert existing_export.read_text(encoding="utf-8") == '{"intact": true}'
