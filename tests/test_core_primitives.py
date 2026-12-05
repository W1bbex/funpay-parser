"""Behavioral regression tests for core primitives: money, proxies, raw_lake, db, and CLI."""
from __future__ import annotations

import gzip
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from bs4 import BeautifulSoup

from funpay_analytics.core import (
    hide_proxy_credentials,
    normalize_proxy,
    parse_price,
    sanitize_proxy_secrets,
    to_price_minor,
)
from funpay_analytics.normalize.extract_own_orders import extract_orders
from funpay_analytics.storage import db as db_mod
from funpay_analytics.storage.raw_lake import save_raw_snapshot


def test_money_leading_dot_scientific_negative_and_nan():
    assert to_price_minor(".50 ₽") == 50
    assert parse_price(".50 ₽") == 0.50

    with pytest.raises(ValueError):
        to_price_minor("1e-5")
    assert parse_price("1e-5") == 0.0

    with pytest.raises(ValueError):
        to_price_minor(float("nan"))
    with pytest.raises(ValueError):
        to_price_minor(float("inf"))
    assert parse_price(float("nan")) == 0.0

    with pytest.raises(ValueError):
        to_price_minor("-100 ₽")
    with pytest.raises(ValueError):
        to_price_minor(-10.0)
    assert parse_price("-100 ₽") == 0.0


@pytest.mark.parametrize(
    "bad_price",
    [
        "100 руб. за 2 шт",
        "1.2.3",
        "ID450",
        "100/200",
        "100 20",
        "1,2,3",
        "abc 100",
    ],
)
def test_money_rejects_composite_and_ambiguous_strings(bad_price):
    with pytest.raises(ValueError):
        to_price_minor(bad_price)
    assert parse_price(bad_price) == 0.0


def test_extract_orders_delegates_european_and_negative_prices():
    html = """
    <a class="tc-item" href="https://funpay.com/orders/EUR1/">
        <div class="tc-order">#EUR1</div>
        <div class="order-desc"><div>Item A</div><div>Cat A</div></div>
        <div class="tc-price tc-seller-sum"> 1.500.50 руб </div>
    </a>
    <a class="tc-item" href="https://funpay.com/orders/NEG1/">
        <div class="tc-order">#NEG1</div>
        <div class="order-desc"><div>Item B</div><div>Cat B</div></div>
        <div class="tc-price tc-seller-sum"> -100.00 руб </div>
    </a>
    """
    orders = extract_orders(BeautifulSoup(html, "html.parser"))
    assert len(orders) == 2
    assert orders[0]["seller_total_minor"] == 150050
    assert orders[1]["seller_total_minor"] is None


def test_proxy_dotted_username_with_numeric_password_not_inverted():
    raw = "1.2.3.4:8080:user.name:12345"
    assert normalize_proxy(raw) == "socks5://user.name:12345@1.2.3.4:8080"
    assert hide_proxy_credentials(raw) == "1.2.3.4:8080"

    dotted_user_last = "user.name:12345:1.2.3.4:8080"
    assert normalize_proxy(dotted_user_last) == "socks5://user.name:12345@1.2.3.4:8080"
    assert hide_proxy_credentials(dotted_user_last) == "1.2.3.4:8080"

    msg = "curl: (7) Failed via socks5://alice:secret123@10.0.0.1:1080"
    masked = sanitize_proxy_secrets(msg, "socks5://alice:secret123@10.0.0.1:1080")
    assert "secret123" not in masked
    assert "alice" not in masked
    assert "10.0.0.1:1080" in masked


def test_raw_lake_short_alphanumeric_content_uses_default_extension(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path))

    for payload in ("json", "abc123", "[]"):
        sha, rel_path = save_raw_snapshot("lot", payload)
        gz_file = tmp_path / "raw" / "lot" / f"{sha}.json.gz"
        assert rel_path.endswith(".json.gz")
        assert gz_file.exists()
        assert gzip.decompress(gz_file.read_bytes()) == payload.encode("utf-8")

    with pytest.raises(TypeError, match="Unsupported raw snapshot content type"):
        save_raw_snapshot("lot", {"bad": "dict"}, "json")  # type: ignore[arg-type]


def test_db_split_sql_statements_empty_env_and_pragma_cleanup(tmp_path, monkeypatch):
    stmts = db_mod._split_sql_statements("CREATE TABLE a (x INT); CREATE TABLE b (y TEXT);")
    assert len(stmts) == 2
    assert stmts[0].startswith("CREATE TABLE a")
    assert stmts[1].startswith("CREATE TABLE b")

    fallback_db = tmp_path / "fallback.sqlite3"
    monkeypatch.setattr(db_mod, "DB_PATH", str(fallback_db))
    monkeypatch.setenv("FUNPAY_DB_PATH", "")
    with db_mod.get_db() as conn:
        conn.execute("SELECT 1")
    assert fallback_db.exists()

    mock_conn = MagicMock()
    mock_conn.execute.side_effect = RuntimeError("PRAGMA failure")
    monkeypatch.setattr(db_mod.sqlite3, "connect", lambda *a, **kw: mock_conn)
    with pytest.raises(RuntimeError, match="PRAGMA failure"):
        db_mod.get_connection()
    mock_conn.close.assert_called_once()


def test_cli_help_does_not_create_logs_dir(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.pop("PYTEST_CURRENT_TEST", None)
    env["FUNPAY_BASE_DIR"] = str(tmp_path)
    env["PYTHONPATH"] = f"{repo / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"

    res = subprocess.run(
        [sys.executable, "-u", "-m", "funpay_analytics.cli", "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0
    assert not (tmp_path / "logs" / "parser.log").exists()
