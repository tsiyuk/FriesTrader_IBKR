"""Read-only portfolio correlation and risk diagnostic CLI powered by quant-trading-math (qtmath)."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from friestrader.brokers.registry import create_broker
from friestrader.config import (
    Settings,
    resolve_conviction_tier_pct,
    resolve_paper_capital_settings,
)
from friestrader.models import FriesTraderError, HistoricalBar
from friestrader.service import TradingService
from friestrader.sync_positions import load_seed_positions


class MissingQuantDependencyError(FriesTraderError):
    """Raised when the optional quant-trading-math (qtmath) package is not installed."""


def compute_volatility_target_sizing(
    assets: list[dict[str, Any]],
    account_budget_usd: float,
    conviction_tier_pct: dict[str, float] | None = None,
    max_position_pct: float = 0.20,
    ref_vol_annual: float = 0.30,
    min_vol_scale: float = 0.20,
    max_vol_scale: float = 1.25,
    buffer_pct: float = 0.10,
) -> dict[str, Any]:
    """Compute Rob Carver-style volatility-targeted position sizes alongside fixed conviction tiers."""
    if account_budget_usd <= 0:
        raise ValueError(f"account_budget_usd must be > 0, got {account_budget_usd}")
    if ref_vol_annual <= 0:
        raise ValueError(f"ref_vol_annual must be > 0, got {ref_vol_annual}")
    if not 0.0 < max_position_pct <= 1.0:
        raise ValueError(f"max_position_pct must be in (0, 1], got {max_position_pct}")

    tiers = {
        "high": float((conviction_tier_pct or {}).get("high", 0.20)),
        "medium": float((conviction_tier_pct or {}).get("medium", 0.12)),
        "low": float((conviction_tier_pct or {}).get("low", 0.06)),
    }
    sqrt_252 = math.sqrt(252.0)
    rows: list[dict[str, Any]] = []

    for row in assets:
        sym = str(row["symbol"])
        ann_vol = float(row["annualized_vol"])
        current_mv = float(row.get("market_value_usd", 0.0))
        raw_scale = (ref_vol_annual / ann_vol) if ann_vol > 0 else 1.0
        vol_scale = max(min_vol_scale, min(max_vol_scale, raw_scale))

        fixed_pct: dict[str, float] = {}
        fixed_usd: dict[str, float] = {}
        vol_pct: dict[str, float] = {}
        vol_usd: dict[str, float] = {}
        for tier_name in ("high", "medium", "low"):
            t_pct = tiers[tier_name]
            fixed_pct[tier_name] = round(t_pct, 6)
            fixed_usd[tier_name] = round(account_budget_usd * t_pct, 2)
            scaled_pct = min(max_position_pct, t_pct * vol_scale)
            vol_pct[tier_name] = round(scaled_pct, 6)
            vol_usd[tier_name] = round(account_budget_usd * scaled_pct, 2)

        daily_vol = ann_vol / sqrt_252
        fixed_med_usd = fixed_usd["medium"]
        vol_med_usd = vol_usd["medium"]
        daily_1sigma_fixed_med_usd = round(fixed_med_usd * daily_vol, 2)
        daily_1sigma_vol_med_usd = round(vol_med_usd * daily_vol, 2)

        diff_usd = round(vol_med_usd - current_mv, 2)
        diff_pct = (abs(diff_usd) / vol_med_usd) if vol_med_usd > 0 else 0.0
        if diff_pct <= buffer_pct:
            buffer_action = "HOLD(buf)"
        elif diff_usd > 0:
            buffer_action = "ADD"
        else:
            buffer_action = "TRIM"

        rows.append(
            {
                "symbol": sym,
                "market_value_usd": round(current_mv, 2),
                "annualized_vol": round(ann_vol, 6),
                "vol_scale": round(vol_scale, 4),
                "raw_vol_scale": round(raw_scale, 4),
                "fixed_pct": fixed_pct,
                "fixed_usd": fixed_usd,
                "vol_target_pct": vol_pct,
                "vol_target_usd": vol_usd,
                "daily_1sigma_fixed_med_usd": daily_1sigma_fixed_med_usd,
                "daily_1sigma_vol_med_usd": daily_1sigma_vol_med_usd,
                "diff_vs_current_usd": diff_usd,
                "diff_vs_target_pct": round(diff_pct, 4),
                "buffer_action": buffer_action,
            }
        )

    return {
        "account_budget_usd": round(float(account_budget_usd), 2),
        "ref_vol_annual": round(float(ref_vol_annual), 6),
        "max_position_pct": round(float(max_position_pct), 6),
        "min_vol_scale": round(float(min_vol_scale), 4),
        "max_vol_scale": round(float(max_vol_scale), 4),
        "buffer_pct": round(float(buffer_pct), 4),
        "conviction_tier_pct": tiers,
        "rows": rows,
    }


def classify_vix_term_structure(
    vix: float,
    vix3m: float,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Classify VIX / VIX3M term structure into tail-risk regimes."""
    if not math.isfinite(vix) or vix <= 0:
        raise ValueError(f"vix must be positive, got {vix}")
    if not math.isfinite(vix3m) or vix3m <= 0:
        raise ValueError(f"vix3m must be positive, got {vix3m}")

    ratio = round(vix / vix3m, 4)
    if ratio < 0.90:
        regime = "calm_contango"
        summary = "Calm contango (<0.90): normal risk-on; tail hedges relatively cheap"
    elif ratio < 1.00:
        regime = "normal_contango"
        summary = "Normal contango (0.90-1.00): watchful"
    elif ratio < 1.10:
        regime = "inverted_stress"
        summary = "Inverted backwardation (1.00-1.10): elevated near-term market stress"
    else:
        regime = "panic_inversion"
        summary = "Panic backwardation (>=1.10): acute tail-risk / hedge-monetization zone"

    return {
        "available": True,
        "as_of_date": as_of_date,
        "vix": round(float(vix), 2),
        "vix3m": round(float(vix3m), 2),
        "vix_vix3m_ratio": ratio,
        "spread": round(float(vix - vix3m), 2),
        "regime": regime,
        "summary": summary,
    }


