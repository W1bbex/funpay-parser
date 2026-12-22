"""Integration tests for funpay_parser.storage.repositories."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from funpay_parser.config import Settings
from funpay_parser.domain.models import (
    CategoryData,
    LotFilterStatus,
    ParsedLot,
    ParsedOwnOrder,
    ParsedProfileHtml,
    ParsedReview,
    ProxyScope,
    RunItemStatus,
    ScrapedSeller,
    ScrapeRunStatus,
    SnapshotStatus,
)
from funpay_parser.storage.db import Database
from funpay_parser.storage.raw_lake import RawLake
from funpay_parser.storage.repositories import (
    AnalyticsQueries,
    OrdersRepository,
    ProxyHealthRepository,
    RunsRepository,
    SellersRepository,
)


def _setup_storage(tmp_path: Path) -> tuple[Database, RawLake]:
    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "funpay_parser.sqlite3",
        raw_dir=tmp_path / "data" / "raw",
        logs_dir=tmp_path / "data" / "logs",
        proxies_file=tmp_path / "proxies.txt",
    )
    db = Database(settings)
    db.init_schema()
    lake = RawLake(settings.raw_dir)
    return db, lake


def test_runs_repository_lifecycle(tmp_path: Path) -> None:
    db, _ = _setup_storage(tmp_path)
    runs = RunsRepository(db)

    t0 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    run = runs.create_run(source="rmthub", target_count=3, started_at_utc=t0)
    assert run.status is ScrapeRunStatus.RUNNING
    assert run.target_count == 3

    added = runs.enqueue_sellers(run.run_id, [(101, 50), (102, None), (101, 60), (0, 5)])
    assert added == 2

    claimed = runs.claim_pending_items(run.run_id, limit=1)
    assert len(claimed) == 1
    assert claimed[0].seller_id == 101
    assert claimed[0].status is RunItemStatus.IN_PROGRESS
    assert claimed[0].attempts == 1

    requeued = runs.requeue_in_progress(run.run_id)
    assert requeued == 1

    claimed_again = runs.claim_pending_items(run.run_id, limit=10)
    assert [item.seller_id for item in claimed_again] == [101, 102]
    assert claimed_again[0].attempts == 2
    assert claimed_again[1].attempts == 1

    runs.mark_item_result(run.run_id, 101, status=RunItemStatus.NOT_FOUND, error_text="404")
    runs.mark_item_result(run.run_id, 102, status=RunItemStatus.FAILED, error_text="timeout")
    runs.save_failed_pages(run.run_id, {2: "HTTP 503", 5: "Proxy reset"})

    failed_pages = runs.list_failed_pages(run.run_id)
    assert [(fp.page_number, fp.error_text) for fp in failed_pages] == [(2, "HTTP 503"), (5, "Proxy reset")]

    finished = runs.finish_run(
        run.run_id,
        status=ScrapeRunStatus.PARTIAL,
        finished_at_utc=datetime(2026, 12, 10, 10, 5, tzinfo=timezone.utc),
    )
    assert finished.status is ScrapeRunStatus.PARTIAL
    assert runs.get_latest_run() == finished


def test_proxy_health_repository(tmp_path: Path) -> None:
    db, _ = _setup_storage(tmp_path)
    repo = ProxyHealthRepository(db)
    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

    repo.upsert_result(
        proxy_url="http://slow:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=420.0,
        succeeded=True,
        checked_at_utc=t0,
    )
    repo.upsert_result(
        proxy_url="http://fast:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=85.5,
        succeeded=True,
        checked_at_utc=t0,
    )
    repo.upsert_result(
        proxy_url="http://dead:8080",
        scope=ProxyScope.FUNPAY,
        latency_ms=None,
        succeeded=False,
        banned=True,
        error_text="403 forbidden",
        checked_at_utc=t0,
    )
    repo.upsert_result(
        proxy_url="http://rmt-only:8080",
        scope=ProxyScope.RMTHUB,
        latency_ms=50.0,
        succeeded=True,
        checked_at_utc=t0,
    )

    healthy = repo.list_healthy(ProxyScope.FUNPAY)
    assert [h.proxy_url for h in healthy] == ["http://fast:8080", "http://slow:8080"]
    assert repo.list_banned(ProxyScope.FUNPAY) == {"http://dead:8080"}

    filtered = repo.list_healthy(ProxyScope.FUNPAY, allowed_proxies=["http://slow:8080"])
    assert [h.proxy_url for h in filtered] == ["http://slow:8080"]

    assert repo.clear_scope(ProxyScope.RMTHUB) == 1
    assert repo.list_healthy(ProxyScope.RMTHUB) == []


def test_sellers_repository_direct_scrape_and_timestamps_and_idempotency(tmp_path: Path) -> None:
    db, lake = _setup_storage(tmp_path)
    sellers = SellersRepository(db, lake)

    observed = datetime(2026, 12, 5, 9, 30, tzinfo=timezone.utc)
    ingested = datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc)
    lot1 = ParsedLot(lot_id=5001, section_name="Steam", title="Top-up", price_minor=10000, category_id="10")
    rev1 = ParsedReview(category_name="Steam", price_minor=10000, rating=5, text="Fast!", date_text="today")

    scraped = ScrapedSeller(
        seller_id=2001,
        username="DirectSeller",
        collected_at_utc=observed,
        currency="RUR",
        total_reviews=1,
        rating=5.0,
        status=SnapshotStatus.SUCCESS,
        categories=(
            CategoryData(
                name="Steam",
                reviews=(rev1,),
                candidate_lots=(lot1,),
                lot_filter_status=LotFilterStatus.FILTERED_BUCKETS,
            ),
            CategoryData(name="EmptyCat", reviews=(), candidate_lots=()),
        ),
        active_lots=(lot1,),
    )

    snap_id_1 = sellers.save_scraped_seller(scraped, ingested_at_utc=ingested)
    snap_id_2 = sellers.save_scraped_seller(scraped, ingested_at_utc=datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc))
    assert snap_id_1 == snap_id_2

    with db.connection(readonly=True) as conn:
        raw = conn.execute("SELECT source_type, compressed_path, fetched_at_utc FROM raw_snapshots WHERE id = ?", (snap_id_1,)).fetchone()
        assert raw["source_type"] == "scrape"
        assert raw["compressed_path"] is None
        assert raw["fetched_at_utc"] == observed.isoformat()

        ls = conn.execute("SELECT snapshot_time_utc, ingested_at_utc FROM lot_snapshots WHERE raw_snapshot_id = ?", (snap_id_1,)).fetchone()
        assert ls["snapshot_time_utc"] == observed.isoformat()
        assert ls["ingested_at_utc"] == ingested.isoformat()

        reviews_cnt = conn.execute("SELECT COUNT(*) FROM reviews WHERE raw_snapshot_id = ?", (snap_id_1,)).fetchone()[0]
        assert int(reviews_cnt) == 1

    # Freshness lookup
    assert sellers.get_latest_complete_snapshot_id(
        2001,
        max_age_seconds=3600,
        now_utc=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
    ) == snap_id_1
    assert sellers.get_latest_complete_snapshot_id(
        2001,
        max_age_seconds=60,
        now_utc=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
    ) is None


def test_sellers_repository_profile_html_projection_and_lot_ownership(tmp_path: Path) -> None:
    db, lake = _setup_storage(tmp_path)
    sellers = SellersRepository(db, lake)

    lot_active = ParsedLot(lot_id=7001, section_name="Brawl", title="Gems", price_minor=15000, category_id="22")
    lot_disabled = ParsedLot(lot_id=7002, section_name="Brawl", title="Disabled", price_minor=5000, category_id="22", is_disabled=True)

    profile = ParsedProfileHtml(
        seller_id=3001,
        username="ProfileSeller",
        status_text="Online",
        registered_at_text="01.01.2020",
        rating=4.9,
        reviews_count=42,
        lots=(lot_active, lot_disabled),
        observed_at_utc=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc),
    )
    raw_bytes = b"<html><body>profile 3001</body></html>"
    snap_id, lot_count, _observed = sellers.save_profile_html(profile, raw_bytes, observed_at_explicit=True)
    assert snap_id > 0
    assert lot_count == 2

    # Same HTML bytes with a different explicit observed_at must fail without mutating
    later_profile = ParsedProfileHtml(
        seller_id=3001,
        username="ProfileSeller",
        status_text="Online",
        registered_at_text="01.01.2020",
        rating=4.9,
        reviews_count=42,
        lots=(lot_active, lot_disabled),
        observed_at_utc=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ValueError, match="фиксирована"):
        sellers.save_profile_html(later_profile, raw_bytes, observed_at_explicit=True)

    # Active flag check: 7001 active, 7002 disabled -> inactive
    with db.connection(readonly=True) as conn:
        rows = {
            int(r["id"]): int(r["is_active"])
            for r in conn.execute("SELECT id, is_active FROM lots WHERE seller_id = 3001").fetchall()
        }
        assert rows == {7001: 1, 7002: 0}

    # Cross-seller lot ownership conflict cleans up newly created blob
    other_seller = ScrapedSeller(
        seller_id=3002,
        username="Thief",
        collected_at_utc=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
        active_lots=(ParsedLot(lot_id=7001, section_name="Brawl", title="Stolen", price_minor=1000),),
    )
    with pytest.raises(ValueError, match="Конфликт владельца"):
        sellers.save_scraped_seller(other_seller)

    # Profile HTML conflict cleanup: orphan .gz must not remain on failed DB commit
    bad_profile = ParsedProfileHtml(
        seller_id=3003,
        username="ThiefHtml",
        status_text=None,
        registered_at_text=None,
        rating=None,
        reviews_count=0,
        lots=(ParsedLot(lot_id=7001, section_name="Brawl", title="Stolen", price_minor=1000),),
        observed_at_utc=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
    )
    bad_bytes = b"<html><body>conflict html</body></html>"
    expected_path = lake.snapshot_path("profile", RawLake.compute_sha256(bad_bytes), "html")
    with pytest.raises(ValueError, match="Конфликт владельца"):
        sellers.save_profile_html(bad_profile, bad_bytes)
    assert not expected_path.exists()


def test_orders_repository_save_and_rollback_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, lake = _setup_storage(tmp_path)
    orders_repo = OrdersRepository(db, lake)

    empty_res = orders_repo.save_own_orders([], b"empty", extension="html", rejected_errors=["bad row"])
    assert empty_res.accepted == 0
    assert empty_res.snapshot_id is None
    assert empty_res.errors == ("bad row",)

    raw_ok = b"<html><body>ok orders</body></html>"
    res = orders_repo.save_own_orders(
        [
            ParsedOwnOrder(order_id="ORD1", title_raw="100 Gems", category_text="Brawl Stars", seller_total_minor=15000, currency="RUR"),
            ParsedOwnOrder(order_id="ORD2", title_raw="5 USD", category_text="Steam", seller_total_minor=500, currency="USD"),
        ],
        raw_ok,
        extension="mhtml",
        rejected_errors=["skipped invalid row"],
    )
    assert res.accepted == 2
    assert res.snapshot_id is not None
    assert lake.snapshot_path("own_orders", RawLake.compute_sha256(raw_ok), "mhtml").is_file()

    # Rollback unlinks newly created raw blob when DB fails
    raw_fail = b"<html><body>fail orders</body></html>"
    fail_blob_path = lake.snapshot_path("own_orders", RawLake.compute_sha256(raw_fail), "html")

    def _broken_tx():  # type: ignore[no-untyped-def]
        raise sqlite3.OperationalError("simulated db outage")

    monkeypatch.setattr(db, "transaction", _broken_tx)
    with pytest.raises(sqlite3.OperationalError, match="simulated db outage"):
        orders_repo.save_own_orders(
            [ParsedOwnOrder(order_id="ORD3", title_raw="T", category_text="C", seller_total_minor=100)],
            raw_fail,
            extension="html",
        )
    assert not fail_blob_path.exists()


def test_analytics_queries_seller_card_and_run_isolated_market(tmp_path: Path) -> None:
    db, lake = _setup_storage(tmp_path)
    sellers = SellersRepository(db, lake)
    runs = RunsRepository(db)
    queries = AnalyticsQueries(db)

    assert queries.count_sellers() == 0
    assert queries.get_seller_card(999) is None
    empty_market = queries.get_market_analytics()
    assert empty_market.complete_sellers_count == 0

    t1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)

    # Seller 1: complete RUB, has 1 non-empty category + 1 completely empty category (P3 check)
    lot1 = ParsedLot(lot_id=8001, section_name="Steam", title="Topup", price_minor=10000)
    s1 = ScrapedSeller(
        seller_id=1,
        username="Alpha",
        collected_at_utc=t1,
        currency="RUB",
        total_reviews=2,
        rating=5.0,
        status=SnapshotStatus.SUCCESS,
        categories=(
            CategoryData(
                name="Steam",
                reviews=(
                    ParsedReview("Steam", 10000, 5, "a", "today"),
                    ParsedReview("Steam", 20000, 5, "b", "today"),
                ),
                candidate_lots=(lot1,),
            ),
            CategoryData(name="ZeroEmpty", reviews=(), candidate_lots=()),
        ),
        active_lots=(lot1,),
    )
    snap1 = sellers.save_scraped_seller(s1)

    # Seller 2: partial RUB in run 2
    s2 = ScrapedSeller(
        seller_id=2,
        username="Beta",
        collected_at_utc=t2,
        currency="RUB",
        total_reviews=5,
        rating=4.5,
        status=SnapshotStatus.PARTIAL,
        categories=(
            CategoryData(
                name="Brawl Stars",
                reviews=(ParsedReview("Brawl Stars", 5000, 5, "ok", "today"),),
            ),
        ),
    )
    snap2 = sellers.save_scraped_seller(s2)

    # Seller 3: USD seller (must be excluded from RUB totals and counted in skipped_non_rub_sellers)
    s3 = ScrapedSeller(
        seller_id=3,
        username="GammaUSD",
        collected_at_utc=t3,
        currency="USD",
        total_reviews=1,
        status=SnapshotStatus.SUCCESS,
        categories=(
            CategoryData(
                name="Steam",
                reviews=(ParsedReview("Steam", 500, 5, "usd", "today"),),
            ),
        ),
    )
    snap3 = sellers.save_scraped_seller(s3)

    # SellerCard check (empty ZeroEmpty hidden)
    card1 = queries.get_seller_card(1)
    assert card1 is not None
    assert [c.name for c in card1.categories] == ["Steam"]
    assert card1.total_turnover_minor == 30000
    assert card1.collected_at_utc == t1
    assert card1.is_complete is True

    # Run 1 contains only seller 1 (new) and seller 3 (USD)
    run1 = runs.create_run(source="manual", target_count=2, started_at_utc=t1)
    runs.enqueue_sellers(run1.run_id, [(1, 2), (3, 1)])
    runs.mark_item_result(run1.run_id, 1, status=RunItemStatus.COMPLETED, raw_snapshot_id=snap1, reused_snapshot=False)
    runs.mark_item_result(run1.run_id, 3, status=RunItemStatus.COMPLETED, raw_snapshot_id=snap3, reused_snapshot=False)
    runs.finish_run(run1.run_id, status=ScrapeRunStatus.COMPLETED, finished_at_utc=t1)

    # Run 2 contains only seller 1 (reused) and seller 2 (new partial)
    run2 = runs.create_run(source="rmthub", target_count=2, started_at_utc=t2)
    runs.enqueue_sellers(run2.run_id, [(1, 2), (2, 5)])
    runs.mark_item_result(run2.run_id, 1, status=RunItemStatus.COMPLETED, raw_snapshot_id=snap1, reused_snapshot=True)
    runs.mark_item_result(run2.run_id, 2, status=RunItemStatus.PARTIAL, raw_snapshot_id=snap2, reused_snapshot=False)
    runs.finish_run(run2.run_id, status=ScrapeRunStatus.PARTIAL, finished_at_utc=t2)

    # Strict run 1 isolation (P2-11)
    m_run1 = queries.get_market_analytics(run_id=run1.run_id)
    assert m_run1.complete_sellers_count == 1
    assert m_run1.partial_sellers_count == 0
    assert m_run1.skipped_non_rub_sellers == 1
    assert m_run1.new_snapshots_count == 1
    assert m_run1.reused_snapshots_count == 0
    assert m_run1.complete_turnover_minor == 30000

    # Run 2 shows new vs reused and honest min/max collected_at (P2-12)
    m_run2 = queries.get_market_analytics(run_id=run2.run_id)
    assert m_run2.complete_sellers_count == 1
    assert m_run2.partial_sellers_count == 1
    assert m_run2.partial_reviews_count == 1
    assert m_run2.partial_turnover_minor == 5000
    assert m_run2.new_snapshots_count == 1
    assert m_run2.reused_snapshots_count == 1
    assert m_run2.min_collected_at_utc == t1
    assert m_run2.max_collected_at_utc == t2
    assert [(c.name, c.seller_count, c.total_minor) for c in m_run2.categories] == [("Steam", 1, 30000)]

    # Global analytics aggregates across all RUB sellers in DB
    m_global = queries.get_market_analytics()
    assert m_global.run_id is None
    assert m_global.complete_sellers_count == 1
    assert m_global.partial_sellers_count == 1
    assert m_global.skipped_non_rub_sellers == 1


def test_stage2_profile_only_completeness_legacy_currency_and_disabled_scrape_lots(tmp_path: Path) -> None:
    db, lake = _setup_storage(tmp_path)
    sellers = SellersRepository(db, lake)
    queries = AnalyticsQueries(db)

    t1 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)

    # 1. Profile-only seller has no reviews snapshot -> completeness=None and is_complete=False
    prof = ParsedProfileHtml(
        seller_id=4001,
        username="ProfileOnly",
        status_text="Online",
        registered_at_text="01.01.2022",
        rating=5.0,
        reviews_count=12,
        lots=(ParsedLot(lot_id=8001, section_name="Steam", title="Active", price_minor=10000),),
        observed_at_utc=t1,
    )
    raw_bytes = b"<html><body>4001</body></html>"
    snap_p1, _cnt, obs1 = sellers.save_profile_html(prof, raw_bytes, observed_at_explicit=True)
    assert obs1 == t1

    # Re-saving identical bytes without explicit observed_at returns the locked original date
    prof_dup = ParsedProfileHtml(
        seller_id=4001,
        username="ProfileOnly",
        status_text="Online",
        registered_at_text="01.01.2022",
        rating=5.0,
        reviews_count=12,
        lots=(ParsedLot(lot_id=8001, section_name="Steam", title="Active", price_minor=10000),),
        observed_at_utc=t2,
    )
    snap_p2, _cnt2, obs2 = sellers.save_profile_html(prof_dup, raw_bytes, observed_at_explicit=False)
    assert snap_p2 == snap_p1
    assert obs2 == t1

    card_only_profile = queries.get_seller_card(4001)
    assert card_only_profile is not None
    assert card_only_profile.has_reviews_snapshot is False
    assert card_only_profile.completeness is None
    assert card_only_profile.is_complete is False

    # 2. Scrape with disabled lot sets is_active = 0; subsequent scrape re-enabling sets is_active = 1
    lot_enabled = ParsedLot(lot_id=8002, section_name="Steam", title="Enabled", price_minor=15000, is_disabled=False)
    lot_disabled = ParsedLot(lot_id=8003, section_name="Steam", title="Disabled", price_minor=15000, is_disabled=True)
    snap_s1 = sellers.save_scraped_seller(
        ScrapedSeller(
            seller_id=4002,
            username="DisabledTest",
            collected_at_utc=t1,
            currency="RUB",
            total_reviews=1,
            categories=(
                CategoryData(
                    name="Steam",
                    reviews=(ParsedReview("Steam", 15000, 5, "ok", "today"),),
                    candidate_lots=(lot_enabled,),
                ),
            ),
            active_lots=(lot_enabled, lot_disabled),
        )
    )
    with db.connection(readonly=True) as conn:
        active_map = {
            int(r["id"]): int(r["is_active"])
            for r in conn.execute("SELECT id, is_active FROM lots WHERE seller_id = 4002").fetchall()
        }
        assert active_map == {8002: 1, 8003: 0}

    # Newer scrape re-enables 8003 and disables 8002
    sellers.save_scraped_seller(
        ScrapedSeller(
            seller_id=4002,
            username="DisabledTest",
            collected_at_utc=t2,
            currency="RUB",
            total_reviews=1,
            categories=(
                CategoryData(
                    name="Steam",
                    reviews=(ParsedReview("Steam", 15000, 5, "ok", "today"),),
                ),
            ),
            active_lots=(
                ParsedLot(lot_id=8002, section_name="Steam", title="Enabled", price_minor=15000, is_disabled=True),
                ParsedLot(lot_id=8003, section_name="Steam", title="Disabled", price_minor=15000, is_disabled=False),
            ),
        )
    )
    with db.connection(readonly=True) as conn:
        active_map2 = {
            int(r["id"]): int(r["is_active"])
            for r in conn.execute("SELECT id, is_active FROM lots WHERE seller_id = 4002").fetchall()
        }
        assert active_map2 == {8002: 0, 8003: 1}

    # Explicit snapshot_id lookup works cleanly
    explicit_card = queries.get_seller_card(4002, snapshot_id=snap_s1)
    assert explicit_card is not None
    assert explicit_card.collected_at_utc == t1

    # max_age_seconds validation rejects NaN, Inf, negative
    for bad_age in (float("nan"), float("inf"), -1.0):
        with pytest.raises(ValueError, match="max_age_seconds"):
            sellers.get_latest_complete_snapshot_id(4002, max_age_seconds=bad_age)

    # 3. Legacy snapshot without currency in metadata_json defaults to RUB (skipped in USD market report)
    with db.transaction() as conn:
        conn.execute("INSERT INTO sellers (id, name, rating, reviews_count) VALUES (4003, 'LegacyNoCurr', 5.0, 1)")
        conn.execute(
            """
            INSERT INTO raw_snapshots (source_type, external_id, seller_id, content_sha256, parser_status, fetched_at_utc, metadata_json)
            VALUES ('seller_snapshot_v2', '4003', 4003, 'legacy-no-curr', 'success', ?, '{"collected_at":"2026-12-12T10:00:00+00:00"}')
            """,
            (t3.isoformat(),),
        )
        legacy_snap = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO reviews (raw_snapshot_id, review_index, seller_id, category_text, price_minor) VALUES (?, 0, 4003, 'Steam', 20000)",
            (legacy_snap,),
        )

    usd_market = queries.get_market_analytics(currency="USD")
    assert usd_market.complete_sellers_count == 0
    assert usd_market.skipped_non_rub_sellers == 2  # 4002 (RUB) + 4003 (legacy missing currency -> RUB)


def test_cleanup_preserves_raw_blob_when_reference_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    db, lake = _setup_storage(tmp_path)
    orders_repo = OrdersRepository(db, lake)
    sellers_repo = SellersRepository(db, lake)

    order_blob = lake.save("own_orders", b"<html>orders</html>", extension="html")
    profile_blob = lake.save("profile", b"<html>profile</html>", extension="html")

    def _fail_readonly(*args: object, **kwargs: object) -> object:
        raise sqlite3.OperationalError("simulated readonly failure")

    monkeypatch.setattr(db, "connection", _fail_readonly)
    with caplog.at_level(logging.WARNING):
        orders_repo._cleanup_orphan_blob(order_blob)
        sellers_repo._cleanup_orphan_blob(profile_blob)

    assert order_blob.path.is_file(), "own_orders raw blob must not be deleted on sqlite3.Error"
    assert profile_blob.path.is_file(), "profile raw blob must not be deleted on sqlite3.Error"
    assert sum("reference check failed" in r.message for r in caplog.records) == 2

    # Also verify seller repository validation branches on missing DB / bad inputs
    missing_dir = tmp_path / "missing" / "data"
    missing_db = Database(
        Settings(
            data_dir=missing_dir,
            db_path=missing_dir / "funpay_parser.sqlite3",
            raw_dir=missing_dir / "raw",
            logs_dir=missing_dir / "logs",
            proxies_file=tmp_path / "missing" / "proxies.txt",
        )
    )
    missing_sellers = SellersRepository(missing_db, None)
    assert missing_sellers.get_latest_complete_snapshot_id(1) is None
    with pytest.raises(ValueError, match="seller_id"):
        missing_sellers.save_scraped_seller(
            ScrapedSeller(
                seller_id=0,
                username="bad",
                collected_at_utc=datetime(2026, 12, 16, tzinfo=timezone.utc),
                currency="RUB",
                total_reviews=0,
                categories=(),
                active_lots=(),
            )
        )
    with pytest.raises(ValueError, match="failed"):
        missing_sellers.save_scraped_seller(
            ScrapedSeller(
                seller_id=1,
                username="bad",
                collected_at_utc=datetime(2026, 12, 16, tzinfo=timezone.utc),
                currency="RUB",
                total_reviews=0,
                categories=(),
                active_lots=(),
                status=SnapshotStatus.FAILED,
            )
        )
    profile = ParsedProfileHtml(
        seller_id=1,
        username="u",
        status_text=None,
        registered_at_text=None,
        rating=None,
        reviews_count=0,
        observed_at_utc=datetime(2026, 12, 16, tzinfo=timezone.utc),
        lots=(ParsedLot(lot_id=0, section_name="S", title="t", price_minor=100),),
    )
    with pytest.raises(RuntimeError, match="RawLake"):
        missing_sellers.save_profile_html(profile, b"<html/>")
    with pytest.raises(ValueError, match="lot_id"):
        sellers_repo.save_profile_html(profile, b"<html/>")
    with pytest.raises(ValueError, match="seller_id"):
        sellers_repo.save_profile_html(
            ParsedProfileHtml(
                seller_id=0,
                username="u",
                status_text=None,
                registered_at_text=None,
                rating=None,
                reviews_count=0,
                observed_at_utc=datetime(2026, 12, 16, tzinfo=timezone.utc),
                lots=(),
            ),
            b"<html/>",
        )
