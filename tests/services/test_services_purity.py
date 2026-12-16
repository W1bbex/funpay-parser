"""Architectural layer boundary checks for funpay_parser.services."""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_IMPORTS = {
    "rich",
    "funpay_analytics",
    "funpay_parser.ui",
}


def test_services_never_import_ui_rich_or_legacy() -> None:
    services_dir = Path(__file__).resolve().parents[2] / "src" / "funpay_parser" / "services"
    py_files = sorted(services_dir.glob("*.py"))
    assert len(py_files) >= 4

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in _FORBIDDEN_IMPORTS, f"{py_file.name} imports {alias.name}"
                    assert not alias.name.startswith("funpay_parser.ui"), f"{py_file.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in _FORBIDDEN_IMPORTS, f"{py_file.name} imports {node.module}"
                assert not node.module.startswith("funpay_parser.ui"), f"{py_file.name} imports {node.module}"
