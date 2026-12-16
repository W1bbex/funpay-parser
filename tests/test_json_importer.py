import pytest
import os
import json
from funpay_analytics.storage.db import init_db, get_db
from funpay_analytics.harvest.json_importer import import_seller_json

@pytest.fixture(autouse=True)
def setup_test_env(tmp_path, monkeypatch):
    import funpay_analytics.storage.db as db_module

    # Изоляция SQLite и переменных окружения
    temp_db = str(tmp_path / "test_analytics.sqlite3")
    monkeypatch.setenv("FUNPAY_DB_PATH", temp_db)
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(db_module, "DB_PATH", temp_db)

    init_db()

    yield temp_db

def get_base_contract():
    return {
      "seller_id": "123456",
      "username": "IvanSeller",
      "currency": "RUB",
      "categories": {
        "Telegram": {
          "reviews": [
            {
              "price": 20.0,
              "rating": 5,
              "text": "Всё отлично",
              "reply": "Спасибо за покупку",
              "date": "В этом месяце"
            },
            {
              "price": 200.0,
              "rating": None,
              "text": "Получил",
              "reply": None,
              "date": "Месяц назад"
            }
          ],
          "candidate_lots": [
            {
              "id": "60019736",
              "section": "Каналы Telegram",
              "text": "Канал 2000 подписчиков",
              "price": 189.99,
              "stock": 10
            }
          ]
        },
        "Genshin": {
          "reviews": [
            {
              "price": 500.0,
              "rating": 4,
              "text": "Всё отлично",
              "reply": None,
              "date": "Год назад"
            }
          ],
          "candidate_lots": [
            {
              "id": "60019736",
              "section": "Каналы Telegram",
              "text": "Канал 2000 подписчиков",
              "price": 189.99,
              "stock": 10
            }
          ]
        }
      }
    }

def test_import_seller_json_full(tmp_path):
    contract_data = get_base_contract()
    test_file = tmp_path / "mock_new.json"
    test_file.write_text(json.dumps(contract_data), encoding='utf-8')

    snapshot_id = import_seller_json(str(test_file))
    assert snapshot_id is not None

    with get_db() as conn:
        cursor = conn.cursor()

        cursor.execute("SELECT id, name FROM sellers WHERE id=123456")
        seller = cursor.fetchone()
        assert seller['name'] == "IvanSeller"

        cursor.execute("SELECT metadata_json FROM raw_snapshots WHERE id=?", (snapshot_id,))
        meta = json.loads(cursor.fetchone()['metadata_json'])
        assert meta['currency'] == "RUB"

        cursor.execute("SELECT review_index, rating, text_content, seller_reply, category_text, price_minor FROM reviews WHERE raw_snapshot_id=? ORDER BY review_index", (snapshot_id,))
        reviews = cursor.fetchall()
        assert len(reviews) == 3

        ratings = [r['rating'] for r in reviews]
        assert None in ratings

        cursor.execute("SELECT id, is_active FROM lots WHERE seller_id=123456")
        lots = cursor.fetchall()
        assert len(lots) == 1
        assert lots[0]['id'] == 60019736
        assert lots[0]['is_active'] == 1

        cursor.execute("SELECT * FROM lot_snapshots WHERE raw_snapshot_id=?", (snapshot_id,))
        lot_snaps = cursor.fetchall()
        assert len(lot_snaps) == 1
        assert lot_snaps[0]['stock'] == 10
        assert lot_snaps[0]['visible_price_minor'] == 18999

        cursor.execute("SELECT category_text, lot_id FROM snapshot_candidate_lots WHERE raw_snapshot_id=? ORDER BY category_text", (snapshot_id,))
        links = cursor.fetchall()
        assert len(links) == 2
        categories = [l['category_text'] for l in links]
        assert "Telegram" in categories
        assert "Genshin" in categories

    snapshot_id_2 = import_seller_json(str(test_file))
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as c FROM lot_snapshots")
        assert cursor.fetchone()['c'] == 1

def test_import_missing_categories(tmp_path):
    contract_data = {
      "seller_id": "123",
      "username": "Ivan",
      "currency": "RUB"
    }
    test_file = tmp_path / "mock_bad.json"
    test_file.write_text(json.dumps(contract_data), encoding='utf-8')
    with pytest.raises(ValueError, match="Отсутствует или некорректен объект categories"):
        import_seller_json(str(test_file))

def test_import_missing_review_field_rolls_back(tmp_path):
    contract_data = get_base_contract()
    del contract_data["categories"]["Telegram"]["reviews"][0]["rating"]
    test_file = tmp_path / "mock_rollback.json"
    test_file.write_text(json.dumps(contract_data), encoding='utf-8')

    raw_dir = tmp_path / "data" / "raw" / "seller_snapshot_v2"
    initial_files = set(raw_dir.glob("*.gz")) if raw_dir.exists() else set()

    with pytest.raises(ValueError, match="Отсутствует поле rating"):
        import_seller_json(str(test_file))

    final_files = set(raw_dir.glob("*.gz")) if raw_dir.exists() else set()
    assert initial_files == final_files

    with get_db() as conn:
        for tbl in ("raw_snapshots", "sellers", "lots", "reviews"):
            cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            assert cnt == 0

def test_import_conflicting_lot_data(tmp_path):
    contract_data = get_base_contract()
    contract_data["categories"]["Genshin"]["candidate_lots"][0]["price"] = 999.99
    test_file = tmp_path / "mock_conflict.json"
    test_file.write_text(json.dumps(contract_data), encoding='utf-8')

    with pytest.raises(ValueError, match="Конфликт данных для лота"):
        import_seller_json(str(test_file))

def test_import_stock_null(tmp_path):
    contract_data = get_base_contract()
    contract_data["categories"]["Telegram"]["candidate_lots"][0]["stock"] = None
    contract_data["categories"]["Genshin"]["candidate_lots"][0]["stock"] = None
    test_file = tmp_path / "mock_stock_null.json"
    test_file.write_text(json.dumps(contract_data), encoding='utf-8')

    snap_id = import_seller_json(str(test_file))
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT stock FROM lot_snapshots WHERE raw_snapshot_id=?", (snap_id,))
        lot_snaps = cursor.fetchall()
        assert lot_snaps[0]['stock'] is None