def fetch_vix_term_structure() -> dict[str, Any]:
    """Best-effort read-only fetch of ^VIX and ^VIX3M via yfinance (never raises)."""
    try:
        import yfinance as yf  # type: ignore[import-not-found]

        vix_hist = yf.Ticker("^VIX").history(period="10d")
        vix3m_hist = yf.Ticker("^VIX3M").history(period="10d")
        if vix_hist is None or vix_hist.empty or vix3m_hist is None or vix3m_hist.empty:
            return {"available": False, "note": "VIX term structure unavailable (empty ^VIX/^VIX3M history)"}

        vix_map = {str(idx)[:10]: float(val) for idx, val in vix_hist["Close"].dropna().items() if float(val) > 0}
        vix3m_map = {str(idx)[:10]: float(val) for idx, val in vix3m_hist["Close"].dropna().items() if float(val) > 0}
        if not vix_map or not vix3m_map:
            return {"available": False, "note": "VIX term structure unavailable (no positive close prices)"}

        common = sorted(set(vix_map.keys()) & set(vix3m_map.keys()))
        if common:
            as_of = common[-1]
            return classify_vix_term_structure(vix_map[as_of], vix3m_map[as_of], as_of_date=as_of)

        vix_date = sorted(vix_map.keys())[-1]
        vix3m_date = sorted(vix3m_map.keys())[-1]
        return classify_vix_term_structure(vix_map[vix_date], vix3m_map[vix3m_date], as_of_date=vix_date)
    except Exception as exc:
        return {"available": False, "note": f"VIX term structure unavailable ({exc})"}


def _load_qtmath() -> dict[str, Any]:
    """Lazily import numpy and quant-trading-math functions so core installs stay lightweight."""
    try:
        import numpy as np  # type: ignore[import-not-found]
        from qtmath.level03_linear_algebra import (  # type: ignore[import-not-found]
            constant_correlation_target,
            covariance_matrix,
            ledoit_wolf_covariance,
            pca_components,
            pca_explained_variance,
            portfolio_variance,
            portfolio_volatility,
            shrink_covariance,
        )
        from qtmath.level05_time_series import (  # type: ignore[import-not-found]
            annualize_vol,
            simple_returns,
        )
        from qtmath.level08_portfolio_risk import (  # type: ignore[import-not-found]
            alpha,
            annualize_sharpe,
            beta,
            max_drawdown,
            parametric_es,
            parametric_var,
            sharpe_ratio,
        )
    except ImportError as exc:
        raise MissingQuantDependencyError(
            "Optional package 'quant-trading-math' (qtmath) is not installed. "
            "Install with: pip install -e '.[quant]' "
            "(or pip install git+https://github.com/51bodila/quant-trading-math.git)"
        ) from exc

    return {
        "np": np,
        "constant_correlation_target": constant_correlation_target,
        "covariance_matrix": covariance_matrix,
        "ledoit_wolf_covariance": ledoit_wolf_covariance,
        "pca_components": pca_components,
        "pca_explained_variance": pca_explained_variance,
        "portfolio_variance": portfolio_variance,
        "portfolio_volatility": portfolio_volatility,
        "shrink_covariance": shrink_covariance,
        "annualize_vol": annualize_vol,
        "simple_returns": simple_returns,
        "alpha": alpha,
        "annualize_sharpe": annualize_sharpe,
        "beta": beta,
        "max_drawdown": max_drawdown,
        "parametric_es": parametric_es,
        "parametric_var": parametric_var,
        "sharpe_ratio": sharpe_ratio,
    }


def _bars_to_close_map(bars: list[HistoricalBar]) -> dict[str, float]:
    """Convert historical bars to {YYYY-MM-DD: close_price}, skipping interpolated/invalid rows."""
    by_date: dict[str, float] = {}
    for bar in sorted(bars, key=lambda b: b.begins_at):
        if bar.interpolated:
            continue
        close_px = float(bar.close_price)
        if not math.isfinite(close_px) or close_px <= 0:
            continue
        day = str(bar.begins_at)[:10]
        if day:
            by_date[day] = close_px
    return by_date


def align_price_series(
    bars_by_symbol: dict[str, list[HistoricalBar]],
    ordered_symbols: list[str],
    min_return_obs: int = 30,
) -> tuple[list[str], list[str], dict[str, list[float]], list[dict[str, Any]]]:
    """Align non-interpolated close series on common dates, dropping short-history or flat symbols."""
    min_bars = max(2, int(min_return_obs) + 1)
    close_maps: dict[str, dict[str, float]] = {}
    remaining: list[str] = []
    excluded: list[dict[str, Any]] = []

    for sym in ordered_symbols:
        cmap = _bars_to_close_map(bars_by_symbol.get(sym, []))
        count = len(cmap)
        if count < min_bars:
            excluded.append(
                {
                    "symbol": sym,
                    "bars": count,
                    "reason": f"insufficient history ({count} bars < {min_bars} required)",
                }
            )
            continue
        close_maps[sym] = cmap
        remaining.append(sym)

    def _common(syms: list[str]) -> list[str]:
        if not syms:
            return []
        shared = set(close_maps[syms[0]].keys())
        for s in syms[1:]:
            shared.intersection_update(close_maps[s].keys())
        return sorted(shared)

    common_dates = _common(remaining)
    while len(remaining) >= 2 and len(common_dates) < min_bars:
        worst_sym = max(remaining, key=lambda s: min(close_maps[s].keys()))
        remaining.remove(worst_sym)
        excluded.append(
            {
                "symbol": worst_sym,
                "bars": len(close_maps[worst_sym]),
                "reason": "short overlap window with remaining holdings",
            }
        )
        common_dates = _common(remaining)

    if remaining and len(common_dates) < min_bars:
        for sym in list(remaining):
            excluded.append(
                {
                    "symbol": sym,
                    "bars": len(close_maps[sym]),
                    "reason": f"insufficient overlapping history ({len(common_dates)} bars < {min_bars} required)",
                }
            )
        remaining = []
        common_dates = []

    # Drop symbols with zero return variance across the aligned window.
    final_symbols: list[str] = []
    for sym in remaining:
        prices = [close_maps[sym][d] for d in common_dates]
        rets = [(prices[i] / prices[i - 1]) - 1.0 for i in range(1, len(prices))]
        if len(rets) < 2 or statistics.pstdev(rets) == 0.0:
            excluded.append(
                {
                    "symbol": sym,
                    "bars": len(prices),
                    "reason": "zero return variance in lookback window",
                }
            )
            continue
        final_symbols.append(sym)

    if len(final_symbols) != len(remaining):
        common_dates = _common(final_symbols)

    aligned_prices = {sym: [close_maps[sym][d] for d in common_dates] for sym in final_symbols}
    return final_symbols, common_dates, aligned_prices, excluded


