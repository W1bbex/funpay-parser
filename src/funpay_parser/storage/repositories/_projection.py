"""Deterministic seller state and lot activity projection helpers."""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass

from funpay_parser.domain.time_utils import snapshot_time_key

_IDENTITY_SOURCES = frozenset({"profile", "scrape", "seller_snapshot_v2"})
_SCRAPE_SOURCES = frozenset({"scrape", "seller_snapshot_v2"})
_ALL_SELLER_SOURCES = frozenset({"profile", "scrape", "seller_snapshot_v2", "reviews"})


@dataclass(frozen=True, slots=True)
class _SnapshotInfo:
    id: int
    source_type: str
    parser_status: str
    time_k: str
    is_complete: bool
    rating: float | None
    reviews_count: int | None
    skipped_offers_count: int
    disabled_lot_ids: frozenset[int]


@dataclass(frozen=True, slots=True)
class SellerProjectionState:
    """Computed projection flags and resolved aggregate seller attributes."""

    should_update_identity: bool
    manual_anchor_key: str | None
    resolved_rating: float | None
    resolved_reviews_count: int | None


def _parse_metadata(raw_meta: object) -> dict[str, object]:
    if not isinstance(raw_meta, str) or not raw_meta.strip():
        return {}
    try:
        loaded: object = json.loads(raw_meta)
    except (TypeError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(k): v for k, v in loaded.items()}


