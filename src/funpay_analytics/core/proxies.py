from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Literal

from funpay_analytics.core.fs import resolve_base_dir

BrowserProfile = Literal["chrome110", "chrome116", "chrome120", "edge101", "chrome124"]
IMPERSONATES: list[BrowserProfile] = ["chrome110", "chrome116", "chrome120", "edge101", "chrome124"]

BROWSER_HEADERS_PROFILES: dict[str, dict[str, str]] = {
    "chrome110": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Chromium";v="110", "Not A(Brand";v="24", "Google Chrome";v="110"',
    },
    "chrome116": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Chromium";v="116", "Not)A;Brand";v="24", "Google Chrome";v="116"',
    },
    "chrome120": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Not.A/Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
    },
    "edge101": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.4951.64 Safari/537.36 Edg/101.0.1210.53"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.4951.64 Safari/537.36 Edg/101.0.1210.53"
        ),
        "sec_ch_ua": '" Not A;Brand";v="99", "Chromium";v="101", "Microsoft Edge";v="101"',
    },
    "chrome124": {
        "windows": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "macos": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    },
}


def _get_default_base_dir() -> str:
    """Returns project root or working directory cleanly across editable and packaged installs."""
    return str(resolve_base_dir())


def _is_valid_port(val: str) -> bool:
    return val.isascii() and val.isdigit() and 1 <= int(val) <= 65535


def _is_ipv4(val: str) -> bool:
    try:
        ipaddress.IPv4Address(val)
        return True
    except ValueError:
        return False


