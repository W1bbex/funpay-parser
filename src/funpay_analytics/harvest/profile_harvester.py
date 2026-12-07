from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from bs4 import BeautifulSoup
from funpayparsers.parsers import ProfilePageParser
from funpay_analytics.storage.db import get_db
from funpay_analytics.storage.raw_lake import get_raw_snapshot_path, save_raw_snapshot_with_status

_DATA_S_PATTERNS = (
    re.compile(r'<div[^>]*class="[^"]*tc-price[^"]*"[^>]*data-s="([\d.]+)"'),
    re.compile(r'<div[^>]*data-s="([\d.]+)"[^>]*class="[^"]*tc-price[^"]*"'),
    re.compile(r'class="[^"]*tc-price[^"]*"[^>]*data-s="([\d.]+)"'),
    re.compile(r'data-s="([\d.]+)"[^>]*class="[^"]*tc-price[^"]*"'),
)


def _extract_data_s(raw_source: Any) -> str | None:
    if not raw_source:
        return None
    if hasattr(raw_source, "css_first"):
        price_node = raw_source.css_first(".tc-price")
        if price_node and "data-s" in price_node.attributes:
            val = price_node.attributes.get("data-s")
            if val is not None:
                return str(val)
    raw_source_str = str(raw_source)
    for pattern in _DATA_S_PATTERNS:
        match = pattern.search(raw_source_str)
        if match:
            return match.group(1)
    return None


def parse_profile(
    html_content: str,
    profile_data: Any = None,
) -> tuple[Any, dict[int, str]]:
    if profile_data is None:
        parser = ProfilePageParser(html_content)
        profile_data = parser.parse()

    soup = BeautifulSoup(html_content, 'html.parser')

    category_names: dict[int, str] = {}
    for c in soup.select('div.offer-list-title'):
        a_tag = c.find('a')
        if a_tag:
            href = a_tag.get('href')
            if isinstance(href, str):
                m = re.search(r'/(?:lots|chips)/(\d+)/', href)
                if m:
                    cat_id = int(m.group(1))
                    category_names[cat_id] = c.text.strip()

    return profile_data, category_names

def import_profile_from_file(file_path: str) -> tuple[Any, int]:
    with open(file_path, 'rb') as f:
        file_bytes = f.read()

    html_content = file_bytes.decode('utf-8', errors='replace')

    parser = ProfilePageParser(html_content)
    profile_data = parser.parse()
    seller_id = profile_data.user_id

    if not seller_id:
        raise ValueError("Не удалось определить ID продавца из HTML")

    raw_snap_path = get_raw_snapshot_path('profile', file_bytes, 'html')
    content_sha256, compressed_path, raw_created_by_me = save_raw_snapshot_with_status('profile', file_bytes, 'html')

    profile_data, category_names = parse_profile(html_content, profile_data=profile_data)

    with get_db() as conn:
        try:
            cursor = conn.cursor()

            cursor.execute('''
                INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, compressed_path, parser_status, parser_version)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
                parser_status='success', compressed_path=excluded.compressed_path
            ''', ('profile', str(seller_id), seller_id, content_sha256, compressed_path, 'success', 'v1'))

            cursor.execute('''
                SELECT id FROM raw_snapshots
                WHERE source_type=? AND external_id=? AND content_sha256=?
            ''', ('profile', str(seller_id), content_sha256))
            row = cursor.fetchone()
            if not row:
                raise RuntimeError(f"Не удалось получить ID сохраненного raw_snapshot для {seller_id}")
            snapshot_id = row[0]

            username = profile_data.username
            status = profile_data.status_text
            reg_date_text = profile_data.registration_date_text

            rating = profile_data.rating.stars if (profile_data.rating and profile_data.rating.stars is not None) else None
            reviews_count = profile_data.rating.reviews_amount if profile_data.rating else 0
            observed_at_utc = datetime.now(timezone.utc).isoformat()

            cursor.execute('''
                INSERT INTO sellers (id, name, status, registered_at, rating, reviews_count, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, status=excluded.status, registered_at=excluded.registered_at,
                rating=excluded.rating, reviews_count=excluded.reviews_count,
                last_seen_at=CASE
                    WHEN sellers.last_seen_at IS NULL OR sellers.last_seen_at < excluded.last_seen_at
                    THEN excluded.last_seen_at
                    ELSE sellers.last_seen_at
                END
            ''', (seller_id, username, status, reg_date_text, rating, reviews_count, observed_at_utc))

            cursor.execute('UPDATE lots SET is_active=0 WHERE seller_id=?', (seller_id,))

            inserted_lots = 0
            for _, categories in (profile_data.offers or {}).items():
                if not categories or not hasattr(categories, "items"):
                    continue
                for cat_id, offers_list in categories.items():
                    if not offers_list:
                        continue
                    native_section_name = category_names.get(cat_id, "Unknown")

                    for offer in offers_list:
                        if offer.id is None:
                            continue
                        try:
                            lot_id = int(offer.id)
                        except (ValueError, TypeError):
                            continue
                        title_raw = offer.title

                        visible_price_minor = None
                        if offer.price and offer.price.value is not None:
                            visible_price_minor = int((Decimal(str(offer.price.value)) * Decimal('100')).to_integral_value())

                        data_s_decimal = _extract_data_s(offer.raw_source)

                        cursor.execute("SELECT seller_id FROM lots WHERE id=?", (lot_id,))
                        existing_lot = cursor.fetchone()
                        if existing_lot and existing_lot[0] is not None and str(existing_lot[0]) != str(seller_id):
                            raise ValueError(f"Конфликт владельца: лот {lot_id} уже принадлежит продавцу {existing_lot[0]}")

                        cursor.execute('''
                            INSERT INTO lots (id, seller_id, category_id, is_active)
                            VALUES (?, ?, ?, 1)
                            ON CONFLICT(id) DO UPDATE SET is_active=1, category_id=excluded.category_id, seller_id=excluded.seller_id
                        ''', (lot_id, seller_id, str(cat_id)))

                        cursor.execute('''
                            INSERT INTO lot_snapshots (
                                lot_id, seller_id, native_section_id, native_section_name,
                                title_raw, visible_price_minor, data_s_decimal, auto_delivery, raw_snapshot_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(raw_snapshot_id, lot_id) DO UPDATE SET
                                native_section_name=excluded.native_section_name,
                                title_raw=excluded.title_raw,
                                visible_price_minor=excluded.visible_price_minor,
                                data_s_decimal=excluded.data_s_decimal,
                                auto_delivery=excluded.auto_delivery
                        ''', (
                            lot_id, seller_id, str(cat_id), native_section_name, title_raw,
                            visible_price_minor, data_s_decimal, offer.auto_delivery, snapshot_id
                        ))
                        inserted_lots += 1

            conn.commit()
            return seller_id, inserted_lots

        except Exception:
            conn.rollback()
            if raw_created_by_me and raw_snap_path.exists():
                has_ref = False
                try:
                    with get_db() as check_conn:
                        has_ref = (
                            check_conn.execute(
                                "SELECT 1 FROM raw_snapshots WHERE source_type = 'profile' AND content_sha256 = ? LIMIT 1",
                                (content_sha256,),
                            ).fetchone()
                            is not None
                        )
                except Exception:
                    has_ref = False
                if not has_ref:
                    try:
                        raw_snap_path.unlink()
                    except OSError:
                        pass
            raise
