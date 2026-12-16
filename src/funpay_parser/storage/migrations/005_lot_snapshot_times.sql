-- 005_lot_snapshot_times.sql

ALTER TABLE lot_snapshots ADD COLUMN ingested_at_utc TEXT;

UPDATE lot_snapshots
SET ingested_at_utc = COALESCE(
    ingested_at_utc,
    (
        SELECT rs.created_at_utc
        FROM raw_snapshots rs
        WHERE rs.id = lot_snapshots.raw_snapshot_id
    ),
    snapshot_time_utc,
    CURRENT_TIMESTAMP
)
WHERE ingested_at_utc IS NULL;

UPDATE lot_snapshots
SET snapshot_time_utc = COALESCE(
    (
        SELECT CASE
            WHEN json_valid(rs.metadata_json)
             AND NULLIF(TRIM(CAST(json_extract(rs.metadata_json, '$.collected_at') AS TEXT)), '') IS NOT NULL
            THEN TRIM(CAST(json_extract(rs.metadata_json, '$.collected_at') AS TEXT))
            WHEN NULLIF(TRIM(CAST(rs.fetched_at_utc AS TEXT)), '') IS NOT NULL
            THEN TRIM(CAST(rs.fetched_at_utc AS TEXT))
            ELSE NULL
        END
        FROM raw_snapshots rs
        WHERE rs.id = lot_snapshots.raw_snapshot_id
    ),
    snapshot_time_utc
)
WHERE raw_snapshot_id IS NOT NULL
  AND EXISTS (
      SELECT 1 FROM raw_snapshots rs
      WHERE rs.id = lot_snapshots.raw_snapshot_id
        AND (
            (json_valid(rs.metadata_json) AND NULLIF(TRIM(CAST(json_extract(rs.metadata_json, '$.collected_at') AS TEXT)), '') IS NOT NULL)
            OR NULLIF(TRIM(CAST(rs.fetched_at_utc AS TEXT)), '') IS NOT NULL
        )
  );
