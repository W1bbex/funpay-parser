"""Pure unit tests for domain proxy/ID parsing and domain error/DTO contracts."""

from __future__ import annotations

import pytest

from funpay_parser.collectors.funpay import ScraperNotFoundError
from funpay_parser.collectors.protocols import ProxyPingResult as ProtocolProxyPingResult
from funpay_parser.domain.errors import SellerNotFoundError
from funpay_parser.domain.models import ProxyPingResult as DomainProxyPingResult
from funpay_parser.domain.parsing import (
    extract_seller_id,
    normalize_proxy,
    parse_proxies_text,
    split_four_part_proxy,
)
from funpay_parser.logging import hide_proxy_credentials


def test_split_four_part_proxy_and_logging_redaction_share_contract() -> None:
    assert split_four_part_proxy(["192.0.2.10", "8080", "alice", "secret"]) == (
        "192.0.2.10",
        "8080",
        "alice",
        "secret",
    )
    assert split_four_part_proxy(["alice", "secret", "192.0.2.10", "8080"]) == (
        "192.0.2.10",
        "8080",
        "alice",
        "secret",
    )
    assert split_four_part_proxy(["bob", "pass", "proxy.example.net", "3128"]) == (
        "proxy.example.net",
        "3128",
        "bob",
        "pass",
    )
    with pytest.raises(ValueError, match="Expected 4"):
        split_four_part_proxy(["192.0.2.10", "8080"])

    assert hide_proxy_credentials("alice:secret:proxy.example.net:3128") == "proxy.example.net:3128"
    assert normalize_proxy("proxy.example.net:3128:alice:secret") == "socks5://alice:secret@proxy.example.net:3128"
    assert parse_proxies_text("# comment\n10.0.0.1:8080\nhttp://10.0.0.1:8080\n") == [
        "http://10.0.0.1:8080"
    ]


def test_extract_seller_id_and_domain_contracts() -> None:
    assert extract_seller_id("123456") == 123456
    assert extract_seller_id("https://funpay.com/users/7654321/") == 7654321
    assert extract_seller_id("0") is None
    assert extract_seller_id("-10") is None
    assert extract_seller_id("not-an-id") is None

    assert DomainProxyPingResult is ProtocolProxyPingResult
    assert issubclass(ScraperNotFoundError, SellerNotFoundError)
