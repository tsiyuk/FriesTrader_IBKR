"""Tests for broker plugin registry, fallback enrichment, and MCPServer Phase A/B tool surfacing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from friestrader.brokers.base import BrokerAdapter, BrokerCapabilities
from friestrader.brokers.mock import MockBroker
from friestrader.brokers.registry import create_broker, list_brokers, register_broker
from friestrader.config import Settings
from friestrader.data.base import MarketDataProvider
from friestrader.mcp_server import build_mcp_server
from friestrader.models import (
    BrokerUnavailableError,
    EarningsEntry,
    EquityFundamentals,
    HistoricalBar,
    OrderRecord,
    OrderRequest,
    Portfolio,
    Position,
    Quote,
)
from friestrader.service import TradingService


class _StubMarketData(MarketDataProvider):
    def get_quotes(self, symbols: list[str]) -> list[Quote]:
        return [
            Quote(symbol=s, last_trade_price=180.0, ask=180.1, bid=179.9, source="stub_data")
            for s in symbols
        ]

    def get_historicals(
        self, symbol: str, start_date: str | None = None, end_date: str | None = None, interval: str = "day"
    ) -> list[HistoricalBar]:
        return [
            HistoricalBar(
                begins_at="2026-08-01",
                open_price=179.0,
                high_price=181.0,
                low_price=178.0,
                close_price=180.0,
                volume=10_000_000,
            )
        ]

    def get_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        return [
            EquityFundamentals(
                symbol=s,
                name=f"{s} Corp",
                description="Enriched semiconductor company description",
                average_volume_30_days=12_345_678.0,
                high_52_weeks=200.0,
                low_52_weeks=120.0,
                market_cap=50_000_000_000.0,
                volume=15_000_000,
                source="yfinance",
            )
            for s in symbols
        ]

    def get_earnings_results(self, symbol: str) -> list[EarningsEntry]:
        return [
            EarningsEntry(
                year=2026,
                quarter=2,
                report_date="2026-07-28",
                timing="pm",
                verified=True,
                eps_actual=1.25,
                eps_estimate=1.18,
            )
        ]


def _setup_repo(tmp_path: Path, provider: str = "mock", exec_mode: str = "dry_run") -> Path:
    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {
                    "provider": provider,
                    "environment": "paper",
                    "fractional_shares_enabled": False,
                    "use_local_watchlist_fallback": True,
                    "use_data_provider_fallback": True,
                },
                "execution": {
                    "mode": exec_mode,
                    "dry_run_min_cycles_before_live": 10,
                },
                "universe": {
                    "watchlist_name": "CustomLocal",
                    "fallback_file": "universe.json",
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "universe.json").write_text(
        json.dumps(
            {
                "watchlists": [
                    {
                        "list_id": "local:CustomLocal",
                        "display_name": "CustomLocal",
                        "symbols": ["AAPL", "NVDA"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_registry_and_custom_broker_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brokers = list_brokers()
    assert "moomoo" in brokers
    assert "mock" in brokers

    # Planned broker produces helpful Adding-a-Broker guidance
    _setup_repo(tmp_path, provider="ibkr")
    settings = Settings.load(repo_root=tmp_path)
    with pytest.raises(BrokerUnavailableError) as exc_info:
        create_broker(settings)
    assert "ADDING_A_BROKER.md" in str(exc_info.value)

    # Register a new dummy broker without touching mcp_server.py
    @register_broker("dummy_test_broker")
    class DummyTestBroker(BrokerAdapter):
        capabilities = BrokerCapabilities(
            supports_watchlists=False,
            supports_fundamentals=True,
            supports_earnings=False,
        )

        def health_check(self) -> dict[str, Any]:
            return {"ok": True, "broker": self.name, "account_number": "D-1"}

        def get_portfolio(self, account_number: str | None = None) -> Portfolio:
            return Portfolio("D-1", self.name, "paper", "USD", 50000.0, 0.0, 50000.0)

        def get_equity_positions(self, account_number: str | None = None) -> list[Position]:
            return []

        def get_equity_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
            return [EquityFundamentals(symbol=s, market_cap=50_000_000_000.0, source="dummy") for s in symbols]

        def place_equity_order(
            self, request: OrderRequest, resolved_quantity: float, reference_price: float | None = None
        ) -> OrderRecord:
            raise NotImplementedError

        def get_equity_orders(self, **kwargs: Any) -> list[OrderRecord]:
            return []

        def cancel_equity_order(self, order_id: str, account_number: str | None = None) -> OrderRecord:
            raise NotImplementedError

    _setup_repo(tmp_path, provider="dummy_test_broker")
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "true")
    s2 = Settings.load(repo_root=tmp_path)
    broker = create_broker(s2)
    service = TradingService(settings=s2, broker=broker, data_provider=_StubMarketData())
    mcp = build_mcp_server(service=service, read_only=True)

    async def _check() -> None:
        tools = {t.name for t in await mcp.list_tools()}
        assert len(tools) == 15
        assert "get_substack_posts" in tools
        assert "get_research_inbox" in tools
        assert "review_equity_order" not in tools
        assert "place_equity_order" not in tools
        assert "cancel_equity_order" not in tools

        # Local universe fallback supplies CustomLocal watchlist
        wl_res = await mcp.call_tool("get_watchlists", {})
        wl_json = json.loads(wl_res.content[0].text)
        assert wl_json["watchlists"][0]["display_name"] == "CustomLocal"

        # Enrichment fills description and 30d avg vol onto broker's partial fundamentals
        fund_res = await mcp.call_tool("get_equity_fundamentals", {"symbols": ["NVDA"]})
        fund_json = json.loads(fund_res.content[0].text)
        item = fund_json["fundamentals"][0]
        assert item["average_volume_30_days"] == 12_345_678.0
        assert "semiconductor" in item["description"]
        assert item["source"] == "dummy+yfinance"

        # Earnings fall back cleanly to MarketDataProvider
        earn_res = await mcp.call_tool("get_earnings_results", {"symbol": "NVDA"})
        earn_json = json.loads(earn_res.content[0].text)
        assert earn_json["results"][0]["eps"]["actual"] == 1.25

    asyncio.run(_check())


def test_mcp_phase_b_tools_safety_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_repo(tmp_path, provider="mock", exec_mode="dry_run")
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    monkeypatch.setenv("FRIESTRADER_ALLOW_PAPER_ORDERS", "true")
    monkeypatch.setenv("FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK", "true")

    settings = Settings.load(repo_root=tmp_path)
    broker = MockBroker(settings=settings, initial_cash=50_000.0)
    service = TradingService(settings=settings, broker=broker, data_provider=_StubMarketData())
    mcp = build_mcp_server(service=service, read_only=False)

    async def _run() -> None:
        tools = {t.name for t in await mcp.list_tools()}
        assert len(tools) == 18
        assert "get_substack_posts" in tools
        assert "get_research_inbox" in tools
        assert {"review_equity_order", "place_equity_order", "cancel_equity_order"}.issubset(tools)

        # Whole-share review works even while execution.mode == dry_run
        rev_res = await mcp.call_tool(
            "review_equity_order",
            {"symbol": "AAPL", "side": "buy", "dollar_amount": 500.0},
        )
        rev_json = json.loads(rev_res.content[0].text)
        assert rev_json["blocking"] is False
        assert rev_json["resolved_quantity"] == 2.0  # floor(500 / 225.05)

        # Placing fails while execution.mode == dry_run
        blocked_res = await mcp.call_tool(
            "place_equity_order",
            {"symbol": "AAPL", "side": "buy", "dollar_amount": 500.0, "ref_id": "ref-1"},
        )
        blocked_json = json.loads(blocked_res.content[0].text)
        assert blocked_json["blocked"] is True
        assert blocked_json["code"] == "EXECUTION_MODE_DRY_RUN"

        # Flip risk_rules.json on disk -> place succeeds & ref_id deduplicates retry
        rules = json.loads((tmp_path / "risk_rules.json").read_text(encoding="utf-8"))
        rules["execution"]["mode"] = "live"
        (tmp_path / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")

        placed_1 = json.loads(
            (
                await mcp.call_tool(
                    "place_equity_order",
                    {"symbol": "AAPL", "side": "buy", "dollar_amount": 500.0, "ref_id": "ref-1"},
                )
            )
            .content[0]
            .text
        )
        assert placed_1["order_state"] == "filled"
        assert placed_1["quantity"] == 2.0
        assert placed_1["duplicate_prevented"] is False

        placed_2 = json.loads(
            (
                await mcp.call_tool(
                    "place_equity_order",
                    {"symbol": "AAPL", "side": "buy", "dollar_amount": 500.0, "ref_id": "ref-1"},
                )
            )
            .content[0]
            .text
        )
        assert placed_2["order_id"] == placed_1["order_id"]
        assert placed_2["duplicate_prevented"] is True

    asyncio.run(_run())
