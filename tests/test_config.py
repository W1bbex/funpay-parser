"""Unit tests for Stage 0 configuration and logging modules."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from funpay_parser.config import Settings
from funpay_parser.logging import configure_logging, hide_proxy_credentials, logger, sanitize_proxy_secrets


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_import_funpay_parser_has_no_filesystem_or_env_side_effects(tmp_path: Path) -> None:
    empty_cwd = tmp_path / "clean_cwd"
    empty_cwd.mkdir()
    (empty_cwd / ".env").write_text("FUNPAY_DB_PATH=should_not_load.sqlite3\n", encoding="utf-8")

    env = os.environ.copy()
    env.pop("FUNPAY_DB_PATH", None)
    env.pop("FUNPAY_DATA_DIR", None)
    env["PYTHONPATH"] = str(_repo_root() / "src")

    script = (
        "import os; "
        "import funpay_parser, funpay_parser.config, funpay_parser.logging; "
        "assert 'FUNPAY_DB_PATH' not in os.environ; "
        "print(funpay_parser.__version__)"
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "1.0.0"
    assert sorted(p.name for p in empty_cwd.iterdir()) == [".env"]


def test_settings_repo_checkout_defaults(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "funpay_parser").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "funpay-parser"\n', encoding="utf-8")

    settings = Settings.from_env(cwd=repo, env={}, package_root=repo)

    assert settings.data_dir == (repo / "data").resolve()
    assert settings.db_path == (repo / "data" / "funpay_parser.sqlite3").resolve()
    assert settings.raw_dir == (repo / "data" / "raw").resolve()
    assert settings.logs_dir == (repo / "data" / "logs").resolve()
    assert settings.proxies_file == (repo / "proxies.txt").resolve()
    assert settings.max_concurrency == 10
    assert settings.sqlite_timeout_s == 30.0


def test_settings_wheel_install_uses_os_user_data_dir(tmp_path: Path) -> None:
    wheel_site = tmp_path / "site-packages" / "funpay_parser"
    wheel_site.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "workdir"
    cwd.mkdir()

    win_local = tmp_path / "LocalAppData"
    s_win_local = Settings.from_env(
        cwd=cwd,
        env={"LOCALAPPDATA": str(win_local), "APPDATA": str(tmp_path / "Roaming")},
        package_root=wheel_site,
        platform="win32",
        home=home,
    )
    assert s_win_local.data_dir == (win_local / "funpay-parser").resolve()
    assert s_win_local.db_path == (win_local / "funpay-parser" / "funpay_parser.sqlite3").resolve()
    assert s_win_local.proxies_file == (win_local / "funpay-parser" / "proxies.txt").resolve()
    assert wheel_site not in s_win_local.data_dir.parents

    s_win_roaming = Settings.from_env(
        cwd=cwd,
        env={"APPDATA": str(tmp_path / "Roaming")},
        package_root=wheel_site,
        platform="win32",
        home=home,
    )
    assert s_win_roaming.data_dir == (tmp_path / "Roaming" / "funpay-parser").resolve()

    s_win_fallback = Settings.from_env(
        cwd=cwd,
        env={},
        package_root=wheel_site,
        platform="win32",
        home=home,
    )
    assert s_win_fallback.data_dir == (home / "AppData" / "Local" / "funpay-parser").resolve()

    s_mac = Settings.from_env(
        cwd=cwd,
        env={},
        package_root=wheel_site,
        platform="darwin",
        home=home,
    )
    assert s_mac.data_dir == (home / "Library" / "Application Support" / "funpay-parser").resolve()

    xdg = tmp_path / "xdg_data"
    s_linux_xdg = Settings.from_env(
        cwd=cwd,
        env={"XDG_DATA_HOME": str(xdg)},
        package_root=wheel_site,
        platform="linux",
        home=home,
    )
    assert s_linux_xdg.data_dir == (xdg / "funpay-parser").resolve()

    s_linux_default = Settings.from_env(
        cwd=cwd,
        env={},
        package_root=wheel_site,
        platform="linux",
        home=home,
    )
    assert s_linux_default.data_dir == (home / ".local" / "share" / "funpay-parser").resolve()


def test_settings_dotenv_relative_paths_resolve_against_dotenv_dir_without_mutating_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "proj"
    sibling = tmp_path / "sibling"
    (proj / "src" / "funpay_parser").mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "funpay-parser"\n', encoding="utf-8")
    sibling.mkdir()

    (proj / ".env").write_text(
        "\n".join(
            [
                "FUNPAY_DATA_DIR=state",
                "FUNPAY_DB_PATH=state/custom.sqlite3",
                "FUNPAY_PROXIES_FILE=cfg/proxies.txt",
                "FUNPAY_MAX_CONCURRENCY=6",
                "FUNPAY_SQLITE_TIMEOUT_S=12.5",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv("FUNPAY_DATA_DIR", raising=False)
    monkeypatch.delenv("FUNPAY_DB_PATH", raising=False)
    monkeypatch.delenv("FUNPAY_PROXIES_FILE", raising=False)

    settings = Settings.from_env(cwd=sibling, env={}, package_root=proj)

    assert settings.data_dir == (proj / "state").resolve()
    assert settings.db_path == (proj / "state" / "custom.sqlite3").resolve()
    assert settings.raw_dir == (proj / "state" / "raw").resolve()
    assert settings.logs_dir == (proj / "state" / "logs").resolve()
    assert settings.proxies_file == (proj / "cfg" / "proxies.txt").resolve()
    assert settings.max_concurrency == 6
    assert settings.sqlite_timeout_s == 12.5
    assert "FUNPAY_DATA_DIR" not in os.environ
    assert "FUNPAY_DB_PATH" not in os.environ


def test_settings_explicit_env_overrides_dotenv_and_ignores_blank_values(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    cwd = tmp_path / "caller_cwd"
    (repo / "src" / "funpay_parser").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "funpay-parser"\n', encoding="utf-8")
    cwd.mkdir()

    (repo / ".env").write_text(
        "FUNPAY_DATA_DIR=env_data\nFUNPAY_DB_PATH=env_data/from_dotenv.sqlite3\n",
        encoding="utf-8",
    )

    settings = Settings.from_env(
        cwd=cwd,
        env={
            "FUNPAY_DATA_DIR": "runtime_data",
            "FUNPAY_DB_PATH": "   ",
            "FUNPAY_MAX_CONCURRENCY": "  ",
        },
        package_root=repo,
    )

    assert settings.data_dir == (cwd / "runtime_data").resolve()
    assert settings.db_path == (repo / "env_data" / "from_dotenv.sqlite3").resolve()
    assert settings.max_concurrency == 10


def test_settings_explicit_missing_dotenv_does_not_fallback_to_cwd_or_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "funpay_parser").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "funpay-parser"\n', encoding="utf-8")
    (repo / ".env").write_text("FUNPAY_DATA_DIR=repo_override\n", encoding="utf-8")

    settings = Settings.from_env(
        cwd=repo,
        dotenv_path=tmp_path / "does_not_exist.env",
        env={},
        package_root=repo,
    )
    assert settings.data_dir == (repo / "data").resolve()


@pytest.mark.parametrize(
    ("env_overrides", "expected_msg"),
    [
        ({"FUNPAY_MAX_CONCURRENCY": "0"}, "FUNPAY_MAX_CONCURRENCY"),
        ({"FUNPAY_MAX_CONCURRENCY": "-3"}, "FUNPAY_MAX_CONCURRENCY"),
        ({"FUNPAY_MAX_CONCURRENCY": "abc"}, "FUNPAY_MAX_CONCURRENCY"),
        ({"FUNPAY_SQLITE_TIMEOUT_S": "0"}, "FUNPAY_SQLITE_TIMEOUT_S"),
        ({"FUNPAY_SQLITE_TIMEOUT_S": "-1.5"}, "FUNPAY_SQLITE_TIMEOUT_S"),
        ({"FUNPAY_SQLITE_TIMEOUT_S": "nan"}, "FUNPAY_SQLITE_TIMEOUT_S"),
        ({"FUNPAY_SQLITE_TIMEOUT_S": "inf"}, "FUNPAY_SQLITE_TIMEOUT_S"),
        ({"FUNPAY_SQLITE_TIMEOUT_S": "nope"}, "FUNPAY_SQLITE_TIMEOUT_S"),
    ],
)
def test_settings_rejects_invalid_numeric_env_values(
    tmp_path: Path,
    env_overrides: dict[str, str],
    expected_msg: str,
) -> None:
    with pytest.raises(ValueError, match=expected_msg):
        Settings.from_env(cwd=tmp_path, dotenv_path=tmp_path / "none.env", env=env_overrides, package_root=tmp_path)


def test_settings_direct_validation_rejects_bool_and_nonpositive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_concurrency"):
        Settings(
            data_dir=tmp_path,
            db_path=tmp_path / "db.sqlite3",
            raw_dir=tmp_path / "raw",
            logs_dir=tmp_path / "logs",
            proxies_file=tmp_path / "proxies.txt",
            max_concurrency=True,  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="sqlite_timeout_s"):
        Settings(
            data_dir=tmp_path,
            db_path=tmp_path / "db.sqlite3",
            raw_dir=tmp_path / "raw",
            logs_dir=tmp_path / "logs",
            proxies_file=tmp_path / "proxies.txt",
            sqlite_timeout_s=False,  # type: ignore[arg-type]
        )


def test_logging_proxy_redaction_and_explicit_file_sink(tmp_path: Path) -> None:
    assert hide_proxy_credentials(None) == "None"
    assert hide_proxy_credentials("socks5://alice:secret@192.0.2.10:8080") == "192.0.2.10:8080"
    assert hide_proxy_credentials("192.0.2.10:8080:alice:secret") == "192.0.2.10:8080"
    assert hide_proxy_credentials("alice:secret:192.0.2.10:8080") == "192.0.2.10:8080"

    msg = "failed via socks5://alice:secret@192.0.2.10:8080 and http://bob:pw@proxy.example:3128"
    sanitized = sanitize_proxy_secrets(msg, "socks5://alice:secret@192.0.2.10:8080")
    assert "alice" not in sanitized
    assert "secret" not in sanitized
    assert "bob" not in sanitized
    assert "pw" not in sanitized
    assert "192.0.2.10:8080" in sanitized
    assert "http://***:***@proxy.example:3128" in sanitized

    logs_dir = tmp_path / "logs"
    assert not logs_dir.exists()

    handlers = configure_logging(
        logs_dir=logs_dir,
        enable_console=False,
        enable_file=True,
        reset_default_sink=False,
    )
    log_file = logs_dir / "funpay_parser.log"
    try:
        import logging
        from logging.handlers import RotatingFileHandler

        assert len(handlers) == 1
        file_handler = handlers[0]
        assert isinstance(file_handler, RotatingFileHandler)
        assert file_handler.maxBytes == 10 * 1024 * 1024
        assert file_handler.backupCount == 5
        assert file_handler.encoding == "utf-8"
        assert log_file.is_file()
        logger.info("stdlib logging check")
        logging.getLogger("funpay_parser.config").warning("child logger check")
        file_handler.flush()
    finally:
        for handler in handlers:
            logger.removeHandler(handler)
            handler.close()

    content = log_file.read_text(encoding="utf-8")
    assert "stdlib logging check" in content
    assert "child logger check" in content

    reset_handlers = configure_logging(
        logs_dir=logs_dir,
        enable_console=True,
        enable_file=False,
        reset_default_sink=True,
    )
    try:
        assert len(reset_handlers) == 1
        assert len(logger.handlers) == 1
    finally:
        for handler in reset_handlers:
            logger.removeHandler(handler)
            handler.close()

    with pytest.raises(ValueError, match="Unsupported log level"):
        configure_logging(enable_console=False, enable_file=False, level="NOPE")


def test_settings_auto_discovers_legacy_analytics_sqlite3(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    legacy_db = data_dir / "analytics.sqlite3"
    legacy_db.write_bytes(b"sqlite-legacy")

    settings_legacy = Settings.from_env(
        cwd=tmp_path,
        dotenv_path=tmp_path / "none.env",
        env={"FUNPAY_DATA_DIR": str(data_dir)},
        package_root=tmp_path,
    )
    assert settings_legacy.db_path == legacy_db.resolve()

    # If FUNPAY_DB_PATH is explicitly set, it always wins
    explicit = tmp_path / "explicit.sqlite3"
    settings_explicit = Settings.from_env(
        cwd=tmp_path,
        dotenv_path=tmp_path / "none.env",
        env={"FUNPAY_DATA_DIR": str(data_dir), "FUNPAY_DB_PATH": str(explicit)},
        package_root=tmp_path,
    )
    assert settings_explicit.db_path == explicit.resolve()

    # If new default DB also exists, funpay_parser.sqlite3 wins over analytics.sqlite3
    new_db = data_dir / "funpay_parser.sqlite3"
    new_db.write_bytes(b"sqlite-new")
    settings_new = Settings.from_env(
        cwd=tmp_path,
        dotenv_path=tmp_path / "none.env",
        env={"FUNPAY_DATA_DIR": str(data_dir)},
        package_root=tmp_path,
    )
    assert settings_new.db_path == new_db.resolve()

    # When neither exists, default is funpay_parser.sqlite3
    empty_dir = tmp_path / "empty_data"
    settings_empty = Settings.from_env(
        cwd=tmp_path,
        dotenv_path=tmp_path / "none.env",
        env={"FUNPAY_DATA_DIR": str(empty_dir)},
        package_root=tmp_path,
    )
    assert settings_empty.db_path == (empty_dir / "funpay_parser.sqlite3").resolve()
