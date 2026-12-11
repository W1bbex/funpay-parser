from __future__ import annotations

import json
import os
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


_LOT_LOOKUP_CHUNK_SIZE = 500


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


def _has_db_profile_reference(content_sha256: str, *, db_opened: bool) -> bool:
    """Checks whether a committed profile snapshot row references the given SHA-256."""
    try:
        with get_db() as check_conn:
            cursor = check_conn.cursor()
            cursor.execute(
                "SELECT 1 FROM raw_snapshots WHERE source_type = 'profile' AND content_sha256 = ? LIMIT 1",
                (content_sha256,),
            )
            return cursor.fetchone() is not None
    except Exception:
        return db_opened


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

def import_profile_from_file(
    file_path: str,
    observed_at: datetime | str | None = None,
) -> tuple[Any, int]:
    with open(file_path, 'rb') as f:
        file_bytes = f.read()

    html_content = file_bytes.decode('utf-8', errors='replace')

    parser = ProfilePageParser(html_content)
    profile_data = parser.parse()
    seller_id = profile_data.user_id

    if not seller_id:
        raise ValueError("Не удалось определить ID продавца из HTML")

    if observed_at is None:
        observed_dt = datetime.fromtimestamp(os.path.getmtime(file_path), tz=timezone.utc)
    elif isinstance(observed_at, datetime):
        observed_dt = observed_at.replace(tzinfo=timezone.utc) if observed_at.tzinfo is None else observed_at.astimezone(timezone.utc)
    else:
        parsed_obs = _parse_iso_datetime(observed_at)
        if parsed_obs is None:
            raise ValueError(f"Некорректная дата observed_at: {observed_at!r}")
        observed_dt = parsed_obs
    observed_at_utc = observed_dt.isoformat()
    imported_at_utc = datetime.now(timezone.utc).isoformat()

    profile_data, category_names = parse_profile(html_content, profile_data=profile_data)

    parsed_lots: dict[int, dict[str, Any]] = {}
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
                visible_price_minor = None
                if offer.price and offer.price.value is not None:
                    visible_price_minor = int((Decimal(str(offer.price.value)) * Decimal('100')).to_integral_value())
                parsed_lots[lot_id] = {
                    "lot_id": lot_id,
                    "category_id": str(cat_id),
                    "native_section_name": native_section_name,
                    "title_raw": offer.title,
                    "visible_price_minor": visible_price_minor,
                    "data_s_decimal": _extract_data_s(offer.raw_source),
                    "auto_delivery": offer.auto_delivery,
                }

    raw_snap_path = get_raw_snapshot_path('profile', file_bytes, 'html')
    content_sha256, compressed_path, raw_created_by_me = save_raw_snapshot_with_status('profile', file_bytes, 'html')
    db_opened = False

    try:
        with get_db() as conn:
            db_opened = True
            try:
                cursor = conn.cursor()

                cursor.execute('''
                    SELECT id, fetched_at_utc FROM raw_snapshots
                    WHERE source_type=? AND external_id=? AND content_sha256=?
                ''', ('profile', str(seller_id), content_sha256))
                existing_snap_row = cursor.fetchone()
                reimported_existing_snapshot = existing_snap_row is not None
                if existing_snap_row is not None and observed_at is None and existing_snap_row[1]:
                    parsed_existing_dt = _parse_iso_datetime(str(existing_snap_row[1]).replace(" ", "T"))
                    if parsed_existing_dt is not None:
                        observed_dt = parsed_existing_dt
                        observed_at_utc = observed_dt.isoformat()

                snap_metadata = json.dumps({"observed_at": observed_at_utc, "imported_at": imported_at_utc})

                cursor.execute('''
                    INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, compressed_path, parser_status, parser_version, fetched_at_utc, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
                    parser_status='success',
                    compressed_path=excluded.compressed_path,
                    fetched_at_utc=CASE
                        WHEN ? THEN excluded.fetched_at_utc
                        ELSE COALESCE(raw_snapshots.fetched_at_utc, excluded.fetched_at_utc)
                    END,
                    metadata_json=excluded.metadata_json
                ''', (
                    'profile',
                    str(seller_id),
                    seller_id,
                    content_sha256,
                    compressed_path,
                    'success',
                    'v1',
                    observed_at_utc,
                    snap_metadata,
                    observed_at is not None,
                ))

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

                cursor.execute("SELECT last_seen_at FROM sellers WHERE id=?", (seller_id,))
                existing_seller = cursor.fetchone()
                should_update_current_state = True
                if existing_seller is None:
                    cursor.execute('''
                        INSERT INTO sellers (id, name, status, registered_at, rating, reviews_count, last_seen_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''', (seller_id, username, status, reg_date_text, rating, reviews_count, observed_at_utc))
                else:
                    existing_last_seen = existing_seller[0]
                    if isinstance(existing_last_seen, str) and existing_last_seen.strip():
                        old_dt = _parse_iso_datetime(existing_last_seen)
                        if old_dt is not None:
                            should_update_current_state = observed_dt >= old_dt
                        else:
                            should_update_current_state = observed_at_utc >= existing_last_seen.strip()

                    if should_update_current_state and reimported_existing_snapshot and observed_at is None:
                        cursor.execute(
                            """
                            SELECT 1 FROM raw_snapshots
                            WHERE seller_id = ? AND source_type = 'profile' AND parser_status = 'success' AND id > ?
                            LIMIT 1
                            """,
                            (seller_id, snapshot_id),
                        )
                        if cursor.fetchone() is not None:
                            should_update_current_state = False

                    if should_update_current_state:
                        cursor.execute('''
                            UPDATE sellers SET name=?, status=?, registered_at=?, rating=?, reviews_count=?, last_seen_at=?
                            WHERE id=?
                        ''', (username, status, reg_date_text, rating, reviews_count, observed_at_utc, seller_id))

                if should_update_current_state:
                    cursor.execute('UPDATE lots SET is_active=0 WHERE seller_id=?', (seller_id,))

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
                        for owner_row in cursor.fetchall():
                            existing_owners[owner_row[0]] = owner_row[1]

                    for lot_id in lot_ids:
                        existing_owner = existing_owners.get(lot_id)
                        if existing_owner is not None and str(existing_owner) != str(seller_id):
                            raise ValueError(
                                f"Конфликт владельца: лот {lot_id} уже принадлежит продавцу {existing_owner}"
                            )

                    if should_update_current_state:
                        cursor.executemany('''
                            INSERT INTO lots (id, seller_id, category_id, is_active)
                            VALUES (?, ?, ?, 1)
                            ON CONFLICT(id) DO UPDATE SET
                                is_active=1,
                                category_id=excluded.category_id,
                                seller_id=excluded.seller_id
                        ''', [(lot_id, seller_id, parsed_lots[lot_id]["category_id"]) for lot_id in lot_ids])
                    else:
                        cursor.executemany('''
                            INSERT INTO lots (id, seller_id, category_id, is_active)
                            VALUES (?, ?, ?, 0)
                            ON CONFLICT(id) DO UPDATE SET
                                seller_id=COALESCE(lots.seller_id, excluded.seller_id),
                                category_id=COALESCE(lots.category_id, excluded.category_id)
                        ''', [(lot_id, seller_id, parsed_lots[lot_id]["category_id"]) for lot_id in lot_ids])

                    cursor.executemany('''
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
                    ''', [
                        (
                            lot_id,
                            seller_id,
                            parsed_lots[lot_id]["category_id"],
                            parsed_lots[lot_id]["native_section_name"],
                            parsed_lots[lot_id]["title_raw"],
                            parsed_lots[lot_id]["visible_price_minor"],
                            parsed_lots[lot_id]["data_s_decimal"],
                            parsed_lots[lot_id]["auto_delivery"],
                            snapshot_id,
                        )
                        for lot_id in lot_ids
                    ])

                conn.commit()
                return seller_id, len(parsed_lots)

            except Exception:
                conn.rollback()
                raise
    except Exception:
        if raw_created_by_me and raw_snap_path.exists() and not _has_db_profile_reference(content_sha256, db_opened=db_opened):
            try:
                raw_snap_path.unlink()
            except OSError:
                pass
        raise