def test_absent_candidate_not_deactivated(tmp_path):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO sellers (id, name) VALUES (123456, 'IvanSeller')")
        cursor.execute("INSERT INTO lots (id, seller_id, is_active) VALUES (999, 123456, 1)")
        conn.commit()

    contract_data = get_base_contract()
    test_file = tmp_path / "mock_no_deactivate.json"
    test_file.write_text(json.dumps(contract_data), encoding='utf-8')
    import_seller_json(str(test_file))

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT is_active FROM lots WHERE id=999")
        lot = cursor.fetchone()
        assert lot['is_active'] == 1

def test_lot_hijack_prevention(tmp_path):
    # Лот уже принадлежит продавцу 999
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO sellers (id, name) VALUES (999, 'AnotherSeller')")
        cursor.execute("INSERT INTO lots (id, seller_id, is_active) VALUES (60019736, 999, 1)")
        conn.commit()

    contract_data = get_base_contract()
    test_file = tmp_path / "mock_hijack.json"
    test_file.write_text(json.dumps(contract_data), encoding='utf-8')

    with pytest.raises(ValueError, match="уже принадлежит продавцу 999"):
        import_seller_json(str(test_file))

def test_migration_003_deduplication(tmp_path):
    from contextlib import closing
    import sqlite3
    db_path = str(tmp_path / "migr_test.sqlite3")
    with closing(sqlite3.connect(db_path)) as conn:
        cursor = conn.cursor()

        # Применяем 001 и 002
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        m001 = os.path.join(base_dir, 'src', 'funpay_analytics', 'storage', 'migrations', '001_initial.sql')
        m002 = os.path.join(base_dir, 'src', 'funpay_analytics', 'storage', 'migrations', '002_stage2.sql')
        m003 = os.path.join(base_dir, 'src', 'funpay_analytics', 'storage', 'migrations', '003_stage2_update.sql')

        with open(m001, encoding='utf-8') as f:
            cursor.executescript(f.read())
        with open(m002, encoding='utf-8') as f:
            cursor.executescript(f.read())

        # Вставляем зависимые данные
        cursor.execute("INSERT INTO raw_snapshots (id, source_type) VALUES (1, 'test')")
        cursor.execute("INSERT INTO sellers (id, name) VALUES (123, 'test')")
        cursor.execute("INSERT INTO lots (id, seller_id) VALUES (456, 123)")

        # Вставляем дубликаты в старую lot_snapshots
        cursor.execute('''INSERT INTO lot_snapshots (lot_id, seller_id, raw_snapshot_id) VALUES (456, 123, 1)''')
        cursor.execute('''INSERT INTO lot_snapshots (lot_id, seller_id, raw_snapshot_id) VALUES (456, 123, 1)''')
        conn.commit()

        cursor.execute("SELECT COUNT(*) FROM lot_snapshots")
        assert cursor.fetchone()[0] == 2

        # Применяем 003
        with open(m003, encoding='utf-8') as f:
            cursor.executescript(f.read())

        cursor.execute("SELECT COUNT(*) FROM lot_snapshots")
        assert cursor.fetchone()[0] == 1

        # Проверка констрейнта
        with pytest.raises(sqlite3.IntegrityError):
            cursor.execute('''INSERT INTO lot_snapshots (lot_id, seller_id, raw_snapshot_id) VALUES (456, 123, 1)''')


def test_import_cleans_new_gzip_on_pre_db_error_and_warns_on_unlink_oserror(tmp_path, monkeypatch):
    import sqlite3
    from pathlib import Path
    import funpay_analytics.harvest.json_importer as importer_mod
    from funpay_analytics.storage.raw_lake import get_raw_snapshot_path

    contract_data = get_base_contract()
    test_file = tmp_path / "pre_db_fail.json"
    raw_bytes = json.dumps(contract_data).encode("utf-8")
    test_file.write_bytes(raw_bytes)
    snap_path = get_raw_snapshot_path("seller_snapshot_v2", raw_bytes, "json")

    def failing_get_db():
        raise sqlite3.OperationalError("db unavailable before context")

    monkeypatch.setattr(importer_mod, "get_db", failing_get_db)

    with pytest.raises(sqlite3.OperationalError, match="db unavailable before context"):
        import_seller_json(str(test_file))
    assert not snap_path.exists()

    # If unlink fails with OSError, warning is logged and original exception still propagates
    warnings: list[str] = []
    monkeypatch.setattr(importer_mod.logger, "warning", lambda msg: warnings.append(str(msg)))

    orig_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self == snap_path:
            raise OSError("permission denied")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    with pytest.raises(sqlite3.OperationalError, match="db unavailable before context"):
        import_seller_json(str(test_file))
    assert len(warnings) == 1
    assert snap_path.exists()


def test_import_preserves_preexisting_gzip_on_error(tmp_path, monkeypatch):
    import sqlite3
    import funpay_analytics.harvest.json_importer as importer_mod
    from funpay_analytics.storage.raw_lake import get_raw_snapshot_path, save_raw_snapshot

    contract_data = get_base_contract()
    test_file = tmp_path / "existing_gz.json"
    raw_bytes = json.dumps(contract_data).encode("utf-8")
    test_file.write_bytes(raw_bytes)

    save_raw_snapshot("seller_snapshot_v2", raw_bytes, "json")
    snap_path = get_raw_snapshot_path("seller_snapshot_v2", raw_bytes, "json")
    assert snap_path.exists()
    original_bytes = snap_path.read_bytes()

    def failing_get_db():
        raise sqlite3.OperationalError("db open failed")

    monkeypatch.setattr(importer_mod, "get_db", failing_get_db)

    with pytest.raises(sqlite3.OperationalError, match="db open failed"):
        import_seller_json(str(test_file))

    assert snap_path.exists()
    assert snap_path.read_bytes() == original_bytes


