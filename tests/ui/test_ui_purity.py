"""Architectural layer boundary checks for funpay_parser.ui."""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_EXACT_IMPORTS = {
    "sqlite3",
    "funpay_analytics",
    "fetch_ids",
    "parser",
    "utils",
    "show_seller",
}

_FORBIDDEN_IMPORT_PREFIXES = (
    "funpay_parser.collectors",
    "funpay_parser.storage",
)

_FORBIDDEN_SERVICE_STORAGE_ATTRS = {
    "db",
    "runs_repo",
    "sellers_repo",
    "orders_repo",
    "proxies_repo",
    "raw_lake",
}


def test_ui_never_imports_collectors_storage_sqlite_or_legacy_modules() -> None:
    ui_dir = Path(__file__).resolve().parents[2] / "src" / "funpay_parser" / "ui"
    py_files = sorted(ui_dir.rglob("*.py"))
    assert len(py_files) >= 5

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in _FORBIDDEN_EXACT_IMPORTS, f"{py_file.name} imports {alias.name}"
                    assert alias.name not in _FORBIDDEN_EXACT_IMPORTS, f"{py_file.name} imports {alias.name}"
                    for prefix in _FORBIDDEN_IMPORT_PREFIXES:
                        assert not alias.name.startswith(prefix), f"{py_file.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in _FORBIDDEN_EXACT_IMPORTS, f"{py_file.name} imports {node.module}"
                assert node.module not in _FORBIDDEN_EXACT_IMPORTS, f"{py_file.name} imports {node.module}"
                for prefix in _FORBIDDEN_IMPORT_PREFIXES:
                    assert not node.module.startswith(prefix), f"{py_file.name} imports {node.module}"


def test_ui_never_bypasses_services_to_storage_attributes() -> None:
    ui_dir = Path(__file__).resolve().parents[2] / "src" / "funpay_parser" / "ui"
    py_files = sorted(ui_dir.rglob("*.py"))
    assert len(py_files) >= 5

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in _FORBIDDEN_SERVICE_STORAGE_ATTRS, (
                    f"{py_file.name} accesses raw storage attribute .{node.attr}"
                )