def constant_correlation_shrinkage_delta(returns: Any) -> float:
    """Scale-invariant Schafer & Strimmer (2005) analytic correlation shrinkage toward constant correlation."""
    import numpy as np  # type: ignore[import-not-found]

    r = np.asarray(returns, dtype=float)
    if r.ndim != 2 or r.shape[0] < 2 or r.shape[1] < 2:
        return 0.0
    t, n = r.shape
    x = r - np.mean(r, axis=0)
    sd = np.sqrt(np.sum(x ** 2, axis=0) / (t - 1))
    if np.any(sd <= 0.0):
        return 0.0
    z = x / sd
    c = np.clip((z.T @ z) / (t - 1), -1.0, 1.0)
    np.fill_diagonal(c, 1.0)

    w_bar = (z.T @ z) / t
    z2 = z ** 2
    sq_diff = np.maximum(0.0, (z2.T @ z2) - t * (w_bar ** 2))
    var_c = (t / ((t - 1) ** 3)) * sq_diff
    np.fill_diagonal(var_c, 0.0)

    rbar = (float(np.sum(c)) - n) / (n * (n - 1))
    target = np.full((n, n), rbar, dtype=float)
    np.fill_diagonal(target, 1.0)
    denom = float(np.sum((c - target) ** 2))
    if denom <= 1e-18:
        return 0.0
    return float(np.clip(float(np.sum(var_c)) / denom, 0.0, 1.0))


