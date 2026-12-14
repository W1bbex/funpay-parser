"""Behavioral regression tests for core primitives: money, proxies, raw_lake, db, and CLI."""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from bs4 import BeautifulSoup
from rich.console import Console

import show_seller
from funpay_analytics.core import (
    hide_proxy_credentials,
    normalize_proxy,
    parse_price,
    sanitize_proxy_secrets,
    to_price_minor,
)
from funpay_analytics.core.logging import setup_file_logging
from funpay_analytics.normalize.extract_own_orders import extract_orders
from funpay_analytics.storage import db as db_mod
from funpay_analytics.storage.raw_lake import save_raw_snapshot
from utils import atomic_write_json, atomic_write_lines, extract_user_id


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

    monkeypatch.setenv("FUNPAY_DB_PATH", "")
    monkeypatch.setattr(db_mod, "DB_PATH", "")
    assert db_mod.get_active_db_path() == db_mod.default_db_path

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


def test_extract_user_id_from_url_or_raw():
    assert extract_user_id("14273448") == "14273448"
    assert extract_user_id("https://funpay.com/users/14273448/") == "14273448"
    assert extract_user_id("https://funpay.com/users/14273448") == "14273448"
    assert extract_user_id("funpay.com/users/14273448/") == "14273448"
    assert extract_user_id("   https://funpay.com/ru/users/3/  ") == "3"
    assert extract_user_id("w1bbex") is None
    assert extract_user_id("W1bbex") is None
    assert extract_user_id("Dipper") is None
    assert extract_user_id("not-a-valid-input") is None
    assert extract_user_id("") is None


def test_atomic_write_json_replaces_from_distinct_temporary_files(tmp_path, monkeypatch):
    """The previous JSON remains readable until each complete replacement is ready."""
    target = tmp_path / "data.json"
    target.write_text('{"version": 0}', encoding="utf-8")
    replace = os.replace
    temporary_paths = []

    def observe_replace(source, destination):
        source = Path(source)
        assert Path(destination) == target
        assert source != target
        assert source.parent == target.parent
        assert json.loads(target.read_text(encoding="utf-8")) == {"version": len(temporary_paths)}
        assert json.loads(source.read_text(encoding="utf-8")) == {"version": len(temporary_paths) + 1}
        temporary_paths.append(source)
        replace(source, destination)

    monkeypatch.setattr("utils.os.replace", observe_replace)
    atomic_write_json(str(target), {"version": 1})
    atomic_write_json(str(target), {"version": 2})

    assert len(temporary_paths) == len(set(temporary_paths)) == 2
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 2}
    assert set(tmp_path.iterdir()) == {target}


def test_atomic_write_json_preserves_old_file_and_cleans_temp_on_replace_error(tmp_path, monkeypatch):
    target = tmp_path / "data.json"
    original = '{"version": 0}\n'
    target.write_text(original, encoding="utf-8")
    replace = MagicMock(side_effect=OSError("replacement denied"))
    monkeypatch.setattr("utils.os.replace", replace)

    atomic_write_json(str(target), {"version": 1})

    replace.assert_called_once()
    assert target.read_text(encoding="utf-8") == original
    assert set(tmp_path.iterdir()) == {target}


def test_atomic_write_lines_unique_tmp(tmp_path, monkeypatch):
    target = tmp_path / "test.txt"
    lines = ["line1", "line2"]
    created_tmps = []
    real_replace = os.replace

    def tracked_replace(src, dst):
        created_tmps.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", tracked_replace)
    atomic_write_lines(str(target), lines)

    assert target.exists()
    assert target.read_text(encoding="utf-8").splitlines() == lines
    assert len(created_tmps) == 1
    assert created_tmps[0].startswith(str(target) + ".tmp.")
    assert not os.path.exists(created_tmps[0])


def test_atomic_write_lines_boolean_contract(tmp_path, monkeypatch):
    target = tmp_path / "test_lines.txt"
    assert atomic_write_lines(str(target), ["line1", "line2"]) is True
    assert target.read_text(encoding="utf-8").splitlines() == ["line1", "line2"]

    monkeypatch.setattr("utils.os.replace", lambda s, d: (_ for _ in ()).throw(OSError("disk full")))
    assert atomic_write_lines(str(target), ["fail"]) is False


def test_markup_escape_prevents_rich_errors(tmp_path, monkeypatch):
    output = StringIO()
    test_console = Console(file=output, force_terminal=False)
    monkeypatch.setattr(show_seller, "console", test_console)

    untrusted_strings = [
        "[/bold]",
        "[bold red]error[/bold red]",
        "User[123]",
        "[/a][/b]",
        "{'key': [1, 2, 3]}",
    ]

    for idx, s in enumerate(untrusted_strings, 1):
        report_file = tmp_path / f"seller_{idx}.json"
        report_file.write_text(
            json.dumps({"username": s, "total_reviews": 1, "categories": {s: {"reviews": [], "candidate_lots": []}}, "source": "json"}),
            encoding="utf-8",
        )
        monkeypatch.setattr("sys.argv", ["show_seller.py", str(report_file)])
        show_seller.main()

    rendered = output.getvalue()
    assert rendered
    for s in untrusted_strings:
        assert s in rendered


def test_core_package_exports_and_imports():
    from funpay_analytics.core import (
        IMPERSONATES,
        atomic_write_json,
        atomic_write_lines,
        extract_user_id,
        get_browser_for_proxy,
        hide_proxy_credentials,
        is_running_under_pytest,
        load_proxies,
        logger,
        normalize_proxy,
        parse_price,
        setup_file_logging,
    )

    assert len(IMPERSONATES) > 0
    assert callable(get_browser_for_proxy)
    assert callable(hide_proxy_credentials)
    assert logger is not None
    assert callable(normalize_proxy)
    assert callable(setup_file_logging)
    assert callable(parse_price)
    assert callable(load_proxies)
    assert callable(atomic_write_json)
    assert callable(atomic_write_lines)
    assert is_running_under_pytest() is True
    assert extract_user_id("seller_12345.json") == "12345"


def test_logging_setup_file_logging_skips_under_pytest(tmp_path):
    log_dir = tmp_path / "test_logs"
    setup_file_logging(log_dir)
    assert not (log_dir / "parser.log").exists()
