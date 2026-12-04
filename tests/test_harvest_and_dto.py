"""Behavioral regression tests for JSON import, DTO summaries, and lot filtering."""
from __future__ import annotations

import json

import pytest

from funpay_analytics.harvest.json_importer import import_seller_json
from funpay_analytics.models import SellerSummary
from funpay_analytics.parser.lot_filter import match_and_filter_lots
from funpay_analytics.storage.db import get_db, init_db


def test_json_importer_rejects_non_rub_bool_ids_and_cleans_orphan_gz(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "test.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    # Non-RUB currency rejected
    usd_file = tmp_path / "usd.json"
    usd_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "101",
                "username": "UsdSeller",
                "currency": "USD",
                "categories": {"Keys": {"reviews": [], "candidate_lots": []}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="RUB"):
        import_seller_json(str(usd_file))

    # Boolean seller_id rejected
    bool_file = tmp_path / "bool.json"
    bool_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": True,
                "username": "BoolSeller",
                "currency": "RUB",
                "categories": {"Keys": {"reviews": [], "candidate_lots": []}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="boolean"):
        import_seller_json(str(bool_file))

    # DB rollback cleans up newly created .gz snapshot
    with get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name) VALUES (999, 'Owner')")
        conn.execute("INSERT INTO lots (id, seller_id, is_active) VALUES (55555, 999, 1)")
        conn.commit()

    conflict_file = tmp_path / "conflict.json"
    conflict_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "102",
                "username": "Attacker",
                "currency": "RUB",
                "categories": {
                    "Keys": {
                        "candidate_lots": [
                            {"id": "55555", "section": "Keys", "text": "Hijack", "price": 100.0}
                        ],
                        "reviews": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Конфликт владельца"):
        import_seller_json(str(conflict_file))

    raw_dir = tmp_path / "data" / "raw" / "seller_snapshot_v2"
    assert not list(raw_dir.glob("*.gz"))


def test_json_importer_updates_reviews_count(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "revcount.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    f = tmp_path / "seller.json"
    f.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "707",
                "username": "RevSeller",
                "currency": "RUB",
                "categories": {
                    "Keys": {
                        "reviews": [
                            {"price": 100.0, "rating": 5, "text": "ok", "date": "today"},
                            {"price": 200.0, "rating": 5, "text": "good", "date": "today"},
                        ],
                        "candidate_lots": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    import_seller_json(str(f))
    with get_db() as conn:
        row = conn.execute("SELECT reviews_count FROM sellers WHERE id=707").fetchone()
        assert row is not None
        assert row[0] == 2


def test_seller_summary_from_dict_null_username_and_bad_total_reviews():
    summary = SellerSummary.from_dict(
        {
            "seller_id": "55",
            "username": None,
            "total_reviews": "not-a-number",
            "categories": {"Keys": {"reviews": [{"price": 100.0}], "candidate_lots": []}},
        }
    )
    assert summary.username == "Unknown"
    assert summary.total_reviews == 1

    with pytest.raises(ValueError):
        SellerSummary.from_dict(["invalid"])  # type: ignore[arg-type]


def test_seller_summary_from_db_ignores_failed_snapshots_and_groups_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "dto.sqlite3"))
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name, rating, reviews_count) VALUES (801, 'Test', 5.0, 1)")
        # Good snapshot 10 with 1 review
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, seller_id, external_id, content_sha256, parser_status) "
            "VALUES (10, 'seller_snapshot_v2', 801, '801', 'sha10', 'success')"
        )
        conn.execute(
            "INSERT INTO reviews (raw_snapshot_id, review_index, seller_id, category_text, price_minor, rating) "
            "VALUES (10, 0, 801, 'Keys', 10000, 5)"
        )
        # Newer failed snapshot 11 with bogus review (must be ignored)
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, seller_id, external_id, content_sha256, parser_status) "
            "VALUES (11, 'reviews', 801, '801', 'sha11', 'failed')"
        )
        conn.execute(
            "INSERT INTO reviews (raw_snapshot_id, review_index, seller_id, category_text, price_minor, rating) "
            "VALUES (11, 0, 801, 'Keys', 999900, 5)"
        )
        # Newer empty pending snapshot 12 (must NOT shadow snapshot 10)
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, seller_id, external_id, content_sha256, parser_status) "
            "VALUES (12, 'seller_snapshot_v2', 801, '801', 'sha12', 'pending')"
        )
        # Profile snapshot 13 with both NULL and 'Unknown' sections
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, seller_id, external_id, content_sha256, parser_status) "
            "VALUES (13, 'profile', 801, '801', 'sha13', 'success')"
        )
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (1, 801)")
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (2, 801)")
        conn.execute(
            "INSERT INTO lot_snapshots (lot_id, seller_id, native_section_name, raw_snapshot_id) VALUES (1, 801, NULL, 13)"
        )
        conn.execute(
            "INSERT INTO lot_snapshots (lot_id, seller_id, native_section_name, raw_snapshot_id) VALUES (2, 801, 'Unknown', 13)"
        )
        conn.commit()

        summary = SellerSummary.from_db(conn, 801)
        assert summary is not None
        by_name = {c.name: c for c in summary.categories}
        assert by_name["Keys"].total_rub == 100.0
        assert by_name["Unknown"].lot_count == 2


