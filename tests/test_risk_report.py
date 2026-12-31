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
    constant_correlation_target,
    covariance_matrix,
    ledoit_wolf_covariance,
    pca_explained_variance,
    portfolio_volatility,
    shrink_covariance,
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

    s_samp = covariance_matrix(ret_mat, ddof=1)
    expected_delta = risk_report.constant_correlation_shrinkage_delta(ret_mat)
    sigma_cc = shrink_covariance(s_samp, constant_correlation_target(s_samp), expected_delta)
    port_vol = portfolio_volatility(w, sigma_cc)
    pca_shares = pca_explained_variance(sigma_cc)
    port_rets = ret_mat @ w
    expected_beta = beta(port_rets, bench_ret)
    expected_alpha = alpha(float(np.mean(port_rets) * 252.0), expected_beta, 0.04, float(np.mean(bench_ret) * 252.0))
    expected_var = parametric_var(port_vol, total, 0.95)
    expected_es = parametric_es(port_vol, total, 0.95)
    expected_mdd = max_drawdown(np.concatenate([[1.0], np.cumprod(1.0 + port_rets)]))

    assert report["metadata"]["included_count"] == 4
    assert report["metadata"]["excluded_count"] == 0
    assert report["metadata"]["return_observations"] == 90
    assert report["portfolio_summary"]["shrinkage_target"] == "constant_correlation"
    assert math.isclose(report["portfolio_summary"]["daily_vol"], port_vol, abs_tol=1e-6)
    assert math.isclose(report["portfolio_summary"]["ledoit_wolf_shrinkage_delta"], expected_delta, abs_tol=1e-6)
    assert math.isclose(report["portfolio_summary"]["max_drawdown"], expected_mdd, abs_tol=1e-6)
    assert math.isclose(report["pca_concentration"]["cov_pc1_share"], float(pca_shares[0]), abs_tol=1e-6)
    assert math.isclose(report["benchmark"]["beta"], expected_beta, abs_tol=1e-6)
    assert math.isclose(report["benchmark"]["capm_alpha_annual"], expected_alpha, abs_tol=1e-6)
    assert math.isclose(report["var_and_es"]["var_1d_usd"], expected_var, abs_tol=0.05)
    assert math.isclose(report["var_and_es"]["es_1d_usd"], expected_es, abs_tol=0.05)
    assert report["var_and_es"]["es_1d_usd"] > report["var_and_es"]["var_1d_usd"]

    by_sym = {row["symbol"]: row for row in report["assets"]}
    for i, sym in enumerate(syms):
        assert math.isclose(by_sym[sym]["daily_vol"], float(np.std(ret_mat[:, i], ddof=1)), abs_tol=1e-6)

    assert report["top_correlated_pairs"][0]["pair"] == ["TECH_A", "TECH_B"]
    rc_sum = sum(row["risk_contribution_pct"] for row in report["assets"])
    assert math.isclose(rc_sum, 1.0, abs_tol=1e-4)
    assert 1.0 <= report["pca_concentration"]["effective_independent_bets"] <= 4.0

    # Legacy scaled_identity target remains available and matches qtmath verbatim.
    legacy = risk_report.compute_portfolio_risk_report(
        market_values_by_symbol=mvs,
        bars_by_symbol=bars,
        benchmark_symbol="QQQM",
        benchmark_bars=bars["QQQM"],
        confidence=0.95,
        rf_annual=0.04,
        min_return_obs=30,
        shrinkage_target="scaled_identity",
    )
    sigma_lw, lw_delta = ledoit_wolf_covariance(ret_mat)
    assert legacy["portfolio_summary"]["shrinkage_target"] == "scaled_identity"
    assert math.isclose(legacy["portfolio_summary"]["daily_vol"], portfolio_volatility(w, sigma_lw), abs_tol=1e-6)
    assert math.isclose(legacy["portfolio_summary"]["ledoit_wolf_shrinkage_delta"], lw_delta, abs_tol=1e-6)

    with pytest.raises(ValueError, match="shrinkage_target"):
        risk_report.compute_portfolio_risk_report(
            market_values_by_symbol=mvs,
            bars_by_symbol=bars,
            shrinkage_target="invalid_target",
        )


