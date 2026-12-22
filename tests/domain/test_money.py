"""Unit tests for funpay_parser.domain.money."""

from __future__ import annotations

from decimal import Decimal

import pytest

from funpay_parser.domain.money import (
    extract_price_and_currency,
    minor_to_major,
    normalize_currency,
    parse_price,
    sum_minor,
    to_price_minor,
)


def test_normalize_currency() -> None:
    assert normalize_currency(None) == "RUB"
    assert normalize_currency("  ") == "RUB"
    assert normalize_currency("rur") == "RUB"
    assert normalize_currency(" rub ") == "RUB"
    assert normalize_currency("usd") == "USD"


def test_to_price_minor_numbers_and_strings() -> None:
    assert to_price_minor(100) == 10000
    assert to_price_minor(Decimal("12.34")) == 1234
    assert to_price_minor("1 234,50 ₽", expected_currency="RUB") == 123450
    assert to_price_minor("10 руб. / 1 шт.", expected_currency="RUR") == 1000
    assert to_price_minor("$49.99", expected_currency="USD") == 4999
    assert minor_to_major(123450) == pytest.approx(1234.50)
    assert sum_minor([100, 250, 50]) == 400


@pytest.mark.parametrize(
    "bad_val",
    [None, True, False, -5, float("nan"), float("inf"), "", "100 / 2", "₽100$", "free"],
)
def test_to_price_minor_rejects_invalid_values(bad_val: object) -> None:
    with pytest.raises(ValueError):
        to_price_minor(bad_val)


def test_to_price_minor_rejects_mismatched_currency() -> None:
    with pytest.raises(ValueError, match="Несовместимая валюта"):
        to_price_minor("100 EUR", expected_currency="RUB")


def test_extract_price_and_currency_edge_cases() -> None:
    assert extract_price_and_currency("€ 15.25") == (15.25, "EUR")
    assert extract_price_and_currency("not-a-price") == (0.0, None)
    assert parse_price("1 500 руб.") == 1500.0
    assert parse_price(True) == 0.0


def test_decimal_rounding_is_independent_of_thread_decimal_context() -> None:
    from decimal import ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext

    from funpay_parser.domain.money import decimal_to_minor

    for mode in (ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_DOWN, ROUND_FLOOR):
        with localcontext() as ctx:
            ctx.rounding = mode
            assert decimal_to_minor(Decimal("1.005")) == 101
            assert decimal_to_minor(Decimal("1.004")) == 100
            assert to_price_minor("1.005 RUB") == 101
            assert to_price_minor(Decimal("1.005")) == 101
            assert to_price_minor(1.005) == 101

    # Fixed-point scale=2 applies uniformly across all currencies including JPY
    assert to_price_minor("100 ¥", expected_currency="JPY") == 10000
    assert minor_to_major(10000) == 100.0


def test_extract_price_and_currency_numeric_and_invalid_bounds() -> None:
    assert extract_price_and_currency(None) == (0.0, None)
    assert extract_price_and_currency(-5) == (0.0, None)
    assert extract_price_and_currency(float("nan")) == (0.0, None)
    assert extract_price_and_currency(float("inf")) == (0.0, None)
    assert extract_price_and_currency(Decimal("12.5")) == (12.5, None)
    assert extract_price_and_currency(10**400) == (0.0, None)
    assert extract_price_and_currency("100.50 USD") == (100.5, "USD")
    assert extract_price_and_currency("100 / 0 шт") == (100.0, None)
    assert extract_price_and_currency("100 / 2") == (0.0, None)
    assert extract_price_and_currency("   ") == (0.0, None)
    assert extract_price_and_currency("1.2.3 ₽") == (0.0, None)
