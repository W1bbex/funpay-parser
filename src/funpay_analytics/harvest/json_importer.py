import json
import math
from datetime import datetime, timezone

from funpay_analytics.core import logger, to_price_minor
from funpay_analytics.core.seller_report import normalize_report_status
from funpay_analytics.core.snapshot_time import parse_snapshot_time, snapshot_time_key
from funpay_analytics.models import CandidateLotDict
from funpay_analytics.storage.db import get_db
from funpay_analytics.storage.raw_lake import get_raw_snapshot_path, save_raw_snapshot_with_status

_to_price_minor = to_price_minor
_LOT_LOOKUP_CHUNK_SIZE = 500


def _has_db_snapshot_reference(source_type: str, content_sha256: str, *, db_opened: bool = False) -> bool:
    """Returns True if any committed raw_snapshots row references the given SHA-256."""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM raw_snapshots WHERE source_type = ? AND content_sha256 = ? LIMIT 1",
                (source_type, content_sha256),
            )
            return cursor.fetchone() is not None
    except Exception:
        return db_opened


def _parse_positive_int_id(val: object, field_name: str) -> int:
    """Strictly parses a positive integer ID, rejecting booleans and non-numeric values."""
    if isinstance(val, bool):
        raise ValueError(f"Некорректный {field_name}: boolean не допускается")
    if isinstance(val, int):
        parsed = val
    elif isinstance(val, str):
        cleaned = val.strip()
        if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
            raise ValueError(f"Некорректный {field_name}: {val}")
        parsed = int(cleaned)
    else:
        raise ValueError(f"Некорректный {field_name}: {val}")
    if parsed <= 0:
        raise ValueError(f"Некорректный {field_name}: {val}")
    return parsed