def compute_portfolio_risk_report(
    market_values_by_symbol: dict[str, float],
    bars_by_symbol: dict[str, list[HistoricalBar]],
    benchmark_symbol: str = "QQQM",
    benchmark_bars: list[HistoricalBar] | None = None,
    confidence: float = 0.95,
    rf_annual: float = 0.04,
    min_return_obs: int = 30,
    daily_loss_limit_pct: float | None = None,
    source_label: str = "custom",
    pre_excluded_symbols: list[dict[str, Any]] | None = None,
    account_budget_usd: float | None = None,
    conviction_tier_pct: dict[str, float] | None = None,
    max_position_pct: float = 0.20,
    ref_vol_annual: float = 0.30,
    buffer_pct: float = 0.10,
    vix_term_structure: dict[str, Any] | None = None,
    shrinkage_target: str = "constant_correlation",
) -> dict[str, Any]:
    """Compute portfolio correlation, shrunk covariance, PCA, VaR/ES, and beta/alpha via qtmath."""
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")
    norm_shrink_target = shrinkage_target.strip().lower()
    if norm_shrink_target not in {"constant_correlation", "scaled_identity"}:
        raise ValueError(
            f"shrinkage_target must be 'constant_correlation' or 'scaled_identity', got {shrinkage_target!r}"
        )

    qm = _load_qtmath()
    np = qm["np"]

    clean_mvs = {
        sym.strip().upper(): float(val)
        for sym, val in market_values_by_symbol.items()
        if sym and float(val) > 0
    }
    ordered_symbols = list(clean_mvs.keys())
    total_input_notional = sum(clean_mvs.values())

    included_symbols, common_dates, aligned_prices, excluded = align_price_series(
        bars_by_symbol=bars_by_symbol,
        ordered_symbols=ordered_symbols,
        min_return_obs=min_return_obs,
    )
    all_excluded = list(pre_excluded_symbols or []) + excluded

    if not included_symbols:
        raise ValueError(
            f"No symbols had enough aligned price history (>= {min_return_obs + 1} bars) "
            f"to compute portfolio risk metrics."
        )

    included_notional = sum(clean_mvs[sym] for sym in included_symbols)
    weights = np.array([clean_mvs[sym] / included_notional for sym in included_symbols], dtype=float)
    n_assets = len(included_symbols)

    ret_cols = [qm["simple_returns"](aligned_prices[sym]) for sym in included_symbols]
    ret_matrix = np.column_stack(ret_cols)
    n_obs = int(ret_matrix.shape[0])
    return_dates = common_dates[1:]

    if n_assets >= 2:
        sigma_sample = qm["covariance_matrix"](ret_matrix, ddof=1)
        if norm_shrink_target == "constant_correlation":
            lw_delta = constant_correlation_shrinkage_delta(ret_matrix)
            f_target = qm["constant_correlation_target"](sigma_sample)
            sigma_lw = qm["shrink_covariance"](sigma_sample, f_target, lw_delta)
        else:
            sigma_lw, lw_delta = qm["ledoit_wolf_covariance"](ret_matrix)

        std_lw = np.sqrt(np.clip(np.diag(sigma_lw), 0.0, None))
        denom_lw = np.outer(std_lw, std_lw)
        with np.errstate(divide="ignore", invalid="ignore"):
            corr_lw = np.where(denom_lw > 0.0, sigma_lw / denom_lw, 0.0)
        corr_lw = np.clip(corr_lw, -1.0, 1.0)
        np.fill_diagonal(corr_lw, 1.0)

        std_sample = np.sqrt(np.clip(np.diag(sigma_sample), 0.0, None))
        denom_sample = np.outer(std_sample, std_sample)
        with np.errstate(divide="ignore", invalid="ignore"):
            corr_sample = np.where(denom_sample > 0.0, sigma_sample / denom_sample, 0.0)
        corr_sample = np.clip(corr_sample, -1.0, 1.0)
        np.fill_diagonal(corr_sample, 1.0)

        port_daily_var = float(qm["portfolio_variance"](weights, sigma_lw))
        port_daily_vol = float(qm["portfolio_volatility"](weights, sigma_lw))

        k_pca = min(3, n_assets)
        cov_pca_shares_arr, cov_pca_loadings = qm["pca_components"](sigma_lw, k=k_pca)
        cov_pca_all = qm["pca_explained_variance"](sigma_lw)
        corr_pca_shares_arr = qm["pca_explained_variance"](corr_lw)

        cov_pca_shares = [round(float(x), 6) for x in cov_pca_shares_arr]
        corr_pca_shares = [round(float(x), 6) for x in corr_pca_shares_arr[:k_pca]]
        sum_sq_corr_shares = float(sum(float(x) ** 2 for x in corr_pca_shares_arr))
        effective_independent_bets = (1.0 / sum_sq_corr_shares) if sum_sq_corr_shares > 0.0 else float(n_assets)

        pc1_loadings_raw = cov_pca_loadings[:, 0]
        pc1_loadings = sorted(
            [
                {"symbol": included_symbols[i], "loading": round(float(pc1_loadings_raw[i]), 6)}
                for i in range(n_assets)
            ],
            key=lambda item: abs(item["loading"]),
            reverse=True,
        )

        pairs: list[dict[str, Any]] = []
        for i in range(n_assets):
            for j in range(i + 1, n_assets):
                pairs.append(
                    {
                        "pair": [included_symbols[i], included_symbols[j]],
                        "correlation": round(float(corr_sample[i, j]), 6),
                        "shrunk_correlation": round(float(corr_lw[i, j]), 6),
                    }
                )
        pairs.sort(key=lambda item: item["correlation"], reverse=True)
        top_correlated_pairs = pairs[:5]
        avg_pairwise_corr = float(sum(p["correlation"] for p in pairs) / len(pairs)) if pairs else None

        marginal = sigma_lw @ weights
        if port_daily_var > 0.0:
            rc_pct = [float((weights[i] * marginal[i]) / port_daily_var) for i in range(n_assets)]
        else:
            rc_pct = [float(weights[i]) for i in range(n_assets)]
        cov_pc1_full = float(cov_pca_all[0])
        corr_pc1_full = float(corr_pca_shares_arr[0])
    else:
        only_var = float(np.var(ret_matrix[:, 0], ddof=1))
        sigma_lw = np.array([[only_var]], dtype=float)
        lw_delta = 0.0
        port_daily_var = only_var
        port_daily_vol = math.sqrt(max(only_var, 0.0))
        cov_pca_shares = [1.0]
        corr_pca_shares = [1.0]
        cov_pc1_full = 1.0
        corr_pc1_full = 1.0
        effective_independent_bets = 1.0
        pc1_loadings = [{"symbol": included_symbols[0], "loading": 1.0}]
        top_correlated_pairs = []
        avg_pairwise_corr = None
        rc_pct = [1.0]

    port_ann_vol = float(qm["annualize_vol"](port_daily_vol, periods=252))
    standalone_daily_vols = [math.sqrt(max(float(sigma_lw[i, i]), 0.0)) for i in range(n_assets)]
    weighted_standalone_vol = float(sum(float(weights[i]) * standalone_daily_vols[i] for i in range(n_assets)))
    diversification_ratio = (weighted_standalone_vol / port_daily_vol) if port_daily_vol > 0.0 else 1.0

    var_usd = float(qm["parametric_var"](port_daily_vol, included_notional, confidence=confidence))
    es_usd = float(qm["parametric_es"](port_daily_vol, included_notional, confidence=confidence))
    var_pct = (var_usd / included_notional) if included_notional > 0.0 else 0.0
    es_pct = (es_usd / included_notional) if included_notional > 0.0 else 0.0

    port_returns = ret_matrix @ weights
    equity_curve = np.concatenate([[1.0], np.cumprod(1.0 + port_returns)])
    mdd = float(qm["max_drawdown"](equity_curve))
    port_ann_return = float(np.mean(port_returns) * 252.0)

    port_std_sample = float(np.std(port_returns, ddof=1)) if n_obs >= 2 else 0.0
    if port_std_sample > 0.0:
        sr_daily = float(qm["sharpe_ratio"](port_returns, rf=rf_annual / 252.0))
        sr_annual = float(qm["annualize_sharpe"](sr_daily, periods_per_year=252))
    else:
        sr_daily = None
        sr_annual = None

    # Benchmark alignment for Beta & CAPM Alpha
    bench_sym = benchmark_symbol.strip().upper()
    raw_bench = benchmark_bars if benchmark_bars is not None else bars_by_symbol.get(bench_sym)
    port_beta: float | None = None
    port_capm_alpha: float | None = None
    bench_ann_return: float | None = None
    bench_ann_vol: float | None = None
    bench_note: str | None = None
    asset_betas: dict[str, float | None] = {sym: None for sym in included_symbols}

    if raw_bench:
        bench_map = _bars_to_close_map(raw_bench)
        bench_overlap_dates = [d for d in common_dates if d in bench_map]
        if len(bench_overlap_dates) >= 3:
            bench_prices = [bench_map[d] for d in bench_overlap_dates]
            bench_rets = qm["simple_returns"](bench_prices)
            bench_ret_dates = bench_overlap_dates[1:]

            port_ret_by_date = {d: float(r) for d, r in zip(return_dates, port_returns, strict=True)}
            bench_ret_by_date = {d: float(r) for d, r in zip(bench_ret_dates, bench_rets, strict=True)}
            aligned_ret_dates = [d for d in return_dates if d in bench_ret_by_date]

            if len(aligned_ret_dates) >= 2:
                aligned_bench = np.array([bench_ret_by_date[d] for d in aligned_ret_dates], dtype=float)
                if float(np.var(aligned_bench, ddof=1)) > 0.0:
                    aligned_port = np.array([port_ret_by_date[d] for d in aligned_ret_dates], dtype=float)
                    port_beta = float(qm["beta"](aligned_port, aligned_bench))
                    bench_ann_return = float(np.mean(aligned_bench) * 252.0)
                    bench_ann_vol = float(qm["annualize_vol"](float(np.std(aligned_bench, ddof=1)), periods=252))
                    aligned_port_ann_ret = float(np.mean(aligned_port) * 252.0)
                    port_capm_alpha = float(
                        qm["alpha"](
                            aligned_port_ann_ret,
                            port_beta,
                            rf=rf_annual,
                            market_return=bench_ann_return,
                        )
                    )
                    for i, sym in enumerate(included_symbols):
                        asset_ret_map = {d: float(r) for d, r in zip(return_dates, ret_matrix[:, i], strict=True)}
                        aligned_asset = np.array([asset_ret_map[d] for d in aligned_ret_dates], dtype=float)
                        asset_betas[sym] = round(float(qm["beta"](aligned_asset, aligned_bench)), 6)
                else:
                    bench_note = f"benchmark {bench_sym} has zero return variance"
            else:
                bench_note = f"insufficient overlapping return dates with {bench_sym}"
        else:
            bench_note = f"insufficient benchmark history for {bench_sym}"
    else:
        bench_note = f"no historical bars available for benchmark {bench_sym}"

    assets: list[dict[str, Any]] = []
    for i, sym in enumerate(included_symbols):
        asset_ann_vol = float(qm["annualize_vol"](standalone_daily_vols[i], periods=252))
        assets.append(
            {
                "symbol": sym,
                "market_value_usd": round(clean_mvs[sym], 2),
                "weight": round(float(weights[i]), 6),
                "risk_contribution_pct": round(float(rc_pct[i]), 6),
                "daily_vol": round(standalone_daily_vols[i], 6),
                "annualized_vol": round(asset_ann_vol, 6),
                "beta_vs_benchmark": asset_betas[sym],
            }
        )
    assets.sort(key=lambda row: row["risk_contribution_pct"], reverse=True)

    eff_budget = float(account_budget_usd) if (account_budget_usd is not None and account_budget_usd > 0) else float(included_notional)
    volatility_sizing = compute_volatility_target_sizing(
        assets=assets,
        account_budget_usd=eff_budget,
        conviction_tier_pct=conviction_tier_pct,
        max_position_pct=max_position_pct,
        ref_vol_annual=ref_vol_annual,
        buffer_pct=buffer_pct,
    )

    return {
        "metadata": {
            "source": source_label,
            "benchmark": bench_sym,
            "confidence": confidence,
            "rf_annual": rf_annual,
            "window_start": common_dates[0],
            "window_end": common_dates[-1],
            "return_observations": n_obs,
            "included_count": n_assets,
            "excluded_count": len(all_excluded),
            "included_notional_usd": round(included_notional, 2),
            "total_input_notional_usd": round(total_input_notional, 2),
        },
        "portfolio_summary": {
            "daily_vol": round(port_daily_vol, 6),
            "annualized_vol": round(port_ann_vol, 6),
            "annualized_return": round(port_ann_return, 6),
            "sharpe_daily": round(sr_daily, 6) if sr_daily is not None else None,
            "sharpe_annual": round(sr_annual, 6) if sr_annual is not None else None,
            "max_drawdown": round(mdd, 6),
            "ledoit_wolf_shrinkage_delta": round(float(lw_delta), 6),
            "shrinkage_target": norm_shrink_target,
            "diversification_ratio": round(diversification_ratio, 6),
            "avg_pairwise_correlation": round(avg_pairwise_corr, 6) if avg_pairwise_corr is not None else None,
        },
        "pca_concentration": {
            "cov_pc1_share": round(cov_pc1_full, 6),
            "cov_top_shares": cov_pca_shares,
            "corr_pc1_share": round(corr_pc1_full, 6),
            "corr_top_shares": corr_pca_shares,
            "effective_independent_bets": round(effective_independent_bets, 4),
            "top_pc1_loadings": pc1_loadings[:5],
        },
        "var_and_es": {
            "confidence": confidence,
            "var_1d_usd": round(var_usd, 2),
            "var_1d_pct": round(var_pct, 6),
            "es_1d_usd": round(es_usd, 2),
            "es_1d_pct": round(es_pct, 6),
            "daily_loss_limit_pct": daily_loss_limit_pct,
            "var_exceeds_daily_loss_limit": (var_pct > daily_loss_limit_pct) if daily_loss_limit_pct is not None else None,
            "es_exceeds_daily_loss_limit": (es_pct > daily_loss_limit_pct) if daily_loss_limit_pct is not None else None,
        },
        "benchmark": {
            "symbol": bench_sym,
            "beta": round(port_beta, 6) if port_beta is not None else None,
            "capm_alpha_annual": round(port_capm_alpha, 6) if port_capm_alpha is not None else None,
            "benchmark_annualized_return": round(bench_ann_return, 6) if bench_ann_return is not None else None,
            "benchmark_annualized_vol": round(bench_ann_vol, 6) if bench_ann_vol is not None else None,
            "note": bench_note,
        },
        "top_correlated_pairs": top_correlated_pairs,
        "assets": assets,
        "volatility_sizing": volatility_sizing,
        "vix_term_structure": vix_term_structure,
        "excluded_symbols": all_excluded,
    }