def test_lot_filter_word_boundary_prevents_substring_false_matches():
    lots = [
        {"section": "Trust Accounts", "price": 100.0, "title": "Trust"},
        {"section": "Rust Аккаунты", "price": 100.0, "title": "Rust"},
    ]
    filtered = match_and_filter_lots(lots, {"Rust": [{"price": 100.0, "date": "today"}]})
    matched_titles = [lot["title"] for lot in filtered["Rust"]["candidate_lots"]]
    assert matched_titles == ["Rust"]


def test_json_importer_allows_empty_categories_and_enforces_collected_at_freshness(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "freshness.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    empty_file = tmp_path / "empty_seller.json"
    empty_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "321",
                "username": "NewSeller",
                "currency": "RUB",
                "total_reviews": 0,
                "collected_at": "2026-05-10T12:00:00+00:00",
                "categories": {},
            }
        ),
        encoding="utf-8",
    )
    snap_new = import_seller_json(str(empty_file))
    assert snap_new > 0

    older_file = tmp_path / "older_seller.json"
    older_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "321",
                "username": "OldName",
                "currency": "RUB",
                "collected_at": "2026-05-01T12:00:00+00:00",
                "categories": {
                    "Steam": {
                        "reviews": [{"price": 250.0, "rating": 5, "text": "old", "date": "May 1"}],
                        "candidate_lots": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    import_seller_json(str(older_file))

    with get_db() as conn:
        row = conn.execute("SELECT name, reviews_count, last_seen_at FROM sellers WHERE id=321").fetchone()
        assert row is not None
        assert row["name"] == "NewSeller"
        assert row["reviews_count"] == 0
        assert row["last_seen_at"] == "2026-05-10T12:00:00+00:00"

    newer_file = tmp_path / "newer_seller.json"
    newer_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "321",
                "username": "NewestName",
                "currency": "RUB",
                "collected_at": "2026-05-12T12:00:00+00:00",
                "categories": {
                    "Steam": {
                        "reviews": [{"price": 300.0, "rating": 5, "text": "new", "date": "May 12"}],
                        "candidate_lots": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    import_seller_json(str(newer_file))

    with get_db() as conn:
        row = conn.execute("SELECT name, reviews_count, last_seen_at FROM sellers WHERE id=321").fetchone()
        assert row is not None
        assert row["name"] == "NewestName"
        assert row["reviews_count"] == 1
        assert row["last_seen_at"] == "2026-05-12T12:00:00+00:00"


def test_seller_summary_from_db_orders_snapshots_by_collected_at_desc(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "order.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    newer_file = tmp_path / "snap_newer.json"
    newer_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "654",
                "username": "OrderedSeller",
                "currency": "RUB",
                "collected_at": "2026-06-15T10:00:00+00:00",
                "categories": {
                    "Steam": {
                        "reviews": [{"price": 400.0, "rating": 5, "text": "fresh", "date": "today"}],
                        "candidate_lots": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    older_file = tmp_path / "snap_older.json"
    older_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "654",
                "username": "OrderedSeller",
                "currency": "RUB",
                "collected_at": "2026-06-01T10:00:00+00:00",
                "categories": {
                    "Valorant": {
                        "reviews": [{"price": 900.0, "rating": 5, "text": "stale", "date": "earlier"}],
                        "candidate_lots": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Import newer first, then older (older gets higher raw_snapshots.id)
    import_seller_json(str(newer_file))
    import_seller_json(str(older_file))

    with get_db() as conn:
        summary = SellerSummary.from_db(conn, 654)
        assert summary is not None
        assert [c.name for c in summary.categories] == ["Steam"]
        assert summary.categories[0].total_rub == 400.0
