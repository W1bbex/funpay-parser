"""Behavioral regression tests for scraper client, engine runner, fetch_ids, and show_seller."""
from __future__ import annotations

import asyncio
import json
from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError
from rich.cells import cell_len
from rich.console import Console

import fetch_ids
import parser as fp_parser
import show_seller
from funpay_analytics.engine.runner import DEFAULT_MAX_CONCURRENCY, mass_parse, parse_worker, run_pipeline
from funpay_analytics.scraper import client as scraper_client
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
    (reports_dir / "seller_1.json").write_text(json.dumps({"seller_id": 1, "total_reviews": 1, "categories": {}}), encoding="utf-8")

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


def test_get_review_interval_zero_negative():
    assert fp_parser.get_review_interval(0.0) is None
    assert fp_parser.get_review_interval(-50.0) is None
    assert fp_parser.get_review_interval(-1.0) is None


def test_funpay_cookies_currency_rub():
    assert fp_parser.FUNPAY_COOKIES.get("cy") == "rub"
    assert fp_parser.FUNPAY_COOKIES.get("locale") == "ru"


def test_show_seller_main_handles_missing_report(tmp_path, monkeypatch):
    monkeypatch.setattr(show_seller, "BASE_DIR", tmp_path)
    monkeypatch.setattr(show_seller.time, "sleep", lambda *_: None)
    output = StringIO()
    monkeypatch.setattr(show_seller, "console", Console(file=output))
    monkeypatch.setattr("sys.argv", ["show_seller.py", "9999999999"])
    show_seller.main()
    rendered = output.getvalue()
    assert "не найден" in rendered or "Файл отчета" in rendered


def test_parse_worker_single_bad_seller_does_not_abort_subsequent_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(fp_parser, "BASE_DIR", str(tmp_path))

    async def _run():
        queue = asyncio.Queue()
        queue.put_nowait("bad_seller")
        queue.put_nowait("good_seller")

        library = {}
        stats = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}, "failed_count": 0}
        retry_map = {}

        async def fake_parse_profile(client, uid, *args, **kwargs):
            if uid == "bad_seller":
                return None
            return {"total_reviews": 5, "categories": {}}

        with patch("parser.parse_profile", side_effect=fake_parse_profile):
            with patch("parser.requests.AsyncSession") as mock_session_cls:
                mock_session = AsyncMock()
                mock_session.__aenter__.return_value = mock_session
                mock_session_cls.return_value = mock_session
                with patch("parser.atomic_write_json", return_value=True):
                    with patch("parser.asyncio.sleep", new=AsyncMock()):
                        await fp_parser.parse_worker(
                            1, "test-ip", "http://fake-proxy:8080", queue, [], library, stats, retry_map
                        )

        assert library["bad_seller"]["status"] == "failed"
        assert library["good_seller"]["status"] == "completed"
        assert stats["parsed_count"] == 1
        assert queue.empty()

    asyncio.run(_run())


def test_library_read_error_aborts_without_overwriting(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fp_parser, "BASE_DIR", str(tmp_path))
    lib_file = tmp_path / "library_v2.json"
    original_content = '["not", "a", "dict"]'
    lib_file.write_text(original_content, encoding="utf-8")

    success = asyncio.run(fp_parser.main_async())
    assert success is False
    assert lib_file.read_text(encoding="utf-8") == original_content


def test_main_async_returns_false_on_interruption(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fp_parser, "BASE_DIR", str(tmp_path))

    async def raise_interrupt(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(fp_parser, "mass_parse", raise_interrupt)
    success = asyncio.run(fp_parser.main_async())
    assert success is False


def test_parse_worker_waits_for_peer_reenqueued_tasks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fp_parser, "BASE_DIR", str(tmp_path))

    async def _run():
        queue = asyncio.Queue()
        library = {}
        stats = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}, "failed_count": 0}
        retry_map = {}
        active_workers = [1]  # Simulate peer worker currently in-flight

        async def fake_parse_profile(client, uid, *args, **kwargs):
            return {"total_reviews": 10, "categories": {}}

        async def peer_simulator():
            await asyncio.sleep(0.05)
            queue.put_nowait("seller_delayed")
            active_workers[0] = 0

        with patch("parser.parse_profile", side_effect=fake_parse_profile):
            with patch("parser.requests.AsyncSession") as mock_session_cls:
                mock_session = AsyncMock()
                mock_session.__aenter__.return_value = mock_session
                mock_session_cls.return_value = mock_session
                with patch("parser.atomic_write_json", return_value=True):
                    with patch("parser.asyncio.sleep", new=AsyncMock()):
                        worker_task = asyncio.create_task(
                            fp_parser.parse_worker(1, "test-ip", None, queue, [], library, stats, retry_map, active_workers)
                        )
                        await peer_simulator()
                        await worker_task

        assert "seller_delayed" in library
        assert library["seller_delayed"]["status"] == "completed"

    asyncio.run(_run())


