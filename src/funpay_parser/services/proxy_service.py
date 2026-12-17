"""Application service for proxies.txt management, proxy health status, and calibration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
import math
from pathlib import Path

from funpay_parser.collectors.protocols import ProxyRanker
from funpay_parser.config import Settings
from funpay_parser.domain.models import ProxyPingResult, ProxyScope, ProxyStatusSummary
from funpay_parser.domain.parsing import parse_proxies_text
from funpay_parser.domain.time_utils import ensure_utc, utc_now
from funpay_parser.storage.db import Database
from funpay_parser.storage.repositories import ProxyHealthRepository

_DEFAULT_PROXIES_HEADER = "# Формат: ip:port:user:pass ИЛИ ip:port ИЛИ socks5://user:pass@ip:port\n"


class ProxyService:
    """Owns proxies.txt creation/loading, SQLite health queries, and calibration."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        proxies_repo: ProxyHealthRepository,
        proxy_ranker: ProxyRanker,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._proxies_repo = proxies_repo
        self._proxy_ranker = proxy_ranker
        self._now: Callable[[], datetime] = utc_now if now_fn is None else now_fn

    def load_configured_proxies(self) -> list[str]:
        """Read and normalize proxies from configured proxies.txt without modifying disk."""
        path = Path(self._settings.proxies_file)
        if not path.is_file() or path.stat().st_size == 0:
            return []
        return parse_proxies_text(path.read_text(encoding="utf-8-sig"))

    def ensure_proxies_file(self) -> list[str]:
        """Ensure proxies.txt exists with format hint and return normalized proxies."""
        path = Path(self._settings.proxies_file)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_DEFAULT_PROXIES_HEADER, encoding="utf-8")
        return self.load_configured_proxies()

    def get_status_summary(self, *, ensure_file: bool = False) -> ProxyStatusSummary:
        """Load proxies.txt (optionally creating it) and summarize SQLite FunPay proxy health."""
        self._db.init_schema()
        proxies = self.ensure_proxies_file() if ensure_file else self.load_configured_proxies()
        healthy = self._proxies_repo.list_healthy(ProxyScope.FUNPAY, allowed_proxies=proxies)
        banned = self._proxies_repo.list_banned(ProxyScope.FUNPAY)
        healthy_zero_fail = sum(1 for rec in healthy if rec.fail_count == 0)
        return ProxyStatusSummary(
            proxies_file=str(self._settings.proxies_file),
            configured_proxies=tuple(proxies),
            healthy_count=healthy_zero_fail,
            banned_count=len(banned),
        )

    def reset_all_bans(self) -> int:
        """Clear SQLite proxy_health cache across FunPay and RMTHub scopes."""
        self._db.init_schema()
        cleared = self._proxies_repo.clear_scope(ProxyScope.FUNPAY)
        cleared += self._proxies_repo.clear_scope(ProxyScope.RMTHUB)
        return cleared

    def resolve_funpay_slots(self) -> list[str]:
        """Return ordered FunPay proxy slots: healthy -> untested -> degraded (excluding banned)."""
        all_proxies = self.load_configured_proxies()
        if not all_proxies:
            return []
        banned = self._proxies_repo.list_banned(ProxyScope.FUNPAY)
        healthy_records = self._proxies_repo.list_healthy(
            ProxyScope.FUNPAY,
            allowed_proxies=all_proxies,
        )
        healthy_urls = [
            rec.proxy_url
            for rec in healthy_records
            if rec.proxy_url not in banned and rec.fail_count == 0
        ]
        degraded_urls = [
            rec.proxy_url
            for rec in healthy_records
            if rec.proxy_url not in banned and rec.fail_count > 0
        ]
        known_set = set(healthy_urls) | set(degraded_urls)
        untested = [p for p in all_proxies if p not in banned and p not in known_set]
        preferred = [*healthy_urls, *untested]
        return preferred if preferred else degraded_urls

    def resolve_rmthub_pool(self) -> tuple[list[str], list[str], list[str]]:
        """Return `(all_proxies, rmt_pool, preferred_rmt)` from file + SQLite RMTHub health."""
        all_proxies = self.load_configured_proxies()
        banned_rmt = self._proxies_repo.list_banned(ProxyScope.RMTHUB)
        healthy_rmt_records = self._proxies_repo.list_healthy(
            ProxyScope.RMTHUB,
            allowed_proxies=all_proxies,
        )
        rmt_pool = [p for p in all_proxies if p not in banned_rmt]
        preferred_rmt = [r.proxy_url for r in healthy_rmt_records if r.proxy_url in rmt_pool]
        return all_proxies, rmt_pool, preferred_rmt

    async def calibrate_proxies(
        self,
        *,
        proxies: Sequence[str] | None = None,
        timeout_s: float = 10.0,
    ) -> list[ProxyPingResult]:
        """Measure proxy latency against FunPay and persist results into SQLite proxy_health."""
        if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError(f"timeout_s must be a finite number > 0, got {timeout_s}")
        await asyncio.to_thread(self._db.init_schema)
        proxy_list = (
            list(proxies)
            if proxies is not None
            else await asyncio.to_thread(self.load_configured_proxies)
        )
        if not proxy_list:
            return []

        results = await self._proxy_ranker.rank_proxies(proxy_list, timeout_s=float(timeout_s))
        checked_at = ensure_utc(self._now())

        def _persist() -> None:
            for item in results:
                self._proxies_repo.upsert_result(
                    proxy_url=item.proxy_url,
                    scope=ProxyScope.FUNPAY,
                    latency_ms=item.latency_ms if item.succeeded else None,
                    succeeded=item.succeeded,
                    banned=False,
                    error_text=item.error_text,
                    checked_at_utc=checked_at,
                )

        await asyncio.to_thread(_persist)
        return results


__all__ = ["ProxyService"]
