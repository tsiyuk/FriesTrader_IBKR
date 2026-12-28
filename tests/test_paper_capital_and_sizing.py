"""Unit tests for paper-only virtual capital budget and configurable conviction tier sizing."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from friestrader.brokers.base import BrokerAdapter, BrokerCapabilities
from friestrader.brokers.mock import MockBroker
from friestrader.config import Settings
from friestrader.models import (
    OrderRecord,
    OrderRequest,
    Portfolio,
    Position,
    Quote,
)
from friestrader.service import TradingService

ROOT = Path(__file__).resolve().parent.parent


class _StubPortfolioBroker(BrokerAdapter):
    name = "moomoo"
    capabilities = BrokerCapabilities(supports_watchlists=False, supports_earnings=False)

    def __init__(self, portfolio: Portfolio, quote_price: float = 100.0, positions: list[Position] | None = None) -> None:
        self._portfolio = portfolio
        self._quote_price = quote_price
        self._positions = positions or []

    def health_check(self) -> dict[str, Any]:
        return {"ok": True, "broker": self.name, "account_number": self._portfolio.account_number}

    def get_portfolio(self, account_number: str | None = None) -> Portfolio:
        return self._portfolio

    def get_equity_positions(self, account_number: str | None = None) -> list[Position]:
        return list(self._positions)

    def get_equity_quotes(self, symbols: list[str]) -> list[Quote]:
        return [
            Quote(
                symbol=s,
                last_trade_price=self._quote_price,
                bid=self._quote_price - 0.05,
                ask=self._quote_price + 0.05,
                source="stub",
            )
            for s in symbols
        ]

    def place_equity_order(
        self, request: OrderRequest, resolved_quantity: float, reference_price: float | None = None
    ) -> OrderRecord:
        raise NotImplementedError

    def get_equity_orders(self, **kwargs: Any) -> list[OrderRecord]:
        return []

    def cancel_equity_order(self, order_id: str, account_number: str | None = None) -> OrderRecord:
        raise NotImplementedError


def _write_rules(
    tmp_path: Path,
    *,
    env: str = "paper",
    paper_capital_usd: float | None = 30000,
    initial_cash_usd: float | None = 1_000_000,
    conviction_tier_pct: dict[str, float] | None = None,
) -> None:
    broker_block: dict[str, Any] = {
        "provider": "moomoo",
        "environment": env,
        "fractional_shares_enabled": False,
        "use_local_watchlist_fallback": True,
        "use_data_provider_fallback": False,
    }
    if paper_capital_usd is not None:
        broker_block["paper_capital_usd"] = paper_capital_usd
    if initial_cash_usd is not None:
        broker_block["paper_broker_initial_cash_usd"] = initial_cash_usd

    ps_block: dict[str, Any] = {
        "max_position_pct_of_account": 0.20,
        "max_concurrent_positions": 12,
        "min_cash_buffer_pct": 0.10,
        "min_top_up_usd": 5.0,
        "min_top_up_pct_of_target": 0.10,
    }
    if conviction_tier_pct is not None:
        ps_block["conviction_tier_pct"] = conviction_tier_pct

    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": broker_block,
                "execution": {"mode": "dry_run", "dry_run_min_cycles_before_live": 10},
                "position_sizing": ps_block,
            }
        ),
        encoding="utf-8",
    )


def test_moomoo_paper_capital_budget_lifecycle_and_pnl_halt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRIESTRADER_PAPER_CAPITAL_USD", raising=False)
    monkeypatch.delenv("FRIESTRADER_PAPER_BROKER_INITIAL_CASH_USD", raising=False)
    monkeypatch.setenv("FRIESTRADER_ENV", "paper")
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    _write_rules(tmp_path)

    settings = Settings.load(repo_root=tmp_path)

    # 1. Initial $1M paper account behaves as $30,000
    b0 = _StubPortfolioBroker(
        Portfolio("SIM-1", "moomoo", "paper", "USD", total_value=1_000_000.0, equity_value=0.0, cash=1_000_000.0, buying_power=1_000_000.0)
    )
    svc0 = TradingService(settings=settings, broker=b0)
    p0 = svc0.get_portfolio()
    assert p0.total_value == 30_000.0
    assert p0.cash == 30_000.0
    assert p0.buying_power == 30_000.0
    assert p0.paper_capital_usd == 30_000.0
    assert p0.raw_total_value == 1_000_000.0
    assert p0.raw_cash == 1_000_000.0
    p0_dict = p0.to_dict()
    assert p0_dict["paper_capital_usd"] == 30_000.0
    assert p0_dict["raw_total_value"] == 1_000_000.0
    assert p0_dict["raw_cash"] == 1_000_000.0

    # 2. After buying $6,000 equity + $300 unrealized gain
    b1 = _StubPortfolioBroker(
        Portfolio("SIM-1", "moomoo", "paper", "USD", total_value=1_000_300.0, equity_value=6_300.0, cash=994_000.0, buying_power=994_000.0)
    )
    svc1 = TradingService(settings=settings, broker=b1)
    p1 = svc1.get_portfolio()
    assert p1.total_value == 30_300.0
    assert p1.cash == 24_000.0
    assert p1.equity_value == 6_300.0
    net_deposits = p1.total_value - (0.0 + 300.0)
    assert net_deposits == 30_000.0

    # 3. After -$1,600 realized loss -> scripts/pnl_pct.py halts entries (-5.33% <= -5%)
    b2 = _StubPortfolioBroker(
        Portfolio("SIM-1", "moomoo", "paper", "USD", total_value=998_400.0, equity_value=0.0, cash=998_400.0, buying_power=998_400.0)
    )
    svc2 = TradingService(settings=settings, broker=b2)
    p2 = svc2.get_portfolio()
    assert p2.total_value == 28_400.0
    assert p2.cash == 28_400.0
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "pnl_pct.py"),
            "--daily-realized-usd",
            "-1600",
            "--weekly-realized-usd",
            "-1600",
            "--net-deposits-usd",
            str(net_deposits),
            "--daily-limit-pct",
            "0.05",
            "--weekly-limit-pct",
            "0.10",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    pnl_out = json.loads(proc.stdout)
    assert pnl_out["entries_halted"] is True
    assert pnl_out["daily_pnl_pct"] < -0.05


def test_live_env_strictly_ignores_paper_capital_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRIESTRADER_PAPER_CAPITAL_USD", "30000")
    monkeypatch.setenv("FRIESTRADER_ENV", "live")
    _write_rules(tmp_path, env="live", paper_capital_usd=30000)

    settings = Settings.load(repo_root=tmp_path)
    broker = _StubPortfolioBroker(
        Portfolio("LIVE-1", "moomoo", "live", "USD", total_value=250_000.0, equity_value=50_000.0, cash=200_000.0, buying_power=200_000.0)
    )
    svc = TradingService(settings=settings, broker=broker)
    p = svc.get_portfolio()
    assert p.total_value == 250_000.0
    assert p.cash == 200_000.0
    assert p.paper_capital_usd is None
    d = p.to_dict()
    assert "paper_capital_usd" not in d
    assert "raw_total_value" not in d
    assert "raw_cash" not in d
    assert svc.broker_health()["paper_capital_usd"] is None


def test_env_override_disable_and_mock_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRIESTRADER_ENV", "paper")
    monkeypatch.delenv("FRIESTRADER_PAPER_BROKER_INITIAL_CASH_USD", raising=False)
    _write_rules(tmp_path, paper_capital_usd=30000, initial_cash_usd=1_000_000)

    # MockBroker starts at $100k, so default Mock baseline adjusts to $30k (not $0)
    monkeypatch.delenv("FRIESTRADER_PAPER_CAPITAL_USD", raising=False)
    mock_settings = Settings.load(repo_root=tmp_path, broker_override="mock")
    mock_svc = TradingService(settings=mock_settings, broker=MockBroker(mock_settings))
    mp = mock_svc.get_portfolio()
    assert mp.total_value == 30_000.0
    assert mp.cash == 30_000.0
    assert mp.raw_total_value == 100_000.0

    # Override to $50,000 via env var
    monkeypatch.setenv("FRIESTRADER_PAPER_CAPITAL_USD", "50000")
    p50 = mock_svc.get_portfolio()
    assert p50.total_value == 50_000.0
    assert p50.cash == 50_000.0

    # Override to 0 disables cap completely
    monkeypatch.setenv("FRIESTRADER_PAPER_CAPITAL_USD", "0")
    p_raw = mock_svc.get_portfolio()
    assert p_raw.total_value == 100_000.0
    assert p_raw.paper_capital_usd is None
    assert "paper_capital_usd" not in p_raw.to_dict()


def test_review_equity_order_enforces_remaining_paper_cash_only_for_buys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRIESTRADER_PAPER_CAPITAL_USD", raising=False)
    monkeypatch.delenv("FRIESTRADER_PAPER_BROKER_INITIAL_CASH_USD", raising=False)
    monkeypatch.setenv("FRIESTRADER_ENV", "paper")
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    _write_rules(tmp_path, paper_capital_usd=30000, initial_cash_usd=1_000_000)

    settings = Settings.load(repo_root=tmp_path)
    broker = _StubPortfolioBroker(
        Portfolio("SIM-1", "moomoo", "paper", "USD", total_value=1_000_000.0, equity_value=25_000.0, cash=975_000.0, buying_power=975_000.0),
        quote_price=100.0,
        positions=[Position("AAPL", quantity=250.0, can_sell_quantity=250.0, average_buy_price=100.0, current_price=100.0, market_value=25_000.0)],
    )
    svc = TradingService(settings=settings, broker=broker)
    # Remaining paper cash = 975,000 - 970,000 = $5,000
    assert svc.get_portfolio().cash == 5_000.0

    # Buy $6,000 blocked
    rev_over = svc.review_equity_order(OrderRequest(symbol="MSFT", side="buy", dollar_amount=6000.0))
    assert rev_over.blocking is True
    assert any(c.code == "INSUFFICIENT_PAPER_BUDGET" for c in rev_over.order_checks)

    # Buy $4,000 allowed
    rev_ok = svc.review_equity_order(OrderRequest(symbol="MSFT", side="buy", dollar_amount=4000.0))
    assert rev_ok.blocking is False
    assert not any(c.code == "INSUFFICIENT_PAPER_BUDGET" for c in rev_ok.order_checks)

    # Sell $10,000 always allowed regardless of remaining cash
    rev_sell = svc.review_equity_order(OrderRequest(symbol="AAPL", side="sell", quantity=100.0))
    assert rev_sell.blocking is False
    assert not any(c.code == "INSUFFICIENT_PAPER_BUDGET" for c in rev_sell.order_checks)


def test_configurable_conviction_tier_pct_reloads_and_drives_position_sizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRIESTRADER_PAPER_CAPITAL_USD", raising=False)
    monkeypatch.delenv("FRIESTRADER_PAPER_BROKER_INITIAL_CASH_USD", raising=False)
    monkeypatch.setenv("FRIESTRADER_ENV", "paper")
    _write_rules(tmp_path, paper_capital_usd=30000, conviction_tier_pct={"high": 0.20, "medium": 0.12, "low": 0.06})

    settings = Settings.load(repo_root=tmp_path)
    broker = _StubPortfolioBroker(
        Portfolio("SIM-1", "moomoo", "paper", "USD", total_value=1_000_000.0, equity_value=0.0, cash=1_000_000.0)
    )
    svc = TradingService(settings=settings, broker=broker)

    candidates = json.dumps(
        [
            {"symbol": "AVGO", "group": "new", "conviction": "high"},
            {"symbol": "META", "group": "new", "conviction": "medium"},
            {"symbol": "SOXX", "group": "new", "conviction": "low"},
        ]
    )

    h1 = svc.broker_health()
    assert h1["paper_capital_usd"] == 30000.0
    assert h1["conviction_tier_pct"] == {"high": 0.20, "medium": 0.12, "low": 0.06}
    assert h1["conviction_pct_arg"] == "high:0.2,medium:0.12,low:0.06"

    proc1 = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "position_sizing.py"),
            "--total-value",
            "30000",
            "--cash-start",
            "30000",
            "--concurrent-positions-start",
            "0",
            "--max-position-pct",
            "0.20",
            "--max-concurrent-positions",
            "12",
            "--min-cash-buffer-pct",
            "0.10",
            "--min-top-up-usd",
            "5",
            "--min-top-up-pct-of-target",
            "0.10",
            "--conviction-pct",
            h1["conviction_pct_arg"],
        ],
        input=candidates,
        capture_output=True,
        text=True,
        check=True,
    )
    out1 = json.loads(proc1.stdout)
    assert [r["dollar_amount"] for r in out1["results"]] == [6000.0, 3600.0, 1800.0]

    # Live-reload custom tiers targeting ~$4,000 / $2,400 / $1,200 on $30,000
    _write_rules(tmp_path, paper_capital_usd=30000, conviction_tier_pct={"high": 0.133333, "medium": 0.08, "low": 0.04})
    h2 = svc.broker_health()
    assert h2["conviction_pct_arg"] == "high:0.133333,medium:0.08,low:0.04"

    proc2 = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "position_sizing.py"),
            "--total-value",
            "30000",
            "--cash-start",
            "30000",
            "--concurrent-positions-start",
            "0",
            "--max-position-pct",
            "0.20",
            "--max-concurrent-positions",
            "12",
            "--min-cash-buffer-pct",
            "0.10",
            "--min-top-up-usd",
            "5",
            "--min-top-up-pct-of-target",
            "0.10",
            "--conviction-pct",
            h2["conviction_pct_arg"],
        ],
        input=candidates,
        capture_output=True,
        text=True,
        check=True,
    )
    out2 = json.loads(proc2.stdout)
    assert [r["dollar_amount"] for r in out2["results"]] == [3999.99, 2400.0, 1200.0]


def test_broker_health_order_gate_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_rules(tmp_path, env="paper")
    monkeypatch.setenv("FRIESTRADER_ENV", "paper")
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    monkeypatch.delenv("FRIESTRADER_ALLOW_PAPER_ORDERS", raising=False)
    monkeypatch.delenv("FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK", raising=False)
    monkeypatch.delenv("FRIESTRADER_ALLOW_LIVE_ORDERS", raising=False)

    # Blocked initially because execution.mode == dry_run
    settings_dry = Settings.load(repo_root=tmp_path)
    broker = _StubPortfolioBroker(
        Portfolio("SIM-1", "moomoo", "paper", "USD", total_value=1_000_000.0, equity_value=0.0, cash=1_000_000.0)
    )
    h_dry = TradingService(settings=settings_dry, broker=broker).broker_health()
    assert h_dry["order_transmission_allowed"] is False
    assert h_dry["order_transmission_block_code"] == "EXECUTION_MODE_DRY_RUN"
    assert h_dry["default_order_type"] == "market"
    assert h_dry["limit_collar_bps"] == 30
    assert h_dry["dry_run_min_cycles_before_live"] == 10
    assert h_dry["skip_dry_run_cycle_check_in_paper"] is False

    # Switch to live execution mode + limit_collar + paper gates enabled
    rules = json.loads((tmp_path / "risk_rules.json").read_text(encoding="utf-8"))
    rules["execution"]["mode"] = "live"
    rules["broker"]["default_order_type"] = "limit_collar"
    rules["broker"]["limit_collar_bps"] = 45
    (tmp_path / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")

    monkeypatch.setenv("FRIESTRADER_ALLOW_PAPER_ORDERS", "true")
    h_cycles = TradingService(settings=Settings.load(repo_root=tmp_path), broker=broker).broker_health()
    assert h_cycles["order_transmission_allowed"] is False
    assert h_cycles["order_transmission_block_code"] == "INSUFFICIENT_DRY_RUN_CYCLES"
    assert h_cycles["default_order_type"] == "limit_collar"
    assert h_cycles["limit_collar_bps"] == 45
    assert h_cycles["allow_paper_orders"] is True
    assert h_cycles["skip_dry_run_cycle_check_in_paper"] is False

    monkeypatch.setenv("FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK", "true")
    h_ok = TradingService(settings=Settings.load(repo_root=tmp_path), broker=broker).broker_health()
    assert h_ok["order_transmission_allowed"] is True
    assert h_ok["order_transmission_block_code"] is None
    assert h_ok["order_transmission_block_reason"] is None
    assert h_ok["skip_dry_run_cycle_check_in_paper"] is True

    # In live environment, skip_dry_run_cycle_check_in_paper MUST always report False and block
    rules["broker"]["environment"] = "live"
    (tmp_path / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")
    monkeypatch.setenv("FRIESTRADER_ENV", "live")
    monkeypatch.setenv("FRIESTRADER_ALLOW_LIVE_ORDERS", "true")
    live_broker = _StubPortfolioBroker(
        Portfolio("LIVE-1", "moomoo", "live", "USD", total_value=50_000.0, equity_value=0.0, cash=50_000.0)
    )
    h_live = TradingService(settings=Settings.load(repo_root=tmp_path), broker=live_broker).broker_health()
    assert h_live["skip_dry_run_cycle_check_in_paper"] is False
    assert h_live["order_transmission_allowed"] is False
    assert h_live["order_transmission_block_code"] == "INSUFFICIENT_DRY_RUN_CYCLES"
