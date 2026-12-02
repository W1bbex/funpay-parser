from unittest.mock import AsyncMock, Mock

import main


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
