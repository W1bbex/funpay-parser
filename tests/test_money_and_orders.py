"""Tests for money parsing, minor-unit conversion, and own-orders extraction."""
from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from funpay_analytics.core import parse_price, to_price_minor
from funpay_analytics.harvest.json_importer import _to_price_minor
from funpay_analytics.normalize.extract_own_orders import (
    extract_orders,
    parse_mhtml,
    validate_orders,
)
from parser import parse_lot_price


def test_extract_own_orders_nbsp_price():
    html = """
    <a class="tc-item" href="https://funpay.com/orders/TEST1234/">
        <div class="tc-order">#TEST1234</div>
        <div class="order-desc">
            <div>Steam Gift 1500 RUB</div>
            <div class="text-muted">Steam, Keys</div>
        </div>
        <div class="tc-price tc-seller-sum"> 1\xa0500.00 <span class="unit">rub</span></div>
    </a>
    """
    soup = BeautifulSoup(html, "html.parser")
    orders = extract_orders(soup)
    assert len(orders) == 1
    assert orders[0]["seller_total_minor"] == 150000
    assert orders[0]["order_id"] == "TEST1234"


def test_parse_plain_html(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path))
    plain_html = b"""<!DOCTYPE html>
    <html><body>
    <a class="tc-item" href="https://funpay.com/orders/PLN1234/">
        <div class="tc-order">#PLN1234</div>
        <div class="order-desc"><div>Item</div><div>Category</div></div>
        <div class="tc-price tc-seller-sum"> 100.00 <span class="unit">rub</span></div>
    </a>
    </body></html>"""
    test_file = tmp_path / "plain_orders.html"
    test_file.write_bytes(plain_html)

    soup, sha, path = parse_mhtml(str(test_file))
    assert soup is not None
    assert len(soup.find_all("a", class_="tc-item")) == 1


def test_parser_lot_price():
    cases = [
        ("1.250.00 \u20bd", 1250.0),
        ("1,250.50 \u20bd", 1250.50),
        ("1 250,50 \u20bd", 1250.5),
        ("1.250,50 \u20bd", 1250.5),
        ("99.90 \u20bd", 99.90),
        ("500 \u20bd", 500.0),
        ("0.50 \u20bd", 0.5),
        ("invalid", 0.0),
        ("", 0.0),
    ]
    for text, expected in cases:
        html = f"<div class='tc-price'>{text}</div>"
        soup = BeautifulSoup(html, "html.parser")
        elem = soup.find("div", class_="tc-price")
        assert parse_lot_price(elem) == expected


def test_extract_own_orders_charset_windows_1251(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path))
    cyrillic_text = bytes.fromhex("d2e5f1f2eefbe9").decode("windows-1251")
    html_content = f"""
    <html><body>
    <a class="tc-item" href="https://funpay.com/orders/TEST1234/">
        <div class="tc-order">#TEST1234</div>
        <div class="tc-title">{cyrillic_text}</div>
        <div class="tc-price">1 500 rub</div>
        <div class="tc-status text-success">OK</div>
    </a>
    </body></html>
    """

    mhtml_body = f"""From: <Saved by Blink>
Snapshot-Content-Location: https://funpay.com/orders/trade
Subject: FunPay
MIME-Version: 1.0
Content-Type: multipart/related;
\ttype="text/html";
\tboundary="----=_NextPart_000_TEST"

------=_NextPart_000_TEST
Content-Type: text/html; charset="windows-1251"
Content-Transfer-Encoding: 8bit

{html_content}
------=_NextPart_000_TEST--
"""
    mhtml_file = tmp_path / "orders.mhtml"
    mhtml_file.write_bytes(mhtml_body.encode("windows-1251"))

    soup, sha256, compressed = parse_mhtml(str(mhtml_file))
    assert cyrillic_text in str(soup)
    assert "TEST1234" in str(soup)


