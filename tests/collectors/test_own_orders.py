"""Pure unit tests for funpay_parser.collectors.own_orders."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from funpay_parser.collectors.own_orders import parse_own_orders_bytes


def _make_html_orders() -> bytes:
    return """
    <html><body>
      <a class="tc-item">
        <div class="tc-order">#AB12</div>
        <div class="order-desc"><div>Gold 100</div><div>WoW Gold</div></div>
        <div class="tc-seller-sum"><s>999 ₽</s> 150,50 ₽</div>
      </a>
    </body></html>
    """.encode()


def _make_mhtml_capture() -> bytes:
    msg = EmailMessage()
    msg["MIME-Version"] = "1.0"
    msg.make_related()
    msg.set_param("type", "text/html")
    msg.set_param("start", "<root>")
    part = EmailMessage()
    part.set_content(_make_html_orders().decode("utf-8"), subtype="html", charset="utf-8")
    part["Content-ID"] = "<root>"
    msg.attach(part)
    return msg.as_bytes()


def test_parse_own_orders_html_and_mhtml_extensions() -> None:
    res_html = parse_own_orders_bytes(_make_html_orders())
    assert res_html.source_extension == "html"
    assert len(res_html.orders) == 1
    assert res_html.orders[0].order_id == "AB12"
    assert res_html.orders[0].seller_total_minor == 15050
    assert res_html.orders[0].currency == "RUB"

    res_mhtml = parse_own_orders_bytes(_make_mhtml_capture())
    assert res_mhtml.source_extension == "mhtml"
    assert len(res_mhtml.orders) == 1


def test_parse_own_orders_rejects_mime_without_html_even_if_plain_text_contains_tags() -> None:
    msg = EmailMessage()
    msg["MIME-Version"] = "1.0"
    msg.set_content('<html><a class="tc-item">#BAD1</a></html>', subtype="plain")

    with pytest.raises(ValueError, match="В MHTML не найдена HTML часть"):
        parse_own_orders_bytes(msg.as_bytes())


def test_parse_own_orders_conflict_revocation_and_allow_partial() -> None:
    html = """
    <html><body>
      <a class="tc-item">
        <div class="tc-order">#OK1</div>
        <div class="order-desc"><div>Item A</div><div>Cat A</div></div>
        <div class="tc-seller-sum">100 ₽</div>
      </a>
      <a class="tc-item">
        <div class="tc-order">#DUP1</div>
        <div class="order-desc"><div>Item X</div><div>Cat X</div></div>
        <div class="tc-seller-sum">100 ₽</div>
      </a>
      <a class="tc-item">
        <div class="tc-order">#DUP1</div>
        <div class="order-desc"><div>Item Y</div><div>Cat X</div></div>
        <div class="tc-seller-sum">200 ₽</div>
      </a>
    </body></html>
    """.encode()

    with pytest.raises(ValueError, match="конфликт"):
        parse_own_orders_bytes(html, allow_partial=False)

    partial = parse_own_orders_bytes(html, allow_partial=True)
    assert [o.order_id for o in partial.orders] == ["OK1"]
    assert len(partial.errors) == 1