def test_import_batch_reviews_and_chunked_lot_owner_lookups_over_500(tmp_path):
    lot_count = 650
    review_count = 550
    lots_payload = [
        {
            "id": str(10000 + i),
            "section": "Steam",
            "text": f"Lot #{i}",
            "price": 50.0 + (i % 10),
            "stock": i % 5,
        }
        for i in range(lot_count)
    ]
    reviews_payload = [
        {
            "price": 100.0 + i,
            "rating": 5 if i % 2 == 0 else None,
            "text": f"Review #{i}",
            "reply": f"Reply #{i}" if i % 3 == 0 else None,
            "date": "Сегодня",
        }
        for i in range(review_count)
    ]
    contract_data = {
        "schema_version": 2,
        "seller_id": "222222",
        "username": "BatchSeller",
        "currency": "RUB",
        "categories": {
            "Steam": {
                "candidate_lots": lots_payload,
                "reviews": reviews_payload,
            }
        },
    }
    batch_file = tmp_path / "batch_large.json"
    batch_file.write_text(json.dumps(contract_data), encoding="utf-8")

    snap_id = import_seller_json(str(batch_file))

    with get_db() as conn:
        cursor = conn.cursor()
        assert cursor.execute("SELECT COUNT(*) FROM lots WHERE seller_id=222222").fetchone()[0] == lot_count
        assert cursor.execute("SELECT COUNT(*) FROM lot_snapshots WHERE raw_snapshot_id=?", (snap_id,)).fetchone()[0] == lot_count
        assert cursor.execute("SELECT COUNT(*) FROM snapshot_candidate_lots WHERE raw_snapshot_id=?", (snap_id,)).fetchone()[0] == lot_count
        assert cursor.execute("SELECT COUNT(*) FROM reviews WHERE raw_snapshot_id=?", (snap_id,)).fetchone()[0] == review_count

    # Conflict on a lot in the second >500 chunk must still be detected and rolled back
    with get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name) VALUES (333333, 'OtherOwner')")
        conn.execute("INSERT INTO lots (id, seller_id, is_active) VALUES (20620, 333333, 1)")
        conn.commit()

    conflict_lots = [
        {"id": str(20000 + i), "section": "Steam", "text": f"Lot {i}", "price": 100.0}
        for i in range(650)
    ]
    conflict_file = tmp_path / "batch_conflict.json"
    conflict_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "444444",
                "username": "Hijacker",
                "currency": "RUB",
                "categories": {"Steam": {"candidate_lots": conflict_lots, "reviews": []}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Конфликт владельца: лот 20620 уже принадлежит продавцу 333333"):
        import_seller_json(str(conflict_file))


def test_json_importer_rejects_non_dict(tmp_path):
    report_file = tmp_path / "bad_report.json"
    report_file.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="Ожидается JSON объект продавца"):
        import_seller_json(str(report_file))


def test_json_importer_handles_currency_strings_and_missing_reply(tmp_path, monkeypatch):
    db_path = str(tmp_path / "importer_test.sqlite3")
    monkeypatch.setenv("FUNPAY_DB_PATH", db_path)
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    payload = {
        "schema_version": 2,
        "seller_id": "99901",
        "username": "SuperSeller",
        "currency": "RUB",
        "categories": {
            "Gems": {
                "candidate_lots": [
                    {"id": "111", "section": "Gems", "text": "100 Gems", "price": "150 ₽", "stock": 5}
                ],
                "reviews": [
                    {"rating": 5, "price": "150,00 ₽", "text": "Great!", "date": "10 мая"}
                ],
            }
        },
    }
    json_file = tmp_path / "seller.json"
    json_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    import_seller_json(str(json_file))

    with get_db() as conn:
        lot = conn.execute("SELECT id, seller_id, is_active FROM lots WHERE id=111").fetchone()
        assert lot[0] == 111
        assert lot[1] == 99901
        review = conn.execute("SELECT rating, price_minor, seller_reply FROM reviews WHERE seller_id=99901").fetchone()
        assert review[0] == 5
        assert review[1] == 15000
        assert review[2] is None


def test_json_importer_null_seller_id_conflict_avoidance(tmp_path, monkeypatch):
    db_path = str(tmp_path / "null_conflict.sqlite3")
    monkeypatch.setenv("FUNPAY_DB_PATH", db_path)
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / "data"))
    init_db()

    with get_db() as conn:
        conn.execute("INSERT INTO lots (id, seller_id, is_active) VALUES (222, NULL, 1)")
        conn.commit()

    payload = {
        "schema_version": 2,
        "seller_id": "88802",
        "username": "OwnerSeller",
        "currency": "RUB",
        "categories": {
            "Coins": {
                "candidate_lots": [
                    {"id": "222", "section": "Coins", "text": "Gold Coin", "price": 50.0}
                ],
                "reviews": [],
            }
        },
    }
    json_file = tmp_path / "seller_claim.json"
    json_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    import_seller_json(str(json_file))

    with get_db() as conn:
        lot = conn.execute("SELECT id, seller_id FROM lots WHERE id=222").fetchone()
        assert lot[1] == 88802


def test_json_importer_null_reviews_and_string_lot_id(tmp_path, monkeypatch):
    test_db = tmp_path / "test_json.sqlite3"
    monkeypatch.setenv("FUNPAY_DB_PATH", str(test_db))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path))
    init_db()

    payload = {
        "schema_version": 2,
        "seller_id": "777888",
        "username": "SellerNullTest",
        "currency": "RUB",
        "categories": {
            "Telegram": {
                "candidate_lots": [
                    {
                        "id": "100500",
                        "section": "Telegram",
                        "text": "Telegram Premium",
                        "price": "250,50 руб.",
                    }
                ],
                "reviews": None,
            }
        },
    }
    json_file = tmp_path / "seller_null.json"
    json_file.write_text(json.dumps(payload), encoding="utf-8")

    snapshot_id = import_seller_json(str(json_file))
    assert snapshot_id > 0

    with get_db() as conn:
        lot = conn.execute("SELECT id, seller_id FROM lots WHERE id=100500").fetchone()
        assert lot is not None
        assert lot["id"] == 100500
        assert lot["seller_id"] == 777888


