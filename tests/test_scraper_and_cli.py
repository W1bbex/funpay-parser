"""Behavioral regression tests for scraper client, engine runner, fetch_ids, and show_seller."""
from __future__ import annotations

import asyncio
import json
from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.cells import cell_len
from rich.console import Console

from funpay_analytics.engine.runner import DEFAULT_MAX_CONCURRENCY, mass_parse, parse_worker, run_pipeline
from funpay_analytics.scraper.client import ScraperNotFoundError, fetch_seller_reviews
from funpay_analytics.storage.db import get_db, init_db


def test_fetch_seller_reviews_stops_immediately_on_404_tls_and_duplicate_cursor():
    class Batch:
        def __init__(self, next_id: str | None) -> None:
            self.reviews = []
            self.next_review_id = next_id

    # 1. Immediate stop on 404 (1 POST, no 4 retries)
    client_404 = AsyncMock()
    resp_404 = MagicMock(status_code=404)
    client_404.post.return_value = resp_404

    with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
        res = asyncio.run(
            fetch_seller_reviews(client_404, "10", "10", Batch("cur1"), headers={})
        )
    assert res is None
    assert client_404.post.await_count == 1

    # 2. Immediate stop on TLS error (1 POST, no 4 retries)
    client_tls = AsyncMock()
    client_tls.post.side_effect = Exception("curl: (35) TLS connect error via socks5://u:p@1.2.3.4:1080")
    with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
        res_tls = asyncio.run(
            fetch_seller_reviews(client_tls, "10", "10", Batch("cur1"), headers={}, proxy="socks5://u:p@1.2.3.4:1080")
        )
    assert res_tls is None
    assert client_tls.post.await_count == 1

    # 3. Repeated cursor guard stops pagination loop after non-empty page
    class ReviewItem:
        def __init__(self, category_str: str, price: float) -> None:
            self.date_text = "Сегодня"
            self.category_str = category_str
            self.order_total = MagicMock(value=price)
            self.rating = 5
            self.text = "Отлично"
            self.reply = None

    class NonEmptyBatch:
        def __init__(self, next_id: str | None, reviews: list[ReviewItem]) -> None:
            self.reviews = reviews
            self.next_review_id = next_id

    client_loop = AsyncMock()
    resp_ok = MagicMock(status_code=200, text="<html></html>")
    client_loop.post.return_value = resp_ok
    parser_cls = MagicMock()
    parser_cls.return_value.parse.return_value = NonEmptyBatch(
        "same_cursor", [ReviewItem("Keys", 100.0)]
    )

    with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
        res_loop = asyncio.run(
            fetch_seller_reviews(
                client_loop,
                "10",
                "10",
                NonEmptyBatch("same_cursor", [ReviewItem("Keys", 50.0)]),
                headers={},
                reviews_parser_cls=parser_cls,
            )
        )
    assert res_loop is not None
    cats_loop, total_loop, truncated_loop = res_loop
    assert total_loop == 2
    assert len(cats_loop["Keys"]) == 2
    assert truncated_loop is True
    assert client_loop.post.await_count == 1


def test_parse_worker_404_marks_not_found_without_killing_worker_and_masks_proxy_stats(tmp_path):
    async def _run():
        queue: asyncio.Queue[str] = asyncio.Queue()
        for uid in ("4041", "4042", "4043", "4044", "2001"):
            queue.put_nowait(uid)

        async def fake_parser(client, user_id, proxy=None, user_agent=None, raise_not_found=False):
            if user_id.startswith("404"):
                if raise_not_found:
                    raise ScraperNotFoundError()
                return None
            return {"total_reviews": 3, "categories": {}}

        mock_session = AsyncMock()
        mock_session.__aenter__.return_value = mock_session
        session_cls = MagicMock(return_value=mock_session)

        library: dict = {}
        stats: dict = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}}

        await parse_worker(
            1,
            "1.2.3.4:8080",
            "socks5://secretuser:secretpass@1.2.3.4:8080",
            queue,
            [],
            library,
            stats,
            base_dir=str(tmp_path),
            profile_parser=fake_parser,
            session_cls=session_cls,
            sleep_fn=AsyncMock(),
        )
        assert queue.empty()
        assert library["4041"]["status"] == "not_found"
        assert library["2001"]["status"] == "completed"
        assert stats["errors"] == 0
        assert "1.2.3.4:8080" in stats["proxy_success"]
        for key in stats["proxy_success"]:
            assert "secretpass" not in key

    asyncio.run(_run())