def import_seller_json(file_path):
    with open(file_path, 'rb') as f:
        file_bytes = f.read()

    data = json.loads(file_bytes.decode('utf-8'))

    if not isinstance(data, dict):
        raise ValueError("Ожидается JSON объект продавца (dict)")

    # 1. Валидация в памяти
    if "schema_version" in data and (isinstance(data["schema_version"], bool) or data["schema_version"] != 2):
        raise ValueError("Ожидается schema_version == 2")

    norm_status = normalize_report_status(data.get("status"))
    if norm_status in ("failed", "error"):
        raise ValueError(f"Неуспешный статус отчёта ({data.get('status')!r}) не может быть импортирован как снимок")

    raw_seller_id = data.get("seller_id")
    if raw_seller_id is None or raw_seller_id == "":
        raise ValueError("Отсутствует seller_id")
    seller_id = _parse_positive_int_id(raw_seller_id, "seller_id")

    username = data.get("username")
    if not isinstance(username, str) or not username.strip():
        raise ValueError("Отсутствует username")
    username = username.strip()

    raw_currency = data.get("currency")
    if not isinstance(raw_currency, str) or not raw_currency.strip():
        raise ValueError("Отсутствует currency")
    currency = raw_currency.strip().upper()
    if currency == "RUR":
        currency = "RUB"
    if currency != "RUB":
        raise ValueError(f"Неподдерживаемая валюта: {raw_currency} (ожидается RUB)")

    categories = data.get("categories")
    if categories is None or not isinstance(categories, dict):
        raise ValueError("Отсутствует или некорректен объект categories")

    raw_collected_at = data.get("collected_at")
    undated = raw_collected_at is None or (isinstance(raw_collected_at, str) and not raw_collected_at.strip())
    if isinstance(raw_collected_at, str) and not raw_collected_at.strip():
        pass
    if undated:
        collected_at = datetime.now(timezone.utc).isoformat()
    else:
        parsed_collected_dt = parse_snapshot_time(raw_collected_at)
        if parsed_collected_dt is None:
            raise ValueError(f"Некорректная дата collected_at: {raw_collected_at!r}")
        collected_at = parsed_collected_dt.isoformat()

    raw_rating = data.get("rating")
    seller_rating: float | None = None
    if raw_rating is not None:
        if isinstance(raw_rating, bool) or not isinstance(raw_rating, (int, float)):
            raise ValueError("Некорректный рейтинг продавца rating")
        seller_rating = float(raw_rating)
        if not math.isfinite(seller_rating) or seller_rating < 0 or seller_rating > 5:
            raise ValueError("Некорректное значение рейтинга продавца rating")

    # Валидация и сбор лотов
    # Один lot_id может прийти из разных категорий.
    # Нужно убедиться, что он идентичен (section, text, price, stock).
    parsed_lots: dict[int, CandidateLotDict] = {} # lot_id -> dict
    candidate_links = [] # list of (category_text, lot_id)

    parsed_reviews = []

    for cat_name, cat_data in categories.items():
        if not isinstance(cat_name, str) or not cat_name.strip():
            raise ValueError(f"Некорректное имя категории: {cat_name}")
        if not isinstance(cat_data, dict):
            raise ValueError(f"Некорректный формат категории {cat_name}: ожидается dict")

        raw_lots = cat_data.get("candidate_lots")
        if raw_lots is None:
            candidate_lots = []
        elif isinstance(raw_lots, list):
            candidate_lots = raw_lots
        else:
            raise ValueError(f"Поле candidate_lots в категории {cat_name} должно быть списком")

        for lot_idx, lot in enumerate(candidate_lots):
            if not isinstance(lot, dict):
                raise ValueError(f"Некорректный формат лота (ожидается dict) в {cat_name}[{lot_idx}]")
            raw_lot_id = lot.get("id")
            section = lot.get("section")
            title = lot.get("text")
            price_val = lot.get("price")
            stock_val = lot.get("stock") # Can be absent or None

            if raw_lot_id is None or title is None or price_val is None:
                raise ValueError(f"Некорректный формат лота в {cat_name}[{lot_idx}]")
            if not isinstance(title, str):
                raise ValueError(f"Некорректное название лота в {cat_name}[{lot_idx}]")
            if section is not None and not isinstance(section, str):
                raise ValueError(f"Некорректная секция лота в {cat_name}[{lot_idx}]")
            if stock_val is not None and (isinstance(stock_val, bool) or not isinstance(stock_val, int)):
                raise ValueError(f"Некорректный остаток лота stock в {cat_name}[{lot_idx}]")

            lot_id = _parse_positive_int_id(raw_lot_id, "ID лота")
            price_minor = _to_price_minor(price_val, expected_currency=currency)

            lot_dict: CandidateLotDict = {
                "id": lot_id,
                "section": section,
                "title": title,
                "price_minor": price_minor,
                "stock": stock_val,
            }

            if lot_id in parsed_lots:
                if parsed_lots[lot_id] != lot_dict:
                    raise ValueError(f"Конфликт данных для лота {lot_id} в разных категориях")
            else:
                parsed_lots[lot_id] = lot_dict

            candidate_links.append((cat_name, lot_id))

        raw_reviews = cat_data.get("reviews")
        if raw_reviews is None:
            reviews = []
        elif isinstance(raw_reviews, list):
            reviews = raw_reviews
        else:
            raise ValueError(f"Поле reviews в категории {cat_name} должно быть списком")

        for rev_idx, review in enumerate(reviews):
            if not isinstance(review, dict):
                raise ValueError(f"Некорректный формат отзыва (ожидается dict) в {cat_name}[{rev_idx}]")
            price_val = review.get("price")
            rating = review.get("rating")
            text_content = review.get("text")
            date_text_raw = review.get("date")
            seller_reply = review.get("reply")
            raw_order_id = review.get("order_id")

            if price_val is None or text_content is None or date_text_raw is None:
                raise ValueError(f"Отсутствуют обязательные поля в отзыве {cat_name}[{rev_idx}]")
            if "rating" not in review:
                raise ValueError(f"Отсутствует поле rating в отзыве {cat_name}[{rev_idx}]")
            if rating is not None and (isinstance(rating, bool) or not isinstance(rating, int)):
                raise ValueError(f"Некорректный рейтинг отзыва в {cat_name}[{rev_idx}]")
            if not isinstance(text_content, str) or not isinstance(date_text_raw, str):
                raise ValueError(f"Некорректные текстовые поля отзыва в {cat_name}[{rev_idx}]")
            if seller_reply is not None and not isinstance(seller_reply, str):
                raise ValueError(f"Некорректный ответ продавца в отзыве {cat_name}[{rev_idx}]")
            order_id: str | None = None
            if raw_order_id is not None:
                if not isinstance(raw_order_id, str):
                    raise ValueError(f"Некорректный order_id в отзыве {cat_name}[{rev_idx}]")
                order_id = raw_order_id.strip() or None

            price_minor = _to_price_minor(price_val, expected_currency=currency)

            parsed_reviews.append({
                "rating": rating,
                "text_content": text_content,
                "seller_reply": seller_reply,
                "date_text_raw": date_text_raw,
                "category_text": cat_name,
                "price_minor": price_minor,
                "order_id": order_id,
            })

    is_partial = bool(data.get("pagination_truncated") or norm_status == "partial")
    truncated_by_limit = bool(data.get("truncated_by_limit") or norm_status == "limited")
    raw_max_reviews = data.get("max_reviews")
    max_reviews = raw_max_reviews if (type(raw_max_reviews) is int and raw_max_reviews >= 0) else None
    is_complete = not is_partial and not truncated_by_limit
    parser_status = "partial" if is_partial else ("limited" if truncated_by_limit else "success")

    raw_total_reviews = data.get("total_reviews")
    if isinstance(raw_total_reviews, int) and not isinstance(raw_total_reviews, bool) and raw_total_reviews >= 0:
        reviews_count = raw_total_reviews
    else:
        reviews_count = len(parsed_reviews)

    # Все валидации пройдены, теперь сохраняем на диск
    raw_snap_path = get_raw_snapshot_path('seller_snapshot_v2', file_bytes, 'json')
    content_sha256, compressed_path, raw_created_by_me = save_raw_snapshot_with_status(
        'seller_snapshot_v2', file_bytes, 'json'
    )

    db_opened = False
    try:
        meta_payload: dict[str, object] = {
            "currency": currency,
            "collected_at": collected_at,
            "is_complete": is_complete,
            "total_reviews": reviews_count,
        }
        if is_partial:
            meta_payload["is_partial"] = True
        if truncated_by_limit:
            meta_payload["truncated_by_limit"] = True
        if max_reviews is not None:
            meta_payload["max_reviews"] = max_reviews
        with get_db() as conn:
            db_opened = True
            try:
                cursor = conn.cursor()
                cursor.execute("BEGIN IMMEDIATE")
                conn.create_function("snapshot_time_key", 1, snapshot_time_key, deterministic=True)

                if undated:
                    previous = cursor.execute(
                        """
                        SELECT CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json, '$.collected_at') END,
                               fetched_at_utc, created_at_utc
                        FROM raw_snapshots
                        WHERE source_type='seller_snapshot_v2' AND external_id=? AND content_sha256=?
                        """,
                        (str(seller_id), content_sha256),
                    ).fetchone()
                    if previous is not None:
                        effective_time = next(
                            (dt for value in previous if (dt := parse_snapshot_time(value)) is not None),
                            None,
                        )
                        if effective_time is None:
                            raise ValueError("У существующего снимка отсутствует корректная дата")
                        collected_at = effective_time.isoformat()
                        meta_payload["collected_at"] = collected_at

                # Запись в raw_snapshots
                cursor.execute('''
                    INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, compressed_path, parser_status, parser_version, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
                    parser_status=excluded.parser_status,
                    compressed_path=excluded.compressed_path,
                    metadata_json=excluded.metadata_json
                ''', ('seller_snapshot_v2', str(seller_id), seller_id, content_sha256, compressed_path, parser_status, 'v2', json.dumps(meta_payload)))

                cursor.execute('''
                    SELECT id FROM raw_snapshots
                    WHERE source_type=? AND external_id=? AND content_sha256=?
                ''', ('seller_snapshot_v2', str(seller_id), content_sha256))
                snapshot_row = cursor.fetchone()
                if not snapshot_row:
                    raise Exception("Не удалось получить ID raw_snapshot")
                snapshot_id = snapshot_row[0]

                # Обновление продавца (только если снимок не старше текущего last_seen_at / профиля)
                this_key = snapshot_time_key(collected_at) or collected_at
                cursor.execute(
                    """
                    SELECT rs.id,
                           COALESCE(
                               snapshot_time_key(rs.fetched_at_utc),
                               snapshot_time_key(rs.created_at_utc)
                           ) AS time_k
                    FROM raw_snapshots rs
                    WHERE rs.seller_id = ? AND rs.source_type = 'profile' AND rs.parser_status = 'success'
                    ORDER BY time_k DESC, rs.id DESC
                    LIMIT 1
                    """,
                    (seller_id,),
                )
                latest_profile_row = cursor.fetchone()
                has_newer_profile = bool(
                    latest_profile_row is not None
                    and latest_profile_row[1] is not None
                    and str(latest_profile_row[1]) > this_key
                )

                cursor.execute("SELECT last_seen_at, reviews_count FROM sellers WHERE id=?", (seller_id,))
                existing_seller = cursor.fetchone()
                should_update_seller = True
                if existing_seller is None:
                    cursor.execute(
                        "INSERT INTO sellers (id, name, rating, reviews_count, last_seen_at) VALUES (?, ?, ?, ?, ?)",
                        (seller_id, username, seller_rating, reviews_count, collected_at),
                    )
                else:
                    existing_last_seen = existing_seller[0]
                    new_dt = parse_snapshot_time(collected_at)

                    if isinstance(existing_last_seen, str) and existing_last_seen.strip():
                        old_dt = parse_snapshot_time(existing_last_seen)
                        if new_dt is not None and old_dt is not None:
                            should_update_seller = new_dt >= old_dt
                        else:
                            should_update_seller = collected_at >= existing_last_seen.strip()

                    if should_update_seller:
                        latest_same_source = cursor.execute(
                            """
                            SELECT rs.id,
                                   COALESCE(
                                       snapshot_time_key(CASE WHEN json_valid(rs.metadata_json) THEN json_extract(rs.metadata_json, '$.collected_at') END),
                                       snapshot_time_key(rs.fetched_at_utc),
                                       snapshot_time_key(rs.created_at_utc)
                                   ) AS time_k
                            FROM raw_snapshots rs
                            WHERE rs.seller_id = ?
                              AND rs.source_type IN ('seller_snapshot_v2', 'profile')
                              AND rs.parser_status = 'success'
                            ORDER BY time_k DESC, rs.id DESC
                            LIMIT 1
                            """,
                            (seller_id,),
                        ).fetchone()
                        if latest_same_source is not None and latest_same_source[1] is not None:
                            if (str(latest_same_source[1]), int(latest_same_source[0])) > (this_key, int(snapshot_id)):
                                should_update_seller = False

                    if should_update_seller and has_newer_profile:
                        should_update_seller = False

                    if not is_complete:
                        has_complete_snapshot = (
                            cursor.execute(
                                """
                                SELECT 1 FROM raw_snapshots
                                WHERE seller_id = ?
                                  AND source_type IN ('seller_snapshot_v2', 'reviews', 'profile')
                                  AND parser_status = 'success'
                                LIMIT 1
                                """,
                                (seller_id,),
                            ).fetchone()
                            is not None
                        )
                        if has_complete_snapshot:
                            should_update_seller = False

                    # Permutation-invariant reviews_count derived from the top-ranked snapshot
                    top_rev_snap = cursor.execute(
                        """
                        SELECT CASE WHEN json_valid(rs.metadata_json) THEN json_extract(rs.metadata_json, '$.total_reviews') END,
                               (SELECT COUNT(*) FROM reviews r WHERE r.raw_snapshot_id = rs.id)
                        FROM raw_snapshots rs
                        WHERE rs.seller_id = ?
                          AND rs.source_type IN ('seller_snapshot_v2', 'reviews')
                          AND rs.parser_status IN ('success', 'partial', 'limited')
                        ORDER BY CASE
                                     WHEN rs.parser_status = 'success' THEN 2
                                     ELSE 0
                                 END DESC,
                                 COALESCE(
                                     snapshot_time_key(CASE WHEN json_valid(rs.metadata_json) THEN json_extract(rs.metadata_json, '$.collected_at') END),
                                     snapshot_time_key(rs.fetched_at_utc),
                                     snapshot_time_key(rs.created_at_utc)
                                 ) DESC,
                                 rs.id DESC
                        LIMIT 1
                        """,
                        (seller_id,),
                    ).fetchone()
                    next_reviews_count = existing_seller[1]
                    if top_rev_snap is not None and not has_newer_profile:
                        meta_total = top_rev_snap[0]
                        if type(meta_total) is int and meta_total >= 0:
                            next_reviews_count = meta_total
                        else:
                            next_reviews_count = int(top_rev_snap[1])

                    if should_update_seller:
                        cursor.execute(
                            "UPDATE sellers SET name=?, rating=COALESCE(?, rating), reviews_count=?, last_seen_at=? WHERE id=?",
                            (username, seller_rating, next_reviews_count, collected_at, seller_id),
                        )
                    elif next_reviews_count != existing_seller[1] and top_rev_snap is not None and not has_newer_profile:
                        cursor.execute(
                            "UPDATE sellers SET reviews_count=? WHERE id=?",
                            (next_reviews_count, seller_id),
                        )

                # Проверка владельцев лотов батчами и вставка уникальных лотов
                if parsed_lots:
                    lot_ids = list(parsed_lots.keys())
                    existing_owners: dict[int, object] = {}
                    for start in range(0, len(lot_ids), _LOT_LOOKUP_CHUNK_SIZE):
                        chunk = lot_ids[start : start + _LOT_LOOKUP_CHUNK_SIZE]
                        placeholders = ", ".join("?" for _ in chunk)
                        cursor.execute(
                            f"SELECT id, seller_id FROM lots WHERE id IN ({placeholders})",
                            chunk,
                        )
                        for row in cursor.fetchall():
                            existing_owners[row[0]] = row[1]

                    for lot_id in lot_ids:
                        existing_owner = existing_owners.get(lot_id)
                        if existing_owner is not None and str(existing_owner) != str(seller_id):
                            raise ValueError(
                                f"Конфликт владельца: лот {lot_id} уже принадлежит продавцу {existing_owner}"
                            )

                    if existing_seller is None or should_update_seller:
                        cursor.executemany(
                            '''
                            INSERT INTO lots (id, seller_id, is_active)
                            VALUES (?, ?, 1)
                            ON CONFLICT(id) DO UPDATE SET is_active=1, seller_id=excluded.seller_id
                            ''',
                            [(lot_id, seller_id) for lot_id in lot_ids],
                        )
                    else:
                        new_lot_default_active = 0 if (has_newer_profile or latest_profile_row is not None) else 1
                        cursor.executemany(
                            '''
                            INSERT INTO lots (id, seller_id, is_active)
                            VALUES (?, ?, ?)
                            ON CONFLICT(id) DO UPDATE SET seller_id=COALESCE(lots.seller_id, excluded.seller_id)
                            ''',
                            [(lot_id, seller_id, new_lot_default_active) for lot_id in lot_ids],
                        )

                    cursor.executemany(
                        '''
                        INSERT INTO lot_snapshots (
                            lot_id, seller_id, native_section_name,
                            title_raw, visible_price_minor, stock, snapshot_time_utc, raw_snapshot_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(raw_snapshot_id, lot_id) DO UPDATE SET
                        native_section_name=excluded.native_section_name,
                        title_raw=excluded.title_raw,
                        visible_price_minor=excluded.visible_price_minor,
                        stock=excluded.stock,
                        snapshot_time_utc=excluded.snapshot_time_utc
                        ''',
                        [
                            (
                                lot_id,
                                seller_id,
                                parsed_lots[lot_id]['section'],
                                parsed_lots[lot_id]['title'],
                                parsed_lots[lot_id]['price_minor'],
                                parsed_lots[lot_id]['stock'],
                                collected_at,
                                snapshot_id,
                            )
                            for lot_id in lot_ids
                        ],
                    )

                # Связи snapshot_candidate_lots
                if candidate_links:
                    cursor.executemany(
                        '''
                        INSERT INTO snapshot_candidate_lots (
                            raw_snapshot_id, category_text, lot_id
                        ) VALUES (?, ?, ?)
                        ON CONFLICT(raw_snapshot_id, category_text, lot_id) DO NOTHING
                        ''',
                        [(snapshot_id, cat_name, lot_id) for cat_name, lot_id in candidate_links],
                    )

                # Пакетная вставка отзывов
                if parsed_reviews:
                    cursor.executemany(
                        '''
                        INSERT INTO reviews (
                            raw_snapshot_id, review_index, seller_id,
                            rating, text_content, seller_reply, date_text_raw, category_text, price_minor, order_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(raw_snapshot_id, review_index) DO UPDATE SET
                        rating=excluded.rating, text_content=excluded.text_content,
                        seller_reply=excluded.seller_reply, date_text_raw=excluded.date_text_raw,
                        category_text=excluded.category_text, price_minor=excluded.price_minor,
                        order_id=excluded.order_id
                        ''',
                        [
                            (
                                snapshot_id,
                                index,
                                seller_id,
                                rev['rating'],
                                rev['text_content'],
                                rev['seller_reply'],
                                rev['date_text_raw'],
                                rev['category_text'],
                                rev['price_minor'],
                                rev['order_id'],
                            )
                            for index, rev in enumerate(parsed_reviews)
                        ],
                    )

                conn.commit()
                return snapshot_id
            except Exception:
                conn.rollback()
                raise
    except Exception:
        if (
            raw_created_by_me
            and raw_snap_path.exists()
            and not _has_db_snapshot_reference("seller_snapshot_v2", content_sha256, db_opened=db_opened)
        ):
            try:
                raw_snap_path.unlink()
            except OSError as unlink_err:
                logger.warning(f"Не удалось удалить осиротевший raw-снимок {raw_snap_path}: {unlink_err}")
        raise