def test_incomplete_json_preserves_full_snapshot_and_reviews_count(tmp_path):
    from funpay_analytics.models import SellerSummary

    full_payload = {
        "schema_version": 2,
        "seller_id": "505050",
        "username": "CompleteSeller",
        "currency": "RUB",
        "total_reviews": 10,
        "collected_at": "2026-12-01T10:00:00Z",
        "categories": {
            "Steam": {
                "reviews": [{"price": 300.0, "rating": 5, "text": "Full", "date": "вчера"}],
                "candidate_lots": [{"id": "7001", "section": "Steam", "text": "Full Lot", "price": 300.0}],
            }
        },
    }
    limited_payload = {
        "schema_version": 2,
        "seller_id": "505050",
        "username": "CompleteSeller",
        "currency": "RUB",
        "total_reviews": 2,
        "truncated_by_limit": True,
        "max_reviews": 2,
        "collected_at": "2026-12-02T10:00:00Z",
        "categories": {
            "Steam": {
                "reviews": [{"price": 50.0, "rating": 5, "text": "Sample", "date": "сегодня"}],
                "candidate_lots": [],
            }
        },
    }
    full_file = tmp_path / "full.json"
    limited_file = tmp_path / "limited.json"
    full_file.write_text(json.dumps(full_payload), encoding="utf-8")
    limited_file.write_text(json.dumps(limited_payload), encoding="utf-8")

    import_seller_json(str(full_file))
    limited_snap_id = import_seller_json(str(limited_file))

    with get_db() as conn:
        snap = conn.execute(
            "SELECT parser_status, metadata_json FROM raw_snapshots WHERE id = ?", (limited_snap_id,)
        ).fetchone()
        assert snap["parser_status"] == "limited"
        assert json.loads(snap["metadata_json"])["is_complete"] is False

        seller = conn.execute("SELECT reviews_count FROM sellers WHERE id = 505050").fetchone()
        assert seller["reviews_count"] == 10

        summary = SellerSummary.from_db(conn, 505050)
        assert summary is not None
        assert summary.is_complete is True
        assert summary.completeness_status == "complete"
        assert summary.total_reviews == 10
        assert summary.categories[0].total_rub == 300.0

    # Seller with only a partial snapshot returns it marked as incomplete
    partial_only = {
        "schema_version": 2,
        "seller_id": "606060",
        "username": "PartialOnly",
        "currency": "RUB",
        "status": "partial",
        "pagination_truncated": True,
        "total_reviews": 1,
        "collected_at": "2026-12-02T11:00:00Z",
        "categories": {
            "Keys": {"reviews": [{"price": 99.0, "rating": 5, "text": "Part", "date": "сегодня"}], "candidate_lots": []}
        },
    }
    partial_file = tmp_path / "partial_only.json"
    partial_file.write_text(json.dumps(partial_only), encoding="utf-8")
    import_seller_json(str(partial_file))

    with get_db() as conn:
        partial_summary = SellerSummary.from_db(conn, 606060)
        assert partial_summary is not None
        assert partial_summary.is_complete is False
        assert partial_summary.completeness_status == "partial"


def test_import_rejects_invalid_collected_at_and_normalizes_utc(tmp_path):
    from funpay_analytics.models import SellerSummary

    bad_payload = get_base_contract()
    bad_payload["collected_at"] = "zzz-invalid-timestamp"
    bad_file = tmp_path / "bad_date.json"
    bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")

    with pytest.raises(ValueError, match="collected_at"):
        import_seller_json(str(bad_file))

    tz_payload = {
        "schema_version": 2,
        "seller_id": "707070",
        "username": "TzSeller",
        "currency": "RUB",
        "collected_at": "2026-12-05T15:00:00+03:00",
        "categories": {
            "Steam": {"reviews": [{"price": 250.0, "rating": 5, "text": "UTC", "date": "сегодня"}], "candidate_lots": []}
        },
    }
    tz_file = tmp_path / "tz.json"
    tz_file.write_text(json.dumps(tz_payload), encoding="utf-8")
    snap_id = import_seller_json(str(tz_file))

    with get_db() as conn:
        meta = json.loads(
            conn.execute("SELECT metadata_json FROM raw_snapshots WHERE id = ?", (snap_id,)).fetchone()[0]
        )
        assert meta["collected_at"] == "2026-12-05T12:00:00+00:00"

        # Legacy unparseable collected_at in metadata_json must not outrank valid ISO timestamp
        conn.execute(
            """
            INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, parser_status, metadata_json, fetched_at_utc, created_at_utc)
            VALUES ('seller_snapshot_v2', '707070', 707070, 'legacy_bad_date', 'success', ?, '2026-12-01 00:00:00', '2026-12-01 00:00:00')
            """,
            (json.dumps({"collected_at": "zzz-corrupt"}),),
        )
        bad_snap_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            """
            INSERT INTO reviews (raw_snapshot_id, review_index, seller_id, rating, text_content, category_text, price_minor)
            VALUES (?, 0, 707070, 5, 'Old', 'Steam', 1000)
            """,
            (bad_snap_id,),
        )
        conn.commit()
        summary = SellerSummary.from_db(conn, 707070)
        assert summary is not None
        assert summary.categories[0].total_rub == 250.0


def test_older_json_does_not_reactivate_inactive_lots(tmp_path):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO sellers (id, name, reviews_count, last_seen_at) VALUES (808080, 'NewerSeller', 5, '2026-12-05T12:00:00+00:00')"
        )
        conn.execute("INSERT INTO lots (id, seller_id, is_active) VALUES (60019736, 808080, 0)")
        conn.commit()

    old_payload = get_base_contract()
    old_payload["seller_id"] = "808080"
    old_payload["collected_at"] = "2026-12-01T12:00:00+00:00"
    old_file = tmp_path / "old.json"
    old_file.write_text(json.dumps(old_payload), encoding="utf-8")

    snap_id = import_seller_json(str(old_file))
    with get_db() as conn:
        lot_row = conn.execute("SELECT is_active FROM lots WHERE id = 60019736").fetchone()
        assert lot_row["is_active"] == 0
        link_cnt = conn.execute(
            "SELECT COUNT(*) FROM snapshot_candidate_lots WHERE raw_snapshot_id = ? AND lot_id = 60019736",
            (snap_id,),
        ).fetchone()[0]
        assert link_cnt > 0


