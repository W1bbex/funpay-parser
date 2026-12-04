import json
from datetime import datetime, timezone

from funpay_analytics.core import to_price_minor
from funpay_analytics.models import CandidateLotDict
from funpay_analytics.storage.db import get_db
from funpay_analytics.storage.raw_lake import get_raw_snapshot_path, save_raw_snapshot

_to_price_minor = to_price_minor


def _parse_iso_datetime(val: object) -> datetime | None:
    """Parses an ISO-8601 timestamp into an aware UTC datetime when possible."""
    if not isinstance(val, str):
        return None
    text = val.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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
    if not isinstance(raw_collected_at, str) or not raw_collected_at.strip():
        collected_at = datetime.now(timezone.utc).isoformat()
    else:
        collected_at = raw_collected_at.strip()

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

        for lot in candidate_lots:
            if not isinstance(lot, dict):
                raise ValueError(f"Некорректный формат лота (ожидается dict): {lot}")
            raw_lot_id = lot.get("id")
            section = lot.get("section")
            title = lot.get("text")
            price_val = lot.get("price")
            stock_val = lot.get("stock") # Can be absent or None

            if raw_lot_id is None or title is None or price_val is None:
                raise ValueError(f"Некорректный формат лота: {lot}")
            if not isinstance(title, str):
                raise ValueError(f"Некорректное название лота: {lot}")
            if section is not None and not isinstance(section, str):
                raise ValueError(f"Некорректная секция лота: {lot}")
            if stock_val is not None and (isinstance(stock_val, bool) or not isinstance(stock_val, int)):
                raise ValueError(f"Некорректный остаток лота stock: {lot}")

            lot_id = _parse_positive_int_id(raw_lot_id, "ID лота")
            price_minor = _to_price_minor(price_val)

            lot_dict: CandidateLotDict = {
                "id": lot_id,
                "section": section,
                "title": title,
                "price_minor": price_minor,
                "stock": stock_val,
            }

            if lot_id in parsed_lots:
                if parsed_lots[lot_id] != lot_dict:
                    raise ValueError(f"Конфликт данных для лота {lot_id} в разных категориях: {parsed_lots[lot_id]} != {lot_dict}")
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

        for review in reviews:
            if not isinstance(review, dict):
                raise ValueError(f"Некорректный формат отзыва (ожидается dict): {review}")
            price_val = review.get("price")
            rating = review.get("rating")
            text_content = review.get("text")
            date_text_raw = review.get("date")
            seller_reply = review.get("reply")

            if price_val is None or text_content is None or date_text_raw is None:
                raise ValueError(f"Отсутствуют обязательные поля в отзыве: {review}")
            if "rating" not in review:
                raise ValueError(f"Отсутствует поле rating в отзыве: {review}")
            if rating is not None and (isinstance(rating, bool) or not isinstance(rating, int)):
                raise ValueError(f"Некорректный рейтинг отзыва: {review}")
            if not isinstance(text_content, str) or not isinstance(date_text_raw, str):
                raise ValueError(f"Некорректные текстовые поля отзыва: {review}")
            if seller_reply is not None and not isinstance(seller_reply, str):
                raise ValueError(f"Некорректный ответ продавца в отзыве: {review}")

            price_minor = _to_price_minor(price_val)

            parsed_reviews.append({
                "rating": rating,
                "text_content": text_content,
                "seller_reply": seller_reply,
                "date_text_raw": date_text_raw,
                "category_text": cat_name,
                "price_minor": price_minor
            })

    raw_total_reviews = data.get("total_reviews")
    if isinstance(raw_total_reviews, int) and not isinstance(raw_total_reviews, bool) and raw_total_reviews >= 0:
        reviews_count = raw_total_reviews
    else:
        reviews_count = len(parsed_reviews)

    # Все валидации пройдены, теперь сохраняем на диск
    raw_snap_path = get_raw_snapshot_path('seller_snapshot_v2', file_bytes, 'json')
    raw_existed_before = raw_snap_path.exists()
    content_sha256, compressed_path = save_raw_snapshot('seller_snapshot_v2', str(seller_id), file_bytes, 'json')

    with get_db() as conn:
        try:
            cursor = conn.cursor()

            # Запись в raw_snapshots
            metadata = json.dumps({"currency": currency, "collected_at": collected_at})
            cursor.execute('''
                INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, compressed_path, parser_status, parser_version, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
                parser_status='success', compressed_path=excluded.compressed_path
            ''', ('seller_snapshot_v2', str(seller_id), seller_id, content_sha256, compressed_path, 'success', 'v2', metadata))

            cursor.execute('''
                SELECT id FROM raw_snapshots
                WHERE source_type=? AND external_id=? AND content_sha256=?
            ''', ('seller_snapshot_v2', str(seller_id), content_sha256))
            snapshot_row = cursor.fetchone()
            if not snapshot_row:
                raise Exception("Не удалось получить ID raw_snapshot")
            snapshot_id = snapshot_row[0]

            # Обновление продавца (только если снимок не старше текущего last_seen_at)
            cursor.execute("SELECT last_seen_at FROM sellers WHERE id=?", (seller_id,))
            existing_seller = cursor.fetchone()
            if existing_seller is None:
                cursor.execute(
                    "INSERT INTO sellers (id, name, reviews_count, last_seen_at) VALUES (?, ?, ?, ?)",
                    (seller_id, username, reviews_count, collected_at),
                )
            else:
                existing_last_seen = existing_seller[0]
                should_update_seller = True
                if isinstance(existing_last_seen, str) and existing_last_seen.strip():
                    new_dt = _parse_iso_datetime(collected_at)
                    old_dt = _parse_iso_datetime(existing_last_seen)
                    if new_dt is not None and old_dt is not None:
                        should_update_seller = new_dt >= old_dt
                    else:
                        should_update_seller = collected_at >= existing_last_seen.strip()
                if should_update_seller:
                    cursor.execute(
                        "UPDATE sellers SET name=?, reviews_count=?, last_seen_at=? WHERE id=?",
                        (username, reviews_count, collected_at, seller_id),
                    )

            # Вставка лотов (уникальных)
            for lot_id, lot_data in parsed_lots.items():
                cursor.execute('SELECT seller_id FROM lots WHERE id=?', (lot_id,))
                existing_lot = cursor.fetchone()
                if existing_lot and existing_lot[0] is not None and str(existing_lot[0]) != str(seller_id):
                    raise ValueError(f"Конфликт владельца: лот {lot_id} уже принадлежит продавцу {existing_lot[0]}")

                cursor.execute('''
                    INSERT INTO lots (id, seller_id, is_active)
                    VALUES (?, ?, 1)
                    ON CONFLICT(id) DO UPDATE SET is_active=1, seller_id=excluded.seller_id
                ''', (lot_id, seller_id))

                cursor.execute('''
                    INSERT INTO lot_snapshots (
                        lot_id, seller_id, native_section_name,
                        title_raw, visible_price_minor, stock, raw_snapshot_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(raw_snapshot_id, lot_id) DO UPDATE SET
                    native_section_name=excluded.native_section_name,
                    title_raw=excluded.title_raw,
                    visible_price_minor=excluded.visible_price_minor,
                    stock=excluded.stock
                ''', (lot_id, seller_id, lot_data['section'], lot_data['title'], lot_data['price_minor'], lot_data['stock'], snapshot_id))

            # Связи snapshot_candidate_lots
            for cat_name, lot_id in candidate_links:
                cursor.execute('''
                    INSERT INTO snapshot_candidate_lots (
                        raw_snapshot_id, category_text, lot_id
                    ) VALUES (?, ?, ?)
                    ON CONFLICT(raw_snapshot_id, category_text, lot_id) DO NOTHING
                ''', (snapshot_id, cat_name, lot_id))

            # Вставка отзывов
            for index, rev in enumerate(parsed_reviews):
                cursor.execute('''
                    INSERT INTO reviews (
                        raw_snapshot_id, review_index, seller_id,
                        rating, text_content, seller_reply, date_text_raw, category_text, price_minor
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(raw_snapshot_id, review_index) DO UPDATE SET
                    rating=excluded.rating, text_content=excluded.text_content,
                    seller_reply=excluded.seller_reply, date_text_raw=excluded.date_text_raw,
                    category_text=excluded.category_text, price_minor=excluded.price_minor
                ''', (
                    snapshot_id, index, seller_id,
                    rev['rating'], rev['text_content'], rev['seller_reply'], rev['date_text_raw'], rev['category_text'], rev['price_minor']
                ))

            conn.commit()
            return snapshot_id

        except Exception as e:
            conn.rollback()
            if not raw_existed_before and raw_snap_path.exists():
                try:
                    raw_snap_path.unlink()
                except OSError:
                    pass
            raise e