def test_fetch_page_retries_on_empty_200_ok(tmp_path, monkeypatch):
    call_count = 0

    class MockResp:
        def __init__(self, status_code, text):
            self.status_code = status_code
            self.text = text

    async def fake_get(url):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # 200 OK challenge page with no seller links
            return MockResp(200, "<html><body><div>Verification required</div></body></html>")
        # 200 OK real page
        return MockResp(200, '<html><body><a href="/ru/funpay/99999"><span class="MuiChip-label">50</span></a></body></html>')

    async def _run():
        sem = asyncio.Semaphore(1)
        good_proxies = set()
        bad_proxies = set()
        pool = ["http://p1:8080"]

        mock_session = AsyncMock()
        mock_session.get.side_effect = fake_get
        mock_session.__aenter__.return_value = mock_session

        with patch("fetch_ids.requests.AsyncSession", return_value=mock_session):
            with patch("fetch_ids.asyncio.sleep", new=AsyncMock()):
                with patch("fetch_ids.atomic_write_lines", return_value=True):
                    res = await fetch_ids.fetch_page(1, pool, good_proxies, bad_proxies, str(tmp_path), sem)

        assert res == [("99999", 50)]
        assert call_count == 2

    asyncio.run(_run())


def test_parse_profile_handles_malformed_reviews_markup():
    mock_client = AsyncMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = '<html><body><span class="mr4">TestSeller</span></body></html>'
    mock_client.get.return_value = mock_resp

    with patch("parser.ReviewsParser") as mock_reviews_cls:
        mock_parser = MagicMock()
        mock_parser.parse.side_effect = IndexError("Malformed review node list")
        mock_reviews_cls.return_value = mock_parser

        res = asyncio.run(fp_parser.parse_profile(mock_client, "123456"))
        assert res is None


def test_fetch_ids_reset_queue_ignores_existing_queue_file(tmp_path):
    q_file = tmp_path / "queue.txt"
    q_file.write_text("999999:10\n", encoding="utf-8")

    async def _test():
        with patch("fetch_ids.load_proxies", return_value=[]):
            with patch("fetch_ids.fetch_page", new=AsyncMock(return_value=[("12345", 50)])):
                ok = await fetch_ids.main(target_count=20, reset_queue=True, base_dir=str(tmp_path))
                assert ok is True

    asyncio.run(_test())

    content = q_file.read_text(encoding="utf-8")
    assert "12345:50" in content
    assert "999999" not in content


def test_runner_parse_worker_guarantees_cleanup_on_cancel():
    queue = asyncio.Queue()
    queue.put_nowait("111")
    active_workers = [0]

    async def cancelled_parser(*args, **kwargs):
        raise asyncio.CancelledError()

    mock_session = AsyncMock()
    mock_session.__aenter__.return_value = mock_session
    mock_session_cls = MagicMock(return_value=mock_session)

    async def _run():
        task = asyncio.create_task(
            parse_worker(
                1,
                "Direct",
                None,
                queue,
                [],
                {},
                {},
                active_workers=active_workers,
                profile_parser=cancelled_parser,
                session_cls=mock_session_cls,
            )
        )
        await asyncio.sleep(0.01)
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())
    assert active_workers[0] == 0


def test_runner_mass_parse_propagates_base_dir_to_worker(tmp_path):
    q_file = tmp_path / "queue.txt"
    q_file.write_text("222:1\n", encoding="utf-8")

    passed_base_dirs = []

    async def mock_worker(*args, **kwargs):
        passed_base_dirs.append(args[9] if len(args) > 9 else kwargs.get("base_dir"))
        queue = args[3]
        queue.get_nowait()
        queue.task_done()

    async def _run():
        await mass_parse(
            {},
            {},
            base_dir=str(tmp_path),
            worker_fn=mock_worker,
            ranker=AsyncMock(return_value=[{"name": "Local", "url": None}]),
            proxy_loader=lambda: [],
        )

    asyncio.run(_run())
    assert len(passed_base_dirs) == 1
    assert passed_base_dirs[0] == str(tmp_path)