def _fetch_bars_for_symbols(
    service: TradingService,
    symbols: list[str],
    lookback_days: int,
) -> tuple[dict[str, list[HistoricalBar]], list[dict[str, Any]]]:
    end_d = date.today().isoformat()
    start_d = (date.today() - timedelta(days=max(30, int(lookback_days)))).isoformat()
    bars_by_sym: dict[str, list[HistoricalBar]] = {}
    fetch_errors: list[dict[str, Any]] = []

    seen: set[str] = set()
    for raw in symbols:
        sym = raw.strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        try:
            bars_by_sym[sym] = service.get_equity_historicals(sym, start_time=start_d, end_time=end_d, interval="day")
        except FriesTraderError as exc:
            fetch_errors.append({"symbol": sym, "bars": 0, "reason": f"history fetch failed: {exc}"})
            bars_by_sym[sym] = []
    return bars_by_sym, fetch_errors


def _fetch_watchlist_symbols(service: TradingService, watchlist_name: str) -> list[str]:
    target = watchlist_name.strip()
    watchlists = service.get_watchlists()
    matched = next(
        (w for w in watchlists if w.list_id == target or w.display_name.lower() == target.lower()),
        None,
    )
    list_id = matched.list_id if matched is not None else target
    items = service.get_watchlist_items(list_id)
    syms: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = item.symbol.strip().upper()
        if s and s not in seen:
            seen.add(s)
            syms.append(s)
    return syms


