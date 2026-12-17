"""Pure proxy string normalization and FunPay seller identifier parsing (zero I/O)."""

from __future__ import annotations

import ipaddress
import re

_HOSTNAME_RE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?")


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
    return bool(_HOSTNAME_RE.fullmatch(val))


def split_four_part_proxy(parts: list[str]) -> tuple[str, str, str, str]:
    """Disambiguate ip:port:user:pass vs user:pass:ip:port and return (host, port, user, password)."""
    if len(parts) != 4:
        raise ValueError(f"Expected 4 colon-separated parts, got {len(parts)}")
    p0, p1, p2, p3 = parts
    if _is_ipv4(p0) and _is_valid_port(p1):
        return p0, p1, p2, p3
    if _is_ipv4(p2) and _is_valid_port(p3):
        return p2, p3, p0, p1

    p0_host = "." in p0 and _is_hostname(p0) and _is_valid_port(p1)
    p2_host = "." in p2 and _is_hostname(p2) and _is_valid_port(p3)
    if p0_host and not p2_host:
        return p0, p1, p2, p3
    if p2_host and not p0_host:
        return p2, p3, p0, p1
    if _is_valid_port(p1) and not _is_valid_port(p3):
        return p0, p1, p2, p3
    if _is_valid_port(p3) and not _is_valid_port(p1):
        return p2, p3, p0, p1
    return p0, p1, p2, p3


def normalize_proxy(line: str) -> str:
    """Normalize a raw proxy entry into a standard URL string."""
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
        ip, port, user, pwd = split_four_part_proxy(parts)
        return f"{proto}://{user}:{pwd}@{ip}:{port}"
    if len(parts) == 2 and not p.startswith(("http://", "https://", "socks")):
        return f"http://{p}"
    return p


def parse_proxies_text(text: str) -> list[str]:
    """Parse, normalize, and deduplicate proxies from text lines."""
    seen: set[str] = set()
    result: list[str] = []
    for line in text.splitlines():
        norm = normalize_proxy(line)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def extract_seller_id(val: str | None) -> int | None:
    """Extract a positive integer FunPay seller ID from string or profile URL."""
    if not val:
        return None
    clean = val.strip()
    if clean.isascii() and clean.isdigit():
        num = int(clean)
        return num if num > 0 else None
    match = re.search(r"users/(\d+)", clean)
    if match:
        num = int(match.group(1))
        return num if num > 0 else None
    return None


__all__ = [
    "extract_seller_id",
    "normalize_proxy",
    "parse_proxies_text",
    "split_four_part_proxy",
]
