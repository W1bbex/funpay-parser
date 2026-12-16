import asyncio
from io import StringIO
import json
from unittest.mock import AsyncMock, MagicMock, Mock

from rich.console import Console

import main
from funpay_analytics.tui import market_report, proxies as tui_proxies, scraping as tui_scraping


def test_menu_dispatches_each_command_with_checkout_path(tmp_path, monkeypatch):
    pipeline = AsyncMock()
    report = Mock()
    seller = AsyncMock()
    proxies = AsyncMock()
    choices = iter(("1", "2", "3", "4", "0"))

    monkeypatch.setattr(main, "run_full_pipeline", pipeline)
    monkeypatch.setattr(main, "show_market_analytics", report)
    monkeypatch.setattr(main, "run_single_seller_parse", seller)
    monkeypatch.setattr(main, "run_proxy_manager", proxies)
    monkeypatch.setattr(main, "show_banner", Mock())
    monkeypatch.setattr(main.Prompt, "ask", lambda *args, **kwargs: next(choices))

    main.main_menu(tmp_path)

    pipeline.assert_awaited_once_with(tmp_path, collect_sellers=main.collect_sellers, parse_market=main.parse_market)
    report.assert_called_once_with(tmp_path)
    seller.assert_awaited_once_with(tmp_path)
    proxies.assert_awaited_once_with(tmp_path)


def test_single_seller_parse_sanitizes_proxy_secrets_and_uses_base_dir(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    project = tmp_path / "project"
    outside.mkdir()
    project.mkdir()
    (outside / "proxies.txt").write_text("socks5://wrong:wrongpass@9.9.9.9:1080\n", encoding="utf-8")
    (project / "proxies.txt").write_text("socks5://secretuser:secretpass@10.0.0.1:1080\n", encoding="utf-8")
    monkeypatch.chdir(outside)

    prompts = iter(["1804150", "все"])
    out_buf = StringIO()
    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(side_effect=lambda *a, **kw: next(prompts)))
    monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
    monkeypatch.setattr(tui_scraping, "console", Console(file=out_buf, force_terminal=False, width=160))

    async def failing_parse_profile(client, user_id, proxy=None, **kwargs):
        if proxy:
            raise RuntimeError(f"connect failed via {proxy}")
        return None

    monkeypatch.setattr(tui_scraping, "parse_profile", failing_parse_profile)
    mock_session = AsyncMock()
    mock_session.__aenter__.return_value = mock_session
    monkeypatch.setattr(tui_scraping.requests, "AsyncSession", MagicMock(return_value=mock_session))

    asyncio.run(tui_scraping.run_single_seller_parse(project))

    rendered = out_buf.getvalue()
    assert "10.0.0.1:1080" in rendered
    assert "secretpass" not in rendered
    assert "secretuser" not in rendered
    assert "9.9.9.9" not in rendered