def test_extreme_outlier_asset_preserves_individual_vols_and_sizing() -> None:
    rng = np.random.default_rng(7)
    t = 124
    m = rng.normal(0.001, 0.015, size=t)
    mrna = 1.2 * m + rng.normal(0.005, 0.045, size=t)
    mrna[80] += 1.65  # single-day biotech jump -> >200% annualized vol

    bars = {
        "QQQ": _make_bars_from_returns(m, 500.0),
        "VST": _make_bars_from_returns(1.1 * m + rng.normal(0.001, 0.025, size=t), 145.0),
        "BEP": _make_bars_from_returns(0.45 * m + rng.normal(0.0005, 0.015, size=t), 35.0),
        "MRNA": _make_bars_from_returns(mrna, 100.0),
        "U": _make_bars_from_returns(0.7 * m + rng.normal(0.001, 0.032, size=t), 30.0),
        "SPCX": _make_bars_from_returns(1.3 * m + rng.normal(0.002, 0.032, size=t), 120.0),
        "AMZN": _make_bars_from_returns(0.85 * m + rng.normal(0.0005, 0.016, size=t), 220.0),
        "META": _make_bars_from_returns(0.9 * m + rng.normal(0.0005, 0.018, size=t), 600.0),
    }
    mvs = {
        "VST": 7_700.0,
        "BEP": 4_900.0,
        "MRNA": 4_300.0,
        "U": 4_600.0,
        "SPCX": 4_500.0,
        "AMZN": 2_100.0,
        "META": 1_900.0,
    }

    report = risk_report.compute_portfolio_risk_report(
        market_values_by_symbol=mvs,
        bars_by_symbol=bars,
        benchmark_symbol="QQQ",
        benchmark_bars=bars["QQQ"],
        account_budget_usd=30_000.0,
        ref_vol_annual=0.30,
    )
    by_sym = {row["symbol"]: row for row in report["assets"]}
    sizing_by_sym = {row["symbol"]: row for row in report["volatility_sizing"]["rows"]}

    # Standalone volatilities match exact sample stds without MRNA variance bleeding into low-vol names.
    for sym in ("BEP", "AMZN", "META", "MRNA"):
        rets = simple_returns([b.close_price for b in bars[sym]])
        expected_ann_vol = float(np.std(rets, ddof=1) * math.sqrt(252.0))
        assert math.isclose(by_sym[sym]["annualized_vol"], expected_ann_vol, abs_tol=1e-4)

    assert by_sym["BEP"]["annualized_vol"] < 0.40
    assert by_sym["AMZN"]["annualized_vol"] < 0.40
    assert by_sym["MRNA"]["annualized_vol"] > 2.0
    assert report["assets"][0]["symbol"] == "MRNA"
    assert report["pca_concentration"]["effective_independent_bets"] < 6.8
    assert report["top_correlated_pairs"][0]["shrunk_correlation"] > 0.05

    assert sizing_by_sym["BEP"]["vol_scale"] > 0.60
    assert sizing_by_sym["AMZN"]["vol_scale"] > 0.60
    assert sizing_by_sym["MRNA"]["vol_scale"] == 0.20
    assert sizing_by_sym["MRNA"]["buffer_action"] == "TRIM"

    # Regression proof: legacy scaled_identity inflates BEP volatility severely on the same returns.
    legacy = risk_report.compute_portfolio_risk_report(
        market_values_by_symbol=mvs,
        bars_by_symbol=bars,
        benchmark_symbol="QQQ",
        benchmark_bars=bars["QQQ"],
        shrinkage_target="scaled_identity",
    )
    legacy_by_sym = {row["symbol"]: row for row in legacy["assets"]}
    assert legacy_by_sym["BEP"]["annualized_vol"] > 0.70

    # N=2 edge case: F_cc == S identically, so correlation shrinkage delta is cleanly 0.0.
    r_two = rng.normal(0.0, 0.02, size=(90, 2))
    assert risk_report.constant_correlation_shrinkage_delta(r_two) == 0.0
    assert risk_report.constant_correlation_shrinkage_delta(r_two[:, :1]) == 0.0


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


