"""Behavioral tests for funpay_analytics.cli entrypoints and error handling."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from funpay_analytics import cli
from funpay_analytics.storage import db as db_module


def test_cli_init_db_and_import_seller_json_end_to_end(tmp_path, monkeypatch, capsys):
    db_path = str(tmp_path / "cli_e2e.sqlite3")
    monkeypatch.setenv("FUNPAY_DB_PATH", db_path)
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(db_module, "DB_PATH", db_path)

    monkeypatch.setattr("sys.argv", ["funpay-analytics", "init-db"])
    cli.main()
    assert "База данных успешно инициализирована" in capsys.readouterr().out

    report = {
        "schema_version": 2,
        "seller_id": "424242",
        "username": "CliSeller",
        "currency": "RUB",
        "categories": {
            "Steam": {
                "reviews": [{"price": 100.0, "rating": 5, "text": "ok", "date": "сегодня"}],
                "candidate_lots": [],
            }
        },
    }
    json_file = tmp_path / "seller.json"
    json_file.write_text(json.dumps(report), encoding="utf-8")

    monkeypatch.setattr("sys.argv", ["funpay-analytics", "import-seller-json", "--file", str(json_file)])
    cli.main()
    out = capsys.readouterr().out
    assert "Успешно импортирован snapshot ID" in out


def test_cli_import_own_orders_passes_allow_partial(monkeypatch, capsys):
    calls: list[tuple[str, bool]] = []

    from funpay_analytics.normalize.extract_own_orders import OrderImportResult

    def fake_import_orders(path: str, allow_partial: bool = False) -> OrderImportResult:
        calls.append((path, allow_partial))
        return OrderImportResult(7)

    with patch("funpay_analytics.normalize.extract_own_orders.import_orders_with_details", side_effect=fake_import_orders):
        monkeypatch.setattr("sys.argv", ["funpay-analytics", "import-own-orders", "--html", "orders.mhtml"])
        cli.main()
        assert "Извлечено/обновлено 7 заказов" in capsys.readouterr().out

        monkeypatch.setattr(
            "sys.argv", ["funpay-analytics", "import-own-orders", "--html", "orders2.mhtml", "--allow-partial"]
        )
        cli.main()
        assert "Извлечено/обновлено 7 заказов" in capsys.readouterr().out

    assert calls == [("orders.mhtml", False), ("orders2.mhtml", True)]


def test_cli_import_profile_success(monkeypatch, capsys):
    with patch(
        "funpay_analytics.harvest.profile_harvester.import_profile_from_file",
        return_value=(9001, 14),
    ) as mock_import:
        monkeypatch.setattr("sys.argv", ["funpay-analytics", "import-profile", "--html", "profile.html"])
        cli.main()

    mock_import.assert_called_once_with("profile.html")
    assert "продавца 9001, обновлено 14 лотов" in capsys.readouterr().out


def test_cli_import_profile_forwards_observed_at(monkeypatch, capsys):
    with patch(
        "funpay_analytics.harvest.profile_harvester.import_profile_from_file",
        return_value=(9002, 3),
    ) as mock_import:
        monkeypatch.setattr(
            "sys.argv",
            ["funpay-analytics", "import-profile", "--html", "old.html", "--observed-at", "2026-12-01T10:00:00Z"],
        )
        cli.main()

    mock_import.assert_called_once_with("old.html", observed_at="2026-12-01T10:00:00Z")
    assert "продавца 9002, обновлено 3 лотов" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "patch_target", "expected_err"),
    [
        (["funpay-analytics", "init-db"], "funpay_analytics.storage.db.init_db", "Ошибка инициализации базы данных"),
        (
            ["funpay-analytics", "import-own-orders", "--html", "bad.mhtml"],
            "funpay_analytics.normalize.extract_own_orders.import_orders_with_details",
            "Ошибка импорта",
        ),
        (
            ["funpay-analytics", "import-seller-json", "--file", "bad.json"],
            "funpay_analytics.harvest.json_importer.import_seller_json",
            "Ошибка импорта JSON",
        ),
        (
            ["funpay-analytics", "import-profile", "--html", "bad.html"],
            "funpay_analytics.harvest.profile_harvester.import_profile_from_file",
            "Ошибка импорта профиля",
        ),
    ],
)
def test_cli_subcommands_exit_1_on_error(argv, patch_target, expected_err, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", argv)
    with patch(patch_target, side_effect=RuntimeError("boom")):
        with pytest.raises(SystemExit) as exc_info:
            cli.main()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert expected_err in err
    assert "boom" in err


def test_cli_no_command_prints_help(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["funpay-analytics"])
    cli.main()
    out = capsys.readouterr().out
    assert "init-db" in out
    assert "import-own-orders" in out
    assert "import-seller-json" in out
    assert "import-profile" in out



def test_cli_distinguishes_all_rejected_orders_from_empty_file(tmp_path, monkeypatch, capsys):
    import pytest

    capture = tmp_path / "orders.html"
    capture.write_text('<a class="tc-item"><div class="tc-order">#BAD</div></a>', encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["funpay-analytics", "import-own-orders", "--html", str(capture), "--allow-partial"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    rejected = capsys.readouterr().out
    assert "Отклонено строк: 1" in rejected
    assert "#BAD" in rejected

    capture.write_text("<html></html>", encoding="utf-8")
    cli.main()
    assert "В файле нет заказов." in capsys.readouterr().out


def test_cli_import_own_orders_survives_ascii_stdout_encoding(tmp_path, monkeypatch):
    from funpay_analytics.storage.db import get_db, init_db

    db_file = tmp_path / "ascii_cli.sqlite3"
    monkeypatch.setenv("FUNPAY_DB_PATH", str(db_file))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(db_module, "DB_PATH", str(db_file))
    init_db()

    html_file = tmp_path / "ord.html"
    html_file.write_text(
        '<a class="tc-item"><div class="tc-order">#ASC1</div>'
        '<div class="order-desc"><div>Товар</div><div>Steam</div></div>'
        '<div class="tc-price tc-seller-sum">16.00 ₽</div></a>',
        encoding="utf-8",
    )

    class AsciiOut:
        encoding = "ascii"

        def write(self, text):
            text.encode("ascii")
            return len(text)

        def flush(self):
            pass

    monkeypatch.setattr("sys.stdout", AsciiOut())
    monkeypatch.setattr("sys.argv", ["funpay-analytics", "import-own-orders", "--html", str(html_file)])
    cli.main()
    with get_db() as conn:
        assert conn.execute("SELECT seller_total_minor FROM own_orders WHERE order_id='ASC1'").fetchone()[0] == 1600