def test_client_parse_profile_retries_on_transient_network_error():
    mock_client = AsyncMock()
    call_count = [0]

    async def mock_get(url, *args, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            raise Exception("curl: (28) Connection timeout")
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "<html><span class='mr4'>TestUser</span></html>"
        return resp

    mock_client.get = mock_get

    async def _run():
        mock_p = MagicMock()
        mock_p.return_value.parse.return_value = MagicMock(user_id=123)
        with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
            with patch("funpay_analytics.scraper.client.extract_profile_lots", return_value=[]):
                with patch("funpay_analytics.scraper.client.fetch_seller_reviews", return_value=({}, 0)):
                    return await scraper_client.parse_profile(mock_client, "123", reviews_parser_cls=mock_p)

    res = asyncio.run(_run())
    assert res is not None
    assert res["username"] == "TestUser"
    assert call_count[0] == 2


def test_client_sec_ch_ua_platform_matches_user_agent():
    captured_headers = []
    mock_client = AsyncMock()

    async def mock_get(url, *args, **kwargs):
        captured_headers.append(kwargs.get("headers", {}))
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "<html><span class='mr4'>MacUser</span></html>"
        return resp

    mock_client.get = mock_get

    async def _run():
        mac_ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        mock_p = MagicMock()
        mock_p.return_value.parse.return_value = MagicMock(user_id=123)
        with patch("funpay_analytics.scraper.client.extract_profile_lots", return_value=[]):
            with patch("funpay_analytics.scraper.client.fetch_seller_reviews", return_value=({}, 0)):
                await scraper_client.parse_profile(mock_client, "123", user_agent=mac_ua, reviews_parser_cls=mock_p)

    asyncio.run(_run())
    assert len(captured_headers) == 1
    assert captured_headers[0]["Sec-Ch-Ua-Platform"] == '"macOS"'


def test_client_parse_profile_does_not_treat_port_40400_as_http_404():
    mock_client = AsyncMock()
    attempts = [0]

    async def mock_get(url, *args, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise CurlConnectionError("Failed to connect to 127.0.0.1 port 40400", code=7)
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "<html><span class='mr4'>RecoveredUser</span></html>"
        return resp

    mock_client.get = mock_get

    async def _run():
        mock_p = MagicMock()
        mock_p.return_value.parse.return_value = MagicMock(user_id=123)
        with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()) as mock_sleep:
            with patch("funpay_analytics.scraper.client.extract_profile_lots", return_value=[]):
                with patch("funpay_analytics.scraper.client.fetch_seller_reviews", return_value=({}, 0)):
                    res = await scraper_client.parse_profile(mock_client, "123", reviews_parser_cls=mock_p)
                    return res, mock_sleep.call_count

    res, sleep_calls = asyncio.run(_run())
    assert res is not None
    assert res["username"] == "RecoveredUser"
    assert attempts[0] == 2
    assert sleep_calls == 1


def test_client_parse_profile_404_does_not_retry_and_429_backs_off():
    mock_client = AsyncMock()
    calls_404 = [0]

    async def mock_get_404(url, *args, **kwargs):
        calls_404[0] += 1
        resp = MagicMock()
        resp.status_code = 404
        return resp

    mock_client.get = mock_get_404
    res_404 = asyncio.run(scraper_client.parse_profile(mock_client, "404"))
    assert res_404 is None
    assert calls_404[0] == 1

    calls_429 = [0]

    async def mock_get_429(url, *args, **kwargs):
        calls_429[0] += 1
        resp = MagicMock()
        resp.status_code = 429
        return resp

    mock_client.get = mock_get_429
    sleep_delays = []

    async def fake_sleep(delay):
        sleep_delays.append(delay)

    with patch("funpay_analytics.scraper.client.asyncio.sleep", side_effect=fake_sleep):
        res_429 = asyncio.run(scraper_client.parse_profile(mock_client, "429"))
    assert res_429 is None
    assert calls_429[0] == 2
    assert sleep_delays == [5.0]


def test_run_pipeline_returns_false_when_queue_file_missing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fp_parser, "BASE_DIR", str(tmp_path))

    # Intentionally do NOT create queue.txt
    reports_dir = tmp_path / "reports_v2"
    reports_dir.mkdir()
    existing_report = tmp_path / "market_report_v2.json"
    existing_report.write_text('[{"sentinel": true}]', encoding="utf-8")

    ok = asyncio.run(fp_parser.run_pipeline(base_dir=str(tmp_path)))
    assert ok is False
    assert existing_report.read_text(encoding="utf-8") == '[{"sentinel": true}]'