def test_mass_parse_cancels_all_workers_on_unexpected_exception(tmp_path):
    (tmp_path / "queue.txt").write_text("101:5\n102:5\n", encoding="utf-8")
    cancelled_flags: list[bool] = []

    async def worker_with_boom(worker_id, *args, **kwargs):
        if worker_id == 1:
            raise RuntimeError("boom")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled_flags.append(True)
            raise

    async def _run():
        with pytest.raises(RuntimeError, match="boom"):
            await mass_parse(
                {},
                {},
                base_dir=str(tmp_path),
                worker_fn=worker_with_boom,
                ranker=AsyncMock(return_value=[{"name": "p1", "url": None}, {"name": "p2", "url": None}]),
                proxy_loader=lambda: [],
            )

    asyncio.run(_run())
    assert cancelled_flags == [True]


def test_run_pipeline_returns_false_if_market_report_write_fails(tmp_path, monkeypatch):
    reports_dir = tmp_path / "reports_v2"
    reports_dir.mkdir()
    (reports_dir / "seller_1.json").write_text(json.dumps({"total_reviews": 1, "categories": {}}), encoding="utf-8")

    monkeypatch.setattr(
        "funpay_analytics.engine.runner.atomic_write_json",
        lambda path, data: False if "market_report" in str(path) else True,
    )
    ok = asyncio.run(run_pipeline(base_dir=str(tmp_path), mass_parser=AsyncMock(return_value=[])))
    assert ok is False


def test_fetch_ids_fail_closed_and_preserves_queue_on_total_failure(tmp_path):
    import fetch_ids

    (tmp_path / "proxies.txt").write_text("1.2.3.4:8080\n", encoding="utf-8")
    (tmp_path / "bad_rmthub.txt").write_text("http://1.2.3.4:8080\n", encoding="utf-8")

    ok_banned = asyncio.run(fetch_ids.main(target_count=20, base_dir=str(tmp_path)))
    assert ok_banned is False

    # 100% page failure must NOT overwrite queue.txt
    (tmp_path / "bad_rmthub.txt").unlink()
    (tmp_path / "proxies.txt").unlink()
    q_file = tmp_path / "queue.txt"
    q_file.write_text("777:99\n", encoding="utf-8")

    with patch("fetch_ids.fetch_page", new=AsyncMock(return_value=[])):
        ok_fail = asyncio.run(fetch_ids.main(target_count=20, reset_queue=True, base_dir=str(tmp_path)))
    assert ok_fail is False
    assert q_file.read_text(encoding="utf-8") == "777:99\n"


def test_show_seller_prefers_explicit_json_and_rejects_missing_or_invalid_args(tmp_path, monkeypatch):
    import show_seller

    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "seller.sqlite3"))
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name, reviews_count) VALUES (12345, 'FromSQLite', 10)")
        conn.commit()

    json_file = tmp_path / "seller_12345.json"
    json_file.write_text(
        json.dumps({"seller_id": "12345", "username": "FromJSON", "total_reviews": 1, "categories": {}}),
        encoding="utf-8",
    )

    out_buf = StringIO()
    monkeypatch.setattr(show_seller, "console", Console(file=out_buf, force_terminal=False))
    monkeypatch.setattr("sys.argv", ["show_seller.py", str(json_file)])
    show_seller.main()
    assert "FromJSON" in out_buf.getvalue()
    assert "FromSQLite" not in out_buf.getvalue()

    err_buf = StringIO()
    missing_report = tmp_path / "missing_report.json"
    wrap_width = cell_len(f"❌ Файл отчета {missing_report} не") + 1
    monkeypatch.setattr(show_seller, "console", Console(file=err_buf, force_terminal=False, width=wrap_width))
    monkeypatch.setattr("sys.argv", ["show_seller.py", str(missing_report)])
    show_seller.main()
    rendered = " ".join(err_buf.getvalue().split())
    assert "не найден" in rendered
    assert "14273448" not in rendered


