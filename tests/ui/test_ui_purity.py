"""Architectural layer boundary checks for funpay_parser.ui."""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_IMPORTS = {
    "sqlite3",
    "funpay_analytics",
    "fetch_ids",
    "parser",
    "utils",
    "show_seller",
}


def test_ui_never_imports_sqlite_or_legacy_modules() -> None:
    ui_dir = Path(__file__).resolve().parents[2] / "src" / "funpay_parser" / "ui"
    py_files = sorted(ui_dir.rglob("*.py"))
    assert len(py_files) >= 5

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in _FORBIDDEN_IMPORTS, f"{py_file.name} imports {alias.name}"
                    assert alias.name not in _FORBIDDEN_IMPORTS, f"{py_file.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in _FORBIDDEN_IMPORTS, f"{py_file.name} imports {node.module}"
                assert node.module not in _FORBIDDEN_IMPORTS, f"{py_file.name} imports {node.module}"