def test_rollback_preserves_raw_gzip_when_committed_by_peer(tmp_path, monkeypatch):
    import hashlib
    import sqlite3
    import funpay_analytics.harvest.json_importer as importer_mod
    from funpay_analytics.storage.raw_lake import get_raw_snapshot_path

    payload = get_base_contract()
    payload["seller_id"] = "919191"
    raw_bytes = json.dumps(payload).encode("utf-8")
    test_file = tmp_path / "peer_race.json"
    test_file.write_bytes(raw_bytes)
    snap_path = get_raw_snapshot_path("seller_snapshot_v2", raw_bytes, "json")
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    # Simulate peer committing DB row for the same content_sha256 before our rollback cleanup runs
    with get_db() as conn:
        conn.execute(
            "INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, parser_status) VALUES ('seller_snapshot_v2', '919191', 919191, ?, 'success')",
            (sha256,),
        )
        conn.commit()

    monkeypatch.setattr(
        importer_mod,
        "save_raw_snapshot_with_status",
        lambda src, content, extension="json": (sha256, str(snap_path), True),
    )
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_bytes(b"committed-gzip")

    orig_get_db = importer_mod.get_db

    def fail_on_first_write():
        # First call inside import raises, subsequent check in _has_db_snapshot_reference uses real DB
        fail_on_first_write.calls += 1
        if fail_on_first_write.calls == 1:
            raise sqlite3.OperationalError("simulated tx failure")
        return orig_get_db()

    fail_on_first_write.calls = 0
    monkeypatch.setattr(importer_mod, "get_db", fail_on_first_write)

    with pytest.raises(sqlite3.OperationalError, match="simulated tx failure"):
        import_seller_json(str(test_file))

    assert snap_path.exists()
    assert importer_mod._has_db_snapshot_reference("seller_snapshot_v2", sha256, db_opened=True) is True


def test_two_incomplete_snapshots_without_complete_keep_total_consistent_with_breakdown(tmp_path):
    from funpay_analytics.models import SellerSummary

    snap1 = {
        "schema_version": 2,
        "seller_id": "818181",
        "username": "PartialSeller",
        "currency": "RUB",
        "status": "partial",
        "pagination_truncated": True,
        "total_reviews": 1,
        "collected_at": "2026-12-01T10:00:00Z",
        "categories": {
            "Keys": {"reviews": [{"price": 100.0, "rating": 5, "text": "r1", "date": "вчера"}], "candidate_lots": []}
        },
    }
    snap2 = {
        "schema_version": 2,
        "seller_id": "818181",
        "username": "PartialSeller",
        "currency": "RUB",
        "status": "partial",
        "pagination_truncated": True,
        "total_reviews": 2,
        "collected_at": "2026-12-02T10:00:00Z",
        "categories": {
            "Keys": {
                "reviews": [
                    {"price": 100.0, "rating": 5, "text": "r1", "date": "сегодня"},
                    {"price": 150.0, "rating": 5, "text": "r2", "date": "сегодня"},
                ],
                "candidate_lots": [],
            }
        },
    }
    f1 = tmp_path / "p1.json"
    f2 = tmp_path / "p2.json"
    f1.write_text(json.dumps(snap1), encoding="utf-8")
    f2.write_text(json.dumps(snap2), encoding="utf-8")

    import_seller_json(str(f1))
    import_seller_json(str(f2))

    with get_db() as conn:
        summary = SellerSummary.from_db(conn, 818181)

    assert summary is not None
    assert summary.is_complete is False
    assert summary.total_reviews == 2
    assert sum(c.review_count for c in summary.categories) == 2


@pytest.mark.parametrize("bad_price", ["10 EUR", "10 €", "15 USD", "$15", "€ 10 RUB"])
def test_import_seller_json_rejects_mismatched_currency_in_prices(tmp_path, bad_price):
    payload_review = get_base_contract()
    payload_review["seller_id"] = "828282"
    payload_review["categories"]["Telegram"]["reviews"][0]["price"] = bad_price
    f_rev = tmp_path / "bad_curr_rev.json"
    f_rev.write_text(json.dumps(payload_review), encoding="utf-8")

    with pytest.raises(ValueError, match="валют|Некорректная цена"):
        import_seller_json(str(f_rev))

    payload_lot = get_base_contract()
    payload_lot["seller_id"] = "828283"
    payload_lot["categories"]["Telegram"]["candidate_lots"][0]["price"] = bad_price
    payload_lot["categories"]["Genshin"]["candidate_lots"][0]["price"] = bad_price
    f_lot = tmp_path / "bad_curr_lot.json"
    f_lot.write_text(json.dumps(payload_lot), encoding="utf-8")

    with pytest.raises(ValueError, match="валют|Некорректная цена"):
        import_seller_json(str(f_lot))

    raw_dir = tmp_path / "data" / "raw" / "seller_snapshot_v2"
    assert not (list(raw_dir.glob("*.gz")) if raw_dir.exists() else [])
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sellers WHERE id IN (828282, 828283)").fetchone()[0] == 0


