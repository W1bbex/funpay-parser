"""Typed repository classes wrapping SQLite persistence and analytical queries."""

from __future__ import annotations

from funpay_parser.storage.repositories.analytics import AnalyticsQueries
from funpay_parser.storage.repositories.orders import OrdersRepository
from funpay_parser.storage.repositories.proxies import ProxyHealthRepository
from funpay_parser.storage.repositories.runs import RunsRepository
from funpay_parser.storage.repositories.sellers import SellersRepository

__all__ = [
    "AnalyticsQueries",
    "OrdersRepository",
    "ProxyHealthRepository",
    "RunsRepository",
    "SellersRepository",
]