def test_mass_parse_serializes_in_flight_background_save_with_final_save(tmp_path, monkeypatch):
    import threading
    from funpay_analytics.core import atomic_write_json as real_atomic_write_json

    (tmp_path / "queue.txt").write_text("501:1\n", encoding="utf-8")
    bg_entered = threading.Event()
    release_bg = threading.Event()
    active_writers = 0
    max_concurrent_writers = 0
    writer_guard = threading.Lock()
    orig_sleep = asyncio.sleep

    async def fast_bg_sleep(delay):
        if delay >= 30:
            await orig_sleep(0)
            return
        await orig_sleep(0)

    def tracked_atomic_write(path, data):
        nonlocal active_writers, max_concurrent_writers
        if str(path).endswith("library_v2.json"):
            with writer_guard:
                active_writers += 1
                max_concurrent_writers = max(max_concurrent_writers, active_writers)
            try:
                if "501" not in data:
                    bg_entered.set()
                    release_bg.wait(timeout=3.0)
                return real_atomic_write_json(path, data)
            finally:
                with writer_guard:
                    active_writers -= 1
        return real_atomic_write_json(path, data)

    async def fake_worker(worker_id, ip_name, proxy_url, queue, results, library, stats, *args, **kwargs):
        uid = await queue.get()
        bg_entered.wait(timeout=3.0)
        library[uid] = {"status": "completed", "reviews": 4}
        queue.task_done()
        # Release slow background writer right as worker exits so cancellation races with it
        threading.Timer(0.05, release_bg.set).start()

    monkeypatch.setattr("funpay_analytics.engine.runner.asyncio.sleep", fast_bg_sleep)
    monkeypatch.setattr("funpay_analytics.engine.runner.atomic_write_json", tracked_atomic_write)

    library: dict = {}
    stats: dict = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "failed_count": 0, "proxy_success": {}}
    asyncio.run(
        mass_parse(
            library,
            stats,
            base_dir=str(tmp_path),
            worker_fn=fake_worker,
            ranker=AsyncMock(return_value=[{"name": "direct", "url": None}]),
            proxy_loader=lambda: [],
        )
    )
    release_bg.set()
    assert max_concurrent_writers == 1
    persisted = json.loads((tmp_path / "library_v2.json").read_text(encoding="utf-8"))
    assert persisted == {"501": {"status": "completed", "reviews": 4}}


def test_run_pipeline_returns_false_when_final_library_save_fails(tmp_path, monkeypatch):
    (tmp_path / "queue.txt").write_text("701:5\n", encoding="utf-8")

    async def fake_worker(worker_id, ip_name, proxy_url, queue, results, library, stats, *args, **kwargs):
        uid = await queue.get()
        library[uid] = {"status": "completed", "reviews": 5}
        stats["parsed_count"] = stats.get("parsed_count", 0) + 1
        queue.task_done()

    monkeypatch.setattr(
        "funpay_analytics.engine.runner.atomic_write_json",
        lambda path, data: False if str(path).endswith("library_v2.json") else True,
    )

    async def fake_mass_parse(library, stats, base_dir=None):
        return await mass_parse(
            library,
            stats,
            base_dir=base_dir,
            worker_fn=fake_worker,
            ranker=AsyncMock(return_value=[{"name": "direct", "url": None}]),
            proxy_loader=lambda: [],
        )

    ok = asyncio.run(run_pipeline(base_dir=str(tmp_path), mass_parser=fake_mass_parse))
    assert ok is False


