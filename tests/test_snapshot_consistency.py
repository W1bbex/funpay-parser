"""An empty successful snapshot must replace, rather than merge with, history."""

import json

import pytest

from funpay_analytics.harvest.json_importer import import_seller_json
from funpay_analytics.models import SellerSummary
from funpay_analytics.storage.db import get_db, init_db


def import_snapshot(tmp_path, name, *, reviews, lots):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({
        "schema_version": 2, "seller_id": 777, "username": "Seller", "currency": "RUB",
        "categories": {"Steam": {"reviews": reviews, "candidate_lots": lots}},
    }), encoding="utf-8")
    return import_seller_json(path)


@pytest.mark.parametrize("empty_reviews", [False, True])
def test_latest_successful_json_keeps_empty_candidate_result(tmp_path, empty_reviews):
    init_db()
    review = {"price": 100, "rating": 5, "text": "First", "date": "yesterday"}
    lot = {"id": 101, "section": "Steam", "text": "Lot", "price": 100}
    import_snapshot(tmp_path, "before", reviews=[review], lots=[lot])
    after_reviews = [] if empty_reviews else [{**review, "price": 200, "date": "today"}]
    import_snapshot(tmp_path, "after", reviews=after_reviews, lots=[])
    with get_db() as conn:
        summary = SellerSummary.from_db(conn, 777)
    assert summary is not None
    assert sum(c.lot_count for c in summary.categories) == 0
    assert sum(c.review_count for c in summary.categories) == len(after_reviews)
    assert sum(c.total_rub for c in summary.categories) == (0 if empty_reviews else 200)


def test_empty_json_does_not_borrow_profile_lots(tmp_path):
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name) VALUES (777, 'Seller')")
        conn.execute("INSERT INTO raw_snapshots (id, source_type, seller_id, parser_status) VALUES (1, 'profile', 777, 'success')")
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (101, 777)")
        conn.execute("INSERT INTO lot_snapshots (lot_id, seller_id, native_section_name, raw_snapshot_id) VALUES (101, 777, 'Steam', 1)")
        conn.commit()
    import_snapshot(tmp_path, "empty", reviews=[], lots=[])
    with get_db() as conn:
        summary = SellerSummary.from_db(conn, 777)
    assert summary is not None
    assert summary.categories == []


def test_failed_json_does_not_replace_successful_snapshot(tmp_path):
    init_db()
    import_snapshot(tmp_path, "valid", reviews=[{"price": 100, "rating": 5, "text": "Good", "date": "today"}], lots=[])
    with get_db() as conn:
        conn.execute("INSERT INTO raw_snapshots (source_type, seller_id, parser_status) VALUES ('seller_snapshot_v2', 777, 'failed')")
        conn.commit()
        summary = SellerSummary.from_db(conn, 777)
    assert summary is not None
    assert summary.categories[0].total_rub == 100


def test_empty_latest_profile_replaces_historical_profile_lots():
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name) VALUES (777, 'Seller')")
        conn.execute("INSERT INTO raw_snapshots (id, source_type, seller_id, parser_status) VALUES (1, 'profile', 777, 'success')")
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (101, 777)")
        conn.execute("INSERT INTO lot_snapshots (lot_id, seller_id, native_section_name, raw_snapshot_id) VALUES (101, 777, 'Steam', 1)")
        conn.execute("INSERT INTO raw_snapshots (id, source_type, seller_id, parser_status) VALUES (2, 'profile', 777, 'success')")
        conn.commit()
        summary = SellerSummary.from_db(conn, 777)
    assert summary is not None
    assert summary.categories == []