def test_json_importer_rejects_error_status_persists_meta_and_order_invariant_state(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch

    from funpay_analytics.harvest.profile_harvester import import_profile_from_file

    # 1. status="error" / "failed" rejected before saving raw archive
    err_payload = get_base_contract()
    err_payload["seller_id"] = "9501"
    err_payload["status"] = "error"
    err_file = tmp_path / "err_report.json"
    err_file.write_text(json.dumps(err_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="статус"):
        import_seller_json(str(err_file))

    # 2. rating, review order_id, and snapshot_time_utc saved; equal timestamp A->B->A keeps B
    a_payload = {
        "schema_version": 2,
        "seller_id": "9502",
        "username": "SellerA",
        "rating": 4.85,
        "currency": "RUB",
        "collected_at": "2026-02-01T10:00:00Z",
        "categories": {
            "Steam": {
                "reviews": [{"price": 100.0, "rating": 5, "text": "a", "date": "today", "order_id": "ORD9502"}],
                "candidate_lots": [{"id": "7001", "section": "Steam", "text": "LotA", "price": 100.0}],
            }
        },
    }
    b_payload = {
        **a_payload,
        "username": "SellerB",
        "categories": {
            "Steam": {
                "reviews": [{"price": 200.0, "rating": 5, "text": "b", "date": "today"}],
                "candidate_lots": [{"id": "7002", "section": "Steam", "text": "LotB", "price": 200.0}],
            }
        },
    }
    fa = tmp_path / "a.json"
    fb = tmp_path / "b.json"
    fa.write_text(json.dumps(a_payload), encoding="utf-8")
    fb.write_text(json.dumps(b_payload), encoding="utf-8")
    import_seller_json(str(fa))
    import_seller_json(str(fb))
    import_seller_json(str(fa))

    with get_db() as conn:
        seller = conn.execute("SELECT name, rating FROM sellers WHERE id=9502").fetchone()
        oid = conn.execute("SELECT order_id FROM reviews WHERE seller_id=9502 AND order_id IS NOT NULL").fetchone()
        lot_time = conn.execute("SELECT snapshot_time_utc FROM lot_snapshots WHERE lot_id=7001").fetchone()
        lot_a_active = conn.execute("SELECT is_active FROM lots WHERE id=7001").fetchone()[0]
    assert seller["name"] == "SellerB"
    assert seller["rating"] == 4.85
    assert oid[0] == "ORD9502"
    assert lot_time[0] == "2026-02-01T10:00:00+00:00"
    assert lot_a_active == 1

    # 3. Limited JSON does not block full HTML profile or change complete reviews_count under permutation
    lim_payload = {
        "schema_version": 2,
        "seller_id": "9503",
        "username": "Seller9503",
        "currency": "RUB",
        "truncated_by_limit": True,
        "total_reviews": 1,
        "collected_at": "2026-03-10T10:00:00Z",
        "categories": {},
    }
    full_payload = {
        "schema_version": 2,
        "seller_id": "9503",
        "username": "Seller9503",
        "currency": "RUB",
        "total_reviews": 5,
        "collected_at": "2026-03-01T10:00:00Z",
        "categories": {},
    }
    f_lim = tmp_path / "lim.json"
    f_full = tmp_path / "full.json"
    f_lim.write_text(json.dumps(lim_payload), encoding="utf-8")
    f_full.write_text(json.dumps(full_payload), encoding="utf-8")
    import_seller_json(str(f_lim))
    import_seller_json(str(f_full))

    prof_file = tmp_path / "prof9503.html"
    prof_file.write_text("<html><body></body></html>", encoding="utf-8")
    parsed_prof = SimpleNamespace(
        user_id=9503,
        username="Prof9503",
        status_text="Online",
        registration_date_text="Reg",
        rating=SimpleNamespace(stars=5.0, reviews_amount=5),
        offers={"offers": {1: [SimpleNamespace(id="8002", title="LiveLot", price=SimpleNamespace(value=100), raw_source=None, auto_delivery=False, disabled=False, amount=1)]}},
    )
    with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as mp:
        mp.return_value.parse.return_value = parsed_prof
        import_profile_from_file(str(prof_file), observed_at="2026-03-05T10:00:00Z")

    with get_db() as conn:
        rev_cnt = conn.execute("SELECT reviews_count FROM sellers WHERE id=9503").fetchone()[0]
        lot_active = conn.execute("SELECT is_active FROM lots WHERE id=8002").fetchone()[0]
    assert rev_cnt == 5
    assert lot_active == 1


@pytest.mark.parametrize("bad_status", ["cancelled", "aborted", "  ", 123, True])
def test_json_importer_rejects_unknown_status_and_preserves_complete_card(tmp_path, bad_status):
    from funpay_analytics.core.seller_report import report_completeness
    from funpay_analytics.models import SellerSummary

    good = get_base_contract()
    good["seller_id"] = "9601"
    good["collected_at"] = "2026-04-01T10:00:00Z"
    good_file = tmp_path / "good_9601.json"
    good_file.write_text(json.dumps(good), encoding="utf-8")
    import_seller_json(str(good_file))

    bad = {
        "schema_version": 2,
        "seller_id": "9601",
        "username": "BadStatus",
        "currency": "RUB",
        "status": bad_status,
        "collected_at": "2026-04-02T10:00:00Z",
        "categories": {},
    }
    bad_file = tmp_path / "bad_9601.json"
    bad_file.write_text(json.dumps(bad), encoding="utf-8")

    assert report_completeness(bad) == "failed"
    with pytest.raises(ValueError, match="статус"):
        import_seller_json(str(bad_file))

    with get_db() as conn:
        summary = SellerSummary.from_db(conn, 9601)
    assert summary is not None
    assert summary.is_complete is True
    assert summary.total_reviews == 3
    raw_files = list((tmp_path / "data" / "raw" / "seller_snapshot_v2").glob("*.gz"))
    assert len(raw_files) == 1


def test_partial_reimport_equal_timestamp_does_not_rollback_seller(tmp_path):
    from funpay_analytics.models import SellerSummary

    base_partial = {
        "schema_version": 2,
        "seller_id": "9602",
        "currency": "RUB",
        "status": "partial",
        "pagination_truncated": True,
        "collected_at": "2026-04-01T10:00:00Z",
        "categories": {
            "Keys": {"reviews": [{"price": 100.0, "rating": 5, "text": "p", "date": "today"}], "candidate_lots": []}
        },
    }
    fa = tmp_path / "pa.json"
    fb = tmp_path / "pb.json"
    fa.write_text(json.dumps({**base_partial, "username": "PartialA"}), encoding="utf-8")
    fb.write_text(json.dumps({**base_partial, "username": "PartialB"}), encoding="utf-8")

    import_seller_json(str(fa))
    import_seller_json(str(fb))
    import_seller_json(str(fa))

    with get_db() as conn:
        name = conn.execute("SELECT name FROM sellers WHERE id=9602").fetchone()[0]
        summary = SellerSummary.from_db(conn, 9602)
    assert name == "PartialB"
    assert summary is not None
    assert summary.username == "PartialB"
    assert summary.completeness_status == "partial"


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 0, 2)])
def test_seller_rating_invariant_under_import_order_when_newest_unrated(tmp_path, monkeypatch, order):
    db_path = tmp_path / f"rating_{''.join(map(str, order))}.sqlite3"
    data_dir = tmp_path / f"data_{''.join(map(str, order))}"
    monkeypatch.setenv("FUNPAY_DB_PATH", str(db_path))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(data_dir))
    init_db()

    snaps = [
        ("r1.json", {"username": "OldRated", "rating": 4.1, "collected_at": "2026-01-01T10:00:00Z"}),
        ("r2.json", {"username": "MidRated", "rating": 4.9, "collected_at": "2026-01-02T10:00:00Z"}),
        ("r3.json", {"username": "NewUnrated", "rating": None, "collected_at": "2026-01-03T10:00:00Z"}),
    ]
    paths = []
    for fname, overrides in snaps:
        payload = {
            "schema_version": 2,
            "seller_id": "9603",
            "currency": "RUB",
            "categories": {},
            **overrides,
        }
        p = tmp_path / f"{''.join(map(str, order))}_{fname}"
        p.write_text(json.dumps(payload), encoding="utf-8")
        paths.append(p)

    for idx in order:
        import_seller_json(str(paths[idx]))

    with get_db() as conn:
        row = conn.execute("SELECT name, rating FROM sellers WHERE id=9603").fetchone()
    assert row is not None
    assert row["name"] == "NewUnrated"
    assert row["rating"] == 4.9


