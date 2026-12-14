"""Tests for raw lake snapshot storage, deduplication, and path sanitization."""
from __future__ import annotations

import gzip
import os

from funpay_analytics.storage.raw_lake import save_raw_snapshot


def test_funpay_data_dir_sync(tmp_path, monkeypatch):
    custom_dir = tmp_path / "custom_data"
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(custom_dir))

    sha256, path_rel = save_raw_snapshot("unit_test", b"hello funpay data", "html")
    expected_file = custom_dir / "raw" / "unit_test" / f"{sha256}.html.gz"

    assert expected_file.exists()
    assert os.path.normpath(path_rel) == os.path.normpath(str(expected_file))


def test_raw_lake_save_snapshot_deduplication(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path))
    content = b"sample raw test payload"
    sha1, path1 = save_raw_snapshot("test_source", content, "json")
    sha2, path2 = save_raw_snapshot("test_source", content, "json")

    assert sha1 == sha2
    assert path1 == path2
    file_path = tmp_path / "raw" / "test_source" / f"{sha1}.json.gz"
    assert file_path.exists()
    assert gzip.decompress(file_path.read_bytes()) == content


def test_raw_lake_save_snapshot_string_content():
    sha256, path_rel = save_raw_snapshot("seller_snapshot_v2", '{"status": "ok", "items": [1, 2, 3]}', "json")
    assert len(sha256) == 64
    assert path_rel.endswith(".json.gz")


def test_raw_lake_path_traversal_sanitization():
    sha256, path_rel = save_raw_snapshot("../../evil_dir", b"clean payload", "../../bad.ext")
    assert len(sha256) == 64
    assert "evil_dir" in path_rel
    assert ".." not in path_rel
    assert path_rel.endswith(".badext.gz")


def test_raw_lake_repairs_corrupted_gzip_on_resave(tmp_path, monkeypatch):
    from funpay_analytics.storage.raw_lake import get_raw_snapshot_path, save_raw_snapshot_with_status

    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path))
    payload = b'{"hello": "world"}'
    sha1, _, created1 = save_raw_snapshot_with_status("seller_snapshot_v2", payload, "json")
    assert created1 is True
    path = get_raw_snapshot_path("seller_snapshot_v2", payload, "json")
    path.write_bytes(b"corrupt!")

    sha2, _, created2 = save_raw_snapshot_with_status("seller_snapshot_v2", payload, "json")
    assert sha2 == sha1
    assert created2 is False
    assert gzip.decompress(path.read_bytes()) == payload
