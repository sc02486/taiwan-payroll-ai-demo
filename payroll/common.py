"""Shared helpers: error type, pay period parsing, rounding from client config."""

from __future__ import annotations

import calendar
import decimal
from datetime import date
from decimal import Decimal


class PayrollDataError(ValueError):
    """Raised when input data or config cannot be used safely."""


def parse_period(period: str) -> tuple[date, date]:
    """'2026-12' -> (first day, last day) of that month."""
    try:
        year, month = (int(p) for p in period.split("-"))
        start = date(year, month, 1)
    except ValueError:
        raise PayrollDataError(f"計薪月份格式錯誤 '{period}'（應為 YYYY-MM）")
    end = date(year, month, calendar.monthrange(year, month)[1])
    return start, end


def round_amount(amount: Decimal, config: dict) -> Decimal:
    places = int(config["rounding"]["decimal_places"])
    quantum = Decimal(1).scaleb(-places)
    return amount.quantize(quantum, rounding=getattr(decimal, config["rounding"]["method"]))
