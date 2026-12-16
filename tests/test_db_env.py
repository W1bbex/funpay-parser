import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path


def test_cli_funpay_db_path_env(tmp_path):
    # Создаем путь к тестовой БД
    custom_db_path = str(tmp_path / "custom_test.sqlite3")
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

    # Запускаем funpay-analytics init-db в отдельном процессе
    # с установленной переменной окружения FUNPAY_DB_PATH
    env = os.environ.copy()
    env["FUNPAY_DB_PATH"] = custom_db_path
    src_dir = os.path.join(base_dir, 'src')
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env.get('PYTHONPATH', '')}"

    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-u", "-m", "funpay_analytics.cli", "init-db"],
        env=env,
        cwd=base_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode == 0

    # Проверяем, что файл БД был создан по кастомному пути
    assert os.path.exists(custom_db_path)

    # Проверяем, что таблица schema_migrations существует
    conn = sqlite3.connect(custom_db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'")
    assert cursor.fetchone() is not None
    conn.close()


def test_load_env_paths_resolves_relative_paths_against_dotenv_dir(tmp_path, monkeypatch):
    from funpay_analytics.storage._env import load_env_paths

    proj = tmp_path / "proj"
    neighbor = tmp_path / "neighbor"
    proj.mkdir()
    neighbor.mkdir()
    (proj / ".env").write_text(
        "FUNPAY_DB_PATH=data/analytics.sqlite3\nFUNPAY_DATA_DIR=data\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("FUNPAY_DB_PATH", raising=False)
    monkeypatch.delenv("FUNPAY_DATA_DIR", raising=False)
    monkeypatch.chdir(neighbor)

    loaded = load_env_paths(project_root=proj)
    assert loaded == (proj / ".env").resolve()
    assert os.environ["FUNPAY_DB_PATH"] == str((proj / "data" / "analytics.sqlite3").resolve())
    assert os.environ["FUNPAY_DATA_DIR"] == str((proj / "data").resolve())

    # Pre-existing explicit environment variable must not be overwritten
    monkeypatch.setenv("FUNPAY_DB_PATH", str(neighbor / "override.sqlite3"))
    load_env_paths(project_root=proj)
    assert os.environ["FUNPAY_DB_PATH"] == str(neighbor / "override.sqlite3")


def test_show_seller_from_neighbor_cwd_uses_project_dotenv_relative_db(tmp_path):
    base_dir = Path(__file__).resolve().parents[1]
    proj = tmp_path / "proj"
    neighbor = tmp_path / "neighbor"
    proj.mkdir()
    neighbor.mkdir()
    (proj / ".env").write_text(
        "FUNPAY_DB_PATH=data/analytics.sqlite3\nFUNPAY_DATA_DIR=data\n",
        encoding="utf-8",
    )
    # Minimal wrapper placing show_seller.py and utils.py next to proj/.env
    show_seller_copy = proj / "show_seller.py"
    show_seller_copy.write_text((base_dir / "show_seller.py").read_text(encoding="utf-8"), encoding="utf-8")
    (proj / "utils.py").write_text((base_dir / "utils.py").read_text(encoding="utf-8"), encoding="utf-8")

    snap_file = tmp_path / "seller_55501.json"
    snap_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": 55501,
                "username": "DotenvSeller",
                "currency": "RUB",
                "total_reviews": 1,
                "categories": {
                    "Steam": {
                        "reviews": [{"price": 100.0, "rating": 5, "text": "ok", "date": "today"}],
                        "candidate_lots": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env.pop("FUNPAY_DB_PATH", None)
    env.pop("FUNPAY_DATA_DIR", None)
    src_dir = str(base_dir / "src")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env.get('PYTHONPATH', '')}"

    init_res = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "funpay_analytics.cli", "init-db"],
        env=env,
        cwd=str(proj),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert init_res.returncode == 0, init_res.stderr

    imp_res = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "funpay_analytics.cli", "import-seller-json", "--file", str(snap_file)],
        env=env,
        cwd=str(proj),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert imp_res.returncode == 0, imp_res.stderr

    show_res = subprocess.run(
        [sys.executable, "-X", "utf8", str(show_seller_copy), "55501"],
        env=env,
        cwd=str(neighbor),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert show_res.returncode == 0, show_res.stdout + show_res.stderr
    assert "DotenvSeller" in show_res.stdout
    assert not (neighbor / "data").exists()
