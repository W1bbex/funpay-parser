"""Behavioral regression tests for JSON import, DTO summaries, and lot filtering."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bs4 import BeautifulSoup

import funpay_analytics.storage.db as db_module
from funpay_analytics.harvest.json_importer import import_seller_json
from funpay_analytics.harvest.profile_harvester import import_profile_from_file, parse_profile
from funpay_analytics.models import SellerSummary
from funpay_analytics.parser.lot_filter import match_and_filter_lots
from funpay_analytics.storage.db import get_db, init_db
from parser import extract_profile_lots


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
        assert "Unknown" not in by_name
        assert summary.profile_lot_counts == {"Unknown": 2}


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


@patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser")
def test_profile_harvester_chips_regex(mock_parser):
    mock_parser.return_value.parse.return_value = MagicMock()
    html = """
    <div class="offer-list-title">
        <a href="https://funpay.com/chips/123/">Path of Exile Валюта</a>
    </div>
    """
    _, category_names = parse_profile(html)
    assert 123 in category_names
    assert category_names[123] == "Path of Exile Валюта"


def test_extract_profile_lots_and_matching():
    html = """
    <div class="mb20">
        <div class="offer">
            <div class="offer-list-title">Telegram Premium</div>
            <a class="tc-item" href="https://funpay.com/lots/offer?id=777123">
                <div class="tc-desc">Premium 1 Year</div>
                <div class="tc-price">1 000 ₽</div>
                <div class="tc-amount">10 шт.</div>
            </a>
        </div>
    </div>
    """
    soup = BeautifulSoup(html, "html.parser")
    lots = extract_profile_lots(soup, "12345")
    assert len(lots) == 1
    assert lots[0]["id"] == "777123"
    assert lots[0]["price"] == 1000.0
    assert lots[0]["stock"] == 10

    categories_reviews = {
        "Telegram": [{"price": 1000.0, "rating": 5, "text": "ok", "reply": None, "date": "1 мая"}]
    }
    categories = match_and_filter_lots(lots, categories_reviews)
    assert "Telegram" in categories
    assert len(categories["Telegram"]["candidate_lots"]) >= 1


def test_profile_harvester_data_s_prefers_tc_price_over_tc_amount(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_data_s.sqlite3")
    test_data = str(tmp_path / "test_data_s_dir")
    monkeypatch.setenv("FUNPAY_DB_PATH", test_db)
    monkeypatch.setenv("FUNPAY_DATA_DIR", test_data)
    monkeypatch.setattr(db_module, "DB_PATH", test_db)
    db_module.init_db()

    mock_profile = MagicMock()
    mock_profile.user_id = 771122
    mock_profile.username = "TestSeller"
    mock_profile.status_text = "Online"
    mock_profile.registration_date_text = "1 января 2024"
    mock_profile.rating = None

    mock_offer = MagicMock()
    mock_offer.id = "8888"
    mock_offer.title = "1000 Gold"
    mock_offer.price = MagicMock(value=0.5)
    mock_offer.raw_source = '<a class="tc-item"><div class="tc-amount" data-s="50000">50,000 шт.</div><div class="tc-price" data-s="0.5">0.50 ₽</div></a>'
    mock_offer.auto_delivery = False

    mock_profile.offers = {"chips": {777: [mock_offer]}}

    html_file = tmp_path / "profile_chips.html"
    html_file.write_text("<html><body></body></html>", encoding="utf-8")

    with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as mock_parser_cls:
        mock_parser = MagicMock()
        mock_parser.parse.return_value = mock_profile
        mock_parser_cls.return_value = mock_parser

        seller_id, count = import_profile_from_file(str(html_file))
        assert seller_id == 771122
        assert count == 1

    with db_module.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT data_s_decimal FROM lot_snapshots WHERE lot_id=8888")
        row = cursor.fetchone()
        assert row is not None
        assert row[0] == "0.5"


def test_match_and_filter_lots_special_chars_category_does_not_match_all():
    lots = [
        {"section": "Steam Keys", "price": 100.0, "title": "Game key"},
        {"section": "Discord Nitro", "price": 200.0, "title": "Nitro subscription"},
    ]
    categories_reviews = {
        "***": [{"price": 100.0, "date": "1 day ago"}],
    }

    filtered = match_and_filter_lots(lots, categories_reviews)
    assert "***" in filtered
    assert len(filtered["***"]["candidate_lots"]) == 0


def test_profile_harvester_conflict_owner_raises_error(tmp_path, monkeypatch):
    init_db()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO sellers (id, name) VALUES (111, 'Owner1')")
        cursor.execute("INSERT INTO sellers (id, name) VALUES (222, 'Owner2')")
        cursor.execute("INSERT INTO lots (id, seller_id, is_active) VALUES (77777, 111, 1)")
        conn.commit()

    html_file = tmp_path / "profile_conflict.html"
    html_file.write_text("<html><body><div class='offer-list-title'><a>Games</a></div></body></html>", encoding="utf-8")

    mock_offer = SimpleNamespace(
        id="77777",
        title="Conflict Item",
        price=SimpleNamespace(value=100),
        raw_source=None,
        auto_delivery=False,
    )
    mock_parsed = SimpleNamespace(
        user_id=222,  # Different seller attempting to claim lot 77777
        username="Owner2",
        status_text="Online",
        registration_date_text="Today",
        rating=None,
        offers={"game": {1: [mock_offer]}},
    )

    with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as mock_parser_cls:
        mock_parser_instance = mock_parser_cls.return_value
        mock_parser_instance.parse.return_value = mock_parsed

        with pytest.raises(ValueError, match="Конфликт владельца: лот 77777 уже принадлежит продавцу 111"):
            import_profile_from_file(str(html_file))


def test_profile_harvester_skips_stale_overwrite_and_batches_lots(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "harvester_batch.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    with get_db() as conn:
        conn.execute(
            "INSERT INTO sellers (id, name, reviews_count, last_seen_at) "
            "VALUES (333, 'NewerSeller', 42, '2026-12-08T12:00:00+00:00')"
        )
        conn.execute("INSERT INTO lots (id, seller_id, category_id, is_active) VALUES (90001, 333, '1', 0)")
        conn.execute("INSERT INTO lots (id, seller_id, category_id, is_active) VALUES (90002, 333, '1', 1)")
        conn.commit()

    html_file = tmp_path / "profile_stale.html"
    html_file.write_text("<html><body><div class='offer-list-title'><a href='/lots/1/'>Games</a></div></body></html>", encoding="utf-8")

    # 550 offers to exercise chunked owner lookup (>500) + stale snapshot protection
    offers = [
        SimpleNamespace(
            id=str(90001 + i),
            title=f"Lot {i}",
            price=SimpleNamespace(value=100 + i),
            raw_source=None,
            auto_delivery=False,
        )
        for i in range(550)
    ]
    # Omit 90002 from stale profile to ensure active lot is not deactivated
    offers = [o for o in offers if o.id != "90002"]
    mock_parsed = SimpleNamespace(
        user_id=333,
        username="OldName",
        status_text="Offline",
        registration_date_text="OldDate",
        rating=SimpleNamespace(stars=4.0, reviews_amount=5),
        offers={"game": {1: offers}},
    )

    with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as mock_parser_cls:
        mock_parser_cls.return_value.parse.return_value = mock_parsed
        sid, count = import_profile_from_file(str(html_file), observed_at="2026-12-01T12:00:00+00:00")

    assert sid == 333
    assert count == 549
    with get_db() as conn:
        seller = conn.execute("SELECT name, reviews_count FROM sellers WHERE id=333").fetchone()
        assert seller["name"] == "NewerSeller"
        assert seller["reviews_count"] == 42
        lot1 = conn.execute("SELECT is_active FROM lots WHERE id=90001").fetchone()
        lot2 = conn.execute("SELECT is_active FROM lots WHERE id=90002").fetchone()
        assert lot1["is_active"] == 0
        assert lot2["is_active"] == 1
        snap_cnt = conn.execute("SELECT COUNT(*) FROM lot_snapshots WHERE seller_id=333").fetchone()[0]
        assert snap_cnt == 549


def test_profile_harvester_old_new_old_sequence_uses_collection_time(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "sequence.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    old_file = tmp_path / "old_profile.html"
    new_file = tmp_path / "new_profile.html"
    old_file.write_text("<html><body>old</body></html>", encoding="utf-8")
    new_file.write_text("<html><body>new</body></html>", encoding="utf-8")

    # Set distinct collection mtimes: old=1000s, new=2000s
    os.utime(old_file, (1_700_000_000, 1_700_000_000))
    os.utime(new_file, (1_700_005_000, 1_700_005_000))

    old_parsed = SimpleNamespace(
        user_id=444,
        username="OldSeller",
        status_text="OldStatus",
        registration_date_text="Reg",
        rating=SimpleNamespace(stars=4.5, reviews_amount=10),
        offers={
            "game": {
                1: [
                    SimpleNamespace(
                        id="1001",
                        title="Old Lot",
                        price=SimpleNamespace(value=100),
                        raw_source=None,
                        auto_delivery=False,
                    )
                ]
            }
        },
    )
    new_parsed = SimpleNamespace(
        user_id=444,
        username="NewSeller",
        status_text="NewStatus",
        registration_date_text="Reg",
        rating=SimpleNamespace(stars=5.0, reviews_amount=25),
        offers={
            "game": {
                1: [
                    SimpleNamespace(
                        id="2002",
                        title="New Lot",
                        price=SimpleNamespace(value=200),
                        raw_source=None,
                        auto_delivery=True,
                    )
                ]
            }
        },
    )

    with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as mock_parser_cls:
        mock_parser_cls.return_value.parse.side_effect = [old_parsed, new_parsed, old_parsed]

        # 1. Import old -> 2. Import new -> 3. Re-import old (even after mtime refresh)
        import_profile_from_file(str(old_file))
        import_profile_from_file(str(new_file))
        os.utime(old_file, (1_700_010_000, 1_700_010_000))
        import_profile_from_file(str(old_file))

    with get_db() as conn:
        seller = conn.execute("SELECT name, status, reviews_count FROM sellers WHERE id=444").fetchone()
        assert seller["name"] == "NewSeller"
        assert seller["status"] == "NewStatus"
        assert seller["reviews_count"] == 25

        lot_old = conn.execute("SELECT is_active FROM lots WHERE id=1001").fetchone()
        lot_new = conn.execute("SELECT is_active FROM lots WHERE id=2002").fetchone()
        assert lot_old["is_active"] == 0
        assert lot_new["is_active"] == 1



def test_rejects_reimport_of_same_profile_with_different_observation_time(tmp_path):
    init_db()
    path = tmp_path / "profile.html"
    path.write_text("<html><body>Profile</body></html>", encoding="utf-8")
    profile = SimpleNamespace(
        user_id=444, username="Seller", status_text=None, registration_date_text=None,
        rating=None, offers={},
    )
    with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as parser:
        parser.return_value.parse.return_value = profile
        import_profile_from_file(str(path), observed_at="2025-01-02T00:00:00Z")
        with pytest.raises(ValueError, match="Снимок уже сохранён"):
            import_profile_from_file(str(path), observed_at="2025-01-01T00:00:00Z")

    with get_db() as conn:
        seen = conn.execute("SELECT last_seen_at FROM sellers WHERE id=444").fetchone()[0]
        observed = conn.execute("SELECT fetched_at_utc FROM raw_snapshots WHERE seller_id=444").fetchone()[0]
    assert observed == seen == "2025-01-02T00:00:00+00:00"


def test_profile_harvester_query_offer_id_spaces_disabled_stock_and_equal_ts(tmp_path, monkeypatch):
    from funpayparsers.parsers import ProfilePageParser

    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "harv_real.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    html = """<!DOCTYPE html>
    <html>
      <head><link rel="canonical" href="https://funpay.com/users/555/"></head>
      <body data-app-data='{"userId":0,"locale":"ru"}'>
        <header>
          <a class="dropdown-toggle menu-item-currencies">₽</a>
          <a class="dropdown-toggle menu-item-langs"><i class="menu-icon icon-lang-ru"></i></a>
        </header>
        <div class="profile-header">
          <h1 class="mb40"><span class="mr4">RealSeller</span></h1>
          <div class="avatar-photo" style="background-image: url(x)"></div>
          <div class="param-item"><div>Регистрация</div><div>1 января 2024<br>1 год</div></div>
          <span class="media-user-status">Онлайн</span>
        </div>
        <div class="mb20">
          <div class="offer">
            <div class="offer-list-title"><a href="https://funpay.com/lots/1/">Items</a></div>
            <a class="tc-item" href="https://funpay.com/lots/offer?id=10&lang=ru">
              <div class="tc-desc"><div class="tc-desc-text">Active Item</div></div>
              <div class="tc-amount">12</div>
              <div class="tc-price" data-s="100">100 ₽</div>
            </a>
            <a class="tc-item warning" href="https://funpay.com/lots/offer?id=11&lang=ru">
              <div class="tc-desc"><div class="tc-desc-text">Disabled Item</div></div>
              <div class="tc-price" data-s="50">50 ₽</div>
            </a>
          </div>
          <div class="offer">
            <div class="offer-list-title"><a href="https://funpay.com/chips/1/">Gold</a></div>
            <a class="tc-item" href="https://funpay.com/chips/offer?id=20">
              <div class="tc-price" data-s="10">10 ₽</div>
            </a>
          </div>
        </div>
      </body>
    </html>"""
    p_file = tmp_path / "real_prof.html"
    p_file.write_text(html, encoding="utf-8")

    # Verify real ProfilePageParser works end-to-end with extra ?lang=ru param, chips/1 vs lots/1, disabled, stock
    _ = ProfilePageParser(html)
    sid, cnt = import_profile_from_file(str(p_file), observed_at="2026-01-01T00:00:00Z")
    assert sid == 555
    assert cnt == 3

    with get_db() as conn:
        lots = {row["id"]: row["is_active"] for row in conn.execute("SELECT id, is_active FROM lots WHERE seller_id=555")}
        snaps = {
            row["lot_id"]: (row["native_section_name"], row["stock"], row["snapshot_time_utc"])
            for row in conn.execute("SELECT lot_id, native_section_name, stock, snapshot_time_utc FROM lot_snapshots WHERE seller_id=555")
        }
    assert lots == {10: 1, 11: 0, 20: 1}
    assert snaps[10] == ("Items", 12, "2026-01-01T00:00:00+00:00")
    assert snaps[20] == ("Gold", None, "2026-01-01T00:00:00+00:00")

    # Equal-timestamp reimport A -> B -> A must preserve B as current state
    p_b = tmp_path / "prof_b.html"
    p_b.write_text(html.replace("RealSeller", "SellerB").replace("id=10&lang=ru", "id=10").replace("100 ₽", "100 ₽"), encoding="utf-8")
    import_profile_from_file(str(p_b), observed_at="2026-01-01T00:00:00Z")
    import_profile_from_file(str(p_file))
    with get_db() as conn:
        name = conn.execute("SELECT name FROM sellers WHERE id=555").fetchone()[0]
    assert name == "SellerB"