def test_parse_profile_and_worker_mark_truncated_by_max_reviews(tmp_path):
    from types import SimpleNamespace

    from funpay_analytics.engine.runner import parse_worker
    from funpay_analytics.scraper import client as scraper_client

    html_profile = '<html><body><span class="mr4">LimitSeller</span></body></html>'

    class _Item:
        def __init__(self, cat: str, price: float):
            self.date_text = "сегодня в 12:00"
            self.category_str = cat
            self.order_total = SimpleNamespace(value=price)
            self.rating = 5
            self.text = "ok"
            self.reply = None

    def _parser_factory(next_cursor, count):
        class _P:
            def __init__(self, _html):
                pass

            def parse(self):
                return SimpleNamespace(
                    user_id="777",
                    next_review_id=next_cursor,
                    reviews=[_Item("Keys", 10.0) for _ in range(count)],
                )

        return _P

    async def _run():
        mock_client = AsyncMock()
        resp = MagicMock(status_code=200, text=html_profile)
        mock_client.get = AsyncMock(return_value=resp)

        # Case 1: more reviews remain in batch -> truncated_by_limit=True (not partial)
        with patch("funpay_analytics.scraper.client.extract_profile_lots", return_value=[]):
            res_capped = await scraper_client.parse_profile(
                mock_client,
                "777",
                max_reviews=2,
                reviews_parser_cls=_parser_factory(None, 3),
            )
        assert res_capped is not None
        assert res_capped["total_reviews"] == 2
        assert res_capped["truncated_by_limit"] is True
        assert res_capped["max_reviews"] == 2
        assert res_capped.get("status") != "partial"

        # Case 2: exact count with no next cursor -> no truncated_by_limit flag
        with patch("funpay_analytics.scraper.client.extract_profile_lots", return_value=[]):
            res_exact = await scraper_client.parse_profile(
                mock_client,
                "777",
                max_reviews=2,
                reviews_parser_cls=_parser_factory(None, 2),
            )
        assert res_exact is not None
        assert res_exact["total_reviews"] == 2
        assert "truncated_by_limit" not in res_exact

        # Case 3: exact count on page 1 but next_review_id exists -> truncated_by_limit=True
        with patch("funpay_analytics.scraper.client.extract_profile_lots", return_value=[]):
            res_next_page = await scraper_client.parse_profile(
                mock_client,
                "777",
                max_reviews=2,
                reviews_parser_cls=_parser_factory("next_123", 2),
            )
        assert res_next_page is not None
        assert res_next_page["truncated_by_limit"] is True

        # Case 4: worker preserves completed status and forwards truncated_by_limit to library
        queue: asyncio.Queue[str] = asyncio.Queue()
        await queue.put("777")
        library: dict[str, dict] = {}
        stats: dict = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}}
        written_files: dict[str, dict] = {}

        def fake_writer(path, data):
            written_files[path] = data
            return True

        mock_session = AsyncMock()
        mock_session.__aenter__.return_value = mock_session
        session_cls = MagicMock(return_value=mock_session)

        await parse_worker(
            1,
            None,
            None,
            queue,
            [],
            library,
            stats,
            base_dir=str(tmp_path),
            profile_parser=AsyncMock(return_value=res_capped),
            session_cls=session_cls,
            sleep_fn=AsyncMock(),
            atomic_writer=fake_writer,
        )

        assert library["777"]["status"] == "completed"
        assert library["777"]["truncated_by_limit"] is True

    asyncio.run(_run())


