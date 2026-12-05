"""Offline unit tests for proxy_pool.ping_and_rank latency ranking and failure filtering."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import fetch_ids
from fetch_ids import mark_proxy
from funpay_analytics.core.proxies import IMPERSONATES, get_sec_ch_ua, get_user_agent_for_browser
from funpay_analytics.scraper import proxy_pool
from utils import get_browser_for_proxy, hide_proxy_credentials, load_proxies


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


def test_hide_proxy_credentials():
    assert hide_proxy_credentials("1.2.3.4:8080:myuser:mypass") == "1.2.3.4:8080"
    assert hide_proxy_credentials("1.2.3.4:8000:myuser:mypass") == "1.2.3.4:8000"
    assert hide_proxy_credentials("socks5://myuser:mypass@1.2.3.4:8080") == "1.2.3.4:8080"
    assert hide_proxy_credentials("http://user:pass@1.2.3.4:8080") == "1.2.3.4:8080"
    assert hide_proxy_credentials("http://1.2.3.4:8080") == "1.2.3.4:8080"
    assert hide_proxy_credentials("") == "None"


def test_load_proxies_comments(tmp_path):
    proxies_content = "# Формат: ip:port:user:pass\n1.2.3.4:8080:u:p\n# Комментарий\n"
    p_file = tmp_path / "proxies.txt"
    p_file.write_text(proxies_content, encoding="utf-8")

    proxies = load_proxies(base_dir=str(tmp_path))
    assert len(proxies) == 1
    assert "socks5://u:p@1.2.3.4:8080" in proxies
    assert not any("#" in p for p in proxies)


def test_mark_proxy_hygiene(tmp_path):
    good_set = {"1.1.1.1:8080"}
    bad_set = set()
    pool = ["1.1.1.1:8080", "2.2.2.2:8080"]

    mark_proxy("1.1.1.1:8080", "bad", str(tmp_path), good_set, bad_set, pool)
    assert "1.1.1.1:8080" not in good_set
    assert "1.1.1.1:8080" in bad_set
    assert "1.1.1.1:8080" not in pool


def test_load_proxies_preserves_order(tmp_path):
    p_file = tmp_path / "good_proxies.txt"
    p_file.write_text("socks5://1.1.1.1:1080\nsocks5://2.2.2.2:1080\nsocks5://3.3.3.3:1080\n", encoding="utf-8")
    proxies = load_proxies(base_dir=str(tmp_path))
    assert proxies == ["socks5://1.1.1.1:1080", "socks5://2.2.2.2:1080", "socks5://3.3.3.3:1080"]


def test_load_proxies_merges_good_and_regular_proxies(tmp_path):
    (tmp_path / "good_proxies.txt").write_text("1.1.1.1:8080\n", encoding="utf-8")
    (tmp_path / "proxies.txt").write_text("1.1.1.1:8080\n2.2.2.2:8080\n", encoding="utf-8")
    loaded = load_proxies(base_dir=str(tmp_path))
    assert loaded == ["http://1.1.1.1:8080", "http://2.2.2.2:8080"]


def test_hide_proxy_credentials_variations():
    assert hide_proxy_credentials("socks5://user:pass@1.2.3.4:1080") == "1.2.3.4:1080"
    assert hide_proxy_credentials("http://user:pass@1.2.3.4:8080") == "1.2.3.4:8080"
    assert hide_proxy_credentials("1.2.3.4:8080:user:pass") == "1.2.3.4:8080"
    assert hide_proxy_credentials("user:pass:1.2.3.4:8080") == "1.2.3.4:8080"
    assert hide_proxy_credentials("http://1.2.3.4:8080") == "1.2.3.4:8080"
    assert hide_proxy_credentials(None) == "None"


def test_get_browser_for_proxy_impersonations():
    allowed = {"chrome110", "chrome116", "chrome120", "edge101", "chrome124"}
    for p in ["http://p1:8080", "socks5://p2:1080", "http://p3:3128", None]:
        browser = get_browser_for_proxy(p)
        assert browser in allowed
        assert "safari" not in browser


def test_fetch_ids_bad_rmthub_file_cleansed_on_recovery(tmp_path):
    base_dir = str(tmp_path)
    good_proxies = set()
    bad_proxies = {"http://recovered-proxy:8080", "http://still-bad:8080"}
    pool = ["http://recovered-proxy:8080"]

    (tmp_path / "bad_rmthub.txt").write_text("http://recovered-proxy:8080\nhttp://still-bad:8080\n", encoding="utf-8")

    mark_proxy("http://recovered-proxy:8080", "good", base_dir, good_proxies, bad_proxies, pool)

    assert "http://recovered-proxy:8080" in good_proxies
    assert "http://recovered-proxy:8080" not in bad_proxies
    bad_lines = (tmp_path / "bad_rmthub.txt").read_text(encoding="utf-8").splitlines()
    assert "http://recovered-proxy:8080" not in bad_lines
    assert "http://still-bad:8080" in bad_lines


def test_mark_proxy_atomic_write_failure_preserves_state(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_ids, "atomic_write_lines", lambda *args, **kwargs: False)
    good_proxies = {"http://p1:8080"}
    bad_proxies = {"http://p2:8080"}
    pool = ["http://p1:8080"]

    # Trying to mark p2 as good when disk write fails must not discard it from memory
    fetch_ids.mark_proxy("http://p2:8080", "good", str(tmp_path), good_proxies, bad_proxies, pool)
    assert "http://p2:8080" in bad_proxies
    assert "http://p2:8080" not in good_proxies


def test_proxy_credentials_numeric_password_preserves_ip_and_port(tmp_path):
    proxy_file = tmp_path / "proxies.txt"
    proxy_file.write_text("user:123456:1.2.3.4:8080\n", encoding="utf-8")
    loaded = load_proxies(base_dir=str(tmp_path))
    assert loaded == ["socks5://user:123456@1.2.3.4:8080"]
    hidden = hide_proxy_credentials(loaded[0])
    assert hidden == "1.2.3.4:8080"
    assert "123456" not in hidden


def test_mark_proxy_error_threshold_retries(tmp_path):
    good_proxies = set()
    bad_proxies = set()
    pool = ["http://proxy1:8080"]
    proxy_errors = {}

    fetch_ids.mark_proxy("http://proxy1:8080", "bad", str(tmp_path), good_proxies, bad_proxies, pool, proxy_errors, permanent=False)
    assert "http://proxy1:8080" not in bad_proxies
    assert proxy_errors["http://proxy1:8080"] == 1

    fetch_ids.mark_proxy("http://proxy1:8080", "bad", str(tmp_path), good_proxies, bad_proxies, pool, proxy_errors, permanent=False)
    assert "http://proxy1:8080" not in bad_proxies
    assert proxy_errors["http://proxy1:8080"] == 2

    fetch_ids.mark_proxy("http://proxy1:8080", "bad", str(tmp_path), good_proxies, bad_proxies, pool, proxy_errors, permanent=False)
    assert "http://proxy1:8080" in bad_proxies


def test_load_proxies_deduplicates_raw_and_normalized(tmp_path):
    p_file = tmp_path / "proxies.txt"
    p_file.write_text("1.2.3.4:8080:user:pass\n", encoding="utf-8")
    g_file = tmp_path / "good_proxies.txt"
    g_file.write_text("socks5://user:pass@1.2.3.4:8080\n", encoding="utf-8")

    proxies = load_proxies(base_dir=str(tmp_path))
    assert len(proxies) == 1
    assert proxies[0] == "socks5://user:pass@1.2.3.4:8080"


def test_fetch_ids_mark_proxy_cleans_good_rmthub_file(tmp_path):
    good_file = tmp_path / "good_rmthub.txt"
    bad_file = tmp_path / "bad_rmthub.txt"
    good_file.write_text("http://p1:8080\nhttp://p2:8080\n", encoding="utf-8")

    good_proxies = {"http://p1:8080", "http://p2:8080"}
    bad_proxies = set()
    pool = ["http://p1:8080", "http://p2:8080"]

    mark_proxy("http://p1:8080", "bad", str(tmp_path), good_proxies, bad_proxies, pool, permanent=True)

    assert "http://p1:8080" not in good_proxies
    assert "http://p1:8080" in bad_proxies
    assert "http://p1:8080" not in good_file.read_text(encoding="utf-8")
    assert "http://p1:8080" in bad_file.read_text(encoding="utf-8")


def test_browser_profile_user_agent_and_sec_ch_ua_match_impersonate():
    for browser in IMPERSONATES:
        ua_win = get_user_agent_for_browser(browser, platform="Windows")
        sec = get_sec_ch_ua(user_agent=ua_win)
        if browser.startswith("edge"):
            ver = browser.replace("edge", "")
            assert f"Edg/{ver}" in ua_win
            assert "Microsoft Edge" in sec
            assert f'v="{ver}"' in sec
        else:
            ver = browser.replace("chrome", "")
            assert f"Chrome/{ver}" in ua_win
            assert "Google Chrome" in sec
            assert f'v="{ver}"' in sec