def test_parse_profile_records_collected_at_and_worker_marks_partial_on_repeated_cursor(tmp_path):
    from datetime import datetime
    from funpay_analytics.scraper.client import parse_profile

    class ReviewObj:
        date_text = "Сегодня"
        category_str = "Steam"
        order_total = MagicMock(value=100.0)
        rating = 5
        text = "ok"
        reply = None

    class BatchObj:
        def __init__(self, uid, next_id, revs):
            self.user_id = uid
            self.next_review_id = next_id
            self.reviews = revs

    client = AsyncMock()
    client.get.return_value = MagicMock(status_code=200, text="<span class='mr4'>PartialSeller</span>")
    client.post.return_value = MagicMock(status_code=200, text="<html></html>")
    parser_cls = MagicMock()
    parser_cls.return_value.parse.side_effect = [
        BatchObj("909", "cur_1", [ReviewObj()]),
        BatchObj("909", "cur_1", [ReviewObj()]),
    ]

    with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
        profile = asyncio.run(parse_profile(client, "909", reviews_parser_cls=parser_cls))

    assert profile is not None
    assert profile["status"] == "partial"
    assert profile["pagination_truncated"] is True
    assert isinstance(profile.get("collected_at"), str)
    datetime.fromisoformat(profile["collected_at"])

    async def _run_worker():
        queue: asyncio.Queue[str] = asyncio.Queue()
        queue.put_nowait("909")
        mock_session = AsyncMock()
        mock_session.__aenter__.return_value = mock_session
        library: dict = {}
        stats: dict = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}}
        await parse_worker(
            1,
            "direct",
            None,
            queue,
            [],
            library,
            stats,
            base_dir=str(tmp_path),
            profile_parser=AsyncMock(return_value=profile),
            session_cls=MagicMock(return_value=mock_session),
            sleep_fn=AsyncMock(),
        )
        assert queue.empty()
        assert library["909"] == {"status": "partial", "reviews": 2}
        assert stats["errors"] == 0
        assert (tmp_path / "reports_v2" / "seller_909.json").exists()

    asyncio.run(_run_worker())


def test_mass_parse_caps_worker_concurrency_and_validates_limit(tmp_path):
    queue_lines = "\n".join(f"{1000 + i}:1" for i in range(70)) + "\n"
    (tmp_path / "queue.txt").write_text(queue_lines, encoding="utf-8")

    large_proxy_pool = [{"name": f"p{i}", "url": f"http://p{i}:8080"} for i in range(55)]

    async def _run_with_cap(max_concurrency=None, ips=None):
        spawned_workers: list[int] = []
        active = 0
        peak_active = 0

        async def tracking_worker(worker_id, ip_name, proxy_url, queue, results, library, stats, *args, **kwargs):
            nonlocal active, peak_active
            spawned_workers.append(worker_id)
            active += 1
            peak_active = max(peak_active, active)
            try:
                await asyncio.sleep(0)
                while not queue.empty():
                    try:
                        uid = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    library[uid] = {"status": "completed", "reviews": 1}
                    queue.task_done()
            finally:
                active -= 1

        library: dict = {}
        stats: dict = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "failed_count": 0, "proxy_success": {}}
        await mass_parse(
            library,
            stats,
            base_dir=str(tmp_path),
            worker_fn=tracking_worker,
            ranker=AsyncMock(return_value=ips if ips is not None else large_proxy_pool),
            proxy_loader=lambda: [],
            max_concurrency=max_concurrency,
        )
        return spawned_workers, peak_active

    # Default cap limits 55 proxies to DEFAULT_MAX_CONCURRENCY (20)
    spawned_default, peak_default = asyncio.run(_run_with_cap())
    assert DEFAULT_MAX_CONCURRENCY == 20
    assert len(spawned_default) == DEFAULT_MAX_CONCURRENCY
    assert peak_default <= DEFAULT_MAX_CONCURRENCY

    # Explicit smaller cap overrides default
    spawned_custom, peak_custom = asyncio.run(_run_with_cap(max_concurrency=5))
    assert len(spawned_custom) == 5
    assert peak_custom <= 5

    # Fewer available proxies than cap spawns only available count
    small_pool = [{"name": f"s{i}", "url": f"http://s{i}:8080"} for i in range(4)]
    spawned_small, _ = asyncio.run(_run_with_cap(max_concurrency=12, ips=small_pool))
    assert len(spawned_small) == 4

    # Invalid concurrency values fail fast
    for bad_cap in (0, -2, True):
        with pytest.raises(ValueError, match="max_concurrency"):
            asyncio.run(_run_with_cap(max_concurrency=bad_cap))
