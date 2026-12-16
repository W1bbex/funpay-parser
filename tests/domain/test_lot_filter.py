"""Unit tests for funpay_parser.domain.lot_filter and layer purity invariant."""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

from funpay_parser.domain.lot_filter import (
    get_review_interval,
    is_candidate,
    is_exact_candidate,
    match_and_filter_lots,
)
from funpay_parser.domain.models import LotFilterStatus, ParsedLot, ParsedReview

_FORBIDDEN_DOMAIN_IMPORTS = {
    "sqlite3",
    "bs4",
    "curl_cffi",
    "rich",
    "loguru",
    "os",
    "pathlib",
    "funpay_parser.storage",
}


def test_domain_layer_has_zero_io_or_framework_imports() -> None:
    domain_dir = Path(__file__).resolve().parents[2] / "src" / "funpay_parser" / "domain"
    py_files = sorted(domain_dir.glob("*.py"))
    assert len(py_files) >= 5

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert alias.name not in _FORBIDDEN_DOMAIN_IMPORTS, py_file.name
                    assert top not in _FORBIDDEN_DOMAIN_IMPORTS, py_file.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert node.module not in _FORBIDDEN_DOMAIN_IMPORTS, py_file.name
                assert top not in _FORBIDDEN_DOMAIN_IMPORTS, py_file.name
                assert not node.module.startswith("funpay_parser.storage"), py_file.name


def test_review_intervals_and_candidates() -> None:
    assert get_review_interval(50) == (Decimal("45"), Decimal("55"))
    assert get_review_interval(100) == (Decimal("95"), Decimal("150"))
    assert get_review_interval(300) == (Decimal("250"), Decimal("350"))
    assert get_review_interval(1000) == (Decimal("950"), Decimal("1500"))
    assert get_review_interval(3000) == (Decimal("2500"), Decimal("3500"))
    assert get_review_interval(125) is None

    assert is_candidate(50, Decimal("95"), Decimal("150")) is True
    assert is_candidate(150, Decimal("95"), Decimal("150")) is False  # upper is exclusive
    assert is_exact_candidate(25, Decimal("125")) is True
    assert is_exact_candidate(30, Decimal("125")) is False


def test_match_and_filter_lots_exact_bucket_mixed_and_unfiltered() -> None:
    lots = [
        ParsedLot(lot_id=1, section_name="Steam Пополнение", title="Exact 50", price_minor=5000),
        ParsedLot(lot_id=2, section_name="Steam Пополнение", title="Non-divisor", price_minor=7000),
        ParsedLot(lot_id=3, section_name="Brawl Stars, Гемы", title="Gems 100", price_minor=10000),
        ParsedLot(lot_id=4, section_name="CS2 Аккаунты", title="Prime", price_minor=55000),
    ]
    reviews_by_cat = {
        "Steam": [
            ParsedReview(category_name="Steam", price_minor=15000, rating=5, text="ok", date_text="today"),
        ],
        "Brawl Stars": [
            ParsedReview(category_name="Brawl Stars", price_minor=20000, rating=5, text="fast", date_text="today"),
            ParsedReview(category_name="Brawl Stars", price_minor=10000, rating=5, text="fast", date_text="today"),
        ],
        "CS2": [
            ParsedReview(category_name="CS2", price_minor=0, rating=5, text="freebie", date_text="today"),
        ],
    }

    matched = match_and_filter_lots(lots, reviews_by_cat)
    by_name = {c.name: c for c in matched}

    assert [lot.lot_id for lot in by_name["Steam"].candidate_lots] == [1]
    assert by_name["Steam"].lot_filter_status is LotFilterStatus.FILTERED_EXACT

    assert [lot.lot_id for lot in by_name["Brawl Stars"].candidate_lots] == [3]
    assert by_name["Brawl Stars"].lot_filter_status is LotFilterStatus.FILTERED_BUCKETS

    assert [lot.lot_id for lot in by_name["CS2"].candidate_lots] == [4]
    assert by_name["CS2"].lot_filter_status is LotFilterStatus.UNFILTERED_NO_VALID_PRICES


def test_match_and_filter_lots_mixed_status() -> None:
    lots = [
        ParsedLot(lot_id=10, section_name="Roblox", title="50R", price_minor=5000),
        ParsedLot(lot_id=11, section_name="Roblox", title="37R", price_minor=3700),
    ]
    reviews = {
        "Roblox": [
            ParsedReview(category_name="Roblox", price_minor=10000, rating=5, text="bucket", date_text="today"),
            ParsedReview(category_name="Roblox", price_minor=3700, rating=5, text="exact", date_text="today"),
        ]
    }
    matched = match_and_filter_lots(lots, reviews)
    assert len(matched) == 1
    assert matched[0].lot_filter_status is LotFilterStatus.FILTERED_MIXED
    assert [lot.lot_id for lot in matched[0].candidate_lots] == [10, 11]
