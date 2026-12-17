"""Pure domain-level exceptions for funpay_parser."""

from __future__ import annotations


class SellerNotFoundError(Exception):
    """Raised when a requested FunPay seller profile does not exist (404)."""


__all__ = ["SellerNotFoundError"]
