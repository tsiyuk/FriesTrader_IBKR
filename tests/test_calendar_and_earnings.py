"""Unit tests for stdlib NYSE trading-day calendar, clock CLI, and earnings enrichment."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from friestrader.brokers.mock import MockBroker
from friestrader.calendar import (
    is_nyse_trading_day,
    nyse_holidays,
    summarize_earnings_distances,
    trading_days_between,
)
from friestrader.config import Settings
from friestrader.data.base import MarketDataProvider
from friestrader.mcp_server import build_mcp_server
from friestrader.models import EarningsEntry, EquityFundamentals, HistoricalBar, Quote
from friestrader.service import TradingService


class _EarningsStubData(MarketDataProvider):
    def __init__(self, entries: list[EarningsEntry]) -> None:
        self._entries = entries

    def get_quotes(self, symbols: list[str]) -> list[Quote]:
        return []

    def get_historicals(
        self, symbol: str, start_date: str | None = None, end_date: str | None = None, interval: str = "day"
    ) -> list[HistoricalBar]:
        return []

    def get_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        return []

    def get_earnings_results(self, symbol: str) -> list[EarningsEntry]:
        return list(self._entries)


def test_nyse_holidays_2026_2027_and_saturday_new_years_rule() -> None:
    h2026 = nyse_holidays(2026)
    assert h2026 == frozenset(
        {
            date(2026, 1, 1),   # New Year's Day
            date(2026, 1, 19),  # MLK Jr. Day
            date(2026, 2, 16),  # Presidents' Day
            date(2026, 4, 3),   # Good Friday
            date(2026, 5, 25),  # Memorial Day
            date(2026, 6, 19),  # Juneteenth
            date(2026, 7, 3),   # Independence Day (observed Fri)
            date(2026, 9, 7),   # Labor Day
            date(2026, 11, 26), # Thanksgiving
            date(2026, 12, 25), # Christmas
        }
    )

    h2027 = nyse_holidays(2027)
    assert h2027 == frozenset(
        {
            date(2027, 1, 1),   # New Year's Day
            date(2027, 1, 18),  # MLK Jr. Day
            date(2027, 2, 15),  # Presidents' Day
            date(2027, 3, 26),  # Good Friday
            date(2027, 5, 31),  # Memorial Day
            date(2027, 6, 18),  # Juneteenth (observed Fri)
            date(2027, 7, 5),   # Independence Day (observed Mon)
            date(2027, 9, 6),   # Labor Day
            date(2027, 11, 25), # Thanksgiving
            date(2027, 12, 24), # Christmas (observed Fri)
        }
    )

    # NYSE Rule 7.2: Jan 1, 2022 was a Saturday, so Dec 31, 2021 was NOT closed.
    assert date(2021, 12, 31) not in nyse_holidays(2022)
    assert date(2021, 12, 31) not in nyse_holidays(2021)
    assert is_nyse_trading_day(date(2021, 12, 31)) is True
    assert is_nyse_trading_day(date(2026, 12, 25)) is False
    assert is_nyse_trading_day(date(2026, 12, 22)) is True


def test_trading_days_between_matches_live_avgo_run() -> None:
    assert trading_days_between(date(2026, 12, 22), date(2026, 12, 22)) == 0
    assert trading_days_between(date(2026, 12, 22), date(2026, 12, 9)) == -9
    assert trading_days_between(date(2026, 12, 22), date(2027, 3, 3)) == 47
    assert trading_days_between(date(2026, 12, 22), date(2027, 3, 4)) == 48


def test_clock_cli_trading_days_to_flag() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "friestrader.clock",
            "--from-date",
            "2026-12-22",
            "--trading-days-to",
            "2027-03-03",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert "is_nyse_trading_day" in payload
    assert payload["from_date"] == "2026-12-22"
    assert payload["target_date"] == "2027-03-03"
    assert payload["trading_days"] == 47
    assert payload["abs_trading_days"] == 47

    bad = subprocess.run(
        [sys.executable, "-m", "friestrader.clock", "--trading-days-to", "not-a-date"],
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2
    assert "Invalid --trading-days-to" in bad.stderr


def test_summarize_earnings_distances_mixed_and_same_day() -> None:
    as_of = date(2026, 12, 22)
    entries = [
        {
            "report": {"date": "2026-12-09"},
            "eps": {"actual": 3.91, "estimate": 3.83},
        },
        {
            "report": {"date": "2026-12-22"},
            "eps": {"actual": None, "estimate": 1.50},
        },
        {
            "report": {"date": "2027-03-03"},
            "eps": {"actual": None, "estimate": 4.10},
        },
        {
            "report": {"date": None},
            "eps": {"actual": None, "estimate": None},
        },
    ]
    summary = summarize_earnings_distances(entries, as_of=as_of)
    assert summary["per_entry_deltas"] == [-9, 0, 47, None]
    assert summary["last_earnings_date"] == "2026-12-09"
    assert summary["trading_days_since_last_earnings"] == 9
    assert summary["next_earnings_date"] == "2026-12-22"
    assert summary["trading_days_to_next_earnings"] == 0

    # Same-day entry with eps_actual populated counts as reported (past), advancing next to 2027-03-03.
    entries_reported = [dict(e, report=dict(e["report"]), eps=dict(e["eps"])) for e in entries]
    entries_reported[1]["eps"]["actual"] = 1.60
    summary2 = summarize_earnings_distances(entries_reported, as_of=as_of)
    assert summary2["last_earnings_date"] == "2026-12-22"
    assert summary2["trading_days_since_last_earnings"] == 0
    assert summary2["next_earnings_date"] == "2027-03-03"
    assert summary2["trading_days_to_next_earnings"] == 47


def test_mcp_get_earnings_results_includes_trading_day_fields(tmp_path: Path) -> None:
    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {"provider": "mock", "environment": "paper", "use_data_provider_fallback": True},
                "execution": {"mode": "dry_run"},
            }
        ),
        encoding="utf-8",
    )
    today_ny = datetime.now(ZoneInfo("America/New_York")).date()
    past_d = today_ny - timedelta(days=14)
    future_d = today_ny + timedelta(days=35)
    stub = _EarningsStubData(
        [
            EarningsEntry(2026, 4, past_d.isoformat(), "pm", True, 2.50, 2.30),
            EarningsEntry(2027, 1, future_d.isoformat(), "pm", False, None, 2.75),
        ]
    )

    class _NoEarningsMockBroker(MockBroker):
        capabilities = MockBroker.capabilities.__class__(
            supports_watchlists=True,
            supports_earnings=False,
        )

    settings = Settings.load(repo_root=tmp_path)
    broker = _NoEarningsMockBroker(settings=settings)
    service = TradingService(settings=settings, broker=broker, data_provider=stub)
    mcp = build_mcp_server(service=service, read_only=True)

    async def _run() -> dict[str, Any]:
        res = await mcp.call_tool("get_earnings_results", {"symbol": "AVGO"})
        return json.loads(res.content[0].text)

    data = asyncio.run(_run())
    assert data["symbol"] == "AVGO"
    assert data["as_of_date"] == today_ny.isoformat()
    assert data["next_earnings_date"] == future_d.isoformat()
    assert data["trading_days_to_next_earnings"] == trading_days_between(today_ny, future_d)
    assert data["last_earnings_date"] == past_d.isoformat()
    assert data["trading_days_since_last_earnings"] == abs(trading_days_between(today_ny, past_d))
    assert data["results"][0]["report"]["trading_days_from_today"] == trading_days_between(today_ny, past_d)
    assert data["results"][1]["report"]["trading_days_from_today"] == trading_days_between(today_ny, future_d)
    assert data["count"] == 2
