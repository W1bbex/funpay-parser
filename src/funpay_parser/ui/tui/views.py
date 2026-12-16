"""Compatibility facade re-exporting TUI renderers and async flows."""

from __future__ import annotations

from funpay_parser.ui.tui.flows import (
    run_full_scrape_view,
    run_market_analytics_view,
    run_proxy_manager_view,
    run_single_seller_view,
)
from funpay_parser.ui.tui.renderers import (
    render_market_analytics,
    render_proxy_results,
    render_run_result,
    render_seller_card,
)

__all__ = [
    "render_market_analytics",
    "render_proxy_results",
    "render_run_result",
    "render_seller_card",
    "run_full_scrape_view",
    "run_market_analytics_view",
    "run_proxy_manager_view",
    "run_single_seller_view",
]