def test_orders_validation_rejects_missing_title_and_allows_empty_placeholder(tmp_path, monkeypatch):
    from funpay_analytics.normalize.extract_own_orders import import_orders
    from funpay_analytics.storage.db import init_db
    import funpay_analytics.storage.db as db_module

    temp_db = str(tmp_path / "orders_val.sqlite3")
    monkeypatch.setenv("FUNPAY_DB_PATH", temp_db)
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(db_module, "DB_PATH", temp_db)
    init_db()

    sample_orders = [
        {"order_id": "1", "title_raw": "Valid Order", "seller_total_minor": 1000, "category_text": "Steam"},
        {"order_id": "2", "title_raw": "", "seller_total_minor": 500, "category_text": "Discord"},
        {"order_id": None, "title_raw": "", "seller_total_minor": None, "category_text": None},
        {"order_id": "3", "title_raw": "Another Valid", "seller_total_minor": 2000, "category_text": "Keys"},
    ]

    valid, errors = validate_orders(sample_orders)
    assert len(valid) == 2
    assert [o["order_id"] for o in valid] == ["1", "3"]
    assert len(errors) == 1
    assert "title_raw" in errors[0]

    html_file = tmp_path / "orders_missing_title.html"
    html_file.write_text(
        """<html><body>
        <a class="tc-item" href="https://funpay.com/orders/OK1/">
            <div class="tc-order">#OK1</div>
            <div class="order-desc"><div>Valid Item</div><div>Steam</div></div>
            <div class="tc-price tc-seller-sum">100.00 rub</div>
        </a>
        <a class="tc-item" href="https://funpay.com/orders/NOTITLE/">
            <div class="tc-order">#NOTITLE</div>
            <div class="order-desc"><div>   </div><div>Steam</div></div>
            <div class="tc-price tc-seller-sum">50.00 rub</div>
        </a>
        </body></html>""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="title_raw"):
        import_orders(str(html_file), allow_partial=False)
    from funpay_analytics.normalize.extract_own_orders import import_orders_with_details
    from funpay_analytics.storage.db import get_db

    result = import_orders_with_details(str(html_file), allow_partial=True)
    assert result.accepted == 1
    assert len(result.errors) == 1 and "#NOTITLE" in result.errors[0]
    with get_db() as conn:
        row = conn.execute("SELECT parser_status, json_extract(metadata_json, '$.rejected') FROM raw_snapshots").fetchone()
    assert tuple(row) == ("partial", 1)


def test_parse_price_formats():
    assert parse_price(150) == 150.0
    assert parse_price(150.75) == 150.75
    assert parse_price(None) == 0.0
    assert parse_price("") == 0.0
    assert parse_price("1 250,50 RUB") == 1250.50
    assert parse_price("99.99 ₽") == 99.99
    assert parse_price("abc") == 0.0


def test_parse_price_handles_thousands_separators_and_currency_formats():
    assert parse_price("1,500.50 RUB") == 1500.50
    assert parse_price("1.500,50 ₽") == 1500.50
    assert parse_price("10,000") == 10000.0
    assert parse_price("10,000 ₽") == 10000.0
    assert parse_price("150,50 ₽") == 150.50
    assert parse_price("150.50") == 150.50
    assert parse_price("10 000 ₽") == 10000.0
    assert parse_price("10\xa0000,50 ₽") == 10000.50
    assert parse_price(1500) == 1500.0
    assert parse_price(1500.75) == 1500.75
    assert parse_price(None) == 0.0
    assert parse_price("") == 0.0
    assert parse_price("invalid") == 0.0


def test_price_minor_currency_abbreviation_with_dot():
    assert _to_price_minor("50,25 руб.") == 5025
    assert _to_price_minor("50.25 руб.") == 5025
    assert _to_price_minor("1,500.50 руб.") == 150050
    assert _to_price_minor("10,000 руб.") == 1000000
    assert _to_price_minor("50,25 р.") == 5025
    assert _to_price_minor("10.50 руб.") == 1050

    assert parse_price("50,25 руб.") == 50.25
    assert parse_price("50.25 руб.") == 50.25
    assert parse_price("1,500.50 руб.") == 1500.50
    assert parse_price("10,000 руб.") == 10000.0


def test_extract_own_orders_mixed_separators_and_title_validation():
    html = """
    <a class="tc-item" href="https://funpay.com/orders/TESTCOMMAS/">
        <div class="tc-order">#TESTCOMMAS</div>
        <div class="order-desc">
            <div>Discord Nitro 1 Year</div>
            <div class="text-muted">Discord</div>
        </div>
        <div class="tc-price tc-seller-sum"> 1,234.56 <span class="unit">rub</span></div>
    </a>
    <a class="tc-item" href="https://funpay.com/orders/TESTNOTITLE/">
        <div class="tc-order">#TESTNOTITLE</div>
        <div class="order-desc">
            <div></div>
            <div class="text-muted">Empty</div>
        </div>
        <div class="tc-price tc-seller-sum"> 50.00 <span class="unit">rub</span></div>
    </a>
    """
    soup = BeautifulSoup(html, "html.parser")
    orders = extract_orders(soup)
    assert len(orders) == 2
    assert orders[0]["seller_total_minor"] == 123456

    valid, errors = validate_orders(orders)
    assert len(valid) == 1
    assert valid[0]["order_id"] == "TESTCOMMAS"
    assert len(errors) == 1
    assert "title_raw" in errors[0]


def test_price_minor_and_parse_price_units_and_formats():
    # Units with slash
    assert to_price_minor("10 руб. / 1 шт.") == 1000
    assert parse_price("10 руб. / 1 шт.") == 10.0

    # Multiple dots (European format)
    assert to_price_minor("1.500.50") == 150050
    assert parse_price("1.500.50") == 1500.50

    # Boolean protection
    with pytest.raises(ValueError, match="boolean"):
        to_price_minor(True)
    with pytest.raises(ValueError, match="boolean"):
        to_price_minor(False)
    assert parse_price(True) == 0.0
    assert parse_price(False) == 0.0

    # Normal prices
    assert to_price_minor("250.00 ₽") == 25000
    assert parse_price("250.00 ₽") == 250.0
    # Leading-zero decimal vs comma ambiguity must agree cleanly
    assert to_price_minor("0,100 ₽") == 10
    assert to_price_minor("0.100 ₽") == 10


def test_extract_and_validate_orders_alnum_ids_conflicts_strike_overflow_and_mhtml_start(tmp_path):
    from funpay_analytics.normalize.extract_own_orders import import_orders_with_details
    from funpay_analytics.storage.db import get_db, init_db

    init_db()

    # 1. MHTML multipart/related start="<main>" picks root HTML rather than first helper HTML
    mhtml = (
        'MIME-Version: 1.0\r\n'
        'Content-Type: multipart/related; boundary="B1"; start="<main>"\r\n\r\n'
        '--B1\r\nContent-Type: text/html; charset="utf-8"\r\nContent-ID: <aux>\r\n\r\n'
        '<html><body>helper</body></html>\r\n'
        '--B1\r\nContent-Type: text/html; charset="utf-8"\r\nContent-ID: <main>\r\n\r\n'
        '<a class="tc-item"><div class="tc-order">#TEST</div>'
        '<div class="order-desc"><div>Item1</div><div>Cat</div></div>'
        '<div class="tc-price tc-seller-sum"><s>200</s> 107.00 ₽</div></a>'
        '<a class="tc-item"><div class="tc-order">#TESTa</div>'
        '<div class="order-desc"><div>Item2</div><div>Cat</div></div>'
        '<div class="tc-price tc-seller-sum">17.00 ₽</div></a>\r\n'
        '--B1--\r\n'
    ).encode()
    mhtml_path = tmp_path / "root_start.mhtml"
    mhtml_path.write_bytes(mhtml)
    res = import_orders_with_details(str(mhtml_path))
    assert res.accepted == 2
    assert res.errors == ()
    with get_db() as conn:
        rows = dict(conn.execute("SELECT order_id, seller_total_minor FROM own_orders").fetchall())
    assert rows["TEST"] == 10700
    assert rows["TESTa"] == 1700

    # 2. Conflicting duplicate IDs and SQLite INT64 overflow are rejected cleanly
    conflict_html = (
        '<html><head><meta charset="windows-1251"></head><body>'
        '<a class="tc-item"><div class="tc-order">#DUP1</div>'
        '<div class="order-desc"><div>Товар</div><div>Steam</div></div>'
        '<div class="tc-price tc-seller-sum">100.00 руб.</div></a>'
        '<a class="tc-item"><div class="tc-order">#DUP1</div>'
        '<div class="order-desc"><div>Товар</div><div>Steam</div></div>'
        '<div class="tc-price tc-seller-sum">200.00 руб.</div></a>'
        '<a class="tc-item"><div class="tc-order">#BIG1</div>'
        '<div class="order-desc"><div>Товар</div><div>Steam</div></div>'
        '<div class="tc-price tc-seller-sum">999999999999999999.00 руб.</div></a>'
        '<a class="tc-item"><div class="tc-order">#OKWIN</div>'
        '<div class="order-desc"><div>Товар</div><div>Steam</div></div>'
        '<div class="tc-price tc-seller-sum">55.00 руб.</div></a>'
        '</body></html>'
    ).encode("windows-1251")
    cp1251_path = tmp_path / "cp1251.html"
    cp1251_path.write_bytes(conflict_html)
    res2 = import_orders_with_details(str(cp1251_path), allow_partial=True)
    assert res2.accepted == 1
    assert len(res2.errors) >= 2
    with get_db() as conn:
        row = conn.execute("SELECT title_raw FROM own_orders WHERE order_id='OKWIN'").fetchone()
    assert row is not None and row[0] == "Товар"


def test_mhtml_ignores_undecodable_auxiliary_part_and_rejects_missing_start(tmp_path, monkeypatch):
    from funpay_analytics.normalize.extract_own_orders import import_orders_with_details
    from funpay_analytics.storage.db import init_db

    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "mhtml_test.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "mhtml_data"))
    init_db()

    mhtml_bad_aux = (
        b'MIME-Version: 1.0\r\n'
        b'Content-Type: multipart/related; boundary="B2"; start="<main>"\r\n\r\n'
        b'--B2\r\n'
        b'Content-Type: text/html; charset="x-unsupported-bogus"\r\n'
        b'Content-ID: <aux>\r\n\r\n'
        b'<html><body>\xff\xfe</body></html>\r\n'
        b'--B2\r\n'
        b'Content-Type: text/html; charset="utf-8"\r\n'
        b'Content-ID: <main>\r\n\r\n'
        b'<html><body><a class="tc-item"><div class="tc-order">#MHTMLOK1</div>'
        b'<div class="order-desc"><div>RootItem</div><div>Cat</div></div>'
        b'<div class="tc-price tc-seller-sum">125.00 rub</div></a></body></html>\r\n'
        b'--B2--\r\n'
    )
    ok_path = tmp_path / "aux_bad_charset.mhtml"
    ok_path.write_bytes(mhtml_bad_aux)
    res = import_orders_with_details(str(ok_path))
    assert res.accepted == 1

    mhtml_missing_start = (
        b'MIME-Version: 1.0\r\n'
        b'Content-Type: multipart/related; boundary="B3"; start="<missing>"\r\n\r\n'
        b'--B3\r\n'
        b'Content-Type: text/html; charset="utf-8"\r\n'
        b'Content-ID: <other>\r\n\r\n'
        b'<html><body><a class="tc-item"><div class="tc-order">#OTHER1</div>'
        b'<div class="order-desc"><div>OtherItem</div><div>Cat</div></div>'
        b'<div class="tc-price tc-seller-sum">50.00 rub</div></a></body></html>\r\n'
        b'--B3--\r\n'
    )
    missing_path = tmp_path / "missing_start.mhtml"
    missing_path.write_bytes(mhtml_missing_start)
    with pytest.raises(ValueError, match="start="):
        import_orders_with_details(str(missing_path))


def test_mhtml_without_html_parts_rejects_text_plain_fallback(tmp_path, monkeypatch):
    from funpay_analytics.normalize.extract_own_orders import (
        _extract_mhtml_html,
        import_orders_with_details,
    )
    from funpay_analytics.storage.db import init_db

    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "mhtml_no_html.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "mhtml_no_html_data"))
    init_db()

    mhtml_missing_start_plain = (
        b'MIME-Version: 1.0\r\n'
        b'Content-Type: multipart/related; boundary="B4"; start="<missing>"\r\n\r\n'
        b'--B4\r\n'
        b'Content-Type: text/plain; charset="utf-8"\r\n\r\n'
        b'<html><body><a class="tc-item"><div class="tc-order">#PLAIN1</div>'
        b'<div class="order-desc"><div>PlainItem</div><div>Cat</div></div>'
        b'<div class="tc-price tc-seller-sum">100.00 rub</div></a></body></html>\r\n'
        b'--B4--\r\n'
    )
    missing_plain_path = tmp_path / "missing_start_plain.mhtml"
    missing_plain_path.write_bytes(mhtml_missing_start_plain)
    with pytest.raises(ValueError, match="start="):
        _extract_mhtml_html(str(missing_plain_path))
    with pytest.raises(ValueError, match="start="):
        import_orders_with_details(str(missing_plain_path))

    mhtml_no_start_plain = (
        b'MIME-Version: 1.0\r\n'
        b'Content-Type: multipart/related; boundary="B5"\r\n\r\n'
        b'--B5\r\n'
        b'Content-Type: text/plain; charset="utf-8"\r\n\r\n'
        b'<html><body><a class="tc-item"><div class="tc-order">#PLAIN2</div>'
        b'<div class="order-desc"><div>PlainItem</div><div>Cat</div></div>'
        b'<div class="tc-price tc-seller-sum">100.00 rub</div></a></body></html>\r\n'
        b'--B5--\r\n'
    )
    no_start_plain_path = tmp_path / "no_start_plain.mhtml"
    no_start_plain_path.write_bytes(mhtml_no_start_plain)
    with pytest.raises(ValueError, match="HTML"):
        _extract_mhtml_html(str(no_start_plain_path))
    with pytest.raises(ValueError, match="HTML"):
        import_orders_with_details(str(no_start_plain_path))


def test_parse_mhtml_deduplicates_raw_blob_regardless_of_filename_extension(tmp_path, monkeypatch):
    data_dir = tmp_path / "raw_dedup_data"
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(data_dir))

    plain_html = (
        b'<!DOCTYPE html><html><body>'
        b'<a class="tc-item" href="https://funpay.com/orders/SAME1/">'
        b'<div class="tc-order">#SAME1</div>'
        b'<div class="order-desc"><div>Item</div><div>Cat</div></div>'
        b'<div class="tc-price tc-seller-sum">100.00 rub</div></a></body></html>'
    )
    p_html = tmp_path / "same_plain.html"
    p_mhtml = tmp_path / "same_plain.mhtml"
    p_html.write_bytes(plain_html)
    p_mhtml.write_bytes(plain_html)

    _, sha_1, path_1 = parse_mhtml(str(p_html))
    _, sha_2, path_2 = parse_mhtml(str(p_mhtml))
    assert sha_1 == sha_2
    assert path_1 == path_2
    assert path_1.endswith(".html.gz")

    mhtml_bytes = (
        b'MIME-Version: 1.0\r\n'
        b'Content-Type: multipart/related; boundary="B6"\r\n\r\n'
        b'--B6\r\nContent-Type: text/html; charset="utf-8"\r\n\r\n'
        b'<html><body><a class="tc-item"><div class="tc-order">#SAME2</div>'
        b'<div class="order-desc"><div>Item2</div><div>Cat</div></div>'
        b'<div class="tc-price tc-seller-sum">200.00 rub</div></a></body></html>\r\n'
        b'--B6--\r\n'
    )
    m_html = tmp_path / "same_mhtml.html"
    m_mhtml = tmp_path / "same_mhtml.mhtml"
    m_html.write_bytes(mhtml_bytes)
    m_mhtml.write_bytes(mhtml_bytes)

    _, m_sha_1, m_path_1 = parse_mhtml(str(m_html))
    _, m_sha_2, m_path_2 = parse_mhtml(str(m_mhtml))
    assert m_sha_1 == m_sha_2
    assert m_path_1 == m_path_2
    assert m_path_1.endswith(".mhtml.gz")

    gz_files = list((data_dir / "raw" / "own_orders").glob("*.gz"))
    assert len(gz_files) == 2