def _extract_valid_rating(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    rating = float(value)
    if not math.isfinite(rating) or rating < 0 or rating > 5:
        return None
    return rating


def _extract_nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _extract_disabled_lot_ids(value: object) -> frozenset[int]:
    if not isinstance(value, list):
        return frozenset()
    result: set[int] = set()
    for item in value:
        if type(item) is int and item > 0:
            result.add(item)
    return frozenset(result)


def _load_seller_snapshots(cursor: sqlite3.Cursor, seller_id: int) -> dict[int, _SnapshotInfo]:
    rows = cursor.execute(
        """
        SELECT id, source_type, parser_status, metadata_json, fetched_at_utc, created_at_utc
        FROM raw_snapshots
        WHERE seller_id = ?
          AND source_type IN ('profile', 'scrape', 'seller_snapshot_v2', 'reviews')
          AND parser_status IN ('success', 'partial', 'limited')
        """,
        (seller_id,),
    ).fetchall()

    snapshots: dict[int, _SnapshotInfo] = {}
    for row in rows:
        snap_id = int(row[0])
        source_type = str(row[1])
        if source_type not in _ALL_SELLER_SOURCES:
            continue
        parser_status = str(row[2])
        meta = _parse_metadata(row[3])
        fetched_at: object = row[4]
        created_at: object = row[5]

        time_k = ""
        for candidate in (meta.get("collected_at"), fetched_at, created_at):
            if isinstance(candidate, str):
                parsed_k = snapshot_time_key(candidate)
                if parsed_k is not None:
                    time_k = parsed_k
                    break

        rev_cnt: int | None
        if source_type == "profile":
            rev_cnt = _extract_nonneg_int(meta.get("reviews_count"))
        else:
            rev_cnt = _extract_nonneg_int(meta.get("total_reviews"))
            if rev_cnt is None:
                count_row = cursor.execute(
                    "SELECT COUNT(*) FROM reviews WHERE raw_snapshot_id = ?",
                    (snap_id,),
                ).fetchone()
                rev_cnt = int(count_row[0]) if count_row is not None else 0

        skipped = _extract_nonneg_int(meta.get("skipped_offers_count"))
        snapshots[snap_id] = _SnapshotInfo(
            id=snap_id,
            source_type=source_type,
            parser_status=parser_status,
            time_k=time_k,
            is_complete=(parser_status == "success"),
            rating=_extract_valid_rating(meta.get("rating")),
            reviews_count=rev_cnt,
            skipped_offers_count=skipped if skipped is not None else 0,
            disabled_lot_ids=_extract_disabled_lot_ids(meta.get("disabled_lot_ids")),
        )
    return snapshots


def _detect_manual_anchor_key(
    snapshots: dict[int, _SnapshotInfo],
    existing_last_seen: object,
) -> str | None:
    if not isinstance(existing_last_seen, str) or not existing_last_seen.strip():
        return None
    manual_k = snapshot_time_key(existing_last_seen)
    if manual_k is None:
        return None
    snap_keys = {s.time_k for s in snapshots.values() if s.time_k}
    if manual_k in snap_keys:
        return None
    identity_keys = [
        s.time_k
        for s in snapshots.values()
        if s.source_type in _IDENTITY_SOURCES and s.is_complete and s.time_k
    ]
    if identity_keys and max(identity_keys) > manual_k:
        return None
    return manual_k


def compute_seller_projection_state(
    cursor: sqlite3.Cursor,
    seller_id: int,
    snapshot_id: int,
    existing_last_seen: object,
) -> SellerProjectionState:
    """Compute order-invariant seller projection decisions from committed raw snapshots."""
    snapshots = _load_seller_snapshots(cursor, seller_id)
    manual_anchor_key = _detect_manual_anchor_key(snapshots, existing_last_seen)

    identity_snaps = [s for s in snapshots.values() if s.source_type in _IDENTITY_SOURCES]
    top_identity = max(
        identity_snaps,
        key=lambda s: (1 if s.is_complete else 0, s.time_k, s.id),
        default=None,
    )
    should_update_identity = (
        manual_anchor_key is None
        and top_identity is not None
        and top_identity.id == snapshot_id
    )

    rated_snaps = [s for s in identity_snaps if s.rating is not None]
    best_rated = max(
        rated_snaps,
        key=lambda s: (s.time_k, 1 if s.is_complete else 0, s.id),
        default=None,
    )
    resolved_rating = best_rated.rating if best_rated is not None else None

    if manual_anchor_key is not None:
        resolved_reviews_count: int | None = None
    else:
        rev_snaps = [s for s in snapshots.values() if s.reviews_count is not None]
        top_rev = max(
            rev_snaps,
            key=lambda s: (1 if s.is_complete else 0, s.time_k, s.id),
            default=None,
        )
        resolved_reviews_count = top_rev.reviews_count if top_rev is not None else None

    return SellerProjectionState(
        should_update_identity=should_update_identity,
        manual_anchor_key=manual_anchor_key,
        resolved_rating=resolved_rating,
        resolved_reviews_count=resolved_reviews_count,
    )


def _desired_lot_active(
    lot_id: int,
    lot_snaps: list[_SnapshotInfo],
    *,
    auth_profile: _SnapshotInfo | None,
    auth_profile_lot_ids: set[int],
    manual_anchor_key: str | None,
    pre_existing_lots: dict[int, int],
) -> int | None:
    if manual_anchor_key is not None:
        max_seen_time = max((s.time_k for s in lot_snaps), default="")
        if not max_seen_time or max_seen_time <= manual_anchor_key:
            return pre_existing_lots.get(lot_id, 0)

    if not lot_snaps:
        return 0 if auth_profile is not None else None

    max_active_scrape_time = max(
        (
            s.time_k
            for s in lot_snaps
            if s.source_type in _SCRAPE_SOURCES and lot_id not in s.disabled_lot_ids
        ),
        default="",
    )
    latest_disabled_check = max(
        (
            s
            for s in lot_snaps
            if (s.source_type == "profile" and s.is_complete) or s.source_type in _SCRAPE_SOURCES
        ),
        key=lambda s: (s.time_k, s.id),
        default=None,
    )

    if (
        auth_profile is not None
        and lot_id not in auth_profile_lot_ids
        and not (max_active_scrape_time and max_active_scrape_time > auth_profile.time_k)
    ):
        return 0
    if latest_disabled_check is not None and lot_id in latest_disabled_check.disabled_lot_ids:
        return 0
    return 1


def recompute_seller_lots_active(
    cursor: sqlite3.Cursor,
    seller_id: int,
    *,
    manual_anchor_key: str | None,
    pre_existing_lots: dict[int, int],
) -> None:
    """Recompute lots.is_active deterministically regardless of snapshot import order."""
    snapshots = _load_seller_snapshots(cursor, seller_id)
    all_lot_rows = cursor.execute(
        "SELECT id, is_active FROM lots WHERE seller_id = ?",
        (seller_id,),
    ).fetchall()
    if not all_lot_rows:
        return

    obs_rows = cursor.execute(
        "SELECT lot_id, raw_snapshot_id FROM lot_snapshots WHERE seller_id = ?",
        (seller_id,),
    ).fetchall()
    lot_snaps_map: dict[int, list[_SnapshotInfo]] = {}
    for row in obs_rows:
        snap = snapshots.get(int(row[1]))
        if snap is not None:
            lot_snaps_map.setdefault(int(row[0]), []).append(snap)

    profile_snaps = [s for s in snapshots.values() if s.source_type == "profile" and s.is_complete]
    auth_profile = max(
        (s for s in profile_snaps if s.skipped_offers_count == 0),
        key=lambda s: (s.time_k, s.id),
        default=None,
    )
    auth_profile_lot_ids = (
        {
            lot_id
            for lot_id, snaps in lot_snaps_map.items()
            if any(s.id == auth_profile.id for s in snaps)
        }
        if auth_profile is not None
        else set()
    )

    updates: list[tuple[int, int]] = []
    for row in all_lot_rows:
        lot_id = int(row[0])
        current_active = int(row[1])
        desired = _desired_lot_active(
            lot_id,
            lot_snaps_map.get(lot_id, []),
            auth_profile=auth_profile,
            auth_profile_lot_ids=auth_profile_lot_ids,
            manual_anchor_key=manual_anchor_key,
            pre_existing_lots=pre_existing_lots,
        )
        if desired is not None and desired != current_active:
            updates.append((desired, lot_id))

    if updates:
        cursor.executemany("UPDATE lots SET is_active = ? WHERE id = ?", updates)


__all__ = [
    "SellerProjectionState",
    "compute_seller_projection_state",
    "recompute_seller_lots_active",
]
