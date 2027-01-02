"""Stdlib NYSE trading-day calendar and earnings distance helpers."""

from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from typing import Any


def _easter_sunday(year: int) -> date:
    """Compute Gregorian Easter Sunday using the Anonymous/Meeus algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th (1-indexed) occurrence of weekday (0=Mon..6=Sun) in month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of weekday (0=Mon..6=Sun) in month."""
    if month == 12:
        next_first = date(year + 1, 1, 1)
    else:
        next_first = date(year, month + 1, 1)
    last_day = next_first - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _observed_nyse(d: date, allow_prev_year_friday: bool = True) -> date | None:
    """Apply NYSE Rule 7.2 weekend observance rules."""
    if d.weekday() == 5:  # Saturday
        if not allow_prev_year_friday:
            return None
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=64)
def nyse_holidays(year: int) -> frozenset[date]:
    """Return the set of observed full-day NYSE holidays for a given calendar year."""
    candidates: list[date | None] = [
        _observed_nyse(date(year, 1, 1), allow_prev_year_friday=False),  # New Year's Day
        _nth_weekday(year, 1, 0, 3),  # MLK Jr. Day (3rd Mon Jan)
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday (3rd Mon Feb)
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day (last Mon May)
        _observed_nyse(date(year, 6, 19)) if year >= 2022 else None,  # Juneteenth
        _observed_nyse(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day (1st Mon Sep)
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving Day (4th Thu Nov)
        _observed_nyse(date(year, 12, 25)),  # Christmas Day
    ]
    return frozenset(d for d in candidates if d is not None)


def is_nyse_trading_day(d: date) -> bool:
    """Return True if d is a scheduled NYSE trading weekday (not a weekend or full holiday)."""
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def trading_days_between(start: date, end: date) -> int:
    """Count NYSE trading days strictly after start up to and including end (signed)."""
    if start == end:
        return 0
    if end < start:
        return -trading_days_between(end, start)

    count = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if is_nyse_trading_day(cur):
            count += 1
        cur += timedelta(days=1)
    return count


def add_trading_days(start: date, n: int) -> date:
    """Return the NYSE trading day ``n`` trading days after ``start`` (``n`` >= 0; 0 returns ``start``)."""
    cur = start
    left = n
    while left > 0:
        cur += timedelta(days=1)
        if is_nyse_trading_day(cur):
            left -= 1
    return cur


QUARTERLY_EXPIRATION_MONTHS = (3, 6, 9, 12)


def quarterly_expiration_date(year: int, month: int) -> date:
    """Quarterly index-derivative expiration ("quad/triple witching") for a Mar/Jun/Sep/Dec month.

    The third Friday of the month; if that Friday is an NYSE holiday the expiration
    moves to the preceding trading day (e.g. Juneteenth 2026 -> Thursday 2026-06-18).
    S&P quarterly rebalances and the annual Nasdaq-100 reconstitution take effect at
    this session's close, so exchange volume is mechanically inflated market-wide.
    """
    if month not in QUARTERLY_EXPIRATION_MONTHS:
        raise ValueError(f"quarterly expirations are in months {QUARTERLY_EXPIRATION_MONTHS}, got {month}")
    d = _nth_weekday(year, month, 4, 3)
    while not is_nyse_trading_day(d):
        d -= timedelta(days=1)
    return d


def is_quad_witching(d: date) -> bool:
    """True if ``d`` is a quarterly expiration session (see :func:`quarterly_expiration_date`)."""
    return d.month in QUARTERLY_EXPIRATION_MONTHS and d == quarterly_expiration_date(d.year, d.month)


def parse_iso_date(value: str | None) -> date | None:
    """Parse the leading YYYY-MM-DD component from an ISO date/timestamp string."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def summarize_earnings_distances(entries: list[dict[str, Any]], as_of: date) -> dict[str, Any]:
    """Compute signed NYSE trading-day distances from as_of for EarningsEntry dicts."""
    per_entry_deltas: list[int | None] = []
    upcoming: list[tuple[date, int]] = []
    past: list[tuple[date, int]] = []

    for entry in entries:
        report = entry.get("report") if isinstance(entry.get("report"), dict) else {}
        eps = entry.get("eps") if isinstance(entry.get("eps"), dict) else {}
        report_d = parse_iso_date(report.get("date"))
        if report_d is None:
            per_entry_deltas.append(None)
            continue

        delta = trading_days_between(as_of, report_d)
        per_entry_deltas.append(delta)
        eps_actual = eps.get("actual")

        if report_d > as_of or (report_d == as_of and eps_actual is None):
            upcoming.append((report_d, delta))
        else:
            past.append((report_d, delta))

    next_earnings_date: str | None = None
    trading_days_to_next: int | None = None
    if upcoming:
        next_d, next_delta = min(upcoming, key=lambda pair: pair[0])
        next_earnings_date = next_d.isoformat()
        trading_days_to_next = next_delta

    last_earnings_date: str | None = None
    trading_days_since_last: int | None = None
    if past:
        last_d, last_delta = max(past, key=lambda pair: pair[0])
        last_earnings_date = last_d.isoformat()
        trading_days_since_last = abs(last_delta)

    return {
        "per_entry_deltas": per_entry_deltas,
        "next_earnings_date": next_earnings_date,
        "trading_days_to_next_earnings": trading_days_to_next,
        "last_earnings_date": last_earnings_date,
        "trading_days_since_last_earnings": trading_days_since_last,
    }
