from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlparse
from bs4 import BeautifulSoup
from funpayparsers.parsers import ProfilePageParser
from funpay_analytics.core.snapshot_time import parse_snapshot_time, snapshot_time_key
from funpay_analytics.harvest._projection import (
    compute_seller_projection_state,
    recompute_seller_lots_active,
)
from funpay_analytics.storage.db import get_db
from funpay_analytics.storage.raw_lake import (
    compute_content_sha256,
    get_raw_snapshot_path,
    raw_snapshot_digest_lock,
    save_raw_snapshot_with_status,
)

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


def _extract_section_names_by_space(html_content: str) -> dict[tuple[str, int], str]:
    """Maps `(space, category_id)` (`lots` vs `chips`) to native section title."""
    soup = BeautifulSoup(html_content, "html.parser")
    names: dict[tuple[str, int], str] = {}
    for c in soup.select("div.offer-list-title"):
        a_tag = c.find("a")
        if a_tag:
            href = a_tag.get("href")
            if isinstance(href, str):
                m = re.search(r"/(lots|chips)/(\d+)/", href)
                if m:
                    space = m.group(1).lower()
                    cat_id = int(m.group(2))
                    names[(space, cat_id)] = c.text.strip()
    return names


def _parse_offer_id(raw_id: object, raw_source: object) -> int | None:
    """Strictly parses a positive integer offer ID, tolerating extra query parameters in raw strings/URLs."""
    if type(raw_id) is int:
        return raw_id if raw_id > 0 else None
    if isinstance(raw_id, str):
        cleaned = raw_id.strip()
        if cleaned.isascii() and cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
        if "id=" in cleaned or "&" in cleaned:
            qs = parse_qs(cleaned if "id=" in cleaned else f"id={cleaned}")
            cand = (qs.get("id") or [""])[0].strip()
            if cand.isascii() and cand.isdigit():
                val = int(cand)
                return val if val > 0 else None
    if isinstance(raw_source, str) and "id=" in raw_source:
        m_href = re.search(r'href\s*=\s*["\']([^"\']+)["\']', raw_source)
        if m_href:
            qs = parse_qs(urlparse(m_href.group(1)).query)
            cand = (qs.get("id") or [""])[0].strip()
            if cand.isascii() and cand.isdigit():
                val = int(cand)
                return val if val > 0 else None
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
        parsed_obs = parse_snapshot_time(observed_at)
        if parsed_obs is None:
            raise ValueError(f"Некорректная дата observed_at: {observed_at!r}")
        observed_dt = parsed_obs
    observed_at_utc = observed_dt.isoformat()
    imported_at_utc = datetime.now(timezone.utc).isoformat()

    profile_data, category_names = parse_profile(html_content, profile_data=profile_data)
    section_names_by_space = _extract_section_names_by_space(html_content)

    parsed_lots: dict[int, dict[str, Any]] = {}
    skipped_offers_count = 0
    for subcat_key, categories in (profile_data.offers or {}).items():
        if not categories or not hasattr(categories, "items"):
            continue
        space = "chips" if "chips" in str(subcat_key).lower() else "lots"
        for cat_id, offers_list in categories.items():
            if not offers_list:
                continue
            native_section_name = section_names_by_space.get(
                (space, int(cat_id)),
                category_names.get(cat_id, "Unknown"),
            )
            for offer in offers_list:
                if offer.id is None:
                    skipped_offers_count += 1
                    continue
                lot_id = _parse_offer_id(offer.id, getattr(offer, "raw_source", None))
                if lot_id is None:
                    skipped_offers_count += 1
                    continue
                visible_price_minor = None
                if offer.price and offer.price.value is not None:
                    visible_price_minor = int((Decimal(str(offer.price.value)) * Decimal('100')).to_integral_value())
                raw_amount = getattr(offer, "amount", None)
                stock_val = raw_amount if (type(raw_amount) is int and raw_amount >= 0) else None
                is_disabled = getattr(offer, "disabled", None) is True
                parsed_lots[lot_id] = {
                    "lot_id": lot_id,
                    "category_id": str(cat_id),
                    "native_section_name": native_section_name,
                    "title_raw": offer.title,
                    "visible_price_minor": visible_price_minor,
                    "data_s_decimal": _extract_data_s(offer.raw_source),
                    "auto_delivery": offer.auto_delivery,
                    "stock": stock_val,
                    "is_active": 0 if is_disabled else 1,
                }

    expected_sha256 = compute_content_sha256(file_bytes)
    with raw_snapshot_digest_lock('profile', expected_sha256):
        raw_snap_path = get_raw_snapshot_path('profile', file_bytes, 'html')
        content_sha256, compressed_path, raw_created_by_me = save_raw_snapshot_with_status('profile', file_bytes, 'html')
        db_opened = False

        try:
            with get_db() as conn:
                db_opened = True
                try:
                    cursor = conn.cursor()
                    cursor.execute("BEGIN IMMEDIATE")
                    conn.create_function("snapshot_time_key", 1, snapshot_time_key, deterministic=True)

                    cursor.execute('''
                        SELECT id, fetched_at_utc, created_at_utc FROM raw_snapshots
                        WHERE source_type=? AND external_id=? AND content_sha256=?
                    ''', ('profile', str(seller_id), content_sha256))
                    existing_snap_row = cursor.fetchone()
                    if existing_snap_row is not None:
                        parsed_existing_dt = parse_snapshot_time(existing_snap_row[1])
                        if parsed_existing_dt is None:
                            parsed_existing_dt = parse_snapshot_time(existing_snap_row[2])
                        if parsed_existing_dt is not None:
                            if observed_at is not None and observed_dt != parsed_existing_dt:
                                raise ValueError(
                                    f"Снимок уже сохранён с датой {parsed_existing_dt.isoformat()}. "
                                    "Для этих же данных дата наблюдения фиксирована."
                                )
                            observed_dt = parsed_existing_dt
                            observed_at_utc = observed_dt.isoformat()

                    username = profile_data.username
                    status = profile_data.status_text
                    reg_date_text = profile_data.registration_date_text

                    rating = profile_data.rating.stars if (profile_data.rating and profile_data.rating.stars is not None) else None
                    reviews_count = profile_data.rating.reviews_amount if profile_data.rating else 0
                    disabled_lot_ids = sorted(
                        int(lid) for lid, info in parsed_lots.items() if int(info["is_active"]) == 0
                    )

                    snap_meta_dict: dict[str, object] = {
                        "observed_at": observed_at_utc,
                        "imported_at": imported_at_utc,
                        "reviews_count": reviews_count,
                        "skipped_offers_count": skipped_offers_count,
                    }
                    if rating is not None:
                        snap_meta_dict["rating"] = float(rating)
                    if disabled_lot_ids:
                        snap_meta_dict["disabled_lot_ids"] = disabled_lot_ids
                    snap_metadata = json.dumps(snap_meta_dict)

                    pre_existing_lots = {
                        int(r[0]): int(r[1])
                        for r in cursor.execute(
                            "SELECT id, is_active FROM lots WHERE seller_id = ?",
                            (seller_id,),
                        ).fetchall()
                    }
                    cursor.execute("SELECT last_seen_at, reviews_count, rating FROM sellers WHERE id=?", (seller_id,))
                    existing_seller = cursor.fetchone()

                    cursor.execute('''
                        INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, compressed_path, parser_status, parser_version, fetched_at_utc, metadata_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
                        parser_status='success',
                        compressed_path=excluded.compressed_path,
                        fetched_at_utc=excluded.fetched_at_utc,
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
                    ))

                    cursor.execute('''
                        SELECT id FROM raw_snapshots
                        WHERE source_type=? AND external_id=? AND content_sha256=?
                    ''', ('profile', str(seller_id), content_sha256))
                    row = cursor.fetchone()
                    if not row:
                        raise RuntimeError(f"Не удалось получить ID сохраненного raw_snapshot для {seller_id}")
                    snapshot_id = row[0]

                    existing_last_seen = existing_seller[0] if existing_seller is not None else None
                    proj = compute_seller_projection_state(
                        cursor,
                        seller_id,
                        snapshot_id,
                        existing_last_seen,
                    )

                    if existing_seller is None:
                        cursor.execute('''
                            INSERT INTO sellers (id, name, status, registered_at, rating, reviews_count, last_seen_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        ''', (seller_id, username, status, reg_date_text, rating, reviews_count, observed_at_utc))
                    else:
                        next_reviews_count = (
                            proj.resolved_reviews_count
                            if proj.resolved_reviews_count is not None
                            else existing_seller[1]
                        )
                        next_rating = (
                            proj.resolved_rating
                            if proj.resolved_rating is not None
                            else existing_seller[2]
                        )
                        if proj.should_update_identity:
                            cursor.execute('''
                                UPDATE sellers SET name=?, status=?, registered_at=?, rating=?, reviews_count=?, last_seen_at=?
                                WHERE id=?
                            ''', (username, status, reg_date_text, next_rating, next_reviews_count, observed_at_utc, seller_id))
                        elif next_rating != existing_seller[2] or next_reviews_count != existing_seller[1]:
                            cursor.execute(
                                "UPDATE sellers SET rating=?, reviews_count=? WHERE id=?",
                                (next_rating, next_reviews_count, seller_id),
                            )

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

                        if proj.should_update_identity:
                            cursor.executemany('''
                                INSERT INTO lots (id, seller_id, category_id, is_active)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(id) DO UPDATE SET
                                    category_id=excluded.category_id,
                                    seller_id=excluded.seller_id
                            ''', [
                                (
                                    lot_id,
                                    seller_id,
                                    parsed_lots[lot_id]["category_id"],
                                    parsed_lots[lot_id]["is_active"],
                                )
                                for lot_id in lot_ids
                            ])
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
                                title_raw, visible_price_minor, data_s_decimal, stock, auto_delivery, snapshot_time_utc, ingested_at_utc, raw_snapshot_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(raw_snapshot_id, lot_id) DO UPDATE SET
                                native_section_name=excluded.native_section_name,
                                title_raw=excluded.title_raw,
                                visible_price_minor=excluded.visible_price_minor,
                                data_s_decimal=excluded.data_s_decimal,
                                stock=excluded.stock,
                                auto_delivery=excluded.auto_delivery,
                                snapshot_time_utc=excluded.snapshot_time_utc,
                                ingested_at_utc=COALESCE(lot_snapshots.ingested_at_utc, excluded.ingested_at_utc)
                        ''', [
                            (
                                lot_id,
                                seller_id,
                                parsed_lots[lot_id]["category_id"],
                                parsed_lots[lot_id]["native_section_name"],
                                parsed_lots[lot_id]["title_raw"],
                                parsed_lots[lot_id]["visible_price_minor"],
                                parsed_lots[lot_id]["data_s_decimal"],
                                parsed_lots[lot_id]["stock"],
                                parsed_lots[lot_id]["auto_delivery"],
                                observed_at_utc,
                                imported_at_utc,
                                snapshot_id,
                            )
                            for lot_id in lot_ids
                        ])

                    recompute_seller_lots_active(
                        cursor,
                        seller_id,
                        manual_anchor_key=proj.manual_anchor_key,
                        pre_existing_lots=pre_existing_lots,
                    )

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