@pytest.mark.parametrize("order", [("P", "A", "B"), ("P", "B", "A"), ("A", "B", "P")])
def test_lot_is_active_invariant_with_profile_and_json_permutations(tmp_path, monkeypatch, order):
    from types import SimpleNamespace
    from unittest.mock import patch

    from funpay_analytics.harvest.profile_harvester import import_profile_from_file

    tag = "".join(order)
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / f"lots_{tag}.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / f"lots_data_{tag}"))
    init_db()

    prof_file = tmp_path / f"p_{tag}.html"
    prof_file.write_text("<html><body></body></html>", encoding="utf-8")
    parsed_prof = SimpleNamespace(
        user_id=9604,
        username="Prof9604",
        status_text="Online",
        registration_date_text="Reg",
        rating=SimpleNamespace(stars=4.7, reviews_amount=5),
        offers={},
    )

    lot10 = {"id": "10", "section": "Steam", "text": "Lot 10", "price": 100.0}
    lot11 = {"id": "11", "section": "Steam", "text": "Lot 11", "price": 100.0}
    fa = tmp_path / f"a_{tag}.json"
    fb = tmp_path / f"b_{tag}.json"
    fa.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "9604",
                "username": "JsonA",
                "currency": "RUB",
                "collected_at": "2026-01-01T10:00:00Z",
                "categories": {"Steam": {"reviews": [], "candidate_lots": [lot10, lot11]}},
            }
        ),
        encoding="utf-8",
    )
    fb.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "9604",
                "username": "JsonB",
                "currency": "RUB",
                "collected_at": "2026-01-02T10:00:00Z",
                "categories": {"Steam": {"reviews": [], "candidate_lots": [lot10]}},
            }
        ),
        encoding="utf-8",
    )

    for step in order:
        if step == "P":
            with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as mp:
                mp.return_value.parse.return_value = parsed_prof
                import_profile_from_file(str(prof_file), observed_at="2025-12-31T10:00:00Z")
        elif step == "A":
            import_seller_json(str(fa))
        else:
            import_seller_json(str(fb))

    with get_db() as conn:
        active_map = {
            row["id"]: row["is_active"]
            for row in conn.execute("SELECT id, is_active FROM lots WHERE seller_id=9604")
        }
    assert active_map == {10: 1, 11: 1}


@pytest.mark.parametrize("order", [("A", "P", "B"), ("A", "B", "P"), ("P", "B", "A")])
def test_lot_is_active_invariant_when_profile_newer_than_candidate_absent(tmp_path, monkeypatch, order):
    from types import SimpleNamespace
    from unittest.mock import patch

    from funpay_analytics.harvest.profile_harvester import import_profile_from_file

    tag = "mid_" + "".join(order)
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / f"lots_{tag}.sqlite3"))
    monkeypatch.setenv("FUNPAY_DATA_DIR", str(tmp_path / f"lots_data_{tag}"))
    init_db()

    prof_file = tmp_path / f"p_{tag}.html"
    prof_file.write_text("<html><body></body></html>", encoding="utf-8")
    parsed_prof = SimpleNamespace(
        user_id=9605,
        username="Prof9605",
        status_text="Online",
        registration_date_text="Reg",
        rating=None,
        offers={
            "game": {
                1: [
                    SimpleNamespace(
                        id="10",
                        title="Lot 10",
                        price=SimpleNamespace(value=100),
                        raw_source=None,
                        auto_delivery=False,
                    )
                ]
            }
        },
    )

    lot10 = {"id": "10", "section": "Steam", "text": "Lot 10", "price": 100.0}
    lot11 = {"id": "11", "section": "Steam", "text": "Lot 11", "price": 100.0}
    fa = tmp_path / f"a_{tag}.json"
    fb = tmp_path / f"b_{tag}.json"
    fa.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "9605",
                "username": "JsonA",
                "currency": "RUB",
                "collected_at": "2026-01-01T10:00:00Z",
                "categories": {"Steam": {"reviews": [], "candidate_lots": [lot10, lot11]}},
            }
        ),
        encoding="utf-8",
    )
    fb.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "9605",
                "username": "JsonB",
                "currency": "RUB",
                "collected_at": "2026-01-03T10:00:00Z",
                "categories": {"Steam": {"reviews": [], "candidate_lots": [lot10]}},
            }
        ),
        encoding="utf-8",
    )

    for step in order:
        if step == "P":
            with patch("funpay_analytics.harvest.profile_harvester.ProfilePageParser") as mp:
                mp.return_value.parse.return_value = parsed_prof
                import_profile_from_file(str(prof_file), observed_at="2026-01-02T10:00:00Z")
        elif step == "A":
            import_seller_json(str(fa))
        else:
            import_seller_json(str(fb))

    with get_db() as conn:
        active_map = {
            row["id"]: row["is_active"]
            for row in conn.execute("SELECT id, is_active FROM lots WHERE seller_id=9605")
        }
    assert active_map == {10: 1, 11: 0}


