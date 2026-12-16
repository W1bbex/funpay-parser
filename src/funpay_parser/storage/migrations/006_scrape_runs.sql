-- 006_scrape_runs.sql

CREATE TABLE IF NOT EXISTS scrape_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    target_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT
);

CREATE TABLE IF NOT EXISTS scrape_run_items (
    run_id INTEGER NOT NULL REFERENCES scrape_runs(id) ON DELETE CASCADE,
    seller_id INTEGER NOT NULL,
    expected_reviews INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    raw_snapshot_id INTEGER REFERENCES raw_snapshots(id) ON DELETE SET NULL,
    reused_snapshot INTEGER NOT NULL DEFAULT 0,
    error_text TEXT,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (run_id, seller_id)
);

CREATE TABLE IF NOT EXISTS scrape_run_failed_pages (
    run_id INTEGER NOT NULL REFERENCES scrape_runs(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    error_text TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (run_id, page_number)
);

CREATE TABLE IF NOT EXISTS proxy_health (
    proxy_url TEXT NOT NULL,
    scope TEXT NOT NULL,
    latency_ms REAL,
    fail_count INTEGER NOT NULL DEFAULT 0,
    is_banned INTEGER NOT NULL DEFAULT 0,
    last_checked_utc TEXT NOT NULL,
    last_error TEXT,
    PRIMARY KEY (proxy_url, scope)
);

CREATE INDEX IF NOT EXISTS idx_scrape_run_items_run_status
    ON scrape_run_items(run_id, status);

CREATE INDEX IF NOT EXISTS idx_raw_snapshots_seller_status_time
    ON raw_snapshots(seller_id, source_type, parser_status);

CREATE INDEX IF NOT EXISTS idx_proxy_health_scope_banned_latency
    ON proxy_health(scope, is_banned, latency_ms);