def test_proxy_manager_loads_proxies_from_base_dir(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    project = tmp_path / "project"
    outside.mkdir()
    project.mkdir()
    (outside / "proxies.txt").write_text("1.1.1.1:8080\n", encoding="utf-8")
    (project / "proxies.txt").write_text("2.2.2.2:8080\n3.3.3.3:8080\n", encoding="utf-8")
    monkeypatch.chdir(outside)

    out_buf = StringIO()
    monkeypatch.setattr(tui_proxies, "console", Console(file=out_buf, force_terminal=False, width=160))
    monkeypatch.setattr(tui_proxies, "async_prompt", AsyncMock(return_value="0"))

    asyncio.run(tui_proxies.run_proxy_manager(project))

    rendered = out_buf.getvalue()
    assert "2 прокси" in rendered


def test_market_report_labels_estimated_turnover(tmp_path, monkeypatch):
    report = [{"total_reviews": 1, "categories": {"Keys": {"reviews": [{"price": 100.0}]}}}]
    (tmp_path / "market_report_v2.json").write_text(json.dumps(report), encoding="utf-8")

    out_buf = StringIO()
    monkeypatch.setattr(market_report, "console", Console(file=out_buf, width=140, color_system=None))
    monkeypatch.setattr("builtins.input", lambda *_: "")

    market_report.show_market_analytics(tmp_path)

    rendered = out_buf.getvalue()
    assert "Оценка оборота (по отзывам)" in rendered
    assert "Оборот (выручка)" not in rendered


def test_run_full_pipeline_existing_queue_and_error_branches(tmp_path, monkeypatch):
    import pytest

    out_buf = StringIO()
    monkeypatch.setattr(tui_scraping, "console", Console(file=out_buf, force_terminal=False, width=140))
    monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
    shown_dirs: list[object] = []
    monkeypatch.setattr(tui_scraping, "show_market_analytics", lambda d: shown_dirs.append(d))

    # 1. Existing queue accepted -> skips collect_sellers, runs parse_market -> success
    (tmp_path / "queue.txt").write_text("101:5\n", encoding="utf-8")
    monkeypatch.setattr(tui_scraping, "async_confirm", AsyncMock(return_value=True))
    collect_mock = AsyncMock(return_value=True)
    parse_mock = AsyncMock(return_value=True)

    asyncio.run(tui_scraping.run_full_pipeline(tmp_path, collect_sellers=collect_mock, parse_market=parse_mock))
    collect_mock.assert_not_awaited()
    parse_mock.assert_awaited_once()
    assert shown_dirs == [tmp_path]
    assert "Массовый парсинг завершен" in out_buf.getvalue()
    assert "Новый отчёт не записан" in out_buf.getvalue()

    # 2. Failed pages retry fails -> cancels mass parse
    (tmp_path / "queue.txt").unlink()
    (tmp_path / "failed_pages.txt").write_text("3\n", encoding="utf-8")
    monkeypatch.setattr(tui_scraping, "async_confirm", AsyncMock(return_value=True))
    collect_fail = AsyncMock(return_value=False)
    parse_skipped = AsyncMock(return_value=True)
    out_buf.truncate(0)
    out_buf.seek(0)

    asyncio.run(tui_scraping.run_full_pipeline(tmp_path, collect_sellers=collect_fail, parse_market=parse_skipped))
    collect_fail.assert_awaited_once_with(use_failed_only=True)
    parse_skipped.assert_not_awaited()
    assert "Массовый парсинг отменен" in out_buf.getvalue()

    # 3. Fresh fetch succeeds, parse_market returns False -> warning displayed, analytics still opens
    (tmp_path / "failed_pages.txt").unlink()
    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(return_value="50"))
    collect_ok = AsyncMock(return_value=True)
    parse_fail = AsyncMock(return_value=False)
    out_buf.truncate(0)
    out_buf.seek(0)

    asyncio.run(tui_scraping.run_full_pipeline(tmp_path, collect_sellers=collect_ok, parse_market=parse_fail))
    collect_ok.assert_awaited_once_with(target_count=50, reset_queue=False)
    assert "завершился с ошибками" in out_buf.getvalue()

    # 4. KeyboardInterrupt propagates cleanly
    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(side_effect=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(tui_scraping.run_full_pipeline(tmp_path, collect_sellers=collect_ok, parse_market=parse_fail))


def test_single_seller_parse_rejects_nickname_and_propagates_interrupt(tmp_path, monkeypatch):
    import pytest

    out_buf = StringIO()
    monkeypatch.setattr(tui_scraping, "console", Console(file=out_buf, force_terminal=False, width=140))
    monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))

    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(return_value="NotANumericId"))
    asyncio.run(tui_scraping.run_single_seller_parse(tmp_path))
    assert "текстовый никнейм" in out_buf.getvalue()

    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(side_effect=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(tui_scraping.run_single_seller_parse(tmp_path))


def test_proxy_manager_calibrates_writes_good_proxies_and_handles_write_error(tmp_path, monkeypatch):
    import pytest

    out_buf = StringIO()
    monkeypatch.setattr(tui_proxies, "console", Console(file=out_buf, force_terminal=False, width=160))
    monkeypatch.setattr(tui_proxies, "async_input", AsyncMock(return_value=""))
    monkeypatch.setattr(tui_proxies, "async_prompt", AsyncMock(return_value="1"))
    monkeypatch.setattr(
        tui_proxies,
        "ping_and_rank",
        AsyncMock(
            return_value=[
                {"name": "1.2.3.4:8080", "url": "http://1.2.3.4:8080", "ping": 0.15},
                {"name": "Родной IP", "url": None, "ping": 999.0},
            ]
        ),
    )

    asyncio.run(tui_proxies.run_proxy_manager(tmp_path))

    assert (tmp_path / "proxies.txt").exists()
    assert (tmp_path / "good_proxies.txt").read_text(encoding="utf-8").strip() == "http://1.2.3.4:8080"
    assert "Сохранено 1 рабочих прокси" in out_buf.getvalue()

    # Write failure branch
    out_buf.truncate(0)
    out_buf.seek(0)
    monkeypatch.setattr(tui_proxies, "atomic_write_lines", lambda *a, **kw: False)
    asyncio.run(tui_proxies.run_proxy_manager(tmp_path))
    assert "Не удалось записать good_proxies.txt" in out_buf.getvalue()

    # Calibration cancellation propagates
    monkeypatch.setattr(tui_proxies, "ping_and_rank", AsyncMock(side_effect=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(tui_proxies.run_proxy_manager(tmp_path))


def test_run_full_pipeline_forwards_base_dir_to_collect_and_parse(tmp_path, monkeypatch):
    out_buf = StringIO()
    monkeypatch.setattr(tui_scraping, "console", Console(file=out_buf, force_terminal=False, width=140))
    monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(return_value="40"))
    monkeypatch.setattr(tui_scraping, "show_market_analytics", lambda d: None)

    seen_collect_dirs: list[str | None] = []
    seen_parse_dirs: list[str | None] = []

    async def fake_collect(target_count=None, reset_queue=False, use_failed_only=False, base_dir=None):
        seen_collect_dirs.append(base_dir)
        return True

    async def fake_parse(base_dir=None):
        seen_parse_dirs.append(base_dir)
        return True

    asyncio.run(tui_scraping.run_full_pipeline(tmp_path, collect_sellers=fake_collect, parse_market=fake_parse))
    assert seen_collect_dirs == [str(tmp_path)]
    assert seen_parse_dirs == [str(tmp_path)]



def test_market_report_keeps_limited_turnover_out_of_complete_totals(tmp_path, monkeypatch):
    (tmp_path / "market_report_v2.json").write_text(json.dumps([
        {"seller_id": 1, "total_reviews": 1, "categories": {"Keys": {"reviews": [{"price": 100}]}}},
        {"seller_id": 2, "truncated_by_limit": True, "total_reviews": 1,
         "categories": {"Sample": {"reviews": [{"price": 900}]}}},
    ]), encoding="utf-8")
    out = StringIO()
    monkeypatch.setattr(market_report, "console", Console(file=out, width=140, color_system=None))
    monkeypatch.setattr("builtins.input", lambda *_: "")
    market_report.show_market_analytics(tmp_path)
    rendered = out.getvalue()
    assert "Оцененный суммарный оборот: 100.00 RUB" in rendered
    assert "Неполные выборки: 1 продавцов · 1 отзывов · 900.00 RUB" in rendered
    assert "Sample" not in rendered


def test_market_report_does_not_substitute_the_documentation_example(tmp_path, monkeypatch):
    examples = tmp_path / "examples"
    examples.mkdir()
    (examples / "market_report.example.json").write_text('[{"total_earned": 150.0}]', encoding="utf-8")
    out = StringIO()
    monkeypatch.setattr(market_report, "console", Console(file=out, width=140, color_system=None))
    monkeypatch.setattr("builtins.input", lambda *_: "")
    market_report.show_market_analytics(tmp_path)
    assert "не найден" in out.getvalue()
    assert "150.00" not in out.getvalue()


def test_full_pipeline_labels_previous_report_after_run_without_output(tmp_path, monkeypatch):
    from funpay_analytics.engine.runner import run_pipeline

    (tmp_path / "queue.txt").write_text("777:1\n", encoding="utf-8")
    (tmp_path / "library_v2.json").write_text('{"777": {"status": "not_found"}}', encoding="utf-8")
    report = tmp_path / "market_report_v2.json"
    report.write_text('[{"total_earned": 999.0}]', encoding="utf-8")
    before = report.stat().st_mtime_ns
    out = StringIO()
    console = Console(file=out, width=140, color_system=None)
    monkeypatch.setattr(tui_scraping, "console", console)
    monkeypatch.setattr(market_report, "console", console)
    monkeypatch.setattr(tui_scraping, "async_confirm", AsyncMock(return_value=True))
    monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
    monkeypatch.setattr("builtins.input", lambda *_: "")
    collect = AsyncMock(side_effect=AssertionError("unexpected network call"))

    asyncio.run(tui_scraping.run_full_pipeline(tmp_path, collect_sellers=collect, parse_market=run_pipeline))
    rendered = out.getvalue()
    assert "Будет показана предыдущая сводка" in rendered
    assert "Отчет обновлен" not in rendered
    assert "999.00 RUB" in rendered
    assert report.stat().st_mtime_ns == before


def test_tui_rejects_invalid_target_and_review_limit_and_marks_partial_banner(tmp_path, monkeypatch):
    # Invalid target count must NOT start collection with 100
    for bad_target in ("0", "-1", "2o"):
        out = StringIO()
        monkeypatch.setattr(tui_scraping, "console", Console(file=out, force_terminal=False, width=140))
        monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(return_value=bad_target))
        monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
        collect_mock = AsyncMock(side_effect=AssertionError("must not collect"))
        parse_mock = AsyncMock(side_effect=AssertionError("must not parse"))
        asyncio.run(tui_scraping.run_full_pipeline(tmp_path, collect_sellers=collect_mock, parse_market=parse_mock))
        assert "Некорректное количество продавцов" in out.getvalue()

    # Invalid review limit must NOT run unlimited scrape
    for bad_limit in ("5o", "-3", "0"):
        out = StringIO()
        prompts = iter(["1804150", bad_limit])
        monkeypatch.setattr(tui_scraping, "console", Console(file=out, force_terminal=False, width=140))
        monkeypatch.setattr(
            tui_scraping,
            "async_prompt",
            AsyncMock(side_effect=lambda *a, p=prompts, **kw: next(p)),
        )
        monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
        monkeypatch.setattr(tui_scraping, "parse_profile", AsyncMock(side_effect=AssertionError("must not scrape")))
        asyncio.run(tui_scraping.run_single_seller_parse(tmp_path))
        assert "Некорректный лимит отзывов" in out.getvalue()

    # Partial report labels status right in the panel
    out = StringIO()
    prompts = iter(["1804150", "все"])
    monkeypatch.setattr(tui_scraping, "console", Console(file=out, force_terminal=False, width=140))
    monkeypatch.setattr(tui_scraping, "async_prompt", AsyncMock(side_effect=lambda *a, **kw: next(prompts)))
    monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
    monkeypatch.setattr(tui_scraping, "load_proxies", lambda *a, **kw: [])
    mock_session = AsyncMock()
    mock_session.__aenter__.return_value = mock_session
    monkeypatch.setattr(tui_scraping.requests, "AsyncSession", MagicMock(return_value=mock_session))
    monkeypatch.setattr(
        tui_scraping,
        "parse_profile",
        AsyncMock(return_value={"seller_id": "1804150", "username": "P", "total_reviews": 3, "status": "partial", "pagination_truncated": True, "categories": {}}),
    )
    asyncio.run(tui_scraping.run_single_seller_parse(tmp_path))
    assert "неполный сбор" in out.getvalue()


def test_market_report_handles_legacy_ids_empty_categories_and_foreign_currency(tmp_path, monkeypatch):
    (tmp_path / "market_report_v2.json").write_text(json.dumps([
        {"user_id": 888, "total_reviews": 1, "total_earned": 100.0, "categories": {"Old": {"count": 1, "earned": 100.0}}},
        {"seller_id": 888, "collected_at": "2026-01-01T00:00:00Z", "categories": {"V2": {"reviews": [{"price": 100.0}]}}},
        {"seller_id": 888, "collected_at": "2026-02-01T00:00:00Z", "categories": {"V2": {"reviews": [{"price": 200.0}]}}},
        {"seller_id": 999, "total_reviews": 1, "total_earned": 700.0, "categories": {"Empty": {"reviews": []}}},
        {"seller_id": 1000, "currency": "USD", "total_reviews": 1, "categories": {"Foreign": {"reviews": [{"price": 100.0}]}}},
    ]), encoding="utf-8")
    out = StringIO()
    monkeypatch.setattr(market_report, "console", Console(file=out, width=160, color_system=None))
    monkeypatch.setattr("builtins.input", lambda *_: "")
    market_report.show_market_analytics(tmp_path)
    rendered = out.getvalue()
    assert "Полные выборки: 2 продавцов · 2 отзывов" in rendered
    assert "Оцененный суммарный оборот: 900.00 RUB" in rendered
    assert "Пропущено отчётов с неподдерживаемой валютой" in rendered


def test_market_report_newer_failed_does_not_hide_usable_partial(tmp_path, monkeypatch):
    (tmp_path / "market_report_v2.json").write_text(
        json.dumps([
            {
                "seller_id": 42,
                "status": "partial",
                "pagination_truncated": True,
                "collected_at": "2026-01-01T10:00:00Z",
                "total_reviews": 1,
                "categories": {"Keys": {"reviews": [{"price": 350.0}]}},
            },
            {
                "seller_id": 42,
                "status": "failed",
                "collected_at": "2026-01-02T10:00:00Z",
                "total_reviews": 0,
                "categories": {},
            },
        ]),
        encoding="utf-8",
    )
    out = StringIO()
    monkeypatch.setattr(market_report, "console", Console(file=out, width=160, color_system=None))
    monkeypatch.setattr("builtins.input", lambda *_: "")
    market_report.show_market_analytics(tmp_path)
    rendered = out.getvalue()
    assert "Неполные выборки: 1 продавцов · 1 отзывов · 350.00 RUB" in rendered
    assert "Пропущено неуспешных отчётов: 1" in rendered


def test_market_report_rejects_foreign_currency_in_explicit_earned_and_total_earned(tmp_path, monkeypatch):
    import pytest

    (tmp_path / "market_report_v2.json").write_text(
        json.dumps([
            {"seller_id": 1, "total_reviews": 1, "categories": {"Keys": {"count": 1, "earned": "100 ₽"}}},
            {"seller_id": 2, "currency": "RUB", "total_reviews": 1, "categories": {"Keys": {"count": 1, "earned": "500 USD"}}},
            {"seller_id": 3, "currency": "RUB", "total_reviews": 1, "total_earned": "700 $", "categories": {}},
            {"seller_id": 4, "total_reviews": 1, "categories": {"Keys": {"count": 1, "earned": "not-a-price"}}},
        ]),
        encoding="utf-8",
    )
    out = StringIO()
    monkeypatch.setattr(market_report, "console", Console(file=out, width=160, color_system=None))
    monkeypatch.setattr("builtins.input", lambda *_: "")
    market_report.show_market_analytics(tmp_path)
    rendered = out.getvalue()
    assert "Полные выборки: 1 продавцов · 1 отзывов" in rendered
    assert "Оцененный суммарный оборот: 100.00 RUB" in rendered
    assert "500.00" not in rendered
    assert "700.00" not in rendered
    assert "Пропущено отчётов с неподдерживаемой валютой (не RUB): 2" in rendered
    assert "В сводке пропущено некорректных записей: 1" in rendered

    with pytest.raises(ValueError, match="Несовместимая валюта"):
        market_report._aggregate_rows([{"categories": {"Keys": {"earned": "100 USD"}}}])


def test_v2_write_failure_shows_fresh_v1_report_without_stale_banner(tmp_path, monkeypatch):
    import os
    import time
    from funpay_analytics.core.fs import atomic_write_json as real_atomic_write_json
    from funpay_analytics.engine import runner

    for has_stale_v2 in (True, False):
        work_dir = tmp_path / f"case_{has_stale_v2}"
        (work_dir / "reports_v2").mkdir(parents=True)
        (work_dir / "queue.txt").write_text("1:1\n", encoding="utf-8")
        (work_dir / "library_v2.json").write_text('{"1": {"status": "completed"}}', encoding="utf-8")
        (work_dir / "reports_v2" / "seller_1.json").write_text(
            json.dumps(
                {
                    "seller_id": 1,
                    "username": "Seller1",
                    "currency": "RUB",
                    "total_reviews": 1,
                    "categories": {"Keys": {"reviews": [{"price": 300.0}], "candidate_lots": []}},
                }
            ),
            encoding="utf-8",
        )
        if has_stale_v2:
            v2_path = work_dir / "market_report_v2.json"
            v2_path.write_text(
                json.dumps([{"seller_id": 1, "total_reviews": 1, "categories": {"Keys": {"reviews": [{"price": 44.0}]}}}]),
                encoding="utf-8",
            )
            past = time.time() - 5.0
            os.utime(v2_path, (past, past))

        out = StringIO()
        con = Console(file=out, width=160, color_system=None)
        monkeypatch.setattr(tui_scraping, "console", con)
        monkeypatch.setattr(market_report, "console", con)
        monkeypatch.setattr(tui_scraping, "async_confirm", AsyncMock(return_value=True))
        monkeypatch.setattr(tui_scraping, "async_input", AsyncMock(return_value=""))
        monkeypatch.setattr("builtins.input", lambda *_: "")

        def fail_v2(path, data):
            if str(path).endswith("market_report_v2.json"):
                return False
            return real_atomic_write_json(path, data)

        monkeypatch.setattr(runner, "atomic_write_json", fail_v2)
        collect = AsyncMock(side_effect=AssertionError("unexpected network call"))
        asyncio.run(tui_scraping.run_full_pipeline(work_dir, collect_sellers=collect, parse_market=runner.run_pipeline))

        rendered = out.getvalue()
        assert "Отчет обновлен в market_report.json" in rendered
        assert "Будет показана предыдущая сводка" not in rendered
        assert "300.00 RUB" in rendered
        assert "44.00 RUB" not in rendered

        # Standalone analytics screen also picks the newer V1 file
        out_standalone = StringIO()
        monkeypatch.setattr(market_report, "console", Console(file=out_standalone, width=160, color_system=None))
        market_report.show_market_analytics(work_dir)
        assert "300.00 RUB" in out_standalone.getvalue()
        assert "44.00 RUB" not in out_standalone.getvalue()


def test_async_input_and_prompts_cancel_promptly_without_waiting_for_enter(monkeypatch):
    import os
    import time
    import pytest
    from funpay_analytics.tui import console as tui_console

    r_fd, w_fd = os.pipe()
    r_stream = os.fdopen(r_fd, "r", encoding="utf-8")
    try:
        t0 = time.monotonic()
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            asyncio.run(asyncio.wait_for(tui_console.async_input("Prompt: ", stream=r_stream), timeout=0.05))
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
    finally:
        try:
            os.close(w_fd)
        except OSError:
            pass
        r_stream.close()

    # Functional checks for async_input, async_prompt, and async_confirm over StringIO
    out_buf = StringIO()
    test_console = Console(file=out_buf, force_terminal=False, width=120, color_system=None)
    monkeypatch.setattr(tui_console, "console", test_console)

    assert asyncio.run(tui_console.async_input(stream=StringIO("hello\n"))) == "hello"
    assert asyncio.run(tui_console.async_prompt("Choice", choices=["1", "2"], default="1", stream=StringIO("\n"))) == "1"
    assert asyncio.run(tui_console.async_prompt("Choice", choices=["1", "2"], stream=StringIO("bad\n2\n"))) == "2"
    assert asyncio.run(tui_console.async_confirm("Proceed?", default=True, stream=StringIO("n\n"))) is False