def test_reimport_undated_json_keeps_first_collection_time(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from funpay_analytics.harvest import json_importer

    moments = iter(datetime(2025, 1, n, tzinfo=timezone.utc) for n in (1, 2, 3))

    class ImportClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(moments)

    init_db()
    monkeypatch.setattr(json_importer, "datetime", ImportClock)
    a = {"price": 100, "rating": 5, "text": "A", "date": "today"}
    first_id = import_snapshot(tmp_path, "first", reviews=[a], lots=[])
    import_snapshot(tmp_path, "second", reviews=[{**a, "price": 200}], lots=[])
    assert import_seller_json(tmp_path / "first.json") == first_id
    with get_db() as conn:
        summary = SellerSummary.from_db(conn, 777)
        times = conn.execute(
            "SELECT json_extract(metadata_json, '$.collected_at') FROM raw_snapshots ORDER BY id"
        ).fetchall()
    assert summary is not None
    assert summary.categories[0].total_rub == 200
    assert [row[0] for row in times] == ["2025-01-01T00:00:00+00:00", "2025-01-02T00:00:00+00:00"]


def test_snapshot_order_preserves_microseconds_across_offsets(tmp_path):
    init_db()
    for name, price, stamp in [
        ("Newest", 200, "2025-01-01T03:00:00.123400+03:00"),
        ("Older", 100, "2025-01-01T00:00:00.123100Z"),
    ]:
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({
            "seller_id": 777, "username": name, "currency": "RUB", "collected_at": stamp,
            "categories": {"Steam": {"reviews": [{"price": price, "rating": 5, "text": name, "date": "today"}]}},
        }), encoding="utf-8")
        import_seller_json(path)

    with get_db() as conn:
        summary = SellerSummary.from_db(conn, 777)
    assert summary is not None
    assert summary.username == "Newest"
    assert summary.categories[0].total_rub == 200


def test_newer_html_profile_keeps_candidates_from_review_snapshot(tmp_path):
    init_db()
    lot = {"id": 101, "section": "Steam", "text": "Matched", "price": 100}
    review = {"price": 100, "rating": 5, "text": "Review", "date": "today"}
    import_snapshot(tmp_path, "matched", reviews=[review], lots=[lot])
    with get_db() as conn:
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, seller_id, parser_status, fetched_at_utc) "
            "VALUES (99, 'profile', 777, 'success', '9999-01-01T00:00:00Z')"
        )
        conn.execute("INSERT INTO lots (id, seller_id) VALUES (102, 777)")
        conn.execute(
            "INSERT INTO lot_snapshots (lot_id, seller_id, native_section_name, raw_snapshot_id) "
            "VALUES (102, 777, 'Assortment', 99)"
        )
        summary = SellerSummary.from_db(conn, 777)
    assert summary is not None
    assert [(c.name, c.lot_count) for c in summary.categories] == [("Steam", 1)]
    assert summary.profile_lot_counts == {"Assortment": 1}


def test_json_and_sqlite_sum_the_same_rounded_review_prices(tmp_path):
    init_db()
    review = {"price": 1.005, "rating": 5, "text": "Review", "date": "today"}
    import_snapshot(tmp_path, "money", reviews=[review, review], lots=[])
    direct = SellerSummary.from_dict(json.loads((tmp_path / "money.json").read_text(encoding="utf-8")))
    with get_db() as conn:
        imported = SellerSummary.from_db(conn, 777)
    assert imported is not None
    assert direct.categories[0].total_rub == imported.categories[0].total_rub == 2.0


@pytest.mark.parametrize(
    ("raw_total", "expected_total"),
    [
        (0, 0),
        ("7", 1),
        (7, 7),
        (-1, 1),
        (True, 1),
        (None, 1),
    ],
)
def test_json_and_sqlite_agree_on_total_reviews_edge_cases(tmp_path, raw_total, expected_total):
    init_db()
    payload: dict[str, object] = {
        "schema_version": 2,
        "seller_id": 777,
        "username": "Seller",
        "currency": "RUB",
        "collected_at": "2026-01-01T00:00:00Z",
        "categories": {
            "Steam": {
                "reviews": [{"price": 100, "rating": 5, "text": "One", "date": "today"}],
                "candidate_lots": [],
            }
        },
    }
    if raw_total is not None:
        payload["total_reviews"] = raw_total

    path = tmp_path / "edge_total.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    import_seller_json(path)

    direct = SellerSummary.from_dict(payload)
    with get_db() as conn:
        imported = SellerSummary.from_db(conn, 777)

    assert imported is not None
    assert direct.total_reviews == expected_total
    assert imported.total_reviews == expected_total
