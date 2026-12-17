"""Typed immutable domain models and enums for funpay_parser."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class SnapshotStatus(str, Enum):
    """Completeness status of a scraped or parsed snapshot."""

    SUCCESS = "success"
    PARTIAL = "partial"
    LIMITED = "limited"
    FAILED = "failed"


class LotFilterStatus(str, Enum):
    """Outcome of matching active lots against category review price signals."""

    UNFILTERED_NO_VALID_PRICES = "unfiltered_no_valid_prices"
    FILTERED_BUCKETS = "filtered_buckets"
    FILTERED_EXACT = "filtered_exact"
    FILTERED_MIXED = "filtered_mixed"


class ScrapeRunStatus(str, Enum):
    """Lifecycle status of an orchestrated scrape run in SQLite."""

    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


class RunItemStatus(str, Enum):
    """Lifecycle status of a seller item within a scrape run."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    PARTIAL = "partial"
    LIMITED = "limited"
    NOT_FOUND = "not_found"
    FAILED = "failed"


class ProxyScope(str, Enum):
    """Target upstream scope tracked in proxy_health."""

    FUNPAY = "funpay"
    RMTHUB = "rmthub"


@dataclass(frozen=True, slots=True)
class ParsedLot:
    """Parsed active or disabled lot from a FunPay seller profile."""

    lot_id: int
    section_name: str
    title: str
    price_minor: int | None
    stock: int | None = None
    category_id: str | None = None
    data_s_decimal: str | None = None
    auto_delivery: bool | None = None
    is_disabled: bool = False


@dataclass(frozen=True, slots=True)
class ParsedReview:
    """Parsed public review extracted from a FunPay seller profile."""

    category_name: str
    price_minor: int
    rating: int | None
    text: str
    date_text: str
    reply: str | None = None
    order_id: str | None = None
    buyer_id: int | None = None
    buyer_name: str | None = None


@dataclass(frozen=True, slots=True)
class CategoryData:
    """Reviews and matched candidate lots grouped by review category."""

    name: str
    reviews: tuple[ParsedReview, ...] = ()
    candidate_lots: tuple[ParsedLot, ...] = ()
    lot_filter_status: LotFilterStatus = LotFilterStatus.UNFILTERED_NO_VALID_PRICES


@dataclass(frozen=True, slots=True)
class ScrapedSeller:
    """Full result of scraping a seller's profile and public reviews."""

    seller_id: int
    username: str
    collected_at_utc: datetime
    currency: str = "RUB"
    total_reviews: int = 0
    rating: float | None = None
    status: SnapshotStatus = SnapshotStatus.SUCCESS
    categories: tuple[CategoryData, ...] = ()
    active_lots: tuple[ParsedLot, ...] = ()
    max_reviews_limit: int | None = None
    snapshot_id: int | None = None


@dataclass(frozen=True, slots=True)
class ParsedProfileHtml:
    """Parsed data extracted from a saved FunPay seller profile HTML page."""

    seller_id: int
    username: str | None
    status_text: str | None
    registered_at_text: str | None
    rating: float | None
    reviews_count: int
    lots: tuple[ParsedLot, ...]
    observed_at_utc: datetime
    skipped_offers_count: int = 0


@dataclass(frozen=True, slots=True)
class ParsedOwnOrder:
    """Validated seller order parsed from FunPay sales HTML/MHTML export."""

    order_id: str
    title_raw: str
    category_text: str
    seller_total_minor: int
    currency: str = "RUB"


@dataclass(frozen=True, slots=True)
class OrderImportResult:
    """Summary of importing own orders into SQLite."""

    accepted: int
    errors: tuple[str, ...] = ()
    snapshot_id: int | None = None


@dataclass(frozen=True, slots=True)
class ScrapeRun:
    """Persisted scrape run record."""

    run_id: int
    source: str
    target_count: int
    status: ScrapeRunStatus
    started_at_utc: datetime
    finished_at_utc: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunItem:
    """Persisted seller work item belonging to a scrape run."""

    run_id: int
    seller_id: int
    expected_reviews: int | None
    status: RunItemStatus
    attempts: int
    raw_snapshot_id: int | None
    reused_snapshot: bool
    error_text: str | None
    updated_at_utc: datetime


