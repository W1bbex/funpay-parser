"""Behavioral regression tests for scraper client, engine runner, fetch_ids, and show_seller."""
from __future__ import annotations

import asyncio
import json
from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.cells import cell_len
from rich.console import Console

from funpay_analytics.engine.runner import mass_parse, parse_worker, run_pipeline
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

    # 3. Repeated cursor guard stops pagination loop
    client_loop = AsyncMock()
    resp_ok = MagicMock(status_code=200, text="<html></html>")
    client_loop.post.return_value = resp_ok
    parser_cls = MagicMock()
    parser_cls.return_value.parse.return_value = Batch("same_cursor")

    with patch("funpay_analytics.scraper.client.asyncio.sleep", new=AsyncMock()):
        res_loop = asyncio.run(
            fetch_seller_reviews(
                client_loop, "10", "10", Batch("same_cursor"), headers={}, reviews_parser_cls=parser_cls
            )
        )
    assert res_loop == ({}, 0)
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
