"""Unit tests for the read-only qtmath-powered portfolio correlation & risk diagnostic CLI."""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from qtmath.level03_linear_algebra import (
    ledoit_wolf_covariance,
    pca_explained_variance,
    portfolio_volatility,
)
from qtmath.level05_time_series import simple_returns
from qtmath.level08_portfolio_risk import (
    alpha,
    beta,
    max_drawdown,
    parametric_es,
    parametric_var,
)

import friestrader.risk_report as risk_report
from friestrader.models import HistoricalBar
from friestrader.service import TradingService


def _make_bars_from_returns(returns: np.ndarray, start_price: float = 100.0, start_date: date = date(2026, 7, 1)) -> list[HistoricalBar]:
    dates: list[date] = []
    cur = start_date
    while len(dates) < len(returns) + 1:
        if cur.weekday() < 5:
            dates.append(cur)
        cur += timedelta(days=1)

    prices = [start_price]
    for r in returns:
        prices.append(prices[-1] * (1.0 + float(r)))

    return [
        HistoricalBar(
            begins_at=d.isoformat(),
            open_price=px,
            high_price=px * 1.01,
            low_price=px * 0.99,
            close_price=px,
            volume=2_000_000,
            interpolated=False,
            adjusted=True,
        )
        for d, px in zip(dates, prices, strict=True)
    ]


def _synthetic_universe_bars() -> dict[str, list[HistoricalBar]]:
    rng = np.random.default_rng(42)
    t = 90
    market = rng.normal(0.0008, 0.012, size=t)
    tech_a = 1.4 * market + rng.normal(0.0005, 0.005, size=t)
    tech_b = 1.35 * market + rng.normal(0.0003, 0.005, size=t)
    util = 0.25 * market + rng.normal(0.0002, 0.006, size=t)
    gold = rng.normal(0.0004, 0.009, size=t)
    return {
        "QQQM": _make_bars_from_returns(market, 275.0),
        "TECH_A": _make_bars_from_returns(tech_a, 300.0),
        "TECH_B": _make_bars_from_returns(tech_b, 200.0),
        "UTIL": _make_bars_from_returns(util, 45.0),
        "GOLD": _make_bars_from_returns(gold, 70.0),
    }


def test_compute_portfolio_risk_report_matches_qtmath_exact() -> None:
    bars = _synthetic_universe_bars()
    mvs = {
        "TECH_A": 40_000.0,
        "TECH_B": 30_000.0,
        "UTIL": 20_000.0,
        "GOLD": 10_000.0,
    }
    report = risk_report.compute_portfolio_risk_report(
        market_values_by_symbol=mvs,
        bars_by_symbol=bars,
        benchmark_symbol="QQQM",
        benchmark_bars=bars["QQQM"],
        confidence=0.95,
        rf_annual=0.04,
        min_return_obs=30,
        daily_loss_limit_pct=0.05,
        source_label="unit-test",
    )

    syms = ["TECH_A", "TECH_B", "UTIL", "GOLD"]
    ret_mat = np.column_stack([simple_returns([b.close_price for b in bars[s]]) for s in syms])
    bench_ret = simple_returns([b.close_price for b in bars["QQQM"]])
    w = np.array([0.4, 0.3, 0.2, 0.1])
    total = 100_000.0

    sigma_lw, lw_delta = ledoit_wolf_covariance(ret_mat)
    port_vol = portfolio_volatility(w, sigma_lw)
    pca_shares = pca_explained_variance(sigma_lw)
    port_rets = ret_mat @ w
    expected_beta = beta(port_rets, bench_ret)
    expected_alpha = alpha(float(np.mean(port_rets) * 252.0), expected_beta, 0.04, float(np.mean(bench_ret) * 252.0))
    expected_var = parametric_var(port_vol, total, 0.95)
    expected_es = parametric_es(port_vol, total, 0.95)
    expected_mdd = max_drawdown(np.concatenate([[1.0], np.cumprod(1.0 + port_rets)]))

    assert report["metadata"]["included_count"] == 4
    assert report["metadata"]["excluded_count"] == 0
    assert report["metadata"]["return_observations"] == 90
    assert math.isclose(report["portfolio_summary"]["daily_vol"], port_vol, abs_tol=1e-6)
    assert math.isclose(report["portfolio_summary"]["ledoit_wolf_shrinkage_delta"], lw_delta, abs_tol=1e-6)
    assert math.isclose(report["portfolio_summary"]["max_drawdown"], expected_mdd, abs_tol=1e-6)
    assert math.isclose(report["pca_concentration"]["cov_pc1_share"], float(pca_shares[0]), abs_tol=1e-6)
    assert math.isclose(report["benchmark"]["beta"], expected_beta, abs_tol=1e-6)
    assert math.isclose(report["benchmark"]["capm_alpha_annual"], expected_alpha, abs_tol=1e-6)
    assert math.isclose(report["var_and_es"]["var_1d_usd"], expected_var, abs_tol=0.05)
    assert math.isclose(report["var_and_es"]["es_1d_usd"], expected_es, abs_tol=0.05)
    assert report["var_and_es"]["es_1d_usd"] > report["var_and_es"]["var_1d_usd"]

    assert report["top_correlated_pairs"][0]["pair"] == ["TECH_A", "TECH_B"]
    rc_sum = sum(row["risk_contribution_pct"] for row in report["assets"])
    assert math.isclose(rc_sum, 1.0, abs_tol=1e-4)
    assert 1.0 <= report["pca_concentration"]["effective_independent_bets"] <= 4.0


