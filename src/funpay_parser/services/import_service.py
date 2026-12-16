"""Application service for importing saved FunPay profile HTML and sales captures."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from funpay_parser.collectors.funpay_profile_html import parse_profile_html
from funpay_parser.collectors.own_orders import parse_own_orders_bytes
from funpay_parser.domain.models import OrderImportResult
from funpay_parser.domain.time_utils import ensure_utc, parse_snapshot_time, utc_now
from funpay_parser.storage.db import Database
from funpay_parser.storage.repositories import OrdersRepository, SellersRepository


@dataclass(frozen=True, slots=True)
class ProfileImportResult:
    """Result returned by ImportService.import_profile_html_file."""

    seller_id: int
    snapshot_id: int
    lots_count: int
    skipped_offers_count: int
    observed_at_utc: datetime


class ImportService:
    """Coordinates reading local HTML/MHTML captures, pure parsing, and SQLite persistence."""

    def __init__(
        self,
        *,
        db: Database,
        sellers_repo: SellersRepository,
        orders_repo: OrdersRepository,
    ) -> None:
        self._db = db
        self._sellers_repo = sellers_repo
        self._orders_repo = orders_repo

    def import_profile_html_file(
        self,
        file_path: str | Path,
        *,
        observed_at: datetime | str | None = None,
    ) -> ProfileImportResult:
        """Import a saved FunPay profile HTML file into RawLake and SQLite."""
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Файл профиля не найден: {path}")

        self._db.init_schema()
        raw_bytes = path.read_bytes()
        html_text = raw_bytes.decode("utf-8", errors="replace")

        if observed_at is None:
            observed_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            observed_explicit = False
        elif isinstance(observed_at, datetime):
            observed_dt = ensure_utc(observed_at)
            observed_explicit = True
        else:
            parsed_obs = parse_snapshot_time(observed_at)
            if parsed_obs is None:
                raise ValueError(f"Некорректная дата observed_at: {observed_at!r}")
            observed_dt = parsed_obs
            observed_explicit = True

        parsed = parse_profile_html(html_text, observed_at_utc=observed_dt)
        snapshot_id, lots_count, effective_observed_dt = self._sellers_repo.save_profile_html(
            parsed,
            raw_bytes,
            observed_at_explicit=observed_explicit,
            ingested_at_utc=utc_now(),
        )
        return ProfileImportResult(
            seller_id=parsed.seller_id,
            snapshot_id=snapshot_id,
            lots_count=lots_count,
            skipped_offers_count=parsed.skipped_offers_count,
            observed_at_utc=effective_observed_dt,
        )

    def import_own_orders_file(
        self,
        file_path: str | Path,
        *,
        allow_partial: bool = False,
    ) -> OrderImportResult:
        """Import a saved FunPay sales MHTML/HTML capture into RawLake and SQLite."""
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Файл заказов не найден: {path}")

        self._db.init_schema()
        raw_bytes = path.read_bytes()
        parsed = parse_own_orders_bytes(raw_bytes, allow_partial=allow_partial)
        return self._orders_repo.save_own_orders(
            parsed.orders,
            raw_bytes,
            extension=parsed.source_extension,
            rejected_errors=parsed.errors,
        )


__all__ = ["ImportService", "ProfileImportResult"]
