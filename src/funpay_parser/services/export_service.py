"""Opt-in JSON and CSV export service reading analytics strictly from SQLite."""

from __future__ import annotations

import csv
import io
import json
import os
import secrets
from pathlib import Path

from funpay_parser.domain.money import minor_to_major
from funpay_parser.storage.repositories import AnalyticsQueries


def _atomic_write_text(output_path: str | Path, content: str) -> Path:
    target = Path(output_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.tmp.{secrets.token_hex(4)}")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(tmp_path, target)
        return target
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class ExportService:
    """Explicit opt-in exporter serializing SQLite analytics snapshots to JSON or CSV.

    Monetary `*_minor` fields always represent fixed-point hundredths (`scale=2`, `1/100`
    of the major currency unit) consistently across all currencies.
    """

    def __init__(self, *, analytics: AnalyticsQueries) -> None:
        self._analytics = analytics

    def export_market_json(
        self,
        output_path: str | Path,
        *,
        run_id: int | None = None,
        currency: str = "RUB",
    ) -> Path:
        """Export run-scoped or global market analytics to JSON (`*_minor` is fixed-point scale=2)."""
        if run_id is not None and not self._analytics.run_exists(run_id):
            raise LookupError(f"Запуск скрапинга #{run_id} не найден в базе данных")
        analytics = self._analytics.get_market_analytics(run_id=run_id, currency=currency)
        payload = {
            "run_id": analytics.run_id,
            "currency": analytics.currency,
            "complete_sellers_count": analytics.complete_sellers_count,
            "complete_reviews_count": analytics.complete_reviews_count,
            "complete_turnover_minor": analytics.complete_turnover_minor,
            "complete_turnover_major": minor_to_major(analytics.complete_turnover_minor),
            "partial_sellers_count": analytics.partial_sellers_count,
            "partial_reviews_count": analytics.partial_reviews_count,
            "partial_turnover_minor": analytics.partial_turnover_minor,
            "partial_turnover_major": minor_to_major(analytics.partial_turnover_minor),
            "new_snapshots_count": analytics.new_snapshots_count,
            "reused_snapshots_count": analytics.reused_snapshots_count,
            "min_collected_at_utc": (
                analytics.min_collected_at_utc.isoformat()
                if analytics.min_collected_at_utc is not None
                else None
            ),
            "max_collected_at_utc": (
                analytics.max_collected_at_utc.isoformat()
                if analytics.max_collected_at_utc is not None
                else None
            ),
            "skipped_non_rub_sellers": analytics.skipped_non_rub_sellers,
            "categories": [
                {
                    "name": cat.name,
                    "seller_count": cat.seller_count,
                    "review_count": cat.review_count,
                    "total_minor": cat.total_minor,
                    "total_major": cat.total_major,
                }
                for cat in analytics.categories
            ],
        }
        return _atomic_write_text(
            output_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    def export_market_csv(
        self,
        output_path: str | Path,
        *,
        run_id: int | None = None,
        currency: str = "RUB",
    ) -> Path:
        """Export category breakdown of market analytics to UTF-8 CSV (`total_minor` is fixed-point scale=2)."""
        if run_id is not None and not self._analytics.run_exists(run_id):
            raise LookupError(f"Запуск скрапинга #{run_id} не найден в базе данных")
        analytics = self._analytics.get_market_analytics(run_id=run_id, currency=currency)
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["category", "seller_count", "review_count", "total_minor", "total_major", "currency"])
        for cat in analytics.categories:
            writer.writerow([
                cat.name,
                cat.seller_count,
                cat.review_count,
                cat.total_minor,
                f"{cat.total_major:.2f}",
                analytics.currency,
            ])
        return _atomic_write_text(output_path, buf.getvalue())

    def export_seller_json(self, seller_id: int, output_path: str | Path) -> Path:
        """Export a single seller analytical card from SQLite to JSON (`*_minor` is fixed-point scale=2)."""
        card = self._analytics.get_seller_card(seller_id)
        if card is None:
            raise LookupError(f"Продавец ID {seller_id} не найден в базе данных")
        payload = {
            "seller_id": card.seller_id,
            "username": card.username,
            "total_reviews": card.total_reviews,
            "rating": card.rating,
            "currency": card.currency,
            "completeness": (
                card.completeness.value
                if (card.has_reviews_snapshot and card.completeness is not None)
                else None
            ),
            "is_complete": card.is_complete,
            "collected_at_utc": (
                card.collected_at_utc.isoformat() if card.collected_at_utc is not None else None
            ),
            "has_reviews_snapshot": card.has_reviews_snapshot,
            "total_turnover_minor": card.total_turnover_minor,
            "total_turnover_major": minor_to_major(card.total_turnover_minor),
            "categories": [
                {
                    "name": cat.name,
                    "review_count": cat.review_count,
                    "lot_count": cat.lot_count,
                    "total_minor": cat.total_minor,
                    "total_major": cat.total_major,
                }
                for cat in card.categories
            ],
            "profile_lot_counts": [
                {"section": name, "count": cnt}
                for name, cnt in card.profile_lot_counts
            ],
        }
        return _atomic_write_text(
            output_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )


__all__ = ["ExportService"]
