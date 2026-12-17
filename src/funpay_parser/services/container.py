"""Explicit composition root wiring Settings, Storage, Collectors, and Services."""

from __future__ import annotations

from dataclasses import dataclass

from funpay_parser.collectors.funpay import FunPayScraper
from funpay_parser.collectors.proxies import CurlProxyRanker
from funpay_parser.collectors.rmthub import RmtHubCollector
from funpay_parser.config import Settings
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


@dataclass(frozen=True, slots=True)
class AppServices:
    """Explicit dependency container replacing all module-level singletons."""

    settings: Settings
    db: Database
    raw_lake: RawLake
    runs_repo: RunsRepository
    sellers_repo: SellersRepository
    orders_repo: OrdersRepository
    proxies_repo: ProxyHealthRepository
    analytics: AnalyticsQueries
    scrape_service: ScrapeService
    import_service: ImportService
    export_service: ExportService
    proxy_service: ProxyService

    def init_database(self) -> list[int]:
        """Initialize SQLite schema and apply pending migrations."""
        return self.db.init_schema()

    @classmethod
    def from_settings(cls, settings: Settings) -> AppServices:
        """Construct the full dependency graph cleanly from Settings."""
        db = Database(settings)
        raw_lake = RawLake(settings.raw_dir)
        runs_repo = RunsRepository(db)
        sellers_repo = SellersRepository(db, raw_lake)
        orders_repo = OrdersRepository(db, raw_lake)
        proxies_repo = ProxyHealthRepository(db)
        analytics = AnalyticsQueries(db)

        scraper = FunPayScraper()
        queue_source = RmtHubCollector()
        proxy_ranker = CurlProxyRanker()

        proxy_service = ProxyService(
            settings=settings,
            db=db,
            proxies_repo=proxies_repo,
            proxy_ranker=proxy_ranker,
        )
        scrape_service = ScrapeService(
            settings=settings,
            db=db,
            runs_repo=runs_repo,
            sellers_repo=sellers_repo,
            proxies_repo=proxies_repo,
            scraper=scraper,
            queue_source=queue_source,
            proxy_ranker=proxy_ranker,
            proxy_service=proxy_service,
        )
        import_service = ImportService(
            db=db,
            sellers_repo=sellers_repo,
            orders_repo=orders_repo,
        )
        export_service = ExportService(analytics=analytics)

        return cls(
            settings=settings,
            db=db,
            raw_lake=raw_lake,
            runs_repo=runs_repo,
            sellers_repo=sellers_repo,
            orders_repo=orders_repo,
            proxies_repo=proxies_repo,
            analytics=analytics,
            scrape_service=scrape_service,
            import_service=import_service,
            export_service=export_service,
            proxy_service=proxy_service,
        )


__all__ = ["AppServices"]