@dataclass(frozen=True, slots=True)
class FailedPage:
    """Persisted RMTHub/queue page failure recorded for a scrape run."""

    run_id: int
    page_number: int
    error_text: str
    updated_at_utc: datetime


@dataclass(frozen=True, slots=True)
class ProxyPingResult:
    """Latency probe result for a proxy URL."""

    proxy_url: str
    display_name: str
    latency_ms: float | None
    succeeded: bool
    error_text: str | None = None


@dataclass(frozen=True, slots=True)
class ProxyStatusSummary:
    """Summary of configured proxies and their SQLite health counts."""

    proxies_file: str
    configured_proxies: tuple[str, ...]
    healthy_count: int
    banned_count: int


@dataclass(frozen=True, slots=True)
class ProxyHealthRecord:
    """Persisted proxy health and latency measurement for a scope."""

    proxy_url: str
    scope: ProxyScope
    latency_ms: float | None
    fail_count: int
    is_banned: bool
    last_checked_utc: datetime
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class CategoryBreakdown:
    """Aggregated review/lot metrics for a category."""

    name: str
    review_count: int
    total_minor: int
    lot_count: int = 0
    seller_count: int = 0

    @property
    def total_major(self) -> float:
        """Total turnover in major currency units (e.g. RUB)."""
        return self.total_minor / 100.0


@dataclass(frozen=True, slots=True)
class SellerCard:
    """Read-model DTO representing a seller's analytical profile card."""

    seller_id: int
    username: str
    total_reviews: int
    rating: float | None
    currency: str
    completeness: SnapshotStatus | None
    collected_at_utc: datetime | None
    has_reviews_snapshot: bool
    categories: tuple[CategoryBreakdown, ...]
    profile_lot_counts: tuple[tuple[str, int], ...] = ()

    @property
    def is_complete(self) -> bool:
        return self.has_reviews_snapshot and self.completeness is SnapshotStatus.SUCCESS

    @property
    def total_turnover_minor(self) -> int:
        return sum(c.total_minor for c in self.categories)


@dataclass(frozen=True, slots=True)
class MarketAnalytics:
    """Aggregated market analytics DTO for a single run or the global database."""

    run_id: int | None
    currency: str
    complete_sellers_count: int
    complete_reviews_count: int
    complete_turnover_minor: int
    partial_sellers_count: int
    partial_reviews_count: int
    partial_turnover_minor: int
    new_snapshots_count: int
    reused_snapshots_count: int
    min_collected_at_utc: datetime | None
    max_collected_at_utc: datetime | None
    categories: tuple[CategoryBreakdown, ...]
    skipped_non_rub_sellers: int = 0


@dataclass(frozen=True, slots=True)
class ScrapeRunResult:
    """Typed completion summary returned by ScrapeService."""

    run_id: int
    status: ScrapeRunStatus
    parsed_count: int
    partial_count: int
    limited_count: int
    not_found_count: int
    failed_count: int
    reused_count: int
    new_reviews_total: int
    started_at_utc: datetime
    finished_at_utc: datetime


__all__ = [
    "CategoryBreakdown",
    "CategoryData",
    "FailedPage",
    "LotFilterStatus",
    "MarketAnalytics",
    "OrderImportResult",
    "ParsedLot",
    "ParsedOwnOrder",
    "ParsedProfileHtml",
    "ParsedReview",
    "ProxyHealthRecord",
    "ProxyPingResult",
    "ProxyScope",
    "ProxyStatusSummary",
    "RunItem",
    "RunItemStatus",
    "ScrapeRun",
    "ScrapeRunResult",
    "ScrapeRunStatus",
    "ScrapedSeller",
    "SellerCard",
    "SnapshotStatus",
]