def _is_hostname(val: str) -> bool:
    if not val or val.isdigit() or len(val) > 253:
        return False
    return bool(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", val))


def _split_four_part_proxy(parts: list[str]) -> tuple[str, str, str, str]:
    """Disambiguates ip:port:user:pass vs user:pass:ip:port reliably."""
    p0, p1, p2, p3 = parts
    # Unambiguous IPv4 + valid port checks first
    if _is_ipv4(p0) and _is_valid_port(p1):
        return p0, p1, p2, p3
    if _is_ipv4(p2) and _is_valid_port(p3):
        return p2, p3, p0, p1
    # Hostname (contains dot) + valid port
    p0_host = "." in p0 and _is_hostname(p0) and _is_valid_port(p1)
    p2_host = "." in p2 and _is_hostname(p2) and _is_valid_port(p3)
    if p0_host and not p2_host:
        return p0, p1, p2, p3
    if p2_host and not p0_host:
        return p2, p3, p0, p1
    # Fallback by valid port position
    if _is_valid_port(p1) and not _is_valid_port(p3):
        return p0, p1, p2, p3
    if _is_valid_port(p3) and not _is_valid_port(p1):
        return p2, p3, p0, p1
    if p0_host:
        return p0, p1, p2, p3
    return p0, p1, p2, p3


def normalize_proxy(line: str) -> str:
    """Normalizes raw proxy string into standard URL format (e.g. socks5://user:pass@ip:port)."""
    p = line.strip()
    if not p or p.startswith("#"):
        return ""

    proto = "socks5"
    clean = p
    if p.startswith(("http://", "https://", "socks5://", "socks4://")):
        proto, clean = p.split("://", 1)

    if "@" in clean:
        return f"{proto}://{clean}" if not p.startswith(("http://", "https://", "socks")) else p

    parts = clean.split(":")
    if len(parts) == 4:
        ip, port, user, pwd = _split_four_part_proxy(parts)
        return f"{proto}://{user}:{pwd}@{ip}:{port}"
    elif len(parts) == 2 and not p.startswith(("http://", "https://", "socks")):
        return f"http://{p}"
    return p


def load_proxies(base_dir: str | Path | None = None) -> list[str]:
    """Loads and formats proxies from good_proxies.txt and proxies.txt with deduplication after normalization."""
    if not base_dir:
        base_dir_path = Path(_get_default_base_dir())
    else:
        base_dir_path = Path(base_dir)

    candidate_files: list[Path] = []
    good_path = base_dir_path / "good_proxies.txt"
    if good_path.exists() and good_path.stat().st_size > 0:
        candidate_files.append(good_path)

    proxy_path = base_dir_path / "proxies.txt"
    if proxy_path.exists() and proxy_path.stat().st_size > 0:
        candidate_files.append(proxy_path)

    seen: set[str] = set()
    formatted_proxies: list[str] = []
    for target_file in candidate_files:
        with open(target_file, encoding="utf-8") as f:
            for line in f:
                norm = normalize_proxy(line)
                if norm and norm not in seen:
                    seen.add(norm)
                    formatted_proxies.append(norm)

    return formatted_proxies


def get_browser_for_proxy(proxy_url: str | None) -> BrowserProfile:
    """Returns deterministic browser fingerprint for a specific proxy based on its URL hash."""
    if not proxy_url:
        return "chrome120"
    hash_val = sum(ord(c) for c in proxy_url)
    return IMPERSONATES[hash_val % len(IMPERSONATES)]


def get_user_agent_for_browser(browser: str | None, platform: str = "Windows") -> str:
    """Returns a User-Agent matching the selected curl_cffi impersonate profile."""
    profile = BROWSER_HEADERS_PROFILES.get(browser or "chrome120", BROWSER_HEADERS_PROFILES["chrome120"])
    key = "macos" if platform.lower().startswith("mac") else "windows"
    return profile[key]


def get_sec_ch_ua(user_agent: str | None = None, browser: str | None = None) -> str:
    """Returns a Sec-Ch-Ua header consistent with the given User-Agent or browser profile."""
    if browser and browser in BROWSER_HEADERS_PROFILES and not user_agent:
        return BROWSER_HEADERS_PROFILES[browser]["sec_ch_ua"]
    if user_agent:
        edge_match = re.search(r"Edg/(\d+)", user_agent)
        if edge_match:
            ver = edge_match.group(1)
            return f'" Not A;Brand";v="99", "Chromium";v="{ver}", "Microsoft Edge";v="{ver}"'
        chrome_match = re.search(r"Chrome/(\d+)", user_agent)
        if chrome_match:
            ver = chrome_match.group(1)
            for prof in BROWSER_HEADERS_PROFILES.values():
                if f'v="{ver}"' in prof["sec_ch_ua"] and "Microsoft Edge" not in prof["sec_ch_ua"]:
                    return prof["sec_ch_ua"]
            return f'"Chromium";v="{ver}", "Google Chrome";v="{ver}", "Not-A.Brand";v="99"'
    return BROWSER_HEADERS_PROFILES["chrome120"]["sec_ch_ua"]


def hide_proxy_credentials(url: str | None) -> str:
    """Strips username, password, and protocol from proxy URL for sanitized logging."""
    if not url:
        return "None"
    clean = url.split("://")[-1]
    if "@" in clean:
        return clean.split("@")[-1]
    parts = clean.split(":")
    if len(parts) == 4:
        ip, port, _, _ = _split_four_part_proxy(parts)
        return f"{ip}:{port}"
    return clean


def sanitize_proxy_secrets(text: str, proxy_url: str | None = None) -> str:
    """Redacts proxy credentials from arbitrary exception or log text."""
    result = str(text)
    if proxy_url:
        masked = hide_proxy_credentials(proxy_url)
        if proxy_url in result:
            result = result.replace(proxy_url, masked)
    return re.sub(r"([a-zA-Z0-9+.-]+://)([^:@/\s]+):([^@/\s]+)@", r"\1***:***@", result)


def extract_user_id(val: str | None) -> str | None:
    """Extracts FunPay seller numeric ID from input string, profile URL, or file path."""
    if not val:
        return None
    clean = val.strip()
    if clean.isdigit():
        return clean
    m = re.search(r"users/(\d+)", clean)
    if m:
        return m.group(1)
    m_file = re.search(r"seller_(\d+)\.json", clean)
    if m_file:
        return m_file.group(1)
    return None


__all__ = [
    "BROWSER_HEADERS_PROFILES",
    "IMPERSONATES",
    "extract_user_id",
    "get_browser_for_proxy",
    "get_sec_ch_ua",
    "get_user_agent_for_browser",
    "hide_proxy_credentials",
    "load_proxies",
    "normalize_proxy",
    "sanitize_proxy_secrets",
]
