"""Tests for SafetyGuard: read-only, paper/live isolation, whole-share rounding, and long-only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from friestrader.config import Settings
from friestrader.models import OrderRequest, Position, SafetyViolationError
from friestrader.safety import SafetyGuard, count_dry_run_cycles


def _write_repo_files(
    tmp_path: Path,
    *,
    exec_mode: str = "dry_run",
    broker_env: str = "paper",
    min_cycles: int = 10,
    dry_run_dates: int = 0,
    max_order_usd: float | None = None,
) -> Path:
    rules = {
        "account_number": "AUTO",
        "broker": {
            "provider": "mock",
            "environment": broker_env,
            "fractional_shares_enabled": False,
        },
        "execution": {
            "mode": exec_mode,
            "dry_run_min_cycles_before_live": min_cycles,
        },
    }
    if max_order_usd is not None:
        rules["broker"]["max_order_usd"] = max_order_usd
    (tmp_path / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")

    lines = [
        json.dumps(
            {
                "date": f"2026-08-{i + 1:02d}",
                "timestamp": "08:40:00",
                "stage": "cycle_summary",
                "mode": "dry_run",
                "candidates_considered": 1,
                "orders_reviewed": 0,
                "orders_placed": 0,
            }
        )
        for i in range(dry_run_dates)
    ]
    # Include a duplicate date entry to confirm distinct-date counting
    if dry_run_dates > 0:
        lines.append(
            json.dumps(
                {
                    "date": "2026-08-01",
                    "timestamp": "09:00:00",
                    "stage": "cycle_summary",
                    "mode": "dry_run",
                    "candidates_considered": 0,
                    "orders_reviewed": 0,
                    "orders_placed": 0,
                }
            )
        )
    (tmp_path / "trade_log.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return tmp_path


def test_count_dry_run_cycles_counts_distinct_dates(tmp_path: Path) -> None:
    _write_repo_files(tmp_path, dry_run_dates=4)
    assert count_dry_run_cycles(tmp_path / "trade_log.jsonl") == 4


def test_read_only_blocks_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_repo_files(tmp_path, exec_mode="live", dry_run_dates=12)
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "true")
    monkeypatch.setenv("FRIESTRADER_ALLOW_PAPER_ORDERS", "true")
    settings = Settings.load(repo_root=tmp_path)
    guard = SafetyGuard(settings)

    with pytest.raises(SafetyViolationError) as exc_info:
        guard.assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "READ_ONLY_MODE"


def test_dry_run_execution_mode_blocks_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_repo_files(tmp_path, exec_mode="dry_run", dry_run_dates=15)
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    monkeypatch.setenv("FRIESTRADER_ALLOW_PAPER_ORDERS", "true")
    settings = Settings.load(repo_root=tmp_path)
    guard = SafetyGuard(settings)

    with pytest.raises(SafetyViolationError) as exc_info:
        guard.assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "EXECUTION_MODE_DRY_RUN"


def test_paper_gates_and_skip_cycle_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_repo_files(tmp_path, exec_mode="live", broker_env="paper", min_cycles=10, dry_run_dates=2)
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    monkeypatch.setenv("FRIESTRADER_ENV", "paper")
    monkeypatch.delenv("FRIESTRADER_ALLOW_PAPER_ORDERS", raising=False)
    monkeypatch.delenv("FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK", raising=False)

    settings = Settings.load(repo_root=tmp_path)
    with pytest.raises(SafetyViolationError) as exc_info:
        SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "PAPER_ORDERS_DISABLED"

    monkeypatch.setenv("FRIESTRADER_ALLOW_PAPER_ORDERS", "true")
    settings = Settings.load(repo_root=tmp_path)
    with pytest.raises(SafetyViolationError) as exc_info:
        SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "INSUFFICIENT_DRY_RUN_CYCLES"

    # Explicit paper bypass allows testing before 10 dry-run days accumulate
    monkeypatch.setenv("FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK", "true")
    settings = Settings.load(repo_root=tmp_path)
    SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)


def test_live_gates_require_every_condition_without_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_repo_files(tmp_path, exec_mode="live", broker_env="live", min_cycles=10, dry_run_dates=9)
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    monkeypatch.setenv("FRIESTRADER_ENV", "live")
    monkeypatch.setenv("FRIESTRADER_ALLOW_LIVE_ORDERS", "true")
    # Even if skip flag is set, live mode must ignore it!
    monkeypatch.setenv("FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK", "true")

    settings = Settings.load(repo_root=tmp_path)
    with pytest.raises(SafetyViolationError) as exc_info:
        SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "INSUFFICIENT_DRY_RUN_CYCLES"

    # With 10 dry-run cycles, check live opt-in & explicit FRIESTRADER_ENV enforcement
    _write_repo_files(tmp_path, exec_mode="live", broker_env="live", min_cycles=10, dry_run_dates=10)
    settings = Settings.load(repo_root=tmp_path)
    SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)

    # Removing FRIESTRADER_ALLOW_LIVE_ORDERS blocks live
    monkeypatch.setenv("FRIESTRADER_ALLOW_LIVE_ORDERS", "false")
    settings = Settings.load(repo_root=tmp_path)
    with pytest.raises(SafetyViolationError) as exc_info:
        SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "LIVE_ORDERS_DISABLED"

    # Removing explicit FRIESTRADER_ENV blocks live even if risk_rules.json says live
    monkeypatch.setenv("FRIESTRADER_ALLOW_LIVE_ORDERS", "true")
    monkeypatch.delenv("FRIESTRADER_ENV", raising=False)
    settings = Settings.load(repo_root=tmp_path)
    with pytest.raises(SafetyViolationError) as exc_info:
        SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "LIVE_ENV_NOT_EXPLICIT"


def test_environment_mismatch_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_repo_files(tmp_path, exec_mode="live", broker_env="paper", min_cycles=10, dry_run_dates=10)
    monkeypatch.setenv("FRIESTRADER_READ_ONLY", "false")
    monkeypatch.setenv("FRIESTRADER_ENV", "live")
    monkeypatch.setenv("FRIESTRADER_ALLOW_LIVE_ORDERS", "true")
    settings = Settings.load(repo_root=tmp_path)

    with pytest.raises(SafetyViolationError) as exc_info:
        SafetyGuard(settings).assert_order_transmission_allowed(settings.risk_rules, settings.trade_log_path)
    assert exc_info.value.code == "ENVIRONMENT_MISMATCH"


def test_whole_share_rounding_and_max_order_usd(tmp_path: Path) -> None:
    _write_repo_files(tmp_path, max_order_usd=300.0)
    settings = Settings.load(repo_root=tmp_path)
    guard = SafetyGuard(settings)

    # Whole-share floor: $250 / $100 -> 2 shares (never exceeds dollar_amount)
    qty, frac, checks = guard.resolve_order_quantity(
        OrderRequest(symbol="AAPL", side="buy", dollar_amount=250.0),
        estimated_price=100.0,
        fractional_enabled=False,
    )
    assert qty == 2.0
    assert frac is False
    assert checks == []

    # Below 1 share -> blocking INSUFFICIENT_FOR_WHOLE_SHARE
    qty, frac, checks = guard.resolve_order_quantity(
        OrderRequest(symbol="MSFT", side="buy", dollar_amount=90.0),
        estimated_price=420.0,
        fractional_enabled=False,
    )
    assert qty == 0.0
    assert any(c.severity == "blocking" and c.code == "INSUFFICIENT_FOR_WHOLE_SHARE" for c in checks)

    # Fractional enabled allows fractional sizing
    qty, frac, checks = guard.resolve_order_quantity(
        OrderRequest(symbol="MSFT", side="buy", dollar_amount=210.0),
        estimated_price=420.0,
        fractional_enabled=True,
    )
    assert qty == 0.5
    assert frac is True
    assert checks == []

    # Max order notional cap
    qty, _, checks = guard.resolve_order_quantity(
        OrderRequest(symbol="AAPL", side="buy", dollar_amount=400.0),
        estimated_price=100.0,
        fractional_enabled=False,
    )
    assert qty == 4.0
    assert any(c.severity == "blocking" and c.code == "MAX_ORDER_USD_EXCEEDED" for c in checks)


def test_long_only_sell_guard() -> None:
    positions = [
        Position(
            symbol="AAPL",
            quantity=10.0,
            can_sell_quantity=8.0,
            average_buy_price=200.0,
            current_price=220.0,
            market_value=2200.0,
        )
    ]

    # Unheld symbol -> blocked
    checks = SafetyGuard.check_long_only("NVDA", "sell", 1.0, positions)
    assert len(checks) == 1 and checks[0].code == "LONG_ONLY_VIOLATION"

    # Exceeds can_sell_quantity -> blocked
    checks = SafetyGuard.check_long_only("AAPL", "sell", 9.0, positions)
    assert len(checks) == 1 and checks[0].code == "LONG_ONLY_VIOLATION"

    # Within can_sell_quantity -> allowed
    checks = SafetyGuard.check_long_only("AAPL", "sell", 8.0, positions)
    assert checks == []


def test_limit_collar_order_type_validation(tmp_path: Path) -> None:
    _write_repo_files(tmp_path)
    settings = Settings.load(repo_root=tmp_path)
    guard = SafetyGuard(settings)

    qty, frac, checks = guard.resolve_order_quantity(
        OrderRequest(symbol="AAPL", side="buy", order_type="limit_collar", dollar_amount=250.0),
        estimated_price=100.0,
        fractional_enabled=False,
    )
    assert qty == 2.0
    assert frac is False
    assert checks == []

    # Plain 'limit' still requires positive limit_price
    _, _, limit_checks = guard.resolve_order_quantity(
        OrderRequest(symbol="AAPL", side="buy", order_type="limit", dollar_amount=250.0),
        estimated_price=100.0,
        fractional_enabled=False,
    )
    assert any(c.code == "INVALID_LIMIT_PRICE" and c.severity == "blocking" for c in limit_checks)

    # Unsupported order type remains blocked
    _, _, bad_checks = guard.resolve_order_quantity(
        OrderRequest(symbol="AAPL", side="buy", order_type="stop_limit", dollar_amount=250.0),
        estimated_price=100.0,
        fractional_enabled=False,
    )
    assert any(c.code == "INVALID_ORDER_TYPE" and c.severity == "blocking" for c in bad_checks)
