"""Offline unit tests for proxy_pool.ping_and_rank latency ranking and failure filtering."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from funpay_analytics.scraper import proxy_pool


def test_ping_and_rank_sorts_by_latency_filters_failures_and_masks_credentials(monkeypatch):
    latencies = {
        "http://user1:secret1@10.0.0.1:8000": 0.45,
        "socks5://user2:secret2@10.0.0.2:1080": 0.08,
        "http://10.0.0.3:8080": 0.22,
        "http://10.0.0.4:8080": "timeout",
        "http://10.0.0.5:8080": 502,
        "http://10.0.0.6:8080": 11.5,
    }

    clock_state = {"now": 1000.0}

    class FakeSession:
        def __init__(self, proxies=None, impersonate=None, timeout=None):
            self.proxy_url = (proxies or {}).get("http")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, cookies=None):
            outcome = latencies[self.proxy_url]
            if outcome == "timeout":
                raise TimeoutError("proxy timed out")
            if isinstance(outcome, int):
                return MagicMock(status_code=outcome)
            clock_state["now"] += float(outcome)
            return MagicMock(status_code=200)

    monkeypatch.setattr(proxy_pool.requests, "AsyncSession", FakeSession)
    monkeypatch.setattr(proxy_pool.time, "time", lambda: clock_state["now"])

    ranked = asyncio.run(proxy_pool.ping_and_rank(list(latencies.keys())))

    # Last entry is always the direct fallback
    assert ranked[-1] == {"url": None, "ping": 999.0, "name": "Родной IP"}

    working = ranked[:-1]
    assert [entry["url"] for entry in working] == [
        "socks5://user2:secret2@10.0.0.2:1080",
        "http://10.0.0.3:8080",
        "http://user1:secret1@10.0.0.1:8000",
    ]
    assert working[0]["ping"] < working[1]["ping"] < working[2]["ping"]
    assert working[0]["name"] == "10.0.0.2:1080"
    assert working[2]["name"] == "10.0.0.1:8000"
    for entry in working:
        assert "secret" not in entry["name"]


def test_ping_and_rank_empty_proxy_list_returns_direct_fallback():
    ranked = asyncio.run(proxy_pool.ping_and_rank([]))
    assert ranked == [{"url": None, "ping": 999.0, "name": "Родной IP"}]
