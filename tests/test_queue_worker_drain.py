import asyncio
from unittest.mock import patch, AsyncMock
from parser import parse_worker, mass_parse


def test_parse_worker_exits_on_consecutive_errors():
    async def _run():
        queue = asyncio.Queue()
        queue.put_nowait("1001")
        queue.put_nowait("1002")
        queue.put_nowait("1003")
        queue.put_nowait("1004")

        results = []
        library = {}
        stats = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}}
        retry_map = {}

        # Mock parse_profile to always return None (simulating failure)
        with patch("parser.parse_profile", new=AsyncMock(return_value=None)):
            with patch("parser.asyncio.sleep", new=AsyncMock()):
                with patch("parser.requests.AsyncSession") as mock_session_cls:
                    mock_session = AsyncMock()
                    mock_session.__aenter__.return_value = mock_session
                    mock_session_cls.return_value = mock_session

                    # Worker will fail 3 times and break
                    await parse_worker(1, "test-ip", "http://fake-proxy:8080", queue, results, library, stats, retry_map)

        # Worker should have exited after consecutive errors, leaving items in queue
        assert queue.qsize() > 0
        assert stats["errors"] >= 3

    asyncio.run(_run())


def test_mass_parse_detects_undrained_queue(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("parser.BASE_DIR", str(tmp_path))
    (tmp_path / "queue.txt").write_text("1001:5\n1002:10\n1003:15\n", encoding="utf-8")

    library = {}
    stats = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}}

    async def _run():
        # Mock parse_worker to immediately exit without draining queue
        async def fake_worker(*args, **kwargs):
            pass

        with patch("parser.load_proxies", return_value=["http://p1:8080"]):
            with patch("parser.ping_and_rank", new=AsyncMock(return_value=[{"name": "p1", "url": "http://p1:8080"}])):
                with patch("parser.parse_worker", new=fake_worker):
                    await mass_parse(library, stats)

    asyncio.run(_run())
    assert stats.get("unprocessed_count", 0) == 3


def test_atomic_write_json_returns_boolean_status(tmp_path, monkeypatch):
    from utils import atomic_write_json
    target = tmp_path / "valid.json"
    assert atomic_write_json(str(target), {"key": "val"}) is True
    assert target.exists()

    # When replacement fails, it must return False honestly
    monkeypatch.setattr("utils.os.replace", lambda s, d: (_ for _ in ()).throw(OSError("disk error")))
    assert atomic_write_json(str(target), {"key": "new_val"}) is False


def test_parse_worker_does_not_mark_completed_when_atomic_write_fails(tmp_path, monkeypatch):
    import parser as fp_parser
    monkeypatch.setattr(fp_parser, "BASE_DIR", str(tmp_path))
    async def _run():
        queue = asyncio.Queue()
        queue.put_nowait("5555")

        results = []
        library = {}
        stats = {"parsed_count": 0, "total_reviews": 0, "errors": 0, "proxy_success": {}}
        retry_map = {}

        with patch("parser.parse_profile", new=AsyncMock(return_value={"total_reviews": 10})):
            with patch("parser.asyncio.sleep", new=AsyncMock()):
                with patch("parser.requests.AsyncSession") as mock_session_cls:
                    mock_session = AsyncMock()
                    mock_session.__aenter__.return_value = mock_session
                    mock_session_cls.return_value = mock_session
                    with patch("parser.atomic_write_json", return_value=False):
                        await parse_worker(1, "test-ip", None, queue, results, library, stats, retry_map)

        assert library.get("5555", {}).get("status") != "completed"
        assert stats["parsed_count"] == 0
        assert stats["errors"] >= 1

    asyncio.run(_run())


def test_batch_with_every_seller_failed_is_not_success(tmp_path, monkeypatch):
    import json
    import parser as fp_parser

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fp_parser, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(fp_parser, "load_proxies", lambda base_dir=None: [])
    (tmp_path / "queue.txt").write_text("12345:1\n", encoding="utf-8")
    monkeypatch.setattr(fp_parser, "parse_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(
        fp_parser,
        "ping_and_rank",
        AsyncMock(return_value=[{"name": "offline", "url": None}]),
    )
    monkeypatch.setattr(fp_parser.random, "uniform", lambda *_: 0)
    orig_sleep = asyncio.sleep

    async def fast_worker_sleep(delay):
        if delay >= 30:
            await orig_sleep(0.05)

    monkeypatch.setattr(fp_parser.asyncio, "sleep", fast_worker_sleep)
    success = asyncio.run(fp_parser.main_async())
    library = json.loads((tmp_path / "library_v2.json").read_text(encoding="utf-8"))
    assert library["12345"]["status"] == "failed"
    assert success is False


def test_concurrent_partial_write_does_not_overwrite_complete_seller_report(tmp_path):
    import json
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path

    reports_dir = tmp_path / "reports_v2"
    reports_dir.mkdir()
    marker = tmp_path / "complete_in_lock.flag"
    repo_root = Path(__file__).resolve().parents[1]

    script = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from funpay_analytics.core.fs import atomic_write_json\n"
        "from funpay_analytics.engine.runner import _write_worker_report_sync\n"
        "reports_dir, mode, marker_path = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "if mode == 'complete':\n"
        "    payload = {'seller_id': '4455', 'total_reviews': 4, 'categories': {'Steam': {'reviews': [{'price': 100}] * 4, 'candidate_lots': []}}}\n"
        "    def slow_writer(path, data):\n"
        "        Path(marker_path).write_text('1', encoding='utf-8')\n"
        "        time.sleep(0.25)\n"
        "        return atomic_write_json(path, data)\n"
        "    _write_worker_report_sync(reports_dir, '4455', payload, {}, slow_writer)\n"
        "else:\n"
        "    payload = {'seller_id': '4455', 'status': 'partial', 'pagination_truncated': True, 'total_reviews': 2, 'categories': {'Steam': {'reviews': [{'price': 100}] * 2, 'candidate_lots': []}}}\n"
        "    _write_worker_report_sync(reports_dir, '4455', payload, {}, atomic_write_json)\n"
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = f"{repo_root / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"

    proc_complete = subprocess.Popen(
        [sys.executable, "-c", script, str(reports_dir), "complete", str(marker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    while not marker.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)

    proc_partial = subprocess.Popen(
        [sys.executable, "-c", script, str(reports_dir), "partial", str(marker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc_complete.wait(timeout=15) == 0
    assert proc_partial.wait(timeout=15) == 0

    canonical = json.loads((reports_dir / "seller_4455.json").read_text(encoding="utf-8"))
    partial_copy = json.loads((reports_dir / "partial" / "seller_4455.json").read_text(encoding="utf-8"))
    assert canonical["total_reviews"] == 4
    assert len(canonical["categories"]["Steam"]["reviews"]) == 4
    assert partial_copy["total_reviews"] == 2

