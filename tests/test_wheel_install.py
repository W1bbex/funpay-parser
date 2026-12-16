"""Smoke test simulating a non-editable wheel installation outside a source checkout."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys


def test_packaged_install_initializes_db_in_os_user_data_dir(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    site_pkg_root = tmp_path / "site-packages"
    installed_pkg = site_pkg_root / "funpay_parser"
    shutil.copytree(
        repo / "src" / "funpay_parser",
        installed_pkg,
        ignore=shutil.ignore_patterns("__pycache__"),
    )

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    user_data = tmp_path / "user_data"
    fake_home = tmp_path / "home"
    user_data.mkdir()
    fake_home.mkdir()

    # Keep all active third-party site directories (including user site-packages)
    # while hiding the editable repo checkout and placing tmp_path/site-packages first.
    excluded = {
        (repo / "src").resolve(),
        repo.resolve(),
        (repo / "tests").resolve(),
    }
    third_party_paths = [
        p
        for p in sys.path
        if p and Path(p).exists() and Path(p).resolve() not in excluded
    ]
    env = {k: v for k, v in os.environ.items() if not k.startswith("FUNPAY_") and k != "PYTEST_CURRENT_TEST"}
    env["PYTHONPATH"] = os.pathsep.join([str(site_pkg_root), *third_party_paths])
    env["PYTHONUTF8"] = "1"
    env["LOCALAPPDATA"] = str(user_data)
    env["APPDATA"] = str(user_data)
    env["XDG_DATA_HOME"] = str(user_data)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)

    script = (
        "from pathlib import Path; import funpay_parser, funpay_parser.ui.cli as cli; "
        f"assert Path(funpay_parser.__file__).resolve().is_relative_to(Path({str(site_pkg_root)!r}).resolve()); "
        "cli.main(['init-db'])"
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    expected_db = (
        fake_home / "Library" / "Application Support" / "funpay-parser" / "funpay_parser.sqlite3"
        if sys.platform == "darwin"
        else user_data / "funpay-parser" / "funpay_parser.sqlite3"
    )
    assert expected_db.is_file(), f"Expected DB at {expected_db}"
    assert not (site_pkg_root / "data").exists()
    assert not (workdir / "data").exists()

    conn = sqlite3.connect(str(expected_db))
    try:
        versions = [int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert versions == [1, 2, 3, 4, 5, 6]
    finally:
        conn.close()

    assert list(tmp_path.rglob("*.json")) == []
    assert list(tmp_path.rglob("queue.txt")) == []
