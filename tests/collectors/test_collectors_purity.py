"""Architectural purity checks for funpay_parser.collectors."""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_IMPORTS = {
    "sqlite3",
    "rich",
    "funpay_analytics",
    "funpay_parser.storage",
    "funpay_parser.ui",
    "funpay_parser.services",
}


def test_collectors_never_import_storage_ui_services_or_legacy() -> None:
    collectors_dir = Path(__file__).resolve().parents[2] / "src" / "funpay_parser" / "collectors"
    py_files = sorted(collectors_dir.glob("*.py"))
    assert len(py_files) >= 6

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
                for forbidden in _FORBIDDEN_IMPORTS:
                    assert not node.module.startswith(forbidden), f"{py_file.name} imports {node.module}"
