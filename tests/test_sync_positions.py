"""Tests for IBKR holdings mirror config and paper-only idempotent sync CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from friestrader.brokers.mock import MockBroker
from friestrader.config import Settings
from friestrader.models import OrderRecord, Position, Quote, SafetyViolationError
from friestrader.service import TradingService
from friestrader.sync_positions import (
    compute_sync_plan,
    execute_sync_plan,
    load_seed_positions,
    main as sync_main,
)

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_LONG_QTYS = {
    "AVGO": 9,
    "CRWV": 11,
    "GLDM": 5,
    "GOOG": 20,
    "META": 1,
    "OKLO": 20,
    "QQQM": 13,
    "SLV": 2,
    "VST": 5,
    "XLU": 10,
}


def test_seed_universe_and_risk_rules_match_snapshot() -> None:
    positions, excluded = load_seed_positions(ROOT / "paper_seed_positions.json")
    assert {p["symbol"]: p["quantity"] for p in positions} == EXPECTED_LONG_QTYS
    assert len(excluded) == 1
    assert excluded[0]["symbol"] == "ANT"
    assert excluded[0]["quantity"] == -2

    universe = json.loads((ROOT / "universe.json").read_text(encoding="utf-8"))
    by_name = {w["display_name"]: w["symbols"] for w in universe["watchlists"]}
    expected_ft_subset = (set(EXPECTED_LONG_QTYS) - {"QQQM"}) | {
        "QQQ",
        "SOXX",
        "SPY",
        "ANT",
        "MU",
        "U",
        "SPCX",
        "LITE",
    }
    assert expected_ft_subset.issubset(set(by_name["FriesTrader"]))
    assert "QQQM" not in by_name["FriesTrader"]
    assert len(by_name["FriesTrader"]) == 22
    assert "GOOGL" not in by_name["FriesTrader"]
    assert set(by_name["IBKR_Holdings"]) == set(EXPECTED_LONG_QTYS)

    rules = json.loads((ROOT / "risk_rules.json").read_text(encoding="utf-8"))
    assert rules["universe"]["max_market_cap_usd"] == 10_000_000_000_000
    assert rules["universe"]["watchlist_max_candidates"] == 30
    assert rules["universe"]["research_inbox_max_candidates"] == 15
    assert rules["universe"]["min_avg_daily_volume"] == 500_000
    assert rules["position_sizing"]["max_concurrent_positions"] == 12
    assert rules["execution"]["mode"] == "live"
    assert rules["execution"]["dry_run_min_cycles_before_live"] == 10
    assert rules["broker"]["environment"] == "paper"
    assert rules["broker"]["default_order_type"] == "limit_collar"
    assert rules["broker"]["limit_collar_bps"] == 30
    assert rules["broker"]["paper_capital_usd"] == 30000
    assert rules["position_sizing"]["conviction_tier_pct"] == {
        "high": 0.20,
        "medium": 0.12,
        "low": 0.06,
    }


def test_compute_sync_plan_subtracts_held_and_pending_buy_orders() -> None:
    target = [
        {"symbol": "AVGO", "quantity": 9, "ibkr_last_price": 383.90},
        {"symbol": "GOOG", "quantity": 20, "ibkr_last_price": 283.79},
        {"symbol": "META", "quantity": 1, "ibkr_last_price": 723.00},
    ]
    current = [
        Position("AVGO", quantity=4.0, can_sell_quantity=4.0, average_buy_price=350.0, current_price=383.0, market_value=1532.0),
        Position("META", quantity=1.0, can_sell_quantity=1.0, average_buy_price=720.0, current_price=723.0, market_value=723.0),
    ]
    open_orders = [
        OrderRecord(
            order_id="o1",
            ref_id="r1",
            symbol="AVGO",
            side="buy",
            order_type="limit",
            state="open",
            raw_state="SUBMITTED",
            quantity=3.0,
            cumulative_quantity=0.0,
        ),
        OrderRecord(
            order_id="o2",
            ref_id="r2",
            symbol="GOOG",
            side="buy",
            order_type="limit",
            state="cancelled",
            raw_state="CANCELLED_ALL",
            quantity=20.0,
            cumulative_quantity=0.0,
        ),
    ]
    quotes = {
        "AVGO": Quote("AVGO", last_trade_price=384.0, ask=384.5, bid=383.5, source="mock"),
    }

    plan = compute_sync_plan(target, current, open_orders, quotes)
    by_sym = {row["symbol"]: row for row in plan}
    assert by_sym["AVGO"]["buy_delta"] == 2  # 9 - (4 held + 3 pending)
    assert by_sym["AVGO"]["estimated_price"] == 384.5
    assert by_sym["AVGO"]["price_source"] == "mock:ask"
    assert by_sym["GOOG"]["buy_delta"] == 20  # cancelled order ignored
    assert by_sym["GOOG"]["price_source"] == "ibkr_snapshot"
    assert by_sym["META"]["buy_delta"] == 0
    assert by_sym["META"]["action"] == "SKIP"


def test_execute_sync_plan_idempotent_on_mock_broker(tmp_path: Path) -> None:
    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {"provider": "mock", "environment": "paper"},
                "execution": {"mode": "dry_run"},
            }
        ),
        encoding="utf-8",
    )
    settings = Settings.load(repo_root=tmp_path, read_only_override=False)
    broker = MockBroker(settings=settings, initial_cash=100_000.0)
    service = TradingService(settings=settings, broker=broker)

    positions, _ = load_seed_positions(ROOT / "paper_seed_positions.json")
    quotes = {q.symbol: q for q in broker.get_equity_quotes([p["symbol"] for p in positions])}
    plan = compute_sync_plan(positions, [], [], quotes)

    res1 = execute_sync_plan(service, plan, order_type="limit_collar", collar_bps=50)
    assert len(res1) == 10
    assert all(r["status"] == "placed" for r in res1)
    assert len(broker.orders) == 10
    assert {p.symbol: int(p.quantity) for p in broker.get_equity_positions()} == EXPECTED_LONG_QTYS

    # Re-running the exact same plan triggers ref_id duplicate prevention
    res2 = execute_sync_plan(service, plan, order_type="limit_collar", collar_bps=50)
    assert all(r["status"] == "duplicate_prevented" for r in res2)
    assert len(broker.orders) == 10

    # Recomputing plan from live positions sees 0 buy deltas
    plan2 = compute_sync_plan(positions, broker.get_equity_positions(), broker.get_equity_orders(), quotes)
    assert all(r["buy_delta"] == 0 and r["action"] == "SKIP" for r in plan2)


def test_sync_cli_dry_run_and_hard_live_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Dry-run succeeds against real seed file using mock broker
    rc = sync_main(["--repo-root", str(ROOT), "--broker", "mock"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ANT" in out
    assert "AVGO" in out
    assert "0 orders placed" in out

    # Hard refusal when environment == 'live'
    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {"provider": "mock", "environment": "live"},
                "execution": {"mode": "live"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "paper_seed_positions.json").write_text(
        (ROOT / "paper_seed_positions.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRIESTRADER_ENV", "live")
    rc_live = sync_main(["--repo-root", str(tmp_path), "--broker", "mock", "--execute"])
    assert rc_live == 1
    assert "LIVE_SYNC_FORBIDDEN" in capsys.readouterr().err

    # Also test execute_sync_plan raises directly
    live_settings = Settings.load(repo_root=tmp_path, read_only_override=False, broker_override="mock")
    live_service = TradingService(settings=live_settings, broker=MockBroker(live_settings))
    with pytest.raises(SafetyViolationError) as exc_info:
        execute_sync_plan(live_service, [{"symbol": "AVGO", "buy_delta": 1, "estimated_price": 380.0}])
    assert exc_info.value.code == "LIVE_SYNC_FORBIDDEN"