def test_volatility_target_sizing_equalizes_risk_and_enforces_buffer() -> None:
    assets = [
        {"symbol": "HIGHVOL", "annualized_vol": 1.00, "market_value_usd": 3_000.0},  # raw scale 0.30 -> med $1,080 -> TRIM
        {"symbol": "REFVOL", "annualized_vol": 0.30, "market_value_usd": 3_400.0},   # raw scale 1.00 -> med $3,600 -> HOLD(buf)
        {"symbol": "MIDVOL", "annualized_vol": 0.60, "market_value_usd": 500.0},     # raw scale 0.50 -> med $1,800 -> ADD
        {"symbol": "LOWVOL", "annualized_vol": 0.15, "market_value_usd": 4_500.0},   # raw 2.00 capped at 1.25 -> med $4,500, high capped at 20% ($6,000)
    ]
    res = risk_report.compute_volatility_target_sizing(
        assets=assets,
        account_budget_usd=30_000.0,
        conviction_tier_pct={"high": 0.20, "medium": 0.12, "low": 0.06},
        max_position_pct=0.20,
        ref_vol_annual=0.30,
        min_vol_scale=0.20,
        max_vol_scale=1.25,
        buffer_pct=0.10,
    )
    by_sym = {r["symbol"]: r for r in res["rows"]}
    assert math.isclose(by_sym["HIGHVOL"]["vol_scale"], 0.30, abs_tol=1e-4)
    assert math.isclose(by_sym["HIGHVOL"]["vol_target_usd"]["medium"], 1_080.0, abs_tol=0.01)
    assert by_sym["HIGHVOL"]["buffer_action"] == "TRIM"

    assert math.isclose(by_sym["REFVOL"]["vol_scale"], 1.00, abs_tol=1e-4)
    assert math.isclose(by_sym["REFVOL"]["vol_target_usd"]["medium"], 3_600.0, abs_tol=0.01)
    assert by_sym["REFVOL"]["buffer_action"] == "HOLD(buf)"

    assert math.isclose(by_sym["MIDVOL"]["vol_scale"], 0.50, abs_tol=1e-4)
    assert math.isclose(by_sym["MIDVOL"]["vol_target_usd"]["medium"], 1_800.0, abs_tol=0.01)
    assert by_sym["MIDVOL"]["buffer_action"] == "ADD"

    assert math.isclose(by_sym["LOWVOL"]["vol_scale"], 1.25, abs_tol=1e-4)
    assert math.isclose(by_sym["LOWVOL"]["vol_target_usd"]["medium"], 4_500.0, abs_tol=0.01)
    assert math.isclose(by_sym["LOWVOL"]["vol_target_usd"]["high"], 6_000.0, abs_tol=0.01)
    assert by_sym["LOWVOL"]["buffer_action"] == "HOLD(buf)"

    # 1-day 1-sigma dollar risk at medium tier equalizes across uncapped assets
    assert math.isclose(by_sym["HIGHVOL"]["daily_1sigma_vol_med_usd"], by_sym["REFVOL"]["daily_1sigma_vol_med_usd"], abs_tol=0.05)
    assert math.isclose(by_sym["MIDVOL"]["daily_1sigma_vol_med_usd"], by_sym["REFVOL"]["daily_1sigma_vol_med_usd"], abs_tol=0.05)


def test_classify_vix_term_structure_regimes() -> None:
    calm = risk_report.classify_vix_term_structure(14.0, 17.5, as_of_date="2026-12-28")
    assert calm["regime"] == "calm_contango"
    assert math.isclose(calm["vix_vix3m_ratio"], 0.80, abs_tol=1e-4)

    normal = risk_report.classify_vix_term_structure(18.0, 19.0)
    assert normal["regime"] == "normal_contango"

    stress = risk_report.classify_vix_term_structure(26.0, 25.0)
    assert stress["regime"] == "inverted_stress"

    panic = risk_report.classify_vix_term_structure(44.0, 35.0)
    assert panic["regime"] == "panic_inversion"
    assert panic["spread"] == 9.0

    with pytest.raises(ValueError):
        risk_report.classify_vix_term_structure(0.0, 20.0)


def test_cli_outputs_vol_sizing_and_vix_offline_on_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {"provider": "mock", "environment": "paper", "paper_capital_usd": 30000},
                "position_sizing": {
                    "max_position_pct_of_account": 0.20,
                    "conviction_tier_pct": {"high": 0.20, "medium": 0.12, "low": 0.06},
                },
                "universe": {"watchlist_name": "TestWL", "fallback_file": "universe.json"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "universe.json").write_text(
        json.dumps(
            {
                "watchlists": [
                    {"list_id": "local:TestWL", "display_name": "TestWL", "symbols": ["TECH_A", "UTIL"]}
                ]
            }
        ),
        encoding="utf-8",
    )
    synth = _synthetic_universe_bars()
    monkeypatch.setattr(
        TradingService,
        "get_equity_historicals",
        lambda self, symbol, start_time=None, end_time=None, interval="day": synth.get(symbol.strip().upper(), []),
    )

    rc_text = risk_report.main(
        [
            "--repo-root",
            str(tmp_path),
            "--broker",
            "mock",
            "--source",
            "watchlist",
            "--watchlist",
            "local:TestWL",
            "--capital-usd",
            "30000",
            "--ref-vol",
            "0.30",
        ]
    )
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "VIX Term Structure & Tail-Risk Monitor" in out_text
    assert "Volatility-Targeted Sizing Reference (Rob Carver)" in out_text
    assert "skipped on mock broker" in out_text
    assert "$30,000.00" in out_text

    rc_json = risk_report.main(
        [
            "--repo-root",
            str(tmp_path),
            "--broker",
            "mock",
            "--source",
            "watchlist",
            "--watchlist",
            "local:TestWL",
            "--capital-usd",
            "30000",
            "--json",
        ]
    )
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["volatility_sizing"]["account_budget_usd"] == 30000.0
    assert len(parsed["volatility_sizing"]["rows"]) == 2
    assert parsed["vix_term_structure"]["available"] is False