def test_parse_profile_404_on_reviews_pagination_does_not_mark_not_found(tmp_path):
    from types import SimpleNamespace

    client = AsyncMock()
    client.get.return_value = MagicMock(status_code=200, text="<span class='mr4'>LiveSeller</span>")
    client.post.return_value = MagicMock(status_code=404)

    parser_cls = MagicMock()
    parser_cls.return_value.parse.return_value = SimpleNamespace(
        user_id="321",
        next_review_id="cur_1",
        reviews=[],
    )

    async def _run():
        with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
            res = await scraper_client.parse_profile(
                client, "321", reviews_parser_cls=parser_cls, raise_not_found=True
            )
        assert res is None

        queue: asyncio.Queue[str] = asyncio.Queue()
        queue.put_nowait("321")
        library: dict = {}
        stats: dict = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "failed_count": 0, "proxy_success": {}}
        mock_session = AsyncMock()
        mock_session.__aenter__.return_value = mock_session

        async def _call_real_parse(sess, uid, **kw):
            return await scraper_client.parse_profile(client, uid, reviews_parser_cls=parser_cls, **kw)

        await parse_worker(
            1,
            "direct",
            None,
            queue,
            [],
            library,
            stats,
            base_dir=str(tmp_path),
            profile_parser=_call_real_parse,
            session_cls=MagicMock(return_value=mock_session),
            sleep_fn=AsyncMock(),
        )
        assert library["321"]["status"] == "failed"
        assert stats.get("not_found_count", 0) == 0

    asyncio.run(_run())


def test_fetch_seller_reviews_empty_page_with_cursor_marks_pagination_truncated():
    from types import SimpleNamespace

    class _Item:
        date_text = "Сегодня"
        category_str = "Steam"
        order_total = SimpleNamespace(value=50.0)
        rating = 5
        text = "ok"
        reply = None

    client = AsyncMock()
    client.get.return_value = MagicMock(status_code=200, text="<span class='mr4'>Seller</span>")
    client.post.return_value = MagicMock(status_code=200, text="<html></html>")

    parser_cls = MagicMock()
    parser_cls.return_value.parse.side_effect = [
        SimpleNamespace(user_id="654", next_review_id="cur_1", reviews=[_Item()]),
        SimpleNamespace(user_id="654", next_review_id="cur_2", reviews=[]),
    ]

    with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
        res = asyncio.run(scraper_client.parse_profile(client, "654", reviews_parser_cls=parser_cls))

    assert res is not None
    assert res["status"] == "partial"
    assert res["pagination_truncated"] is True
    assert res["total_reviews"] == 1


def test_run_pipeline_returns_false_on_partial_failures(tmp_path):
    (tmp_path / "queue.txt").write_text("1:1\n2:1\n", encoding="utf-8")

    async def fake_mass_parse(library, stats, base_dir=None):
        stats["parsed_count"] = 1
        stats["failed_count"] = 1
        stats["unprocessed_count"] = 0
        return []

    ok = asyncio.run(run_pipeline(base_dir=str(tmp_path), mass_parser=fake_mass_parse))
    assert ok is False


def test_mass_parse_requeues_completed_seller_when_report_missing(tmp_path):
    (tmp_path / "queue.txt").write_text("888:10\n", encoding="utf-8")
    seen_uids: list[str] = []

    async def fake_worker(worker_id, ip_name, proxy_url, queue, results, library, stats, *args, **kwargs):
        while not queue.empty():
            uid = queue.get_nowait()
            seen_uids.append(uid)
            library[uid] = {"status": "completed", "reviews": 10}
            queue.task_done()

    library = {"888": {"status": "completed", "reviews": 10}}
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
    assert seen_uids == ["888"]


def test_mass_parse_forwards_base_dir_to_load_proxies(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    custom = tmp_path / "custom"
    outside.mkdir()
    custom.mkdir()
    (outside / "proxies.txt").write_text("10.0.0.1:8080\n", encoding="utf-8")
    (custom / "proxies.txt").write_text("10.0.0.2:9090\n", encoding="utf-8")
    (custom / "queue.txt").write_text("42:1\n", encoding="utf-8")
    monkeypatch.chdir(outside)

    received_proxies: list[list[str]] = []

    async def fake_ranker(proxy_list):
        received_proxies.append(list(proxy_list))
        return [{"name": "direct", "url": None}]

    async def fake_worker(worker_id, ip_name, proxy_url, queue, results, library, stats, *args, **kwargs):
        while not queue.empty():
            queue.get_nowait()
            queue.task_done()

    asyncio.run(
        mass_parse(
            {},
            {},
            base_dir=str(custom),
            worker_fn=fake_worker,
            ranker=fake_ranker,
        )
    )
    assert received_proxies == [["http://10.0.0.2:9090"]]


def test_fetch_ids_blocks_direct_fallback_when_proxies_exhausted_mid_run(tmp_path):
    (tmp_path / "proxies.txt").write_text("10.0.0.1:8080\n", encoding="utf-8")
    seen_proxies: list[object] = []

    class FakeSession:
        def __init__(self, proxies=None, **kwargs):
            seen_proxies.append(proxies)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url):
            return MagicMock(status_code=403, text="Forbidden")

    with patch("fetch_ids.requests.AsyncSession", FakeSession):
        with patch("fetch_ids.asyncio.sleep", new=AsyncMock()):
            ok = asyncio.run(
                fetch_ids.main(target_count=20, allow_direct_fallback=False, base_dir=str(tmp_path))
            )

    assert ok is False
    assert len(seen_proxies) == 1
    assert seen_proxies[0] == {"http": "http://10.0.0.1:8080", "https": "http://10.0.0.1:8080"}


