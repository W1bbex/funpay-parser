-- 004_indexes.sql

CREATE INDEX IF NOT EXISTS idx_raw_snapshots_seller_source ON raw_snapshots(seller_id, source_type);
CREATE INDEX IF NOT EXISTS idx_reviews_seller_snapshot ON reviews(seller_id, raw_snapshot_id);
CREATE INDEX IF NOT EXISTS idx_lot_snapshots_seller_snapshot ON lot_snapshots(seller_id, raw_snapshot_id);
CREATE INDEX IF NOT EXISTS idx_lots_seller ON lots(seller_id);