def resolve_portfolio_inputs(
    service: TradingService,
    settings: Settings,
    source: str = "auto",
    watchlist_name: str | None = None,
    symbols_arg: str | None = None,
    seed_file: Path | None = None,
    benchmark_symbol: str = "QQQM",
    notional: float = 100_000.0,
    lookback_days: int = 180,
) -> tuple[dict[str, float], dict[str, list[HistoricalBar]], list[HistoricalBar], str, list[dict[str, Any]]]:
    """Resolve portfolio weights and fetch deduplicated daily historical bars (zero orders)."""
    if notional <= 0:
        raise ValueError(f"--notional must be positive, got {notional}")

    norm_source = source.strip().lower()
    bench_sym = benchmark_symbol.strip().upper()
    resolved_seed = seed_file if seed_file is not None else (settings.repo_root / "paper_seed_positions.json")
    default_wl = str(settings.risk_rules.get("universe", {}).get("watchlist_name") or "FriesTrader")

    def _equal_weights(syms: list[str]) -> dict[str, float]:
        per_sym = float(notional) / len(syms)
        return {s: per_sym for s in syms}

    def _load_seed_payload(label: str) -> tuple[dict[str, float], dict[str, list[HistoricalBar]], list[HistoricalBar], str, list[dict[str, Any]]]:
        if not resolved_seed.is_file():
            raise ValueError(f"Seed positions file not found: {resolved_seed}")
        seed_rows, _excluded_shorts = load_seed_positions(resolved_seed)
        if not seed_rows:
            raise ValueError(f"Seed positions file is empty: {resolved_seed}")
        syms = [row["symbol"] for row in seed_rows]
        bars_map, fetch_errs = _fetch_bars_for_symbols(service, [*syms, bench_sym], lookback_days)
        mvs: dict[str, float] = {}
        for row in seed_rows:
            sym = row["symbol"]
            qty = float(row["quantity"])
            valid_map = _bars_to_close_map(bars_map.get(sym, []))
            if valid_map:
                last_close = valid_map[max(valid_map.keys())]
            else:
                last_close = float(row.get("ibkr_last_price") or row.get("ibkr_avg_price") or 0.0)
            if last_close > 0:
                mvs[sym] = qty * last_close
        pre_errs = [e for e in fetch_errs if e["symbol"] != bench_sym]
        return mvs, bars_map, bars_map.get(bench_sym, []), label, pre_errs

    if symbols_arg and norm_source in {"auto", "symbols"}:
        syms = []
        for part in symbols_arg.split(","):
            s = part.strip().upper()
            if s and s not in syms:
                syms.append(s)
        if not syms:
            raise ValueError("--symbols was provided but contained no valid ticker symbols.")
        bars_map, fetch_errs = _fetch_bars_for_symbols(service, [*syms, bench_sym], lookback_days)
        pre_errs = [e for e in fetch_errs if e["symbol"] != bench_sym]
        return _equal_weights(syms), bars_map, bars_map.get(bench_sym, []), f"symbols (equal-weight ${notional:,.0f})", pre_errs

    if watchlist_name and norm_source in {"auto", "watchlist"}:
        syms = _fetch_watchlist_symbols(service, watchlist_name)
        if not syms:
            raise ValueError(f"Watchlist {watchlist_name!r} returned no symbols.")
        bars_map, fetch_errs = _fetch_bars_for_symbols(service, [*syms, bench_sym], lookback_days)
        pre_errs = [e for e in fetch_errs if e["symbol"] != bench_sym]
        return _equal_weights(syms), bars_map, bars_map.get(bench_sym, []), f"watchlist:{watchlist_name} (equal-weight ${notional:,.0f})", pre_errs

    if norm_source == "symbols":
        raise ValueError("--source symbols requires --symbols SYM1,SYM2,...")

    if norm_source == "watchlist":
        wl = watchlist_name or default_wl
        syms = _fetch_watchlist_symbols(service, wl)
        if not syms:
            raise ValueError(f"Watchlist {wl!r} returned no symbols.")
        bars_map, fetch_errs = _fetch_bars_for_symbols(service, [*syms, bench_sym], lookback_days)
        pre_errs = [e for e in fetch_errs if e["symbol"] != bench_sym]
        return _equal_weights(syms), bars_map, bars_map.get(bench_sym, []), f"watchlist:{wl} (equal-weight ${notional:,.0f})", pre_errs

    if norm_source == "seed":
        return _load_seed_payload(f"seed:{resolved_seed.name}")

    if norm_source == "positions":
        positions = service.get_equity_positions()
        if not positions:
            raise ValueError(
                "Broker returned 0 open positions. Try --source seed (paper_seed_positions.json) "
                "or --source watchlist."
            )
        mvs: dict[str, float] = {}
        for pos in positions:
            mv = pos.market_value
            if mv is None or mv <= 0:
                px = pos.current_price if (pos.current_price and pos.current_price > 0) else pos.average_buy_price
                mv = pos.quantity * px
            if mv > 0:
                mvs[pos.symbol.strip().upper()] = float(mv)
        if not mvs:
            raise ValueError("Open positions had no positive market value.")
        bars_map, fetch_errs = _fetch_bars_for_symbols(service, [*mvs.keys(), bench_sym], lookback_days)
        pre_errs = [e for e in fetch_errs if e["symbol"] != bench_sym]
        return mvs, bars_map, bars_map.get(bench_sym, []), "positions (live broker)", pre_errs

    # norm_source == "auto": live positions -> seed file -> default watchlist
    try:
        positions = service.get_equity_positions()
    except FriesTraderError:
        positions = []
    if positions:
        mvs = {}
        for pos in positions:
            mv = pos.market_value
            if mv is None or mv <= 0:
                px = pos.current_price if (pos.current_price and pos.current_price > 0) else pos.average_buy_price
                mv = pos.quantity * px
            if mv > 0:
                mvs[pos.symbol.strip().upper()] = float(mv)
        if mvs:
            bars_map, fetch_errs = _fetch_bars_for_symbols(service, [*mvs.keys(), bench_sym], lookback_days)
            pre_errs = [e for e in fetch_errs if e["symbol"] != bench_sym]
            return mvs, bars_map, bars_map.get(bench_sym, []), "positions (live broker)", pre_errs

    if resolved_seed.is_file():
        return _load_seed_payload("seed (broker has 0 open positions)")

    syms = _fetch_watchlist_symbols(service, default_wl)
    if not syms:
        raise ValueError(f"Default watchlist {default_wl!r} returned no symbols.")
    bars_map, fetch_errs = _fetch_bars_for_symbols(service, [*syms, bench_sym], lookback_days)
    pre_errs = [e for e in fetch_errs if e["symbol"] != bench_sym]
    return _equal_weights(syms), bars_map, bars_map.get(bench_sym, []), f"watchlist:{default_wl} (equal-weight ${notional:,.0f})", pre_errs