def test_fetch_ids_parses_spaced_chip_count_without_concatenating_extra_digits(tmp_path):
    html = (
        '<html><body><a href="/ru/funpay/123456">'
        '<span class="MuiChip-label">1\xa0250 отзывов за 7 дней</span>'
        "</a></body></html>"
    )
    mock_session = AsyncMock()
    mock_session.__aenter__.return_value = mock_session
    mock_session.get.return_value = MagicMock(status_code=200, text=html)

    with patch("fetch_ids.requests.AsyncSession", return_value=mock_session):
        with patch("fetch_ids.atomic_write_lines", return_value=True):
            res = asyncio.run(
                fetch_ids.fetch_page(1, ["http://p1:8080"], set(), set(), str(tmp_path))
            )

    assert res == [("123456", 1250)]


def test_fetch_ids_cli_main_exits_nonzero_on_failure(monkeypatch):
    monkeypatch.setattr(fetch_ids, "main", AsyncMock(return_value=False))
    with pytest.raises(SystemExit) as exc_info:
        fetch_ids.cli_main()
    assert exc_info.value.code == 1


def test_fetch_ids_respects_target_count_and_page_order(tmp_path):
    async def fake_fetch_page(page, *args, **kwargs):
        base = (page - 1) * 20
        return [(str(1000 + base + i), 500 - (base + i)) for i in range(20)]

    with patch("fetch_ids.load_proxies", return_value=[]):
        with patch("fetch_ids.fetch_page", side_effect=fake_fetch_page):
            ok = asyncio.run(fetch_ids.main(target_count=50, reset_queue=True, base_dir=str(tmp_path)))

    assert ok is True
    lines = [line.strip() for line in (tmp_path / "queue.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 50
    saved_uids = {line.split(":")[0] for line in lines}
    assert "1049" in saved_uids
    assert "1050" not in saved_uids


def test_show_seller_accepts_profile_url(tmp_path, monkeypatch):
    monkeypatch.setenv("FUNPAY_DB_PATH", str(tmp_path / "seller_url.sqlite3"))
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO sellers (id, name, reviews_count) VALUES (555111, 'UrlSeller', 12)")
        conn.commit()

    out_buf = StringIO()
    monkeypatch.setattr(show_seller, "BASE_DIR", tmp_path)
    monkeypatch.setattr(show_seller, "console", Console(file=out_buf, force_terminal=False))
    monkeypatch.setattr("sys.argv", ["show_seller.py", "https://funpay.com/users/555111/"])
    show_seller.main()

    rendered = out_buf.getvalue()
    assert "UrlSeller" in rendered
    assert "не найден" not in rendered


def test_single_seller_parse_limited_does_not_overwrite_full_report(tmp_path, monkeypatch):
    from funpay_analytics.tui import scraping as tui_scraping

    reports_dir = tmp_path / "reports_v2"
    reports_dir.mkdir(parents=True)
    canonical = reports_dir / "seller_1804150.json"
    full_payload = {"seller_id": "1804150", "username": "FullSeller", "total_reviews": 1000, "categories": {}}
    canonical.write_text(json.dumps(full_payload), encoding="utf-8")

    prompts = iter(["1804150", "10"])
    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(side_effect=lambda *a, **kw: next(prompts)))
    monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
    monkeypatch.setattr(tui_scraping, "load_proxies", lambda *a, **kw: [])
    monkeypatch.setattr(tui_scraping, "console", Console(file=StringIO(), force_terminal=False))

    limited_payload = {
        "schema_version": 2,
        "seller_id": "1804150",
        "username": "FullSeller",
        "total_reviews": 10,
        "truncated_by_limit": True,
        "max_reviews": 10,
        "categories": {},
    }
    monkeypatch.setattr(tui_scraping, "parse_profile", AsyncMock(return_value=limited_payload))

    mock_session = AsyncMock()
    mock_session.__aenter__.return_value = mock_session
    monkeypatch.setattr(tui_scraping.requests, "AsyncSession", MagicMock(return_value=mock_session))

    asyncio.run(tui_scraping.run_single_seller_parse(tmp_path))

    assert json.loads(canonical.read_text(encoding="utf-8"))["total_reviews"] == 1000
    sample_file = reports_dir / "samples" / "seller_1804150_limit_10.json"
    assert sample_file.exists()
    assert json.loads(sample_file.read_text(encoding="utf-8"))["total_reviews"] == 10


def test_show_seller_returns_nonzero_exit_code_on_errors(tmp_path, monkeypatch):
    import subprocess
    import sys

    out_buf = StringIO()
    monkeypatch.setattr(show_seller, "BASE_DIR", tmp_path)
    monkeypatch.setattr(show_seller, "console", Console(file=out_buf, force_terminal=False))

    monkeypatch.setattr("sys.argv", ["show_seller.py", str(tmp_path / "missing.json")])
    assert show_seller.main() == 1

    monkeypatch.setattr("sys.argv", ["show_seller.py", "not-an-id"])
    assert show_seller.main() == 1

    valid_json = tmp_path / "seller_999000.json"
    valid_json.write_text(
        json.dumps({"seller_id": "999000", "username": "OkSeller", "total_reviews": 0, "categories": {}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", ["show_seller.py", str(valid_json)])
    assert show_seller.main() == 0

    proc = subprocess.run(
        [sys.executable, str(show_seller.__file__), str(tmp_path / "absent.json")],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 1



def test_market_summary_uses_one_canonical_report_per_seller(tmp_path):
    from funpay_analytics.engine.runner import _collect_market_summary_sync

    data = {"seller_id": 777, "total_reviews": 1, "categories": {"Steam": {"reviews": [{"price": 100}]}}}
    for name in ("seller_777.json", "backup.json", "seller_778.json"):
        (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")
    summary, counts = _collect_market_summary_sync(str(tmp_path))
    assert summary == [data]
    assert counts == {"Steam": 1}


def test_mass_parse_requeues_completed_seller_with_mismatched_report_id(tmp_path):
    reports = tmp_path / "reports_v2"
    reports.mkdir()
    (reports / "seller_777.json").write_text(json.dumps({"seller_id": 888, "categories": {}}), encoding="utf-8")
    (tmp_path / "queue.txt").write_text("777:1\n", encoding="utf-8")
    visited = []

    async def worker(*args):
        visited.append(args[3].get_nowait())

    asyncio.run(mass_parse(
        {"777": {"status": "completed"}}, {"unprocessed_count": 0}, str(tmp_path),
        worker_fn=worker, ranker=AsyncMock(return_value=[{"name": "local", "url": None}]),
        proxy_loader=lambda: [],
    ))
    assert visited == ["777"]


def test_runner_queue_bom_null_library_entry_unique_backup_and_missing_canonical_partial(tmp_path):
    from funpay_analytics.engine.runner import _load_library_sync, _resolve_worker_report_path

    # 1. UTF-8 BOM in queue.txt + {"122": null} in library_v2.json
    (tmp_path / "queue.txt").write_bytes(b"\xef\xbb\xbf122:10\n")
    (tmp_path / "library_v2.json").write_text('{"122": null}', encoding="utf-8")
    (tmp_path / "library_v2.json.bak").write_text('{"good_backup": true}', encoding="utf-8")
    visited = []

    async def worker(*args):
        visited.append(args[3].get_nowait())
        args[3].task_done()

    ok = asyncio.run(
        run_pipeline(
            base_dir=str(tmp_path),
            mass_parser=lambda lib, st, base_dir=None: mass_parse(
                lib, st, base_dir=base_dir, worker_fn=worker,
                ranker=AsyncMock(return_value=[{"name": "local", "url": None}]),
                proxy_loader=lambda: [],
            ),
        )
    )
    assert ok is True
    assert visited == ["122"]

    # 2. Corrupt library preserves existing .bak by creating .bak.1
    (tmp_path / "library_v2.json").write_text("{broken", encoding="utf-8")
    loaded, load_ok = _load_library_sync(str(tmp_path / "library_v2.json"))
    assert load_ok is True and loaded == {}
    assert (tmp_path / "library_v2.json.bak").read_text(encoding="utf-8") == '{"good_backup": true}'
    assert (tmp_path / "library_v2.json.bak.1").exists()

    # 3. Missing canonical report does NOT rely on library["completed"] cache when routing partial result
    reports_dir = tmp_path / "reports_v2"
    reports_dir.mkdir(exist_ok=True)
    target, is_canonical = _resolve_worker_report_path(
        str(reports_dir),
        "500",
        {"status": "partial", "pagination_truncated": True},
        {"500": {"status": "completed"}},
    )
    assert is_canonical is True
    assert target.endswith("seller_500.json")
    assert "partial" not in target

    # 4. Invalid non-empty queue fails without clearing file
    (tmp_path / "queue.txt").write_text("not_an_id\nbad_line\n", encoding="utf-8")
    assert asyncio.run(run_pipeline(base_dir=str(tmp_path))) is False
    assert "not_an_id" in (tmp_path / "queue.txt").read_text(encoding="utf-8")


def test_parse_worker_404_resets_consecutive_errors_and_partial_run_returns_false(tmp_path):
    queue: asyncio.Queue[str] = asyncio.Queue()
    for uid in ("1", "404a", "2", "404b", "3", "4"):
        queue.put_nowait(uid)

    seen_counts: dict[str, int] = {}

    async def fake_parser(client, uid, **kwargs):
        seen_counts[uid] = seen_counts.get(uid, 0) + 1
        if uid.startswith("404"):
            raise ScraperNotFoundError()
        if uid in ("1", "2", "3") and seen_counts[uid] == 1:
            return None
        return {"seller_id": uid, "total_reviews": 1, "status": "partial", "pagination_truncated": True, "categories": {}}

    mock_session = AsyncMock()
    mock_session.__aenter__.return_value = mock_session
    library: dict = {}
    stats: dict = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "failed_count": 0, "proxy_success": {}}
    asyncio.run(
        parse_worker(
            1, "direct", None, queue, [], library, stats,
            base_dir=str(tmp_path),
            profile_parser=fake_parser,
            session_cls=MagicMock(return_value=mock_session),
            sleep_fn=AsyncMock(),
        )
    )
    assert queue.empty()
    assert library["3"]["status"] == "partial"
    assert library["4"]["status"] == "partial"

    (tmp_path / "queue.txt").write_text("3:1\n", encoding="utf-8")

    async def partial_mass_parse(lib, st, base_dir=None):
        st["parsed_count"] = 1
        st["partial_count"] = 1
        return []

    assert asyncio.run(run_pipeline(base_dir=str(tmp_path), mass_parser=partial_mass_parse)) is False


def test_fetch_ids_retry_keeps_target_cap_and_preserves_failed_pages_on_queue_write_error(tmp_path):
    async def page_fetch_partial(page, *args, **kwargs):
        if page == 1:
            return [(str(100 + i), 100 - i) for i in range(20)]
        return []

    with patch("fetch_ids.load_proxies", return_value=[]):
        with patch("fetch_ids.fetch_page", side_effect=page_fetch_partial):
            ok_partial = asyncio.run(fetch_ids.main(target_count=21, reset_queue=True, base_dir=str(tmp_path)))
    assert ok_partial is False
    assert (tmp_path / "failed_pages.txt").read_text(encoding="utf-8").strip() == "2"

    # Retry failed page 2 with 20 results -> total queue must stay capped at 21
    async def page_fetch_retry(page, *args, **kwargs):
        return [(str(200 + i), 50 - i) for i in range(20)]

    with patch("fetch_ids.load_proxies", return_value=[]):
        with patch("fetch_ids.fetch_page", side_effect=page_fetch_retry):
            ok_retry = asyncio.run(fetch_ids.main(use_failed_only=True, base_dir=str(tmp_path)))
    assert ok_retry is True
    lines = [ln.strip() for ln in (tmp_path / "queue.txt").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 21
    assert not (tmp_path / "failed_pages.txt").exists()

    # If writing queue.txt fails, failed_pages.txt must NOT be removed
    (tmp_path / "failed_pages.txt").write_text("1\n", encoding="utf-8")
    with patch("fetch_ids.load_proxies", return_value=[]):
        with patch("fetch_ids.fetch_page", side_effect=page_fetch_retry):
            with patch("fetch_ids.atomic_write_lines", side_effect=lambda p, l: False if "queue.txt" in str(p) else True):
                ok_write_fail = asyncio.run(fetch_ids.main(use_failed_only=True, base_dir=str(tmp_path)))
    assert ok_write_fail is False
    assert (tmp_path / "failed_pages.txt").exists()
