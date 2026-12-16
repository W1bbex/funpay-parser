"""Terminal UI components for funpay_parser."""

from __future__ import annotations

from funpay_parser.ui.tui.console import (
    FP_BLUE,
    FP_WHITE,
    async_confirm,
    async_input,
    async_prompt,
    configure_windows_console,
    console,
    funpay_theme,
    show_banner,
)
from funpay_parser.ui.tui.flows import (
    run_full_scrape_view,
    run_market_analytics_view,
    run_proxy_manager_view,
    run_single_seller_view,
)
from funpay_parser.ui.tui.menu import run_main_menu, run_main_menu_async
from funpay_parser.ui.tui.renderers import (
    render_market_analytics,
    render_proxy_results,
    render_run_result,
    render_seller_card,
)

__all__ = [
    "FP_BLUE",
    "FP_WHITE",
    "async_confirm",
    "async_input",
    "async_prompt",
    "configure_windows_console",
    "console",
    "funpay_theme",
    "render_market_analytics",
    "render_proxy_results",
    "render_run_result",
    "render_seller_card",
    "run_full_scrape_view",
    "run_main_menu",
    "run_main_menu_async",
    "run_market_analytics_view",
    "run_proxy_manager_view",
    "run_single_seller_view",
    "show_banner",
]