def format_risk_report(report: dict[str, Any]) -> str:
    """Format a portfolio risk report dictionary into scannable plain-text tables."""
    meta = report["metadata"]
    summary = report["portfolio_summary"]
    pca = report["pca_concentration"]
    var_es = report["var_and_es"]
    bench = report["benchmark"]
    pairs = report["top_correlated_pairs"]
    assets = report["assets"]
    excluded = report["excluded_symbols"]

    def _pct(val: float | None, digits: int = 2) -> str:
        if val is None:
            return "n/a"
        return f"{val * 100:.{digits}f}%"

    def _num(val: float | None, digits: int = 2) -> str:
        if val is None:
            return "n/a"
        return f"{val:.{digits}f}"

    lines = [
        "=== FriesTrader Read-Only Portfolio Correlation & Risk Check (qtmath) ===",
        f"Source:        {meta['source']}",
        f"Broker / Env:  {meta.get('broker', 'n/a')} / {meta.get('environment', 'n/a')} (read_only=True, 0 orders)",
        f"Window:        {meta['window_start']} -> {meta['window_end']} ({meta['return_observations']} daily returns)",
        f"Assets:        {meta['included_count']} included, {meta['excluded_count']} excluded",
        f"Notional:      ${meta['included_notional_usd']:,.2f}"
        + (
            f" (of ${meta['total_input_notional_usd']:,.2f} input)"
            if meta["excluded_count"] > 0 and meta["total_input_notional_usd"] != meta["included_notional_usd"]
            else ""
        ),
        "",
        "--- Portfolio Risk Summary ---",
        f"Daily / Annualized Vol:      {_pct(summary['daily_vol'])} / {_pct(summary['annualized_vol'])}",
        f"Ledoit-Wolf Shrinkage delta: {_num(summary['ledoit_wolf_shrinkage_delta'], 4)} "
        f"({'constant-corr, variances preserved' if summary.get('shrinkage_target') == 'constant_correlation' else 'scaled-identity'})",
        f"Diversification Ratio:       {_num(summary['diversification_ratio'], 2)}x",
        f"Avg Pairwise Correlation:    {_num(summary['avg_pairwise_correlation'], 3)}",
        f"Max Drawdown (window):       {_pct(summary['max_drawdown'])}",
        f"Annualized Sharpe (rf={meta['rf_annual']*100:.1f}%): {_num(summary['sharpe_annual'], 2)}",
        f"Beta vs {bench['symbol']}:               {_num(bench['beta'], 2)}",
        f"CAPM Alpha vs {bench['symbol']} (ann):    {_pct(bench['capm_alpha_annual'])}",
    ]
    if bench.get("note"):
        lines.append(f"Benchmark Note:              {bench['note']}")

    conf_label = f"{var_es['confidence'] * 100:.0f}%"
    limit = var_es.get("daily_loss_limit_pct")
    limit_note = ""
    if limit is not None:
        var_flag = "EXCEEDS" if var_es["var_exceeds_daily_loss_limit"] else "within"
        es_flag = "EXCEEDS" if var_es["es_exceeds_daily_loss_limit"] else "within"
        limit_note = f"  [vs daily loss limit {_pct(limit, 1)}: VaR {var_flag}, ES {es_flag}]"

    lines.extend(
        [
            "",
            f"--- Parametric VaR & Expected Shortfall ({conf_label}, 1-day) ---",
            f"1-day VaR ({conf_label}): ${var_es['var_1d_usd']:,.2f} ({_pct(var_es['var_1d_pct'])})",
            f"1-day ES  ({conf_label}): ${var_es['es_1d_usd']:,.2f} ({_pct(var_es['es_1d_pct'])}){limit_note}",
            "",
            "--- PCA Factor Concentration ---",
            f"Covariance PCA top shares:   " + ", ".join(f"PC{i+1}={_pct(s, 1)}" for i, s in enumerate(pca["cov_top_shares"])),
            f"Correlation PCA top shares:  " + ", ".join(f"PC{i+1}={_pct(s, 1)}" for i, s in enumerate(pca["corr_top_shares"])),
            f"Effective Independent Bets:  {_num(pca['effective_independent_bets'], 2)} (of {meta['included_count']} assets)",
            "Top PC1 Loadings:            "
            + ", ".join(f"{item['symbol']}({item['loading']:+.3f})" for item in pca["top_pc1_loadings"]),
        ]
    )

    lines.append("")
    lines.append("--- Top Correlated Pairs (Sample Corr) ---")
    if pairs:
        for p in pairs:
            lines.append(
                f"  {p['pair'][0]:<6} - {p['pair'][1]:<6}  corr={p['correlation']:+.3f}  (shrunk={p['shrunk_correlation']:+.3f})"
            )
    else:
        lines.append("  (fewer than 2 assets included)")

    beta_col = f"Beta({bench['symbol']})"
    lines.extend(
        [
            "",
            "--- Per-Asset Risk Breakdown (sorted by RiskContrib desc) ---",
            f"{'Symbol':<8} {'Weight%':>9} {'RiskC%':>9} {'AnnVol%':>9} {beta_col:>12}",
            "-" * 51,
        ]
    )
    for row in assets:
        beta_str = _num(row["beta_vs_benchmark"], 2)
        lines.append(
            f"{row['symbol']:<8} {row['weight']*100:>8.2f}% {row['risk_contribution_pct']*100:>8.2f}% "
            f"{row['annualized_vol']*100:>8.2f}% {beta_str:>12}"
        )

    vix_info = report.get("vix_term_structure")
    if vix_info is not None:
        lines.append("")
        lines.append("--- VIX Term Structure & Tail-Risk Monitor ---")
        if vix_info.get("available"):
            as_of = f" ({vix_info['as_of_date']})" if vix_info.get("as_of_date") else ""
            lines.append(
                f"^VIX={vix_info['vix']:.2f}, ^VIX3M={vix_info['vix3m']:.2f}, "
                f"Ratio={vix_info['vix_vix3m_ratio']:.4f}, Spread={vix_info['spread']:+.2f}{as_of}"
            )
            lines.append(f"Regime: {vix_info['summary']}")
        else:
            lines.append(f"  {vix_info.get('note', 'VIX term structure unavailable')}")

    vol_sizing = report.get("volatility_sizing")
    if vol_sizing is not None and vol_sizing.get("rows"):
        tiers = vol_sizing["conviction_tier_pct"]
        lines.extend(
            [
                "",
                "--- Volatility-Targeted Sizing Reference (Rob Carver) ---",
                f"Budget: ${vol_sizing['account_budget_usd']:,.2f} | "
                f"RefVol: {vol_sizing['ref_vol_annual']*100:.0f}% | "
                f"ScaleClamp: [{vol_sizing['min_vol_scale']:.2f}x, {vol_sizing['max_vol_scale']:.2f}x] | "
                f"MaxPos: {vol_sizing['max_position_pct']*100:.0f}% | "
                f"Buffer: {vol_sizing['buffer_pct']*100:.0f}% | "
                f"Tiers(H/M/L): {tiers['high']*100:.1f}%/{tiers['medium']*100:.1f}%/{tiers['low']*100:.1f}%",
                f"{'Symbol':<8} {'AnnVol%':>8} {'Scale':>7} {'FixMed$':>9} {'VolMed$':>9} {'VolHi$':>9} {'1d1s(V)':>9} {'vsCurr(buf)':>12}",
                "-" * 78,
            ]
        )
        for r in vol_sizing["rows"]:
            lines.append(
                f"{r['symbol']:<8} {r['annualized_vol']*100:>7.2f}% {r['vol_scale']:>6.2f}x "
                f"${r['fixed_usd']['medium']:>8,.0f} ${r['vol_target_usd']['medium']:>8,.0f} "
                f"${r['vol_target_usd']['high']:>8,.0f} ${r['daily_1sigma_vol_med_usd']:>8,.2f} "
                f"{r['buffer_action']:>12}"
            )

    if excluded:
        lines.append("")
        lines.append("--- Excluded Symbols ---")
        for item in excluded:
            lines.append(f"  {item['symbol']:<8} {item['reason']}")

    lines.append("")
    lines.append("Risk check completed (0 orders placed).")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="friestrader-risk-check",
        description="Read-only portfolio correlation, PCA concentration, beta, VaR/ES, vol-sizing, and VIX diagnostic.",
    )
    parser.add_argument(
        "--source",
        choices=["auto", "positions", "seed", "watchlist", "symbols"],
        default="auto",
        help="Input source: auto (positions -> seed -> watchlist), positions, seed, watchlist, or symbols.",
    )
    parser.add_argument("--watchlist", default=None, help="Watchlist name/id to analyze (equal-weight).")
    parser.add_argument("--symbols", default=None, help="Comma-separated ticker list to analyze (equal-weight).")
    parser.add_argument("--seed-file", default=None, help="Override path to paper_seed_positions.json.")
    parser.add_argument("--benchmark", default="QQQM", help="Benchmark ticker for beta & CAPM alpha (default: QQQM).")
    parser.add_argument("--lookback-days", type=int, default=180, help="Calendar days of history to pull (default: 180).")
    parser.add_argument("--min-return-obs", type=int, default=30, help="Minimum aligned daily return observations (default: 30).")
    parser.add_argument("--confidence", type=float, default=0.95, help="VaR/ES confidence level in (0, 1) (default: 0.95).")
    parser.add_argument(
        "--shrink-target",
        choices=["constant_correlation", "scaled_identity"],
        default="constant_correlation",
        help="Covariance shrinkage target: constant_correlation (preserves per-asset variances, default) or scaled_identity.",
    )
    parser.add_argument("--rf-annual", type=float, default=0.04, help="Annualized risk-free rate for Sharpe/CAPM (default: 0.04).")
    parser.add_argument("--notional", type=float, default=100_000.0, help="Notional USD for equal-weight sources (default: 100000).")
    parser.add_argument("--capital-usd", type=float, default=None, help="Override account budget USD for volatility-targeted sizing reference.")
    parser.add_argument("--ref-vol", type=float, default=0.30, help="Reference annualized volatility for vol-targeting (default: 0.30).")
    parser.add_argument("--buffer-pct", type=float, default=0.10, help="Rob Carver no-trade buffer fraction (default: 0.10).")
    parser.add_argument("--with-vix", action="store_true", help="Force live ^VIX/^VIX3M fetch even on --broker mock.")
    parser.add_argument("--no-vix", action="store_true", help="Skip live ^VIX/^VIX3M term-structure fetch.")
    parser.add_argument("--broker", default=None, help="Broker provider override (e.g. moomoo, mock).")
    parser.add_argument("--repo-root", default=None, help="Path to the FriesTrader repository root.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output instead of formatted tables.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        _load_qtmath()
    except MissingQuantDependencyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    settings = Settings.load(
        repo_root=args.repo_root,
        read_only_override=True,
        broker_override=args.broker,
    )
    broker = create_broker(settings)
    service = TradingService(settings=settings, broker=broker)

    try:
        seed_path = Path(args.seed_file).expanduser().resolve() if args.seed_file else None
        mvs, bars_map, bench_bars, source_label, pre_excluded = resolve_portfolio_inputs(
            service=service,
            settings=settings,
            source=args.source,
            watchlist_name=args.watchlist,
            symbols_arg=args.symbols,
            seed_file=seed_path,
            benchmark_symbol=args.benchmark,
            notional=args.notional,
            lookback_days=args.lookback_days,
        )
        loss_limit_raw = settings.risk_rules.get("loss_limits", {}).get("daily_loss_limit_pct_of_account")
        daily_loss_limit_pct = float(loss_limit_raw) if loss_limit_raw is not None else None
        paper_cap, _init_cash = resolve_paper_capital_settings(
            settings.risk_rules,
            broker.name,
            settings.broker.environment,
        )
        account_budget_usd = args.capital_usd if args.capital_usd is not None else paper_cap
        conviction_tier_pct = resolve_conviction_tier_pct(settings.risk_rules)
        max_position_pct = float(
            settings.risk_rules.get("position_sizing", {}).get("max_position_pct_of_account", 0.20)
        )

        if args.no_vix:
            vix_info: dict[str, Any] = {"available": False, "note": "skipped (--no-vix)"}
        elif broker.name == "mock" and not args.with_vix:
            vix_info = {
                "available": False,
                "note": "skipped on mock broker (use --with-vix to fetch live ^VIX/^VIX3M)",
            }
        else:
            vix_info = fetch_vix_term_structure()

        report = compute_portfolio_risk_report(
            market_values_by_symbol=mvs,
            bars_by_symbol=bars_map,
            benchmark_symbol=args.benchmark,
            benchmark_bars=bench_bars,
            confidence=args.confidence,
            rf_annual=args.rf_annual,
            min_return_obs=args.min_return_obs,
            daily_loss_limit_pct=daily_loss_limit_pct,
            source_label=source_label,
            pre_excluded_symbols=pre_excluded,
            account_budget_usd=account_budget_usd,
            conviction_tier_pct=conviction_tier_pct,
            max_position_pct=max_position_pct,
            ref_vol_annual=args.ref_vol,
            buffer_pct=args.buffer_pct,
            vix_term_structure=vix_info,
            shrinkage_target=args.shrink_target,
        )
        report["metadata"]["broker"] = broker.name
        report["metadata"]["environment"] = settings.broker.environment
    except (FriesTraderError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        broker.close()

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_risk_report(report))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
