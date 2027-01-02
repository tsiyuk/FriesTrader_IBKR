"""Tests for quarterly-expiration (quad witching) detection and trading-day arithmetic."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from friestrader.calendar import add_trading_days, is_quad_witching, quarterly_expiration_date
from friestrader.clock import get_clock_snapshot


@pytest.mark.parametrize(
    ("year", "month", "expected"),
    [
        (2025, 3, date(2025, 3, 21)),
        (2025, 6, date(2025, 6, 20)),
        (2025, 9, date(2025, 9, 19)),
        (2025, 12, date(2025, 12, 19)),
        (2026, 3, date(2026, 3, 20)),
        (2026, 6, date(2026, 6, 18)),  # 3rd Friday 06-19 is Juneteenth -> Thursday
        (2026, 9, date(2026, 9, 18)),
        (2026, 12, date(2026, 12, 18)),
        (2027, 6, date(2027, 6, 17)),  # 3rd Friday 06-18 is the observed Juneteenth holiday
    ],
)
def test_quarterly_expiration_dates(year: int, month: int, expected: date) -> None:
    assert quarterly_expiration_date(year, month) == expected


def test_quarterly_expiration_rejects_non_quarter_month() -> None:
    with pytest.raises(ValueError):
        quarterly_expiration_date(2026, 5)


def test_is_quad_witching() -> None:
    assert is_quad_witching(date(2026, 12, 18))
    assert is_quad_witching(date(2026, 6, 18))
    assert not is_quad_witching(date(2026, 6, 19))  # holiday, expiration moved
    assert not is_quad_witching(date(2026, 11, 20))  # monthly (non-quarter) expiration
    assert not is_quad_witching(date(2026, 12, 17))


def test_add_trading_days_skips_weekends_and_holidays() -> None:
    assert add_trading_days(date(2026, 12, 24), 0) == date(2026, 12, 24)
    assert add_trading_days(date(2026, 12, 24), 1) == date(2026, 12, 28)  # Christmas + weekend
    assert add_trading_days(date(2026, 12, 31), 1) == date(2027, 1, 4)  # New Year + weekend
    assert add_trading_days(date(2026, 12, 18), 5) == date(2026, 12, 28)


def test_clock_snapshot_reports_quad_witching() -> None:
    tz = ZoneInfo("America/Chicago")
    on = get_clock_snapshot(now=datetime(2026, 12, 18, 16, 30, tzinfo=tz))
    off = get_clock_snapshot(now=datetime(2026, 12, 21, 16, 30, tzinfo=tz))
    assert on["is_quad_witching"] is True
    assert off["is_quad_witching"] is False
