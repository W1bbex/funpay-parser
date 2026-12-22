"""Pure unit tests for funpay_parser.collectors.funpay_profile_html."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from funpay_parser.collectors.funpay_profile_html import parse_profile_html


def test_parse_profile_html_extracts_lots_chips_disabled_and_data_s() -> None:
    html = """<!DOCTYPE html>
    <html>
      <head><link rel="canonical" href="https://funpay.com/users/555/"></head>
      <body data-app-data='{"userId":0,"locale":"ru"}'>
        <header>
          <a class="dropdown-toggle menu-item-currencies">₽</a>
          <a class="dropdown-toggle menu-item-langs"><i class="menu-icon icon-lang-ru"></i></a>
        </header>
        <div class="profile-header">
          <h1 class="mb40"><span class="mr4">RealSeller</span></h1>
          <div class="avatar-photo" style="background-image: url(x)"></div>
          <div class="param-item"><div>Регистрация</div><div>1 января 2024<br>1 год</div></div>
          <span class="media-user-status">Онлайн</span>
        </div>
        <div class="mb20">
          <div class="offer">
            <div class="offer-list-title"><a href="https://funpay.com/lots/1/">Items</a></div>
            <a class="tc-item" href="https://funpay.com/lots/offer?id=10&lang=ru">
              <div class="tc-desc"><div class="tc-desc-text">Active Item</div></div>
              <div class="tc-amount">12</div>
              <div class="tc-price" data-s="100">100 ₽</div>
            </a>
            <a class="tc-item warning" href="https://funpay.com/lots/offer?id=11&lang=ru">
              <div class="tc-desc"><div class="tc-desc-text">Disabled Item</div></div>
              <div class="tc-price" data-s="50">50 ₽</div>
            </a>
          </div>
          <div class="offer">
            <div class="offer-list-title"><a href="https://funpay.com/chips/1/">Gold</a></div>
            <a class="tc-item" href="https://funpay.com/chips/offer?id=20">
              <div class="tc-price" data-s="10">10 ₽</div>
            </a>
          </div>
        </div>
      </body>
    </html>"""
    observed = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
    parsed = parse_profile_html(html, observed_at_utc=observed)

    assert parsed.seller_id == 555
    assert parsed.username == "RealSeller"
    assert parsed.observed_at_utc == observed
    assert len(parsed.lots) == 3

    by_id = {lot.lot_id: lot for lot in parsed.lots}
    assert by_id[10].section_name == "Items"
    assert by_id[10].stock == 12
    assert by_id[10].price_minor == 10000
    assert by_id[10].data_s_decimal == "100"
    assert by_id[10].is_disabled is False
    assert by_id[11].is_disabled is True
    assert by_id[20].section_name == "Gold"


def test_parse_profile_html_missing_seller_id_raises() -> None:
    with pytest.raises(ValueError, match="Не удалось определить ID продавца"):
        parse_profile_html(
            "<html><body><p>no user</p></body></html>",
            observed_at_utc=datetime(2026, 12, 16, tzinfo=timezone.utc),
        )


def test_profile_html_helper_edge_cases() -> None:
    from types import SimpleNamespace

    from funpay_parser.collectors.funpay_profile_html import (
        _extract_data_s,
        _extract_profile_lots,
        _extract_rating_info,
        _extract_section_names,
        _parse_offer_id,
        _parse_offer_price_minor,
    )

    assert _extract_data_s(None) is None
    assert _extract_data_s('<a class="tc-price" data-s="12.50">12</a>') == "12.50"
    assert _extract_data_s("<span>no price</span>") is None

    node = SimpleNamespace(attributes={"data-s": "99.9"})
    raw_obj = SimpleNamespace(css_first=lambda sel: node if sel == ".tc-price" else None)
    assert _extract_data_s(raw_obj) == "99.9"

    by_space, by_cat = _extract_section_names(
        """
        <div class="offer-list-title">no link</div>
        <div class="offer-list-title"><a>no href</a></div>
        <div class="offer-list-title"><a href="https://funpay.com/other/">Bad</a></div>
        <div class="offer-list-title"><a href="https://funpay.com/lots/42/">Good</a></div>
        """
    )
    assert by_space == {("lots", 42): "Good"}
    assert by_cat == {42: "Good"}

    assert _parse_offer_id(123, None) == 123
    assert _parse_offer_id(0, None) is None
    assert _parse_offer_id("456", None) == 456
    assert _parse_offer_id("foo=bar&id=789", None) == 789
    assert _parse_offer_id("invalid", '<a href="https://funpay.com/lots/offer?id=321">x</a>') == 321
    assert _parse_offer_id("invalid", "no-id") is None

    assert _parse_offer_price_minor(SimpleNamespace(price=None)) is None
    assert _parse_offer_price_minor(SimpleNamespace(price=SimpleNamespace(value="not-a-num"))) is None
    assert _parse_offer_price_minor(SimpleNamespace(price=SimpleNamespace(value="-5"))) is None
    assert _parse_offer_price_minor(SimpleNamespace(price=SimpleNamespace(value="12.34"))) == 1234

    assert _extract_profile_lots(object(), {}, {}) == ((), 0)
    lots, skipped = _extract_profile_lots(
        {
            "lots": {
                "1": [],
                "42": [
                    SimpleNamespace(id=None),
                    SimpleNamespace(id="bad", raw_source=None),
                    SimpleNamespace(id=10, title="Item", amount=3, auto_delivery=True, disabled=False, price=SimpleNamespace(value="5")),
                ],
            },
            "empty": {},
        },
        by_space,
        by_cat,
    )
    assert skipped == 2
    assert len(lots) == 1 and lots[0].lot_id == 10 and lots[0].section_name == "Good"

    assert _extract_rating_info(None) == (None, 0)
    assert _extract_rating_info(SimpleNamespace(stars=True, reviews_amount=-1)) == (None, 0)
    assert _extract_rating_info(SimpleNamespace(stars=4.5, reviews_amount=12)) == (4.5, 12)