def test_json_importer_separates_lot_snapshot_time_from_ingested_time(tmp_path):
    init_db()
    dump_path = tmp_path / "historical.json"
    dump_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "seller_id": "9606",
                "username": "HistSeller",
                "currency": "RUB",
                "collected_at": "2024-01-03T00:00:00Z",
                "categories": {
                    "Steam": {
                        "reviews": [],
                        "candidate_lots": [
                            {"id": "8001", "section": "Steam", "text": "Hist Lot", "price": 150.0}
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    import_seller_json(str(dump_path))

    with get_db() as conn:
        row = conn.execute(
            "SELECT snapshot_time_utc, ingested_at_utc FROM lot_snapshots WHERE lot_id=8001"
        ).fetchone()
    assert row is not None
    assert row["snapshot_time_utc"] == "2024-01-03T00:00:00+00:00"
    assert row["ingested_at_utc"] is not None
    assert row["ingested_at_utc"] != row["snapshot_time_utc"]


def test_reimport_prunes_legacy_duplicate_review_indices(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path
    from funpay_analytics.models import SellerSummary
    from funpay_analytics.storage import db

    full_migrations = Path(db.MIGRATIONS_DIR)
    pre_003_migrations = tmp_path / "pre_003_migrations"
    pre_003_migrations.mkdir()
    for migration in full_migrations.glob("00[12]_*.sql"):
        (pre_003_migrations / migration.name).write_bytes(migration.read_bytes())

    with monkeypatch.context() as staging:
        staging.setattr(db, "MIGRATIONS_DIR", str(pre_003_migrations))
        db.init_db()

    payload_bytes = json.dumps(
        {
            "schema_version": 2,
            "seller_id": 9607,
            "username": "DupSeller",
            "currency": "RUB",
            "collected_at": "2025-02-01T00:00:00Z",
            "total_reviews": 1,
            "categories": {
                "Steam": {
                    "reviews": [{"price": 100.0, "rating": 5, "text": "Single", "date": "today"}],
                    "candidate_lots": [],
                }
            },
        }
    ).encode("utf-8")
    json_path = tmp_path / "single.json"
    json_path.write_bytes(payload_bytes)
    sha256 = hashlib.sha256(payload_bytes).hexdigest()

    with db.get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name) VALUES (9607, 'DupSeller')")
        conn.execute(
            "INSERT INTO raw_snapshots (id, source_type, external_id, seller_id, content_sha256, parser_status) "
            "VALUES (1, 'seller_snapshot_v2', '9607', 9607, ?, 'success')",
            (sha256,),
        )
        conn.executemany(
            "INSERT INTO reviews (raw_snapshot_id, seller_id, rating, text_content, date_text_raw, category_text, price_minor) "
            "VALUES (1, 9607, 5, 'Single', 'today', 'Steam', 10000)",
            [(), ()],
        )
        conn.commit()

    db.init_db()
    import_seller_json(str(json_path))
    import_seller_json(str(json_path))

    with db.get_db() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM reviews WHERE raw_snapshot_id = 1").fetchone()[0]
        summary = SellerSummary.from_db(conn, 9607)
    assert cnt == 1
    assert summary is not None
    assert summary.total_reviews == 1
    assert len(summary.categories) == 1
    assert summary.categories[0].review_count == 1
    assert summary.categories[0].total_rub == 100.0


def test_concurrent_failed_import_does_not_delete_gzip_used_by_successful_peer(tmp_path):
    import gzip
    import os
    import subprocess
    import sys
    from pathlib import Path
    from funpay_analytics.storage.raw_lake import get_raw_snapshot_path

    init_db()
    json_path = tmp_path / "shared_snap.json"
    payload_bytes = json.dumps(
        {
            "schema_version": 2,
            "seller_id": 9608,
            "username": "RaceSeller",
            "currency": "RUB",
            "collected_at": "2025-03-01T00:00:00Z",
            "total_reviews": 1,
            "categories": {
                "Steam": {
                    "reviews": [{"price": 100.0, "rating": 5, "text": "ok", "date": "today"}],
                    "candidate_lots": [],
                }
            },
        }
    ).encode("utf-8")
    json_path.write_bytes(payload_bytes)
    expected_gz = get_raw_snapshot_path("seller_snapshot_v2", payload_bytes, "json")

    marker = tmp_path / "proc_a_entered_lock.flag"
    script = (
        "import sqlite3, sys\n"
        "from pathlib import Path\n"
        "import funpay_analytics.harvest.json_importer as imp_mod\n"
        "import funpay_analytics.storage.db as db_mod\n"
        "timeout = float(sys.argv[2])\n"
        "marker_arg = sys.argv[3]\n"
        "orig_conn = db_mod.get_connection\n"
        "def patched_conn(*, readonly=False):\n"
        "    conn = orig_conn(readonly=readonly)\n"
        "    conn.execute(f'PRAGMA busy_timeout = {int(timeout * 1000)}')\n"
        "    return conn\n"
        "db_mod.get_connection = patched_conn\n"
        "if marker_arg:\n"
        "    orig_save = imp_mod.save_raw_snapshot_with_status\n"
        "    def marked_save(source_type, content, extension='json'):\n"
        "        Path(marker_arg).write_text('1', encoding='utf-8')\n"
        "        return orig_save(source_type, content, extension=extension)\n"
        "    imp_mod.save_raw_snapshot_with_status = marked_save\n"
        "imp_mod.import_seller_json(sys.argv[1])\n"
    )

    env = os.environ.copy()
    repo_root = Path(__file__).resolve().parents[1]
    env["PYTHONPATH"] = f"{repo_root / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"

    import time

    with get_db() as holder_conn:
        holder_conn.execute("BEGIN IMMEDIATE")
        proc_a = subprocess.Popen(
            [sys.executable, "-c", script, str(json_path), "0.1", str(marker)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 10.0
        while not marker.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        proc_b = subprocess.Popen(
            [sys.executable, "-c", script, str(json_path), "10.0", ""],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        rc_a = proc_a.wait(timeout=15)
        assert rc_a != 0
        holder_conn.rollback()

    rc_b = proc_b.wait(timeout=15)
    out_b, err_b = proc_b.communicate()
    assert rc_b == 0, out_b + err_b
    assert expected_gz.exists()
    assert gzip.decompress(expected_gz.read_bytes()) == payload_bytes
    with get_db() as conn:
        row = conn.execute(
            "SELECT parser_status, compressed_path FROM raw_snapshots WHERE seller_id = 9608"
        ).fetchone()
    assert row is not None
    assert row["parser_status"] == "success"