def test_short_history_ipo_excluded_and_weights_renormalized() -> None:
    bars = _synthetic_universe_bars()
    bars["NEWIPO"] = bars["TECH_A"][-10:]
    mvs = {
        "TECH_A": 40_000.0,
        "UTIL": 40_000.0,
        "NEWIPO": 20_000.0,
    }
    report = risk_report.compute_portfolio_risk_report(
        market_values_by_symbol=mvs,
        bars_by_symbol=bars,
        benchmark_symbol="QQQM",
        min_return_obs=30,
    )
    assert report["metadata"]["included_count"] == 2
    assert report["metadata"]["excluded_count"] == 1
    assert report["excluded_symbols"][0]["symbol"] == "NEWIPO"
    assert "insufficient history" in report["excluded_symbols"][0]["reason"]
    assert report["metadata"]["return_observations"] == 90
    weights = {a["symbol"]: a["weight"] for a in report["assets"]}
    assert math.isclose(weights["TECH_A"], 0.5, abs_tol=1e-6)
    assert math.isclose(weights["UTIL"], 0.5, abs_tol=1e-6)


def test_benchmark_included_in_portfolio_has_unit_beta() -> None:
    bars = _synthetic_universe_bars()
    report = risk_report.compute_portfolio_risk_report(
        market_values_by_symbol={"QQQM": 50_000.0, "TECH_A": 50_000.0},
        bars_by_symbol=bars,
        benchmark_symbol="QQQM",
        min_return_obs=30,
    )
    by_sym = {a["symbol"]: a for a in report["assets"]}
    assert len(by_sym) == 2
    assert math.isclose(by_sym["QQQM"]["beta_vs_benchmark"], 1.0, abs_tol=1e-6)


def test_cli_main_seed_and_watchlist_zero_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {"provider": "mock", "environment": "paper", "use_local_watchlist_fallback": True},
                "execution": {"mode": "dry_run"},
                "universe": {"watchlist_name": "TestWL", "fallback_file": "universe.json"},
                "loss_limits": {"daily_loss_limit_pct_of_account": 0.05},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "universe.json").write_text(
        json.dumps(
            {
                "watchlists": [
                    {
                        "list_id": "local:TestWL",
                        "display_name": "TestWL",
                        "symbols": ["TECH_A", "TECH_B", "UTIL", "GOLD"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "paper_seed_positions.json").write_text(
        json.dumps(
            {
                "positions": [
                    {"symbol": "TECH_A", "quantity": 10, "ibkr_last_price": 300.0},
                    {"symbol": "TECH_B", "quantity": 10, "ibkr_last_price": 200.0},
                    {"symbol": "UTIL", "quantity": 20, "ibkr_last_price": 45.0},
                ]
            }
        ),
        encoding="utf-8",
    )

    synth = _synthetic_universe_bars()

    def _fake_hist(self: TradingService, symbol: str, start_time: str | None = None, end_time: str | None = None, interval: str = "day") -> list[HistoricalBar]:
        return synth.get(symbol.strip().upper(), [])

    monkeypatch.setattr(TradingService, "get_equity_historicals", _fake_hist)

    rc_text = risk_report.main(["--repo-root", str(tmp_path), "--broker", "mock", "--source", "seed"])
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "Portfolio Risk Summary" in out_text
    assert "Effective Independent Bets" in out_text
    assert "0 orders placed" in out_text

    rc_json = risk_report.main(
        ["--repo-root", str(tmp_path), "--broker", "mock", "--source", "watchlist", "--watchlist", "local:TestWL", "--json"]
    )
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["metadata"]["included_count"] == 4
    assert parsed["metadata"]["broker"] == "mock"
    assert parsed["top_correlated_pairs"][0]["pair"] == ["TECH_A", "TECH_B"]


def test_missing_qtmath_returns_actionable_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom() -> dict[str, Any]:
        raise risk_report.MissingQuantDependencyError("Install with: pip install -e '.[quant]'")

    monkeypatch.setattr(risk_report, "_load_qtmath", _boom)
    rc = risk_report.main(["--broker", "mock"])
    assert rc == 1
    assert "pip install -e '.[quant]'" in capsys.readouterr().err
