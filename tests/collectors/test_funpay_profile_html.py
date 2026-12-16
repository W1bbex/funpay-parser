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
