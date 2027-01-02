"""Read-only event study of FriesTrader's Phase A Step 2 mechanical signals.

Question answered: *when a Step 2 signal fires, what happens to the stock
over the next 5 / 10 / 20 trading days relative to QQQ?* It does **not**
optimise or change any threshold — ``risk_rules.json`` and ``scripts/*.py``
are read, never written, and no broker or order tool is touched.

Method (point-in-time, no look-ahead inside the signal math):

* Daily bars from yfinance (split/dividend adjusted). Signals on day ``t``
  use only bars up to and including ``t``:
  - ``price_up_60d`` / ``price_down_60d``: ``(close_t - close_60cal_ago) /
    close_60cal_ago`` beyond ``signal_thresholds.price_move_60d_pct``
    (Phase A treats ``abs()``; split by direction here).
  - ``volume_spike``: ``volume_t / mean(volume of the prior 30 bars)`` >=
    ``signal_thresholds.volume_spike_multiple``.
  - ``near_52w_high`` / ``near_52w_low``: distance from trailing 252-bar
    high/low <= ``signal_thresholds.pct_from_52wk_extreme``.
  - ``phase_a_candidate``: passes the mechanical Step 1 filters we can
    reproduce point-in-time (30-day avg volume, penny-stock price, 200-day
    trend) **and** at least one of the three Phase A signals fires.
* Events are signal *onsets* (false -> true) with a per-symbol, per-signal
  cooldown, so one long trend is not counted 40 times.
* Entry = next day's open (Phase A runs after the close, Phase B buys after
  the next open). Exit = close ``h`` trading days after the signal day.
  Excess return = stock return - QQQ return over the identical window.
* ``scripts/entry_gate.py`` is invoked verbatim (subprocess) per event with
  the price-gap and 20-day extension inputs Phase B would have had that
  morning. Earnings blackout, wash-sale and re-entry locks are not
  simulated (no point-in-time earnings calendar / trade history).
* Statistics use a date-clustered bootstrap (resampling signal *dates*) for
  95% confidence intervals, and are compared with an unconditional baseline
  (every symbol-day in the same pool).

Known biases (printed in every report): survivorship (today's watchlist /
Nasdaq-100 membership applied to the past), selection (the watchlist and
research inbox were picked with hindsight), no market-cap filter (no
point-in-time market cap), and multiple testing across many groups.

CLI::

    python -m friestrader.signal_study --years 2 \
        --control-file research/control_pools/nasdaq100_2026-12-21.txt
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

try:  # optional extras: pip install -e '.[data,quant]'
    import numpy as np
    import pandas as pd
except ImportError:  # pragma: no cover - exercised only without extras
    np = None  # type: ignore[assignment]
    pd = None  # type: ignore[assignment]

SIGNALS = ("price_up_60d", "price_down_60d", "volume_spike", "near_52w_high", "near_52w_low")
PHASE_A = "phase_a_candidate"
ALL_SIGNALS = SIGNALS + (PHASE_A,)
BENCHMARK = "QQQ"


# --------------------------------------------------------------------------- config


@dataclass
class StudyConfig:
    price_move_60d_pct: float = 0.10
    volume_spike_multiple: float = 2.0
    pct_from_52wk_extreme: float = 0.03
    min_avg_daily_volume: float = 500_000
    penny_stock_filter_enabled: bool = True
    penny_stock_price_threshold_usd: float = 5.0
    trend_filter_enabled: bool = True
    trend_filter_lookback_trading_days: int = 200
    entry_price_gap_max_pct: float = 0.03
    entry_extension_enabled: bool = True
    entry_extension_lookback: int = 20
    entry_extension_max_pct: float = 0.10
    hard_stop_pct: float = 0.07
    horizons: tuple[int, ...] = (5, 10, 20)
    cooldown_trading_days: int = 10
    volume_avg_window: int = 30
    extreme_window: int = 252
    bootstrap_iters: int = 1000
    seed: int = 7


def load_study_config(risk_rules: dict[str, Any], **overrides: Any) -> StudyConfig:
    st = risk_rules.get("signal_thresholds", {}) or {}
    uni = risk_rules.get("universe", {}) or {}
    gap = risk_rules.get("entry_price_gap", {}) or {}
    ext = risk_rules.get("entry_extension", {}) or {}
    sl = risk_rules.get("stop_loss", {}) or {}
    cfg = StudyConfig(
        price_move_60d_pct=float(st.get("price_move_60d_pct", 0.10)),
        volume_spike_multiple=float(st.get("volume_spike_multiple", 2.0)),
        pct_from_52wk_extreme=float(st.get("pct_from_52wk_extreme", 0.03)),
        min_avg_daily_volume=float(uni.get("min_avg_daily_volume", 500_000)),
        penny_stock_filter_enabled=bool(uni.get("penny_stock_filter_enabled", True)),
        penny_stock_price_threshold_usd=float(uni.get("penny_stock_price_threshold_usd", 5.0)),
        trend_filter_enabled=bool(uni.get("trend_filter_enabled", True)),
        trend_filter_lookback_trading_days=int(uni.get("trend_filter_lookback_trading_days", 200)),
        entry_price_gap_max_pct=float(gap.get("max_pct", 0.03)),
        entry_extension_enabled=bool(ext.get("enabled", True)),
        entry_extension_lookback=int(ext.get("lookback_trading_days", 20)),
        entry_extension_max_pct=float(ext.get("max_extension_pct", 0.10)),
        hard_stop_pct=float(sl.get("hard_stop_pct", 0.07)),
    )
    for k, v in overrides.items():
        if v is not None:
            setattr(cfg, k, v)
    return cfg


def _require_pandas() -> None:
    if pd is None or np is None:
        raise RuntimeError("signal_study needs pandas + numpy: pip install -e '.[data,quant]'")


# --------------------------------------------------------------------------- pools


def load_pools(repo_root: Path, control_file: Path | None, asof: date | None = None) -> dict[str, list[str]]:
    """Return {"watchlist": [...], "inbox": [...], "control": [...]} (control excludes core names)."""
    rules = json.loads((repo_root / "risk_rules.json").read_text(encoding="utf-8"))
    wl_name = (rules.get("universe", {}) or {}).get("watchlist_name", "FriesTrader")
    uni = json.loads((repo_root / "universe.json").read_text(encoding="utf-8"))
    watchlist: list[str] = []
    for wl in uni.get("watchlists", []):
        if wl.get("display_name") == wl_name or str(wl.get("list_id", "")).endswith(f":{wl_name}"):
            watchlist = [str(s).upper() for s in wl.get("symbols", [])]
    inbox: list[str] = []
    inbox_path = repo_root / "research_inbox.jsonl"
    today = (asof or date.today()).isoformat()
    if inbox_path.exists():
        for raw in inbox_path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if str(obj.get("status", "")).lower() != "active":
                continue
            if str(obj.get("expires_date") or "9999") < today:
                continue
            for s in obj.get("symbols") or []:
                s = str(s).upper().lstrip("$")
                if s and s not in inbox and s not in watchlist:
                    inbox.append(s)
    control: list[str] = []
    if control_file is not None:
        core = set(watchlist) | set(inbox)
        for line in control_file.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0]
            for tok in line.split():
                tok = tok.upper()
                if tok and tok not in core and tok not in control and tok != BENCHMARK:
                    control.append(tok)
    return {"watchlist": watchlist, "inbox": inbox, "control": control}


# --------------------------------------------------------------------------- data


def fetch_bars(symbols: Iterable[str], start: date, end: date) -> dict[str, Any]:
    """Download adjusted daily OHLCV per symbol via yfinance. Missing symbols are skipped."""
    _require_pandas()
    import yfinance as yf  # imported lazily: optional extra

    syms = sorted(set(symbols))
    raw = yf.download(
        syms,
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        interval="1d",
        auto_adjust=True,
        progress=False,
        group_by="ticker",
        threads=True,
    )
    out: dict[str, Any] = {}
    for s in syms:
        try:
            df = raw[s] if isinstance(raw.columns, pd.MultiIndex) else raw
        except KeyError:
            continue
        df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open", "Close"])
        if len(df) == 0:
            continue
        df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
        out[s] = df.sort_index()
    return out


# --------------------------------------------------------------------------- features & events


def compute_features(df: Any, cfg: StudyConfig) -> Any:
    """Per-day point-in-time features and boolean signals for one symbol."""
    _require_pandas()
    f = pd.DataFrame(index=df.index)
    close = df["Close"].astype(float)
    f["open"] = df["Open"].astype(float)
    f["close"] = close
    f["low"] = df["Low"].astype(float)

    idx = df.index
    targets = idx - pd.Timedelta(days=60)
    pos = idx.searchsorted(targets, side="left")
    c60 = close.to_numpy()[pos]
    have_window = idx[0] <= targets  # history actually reaches back 60 calendar days
    move = (close.to_numpy() - c60) / c60
    f["move60"] = np.where(have_window, move, np.nan)

    avg_vol = df["Volume"].astype(float).shift(1).rolling(cfg.volume_avg_window, min_periods=cfg.volume_avg_window).mean()
    f["avg_vol30"] = avg_vol
    f["vol_ratio"] = df["Volume"].astype(float) / avg_vol.replace(0, np.nan)

    min_ext = int(cfg.extreme_window * 0.8)
    hi = df["High"].astype(float).rolling(cfg.extreme_window, min_periods=min_ext).max()
    lo = df["Low"].astype(float).rolling(cfg.extreme_window, min_periods=min_ext).min()
    f["pct_from_high"] = (hi - close) / hi
    f["pct_from_low"] = (close - lo) / lo

    sma = close.rolling(cfg.trend_filter_lookback_trading_days, min_periods=cfg.trend_filter_lookback_trading_days).mean()
    f["sma_trend"] = sma
    trend_ok = (close >= sma) | sma.isna() if cfg.trend_filter_enabled else pd.Series(True, index=idx)
    liq_ok = f["avg_vol30"] >= cfg.min_avg_daily_volume
    penny_ok = close >= cfg.penny_stock_price_threshold_usd if cfg.penny_stock_filter_enabled else pd.Series(True, index=idx)
    f["passes_filters"] = (trend_ok & liq_ok & penny_ok).astype(bool)

    thr = cfg.price_move_60d_pct
    f["price_up_60d"] = (f["move60"] >= thr).fillna(False).astype(bool)
    f["price_down_60d"] = (f["move60"] <= -thr).fillna(False).astype(bool)
    f["volume_spike"] = (f["vol_ratio"] >= cfg.volume_spike_multiple).fillna(False).astype(bool)
    f["near_52w_high"] = (f["pct_from_high"] <= cfg.pct_from_52wk_extreme).fillna(False).astype(bool)
    f["near_52w_low"] = (f["pct_from_low"] <= cfg.pct_from_52wk_extreme).fillna(False).astype(bool)
    any_sig = f["price_up_60d"] | f["price_down_60d"] | f["volume_spike"] | f["near_52w_high"] | f["near_52w_low"]
    f[PHASE_A] = (any_sig & f["passes_filters"]).astype(bool)
    return f


def onset_days(flags: Any, cooldown: int) -> list[int]:
    """Integer positions where ``flags`` turns True, at least ``cooldown`` bars after the last onset."""
    arr = np.asarray(flags, dtype=bool)
    out: list[int] = []
    last = -10**9
    for i in range(len(arr)):
        if arr[i] and (i == 0 or not arr[i - 1]) and i - last >= cooldown:
            out.append(i)
            last = i
    return out


def forward_metrics(f: Any, bench: Any, i: int, horizons: Iterable[int]) -> dict[str, Any]:
    """Entry at open[i+1]; exit at close[i+h]. Benchmark aligned on the same dates."""
    res: dict[str, Any] = {}
    n = len(f)
    if i + 1 >= n:
        return res
    entry_date = f.index[i + 1]
    entry = float(f["open"].iloc[i + 1])
    b_entry = float(bench["Open"].get(entry_date, np.nan)) if bench is not None else np.nan
    for h in horizons:
        j = i + h
        if j >= n:
            res[f"ret_{h}"] = res[f"xret_{h}"] = res[f"mae_{h}"] = None
            continue
        exit_date = f.index[j]
        r = float(f["close"].iloc[j]) / entry - 1.0
        mae = float(f["low"].iloc[i + 1 : j + 1].min()) / entry - 1.0
        b_exit = float(bench["Close"].get(exit_date, np.nan)) if bench is not None else np.nan
        br = b_exit / b_entry - 1.0 if b_entry and not math.isnan(b_entry) and not math.isnan(b_exit) else np.nan
        res[f"ret_{h}"] = r
        res[f"xret_{h}"] = r - br if not math.isnan(br) else None
        res[f"mae_{h}"] = mae
    return res


def build_events(
    bars: dict[str, Any],
    pools: dict[str, list[str]],
    cfg: StudyConfig,
    study_start: Any,
) -> tuple[Any, Any]:
    """Return (events DataFrame, baseline DataFrame of every symbol-day in the study window)."""
    _require_pandas()
    bench = bars.get(BENCHMARK)
    pool_of: dict[str, str] = {}
    for pool in ("control", "inbox", "watchlist"):  # later pools win on overlap
        for s in pools.get(pool, []):
            pool_of[s] = pool
    ev_rows: list[dict[str, Any]] = []
    base_rows: list[dict[str, Any]] = []
    for sym, df in bars.items():
        if sym == BENCHMARK or sym not in pool_of:
            continue
        f = compute_features(df, cfg)
        in_window = f.index >= study_start
        for sig in ALL_SIGNALS:
            for i in onset_days(f[sig].to_numpy(), cfg.cooldown_trading_days):
                if not in_window[i]:
                    continue
                row = {
                    "symbol": sym,
                    "pool": pool_of[sym],
                    "signal": sig,
                    "date": f.index[i].date().isoformat(),
                    "pos": i,
                    "close": float(f["close"].iloc[i]),
                    "passes_filters": bool(f["passes_filters"].iloc[i]),
                    "move60": _f(f["move60"].iloc[i]),
                    "vol_ratio": _f(f["vol_ratio"].iloc[i]),
                    "pct_from_high": _f(f["pct_from_high"].iloc[i]),
                    "pct_from_low": _f(f["pct_from_low"].iloc[i]),
                    "next_open": _f(f["open"].iloc[i + 1]) if i + 1 < len(f) else None,
                    "next_date": f.index[i + 1].date().isoformat() if i + 1 < len(f) else None,
                    "ext_closes": [float(x) for x in f["close"].iloc[max(0, i - cfg.entry_extension_lookback + 1) : i + 1]],
                }
                row.update(forward_metrics(f, bench, i, cfg.horizons))
                ev_rows.append(row)
        # Unconditional baseline: every in-window symbol-day with a next-day open. Horizons that run past
        # the data end are NaN per horizon (summaries count only complete rows, reported as n_complete).
        fw = forward_frame(f, bench, cfg.horizons)
        keep = in_window & (np.arange(len(f)) + 1 < len(f))
        if keep.any():
            part = fw[keep].copy()
            part.insert(0, "passes_filters", f["passes_filters"].to_numpy()[keep])
            part.insert(0, "date", [d.date().isoformat() for d in f.index[keep]])
            part.insert(0, "pool", pool_of[sym])
            part.insert(0, "symbol", sym)
            base_rows.extend(part.to_dict("records"))
    return pd.DataFrame(ev_rows), pd.DataFrame(base_rows)


def forward_frame(f: Any, bench: Any, horizons: Iterable[int]) -> Any:
    """Vectorised equivalent of :func:`forward_metrics` for every row of ``f``."""
    out = pd.DataFrame(index=f.index)
    entry = f["open"].shift(-1)
    b_open = bench["Open"].reindex(f.index).shift(-1) if bench is not None else pd.Series(np.nan, index=f.index)
    for h in horizons:
        ret = f["close"].shift(-h) / entry - 1.0
        b_close = bench["Close"].reindex(f.index).shift(-h) if bench is not None else pd.Series(np.nan, index=f.index)
        bret = b_close / b_open - 1.0
        fwd_min = f["low"].iloc[::-1].rolling(h, min_periods=h).min().iloc[::-1].shift(-1)
        out[f"ret_{h}"] = ret
        out[f"xret_{h}"] = ret - bret
        out[f"mae_{h}"] = fwd_min / entry - 1.0
    return out



def _f(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


# --------------------------------------------------------------------------- entry_gate (verbatim script)


def run_entry_gate(repo_root: Path, cfg: StudyConfig, row: dict[str, Any]) -> dict[str, Any]:
    """Invoke scripts/entry_gate.py verbatim for one historical event."""
    nxt_open, nxt_date, closes = _f(row.get("next_open")), row.get("next_date"), row.get("ext_closes")
    if nxt_open is None or not isinstance(nxt_date, str) or not isinstance(closes, list) or not closes:
        return {"gate_passed": None, "gate_blocking": "no next-day bar"}
    ext_max = cfg.entry_extension_max_pct if cfg.entry_extension_enabled else 1e9
    cmd = [
        sys.executable,
        str(repo_root / "scripts" / "entry_gate.py"),
        "--fresh-ask", f"{row['next_open']:.6f}",
        "--thesis-price", f"{row['close']:.6f}",
        "--entry-price-gap-max-pct", str(cfg.entry_price_gap_max_pct),
        "--daily-closes", ",".join(f"{c:.6f}" for c in row["ext_closes"]),
        "--max-extension-pct", str(ext_max),
        "--today", row["next_date"],
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        return {"gate_passed": None, "gate_blocking": f"entry_gate.py error: {proc.stderr.strip()[:200]}"}
    out = json.loads(proc.stdout)
    return {"gate_passed": bool(out.get("passed")), "gate_blocking": ",".join(out.get("blocking_conditions") or [])}


def attach_entry_gate(events: Any, repo_root: Path, cfg: StudyConfig, workers: int = 8) -> Any:
    if events.empty:
        events["gate_passed"] = []
        events["gate_blocking"] = []
        return events
    firsts = events.drop_duplicates(subset=["symbol", "date"]).to_dict("records")
    rows = {(r["symbol"], r["date"]): r for r in firsts}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = dict(zip(rows.keys(), pool.map(lambda r: run_entry_gate(repo_root, cfg, r), rows.values())))
    events = events.copy()
    events["gate_passed"] = [results[(s, d)]["gate_passed"] for s, d in zip(events.symbol, events.date)]
    events["gate_blocking"] = [results[(s, d)]["gate_blocking"] for s, d in zip(events.symbol, events.date)]
    return events


# --------------------------------------------------------------------------- statistics


MIN_CI_DATES = 5


def _date_sums(values: Any, dates: Any) -> tuple[Any, Any] | None:
    vals = np.asarray(values, dtype=float)
    dts = np.asarray(dates)
    mask = ~np.isnan(vals)
    vals, dts = vals[mask], dts[mask]
    if len(vals) == 0:
        return None
    uniq, inv = np.unique(dts, return_inverse=True)
    if len(uniq) < MIN_CI_DATES:
        return None
    return np.bincount(inv, weights=vals), np.bincount(inv)


def _boot_means(sums: Any, counts: Any, iters: int, rng: Any) -> Any:
    k = len(sums)
    pick = rng.integers(0, k, size=(iters, k))
    return sums[pick].sum(axis=1) / counts[pick].sum(axis=1)


def clustered_bootstrap_ci(values: Any, dates: Any, iters: int, seed: int) -> tuple[float | None, float | None]:
    """95% CI of the mean, resampling whole signal dates (events on one day are correlated)."""
    agg = _date_sums(values, dates)
    if agg is None:
        return None, None
    means = _boot_means(*agg, iters, np.random.default_rng(seed))
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def diff_bootstrap_ci(a_vals: Any, a_dates: Any, b_vals: Any, b_dates: Any, iters: int, seed: int) -> dict[str, Any] | None:
    """mean(a) - mean(b) with a 95% CI; each sample is resampled by its own dates."""
    a, b = _date_sums(a_vals, a_dates), _date_sums(b_vals, b_dates)
    if a is None or b is None:
        return None
    rng = np.random.default_rng(seed)
    d = _boot_means(*a, iters, rng) - _boot_means(*b, iters, rng)
    point = float(a[0].sum() / a[1].sum() - b[0].sum() / b[1].sum())
    lo, hi = float(np.percentile(d, 2.5)), float(np.percentile(d, 97.5))
    return {"diff": point, "ci95": [lo, hi], "ci_excludes_zero": bool(lo > 0 or hi < 0)}


def _xret(sub: Any, h: int) -> tuple[Any, Any]:
    if not len(sub):
        return np.array([]), np.array([])
    x = pd.to_numeric(sub[f"xret_{h}"], errors="coerce").to_numpy(dtype=float)
    return x, sub["date"].to_numpy()


def summarize(sub: Any, h: int, cfg: StudyConfig) -> dict[str, Any]:
    x = pd.to_numeric(sub.get(f"xret_{h}"), errors="coerce") if len(sub) else pd.Series(dtype=float)
    r = pd.to_numeric(sub.get(f"ret_{h}"), errors="coerce") if len(sub) else pd.Series(dtype=float)
    mae = pd.to_numeric(sub.get(f"mae_{h}"), errors="coerce") if len(sub) else pd.Series(dtype=float)
    valid = x.notna()
    n = int(valid.sum())
    out: dict[str, Any] = {"n_events": int(len(sub)), "n_complete": n}
    if n == 0:
        return out
    lo, hi = clustered_bootstrap_ci(x[valid].to_numpy(), sub.loc[valid, "date"].to_numpy(), cfg.bootstrap_iters, cfg.seed)
    out.update(
        {
            "n_dates": int(sub.loc[valid, "date"].nunique()),
            "mean_xret": float(x[valid].mean()),
            "median_xret": float(x[valid].median()),
            "hit_rate_vs_qqq": float((x[valid] > 0).mean()),
            "mean_ret": float(r[valid].mean()),
            "ci95_mean_xret": [lo, hi],
            "ci_excludes_zero": bool(lo is not None and (lo > 0 or hi < 0)),
            "median_mae": float(mae[valid].median()),
            "pct_mae_beyond_hard_stop": float((mae[valid] <= -cfg.hard_stop_pct).mean()),
        }
    )
    return out


def build_summary(events: Any, baseline: Any, cfg: StudyConfig, last_month_start: str, split_date: str) -> dict[str, Any]:
    groups: list[dict[str, Any]] = []
    pools = {"core": ("watchlist", "inbox"), "control": ("control",), "all": ("watchlist", "inbox", "control")}
    periods = {
        "full": lambda d: d.notna(),
        "first_half": lambda d: d < split_date,
        "second_half": lambda d: d >= split_date,
        "last_month": lambda d: d >= last_month_start,
    }
    n_tests = n_sig = n_diff_tests = n_diff_sig = 0
    for pool_name, members in pools.items():
        ev_p = events[events.pool.isin(members)] if len(events) else events
        bl_p = baseline[baseline.pool.isin(members)] if len(baseline) else baseline
        for period, pred in periods.items():
            bl_sub = bl_p[pred(bl_p.date)] if len(bl_p) else bl_p
            base = {f"h{h}": summarize(bl_sub, h, cfg) for h in cfg.horizons} if len(bl_sub) else {}
            groups.append({"pool": pool_name, "period": period, "signal": "BASELINE_all_days", "gate": "n/a", "stats": base})
            bl_f = bl_sub[bl_sub.passes_filters == True] if len(bl_sub) else bl_sub  # noqa: E712
            base_f = {f"h{h}": summarize(bl_f, h, cfg) for h in cfg.horizons} if len(bl_f) else {}
            groups.append({"pool": pool_name, "period": period, "signal": "BASELINE_filtered_days", "gate": "n/a", "stats": base_f})
            for sig in ALL_SIGNALS:
                ev_s = ev_p[(ev_p.signal == sig) & pred(ev_p.date)] if len(ev_p) else ev_p
                gate_splits = {"any": ev_s}
                if sig == PHASE_A and len(ev_s):
                    gate_splits["gate_pass"] = ev_s[ev_s.gate_passed == True]  # noqa: E712
                    gate_splits["gate_block"] = ev_s[ev_s.gate_passed == False]  # noqa: E712
                for gname, sub in gate_splits.items():
                    stats = {f"h{h}": summarize(sub, h, cfg) for h in cfg.horizons}
                    for h in cfg.horizons:
                        s = stats[f"h{h}"]
                        if s.get("ci95_mean_xret", [None])[0] is not None:
                            n_tests += 1
                            n_sig += int(s["ci_excludes_zero"])
                        d = diff_bootstrap_ci(*_xret(sub, h), *_xret(bl_f, h), cfg.bootstrap_iters, cfg.seed)
                        s["vs_filtered_baseline"] = d
                        if d is not None:
                            n_diff_tests += 1
                            n_diff_sig += int(d["ci_excludes_zero"])
                        if gname == "gate_block":
                            d2 = diff_bootstrap_ci(*_xret(sub, h), *_xret(gate_splits["gate_pass"], h), cfg.bootstrap_iters, cfg.seed)
                            s["vs_gate_pass"] = d2
                            if d2 is not None:
                                n_diff_tests += 1
                                n_diff_sig += int(d2["ci_excludes_zero"])
                    groups.append({"pool": pool_name, "period": period, "signal": sig, "gate": gname, "stats": stats})
    return {
        "groups": groups,
        "n_tests_with_ci": n_tests,
        "n_ci_excluding_zero": n_sig,
        "n_diff_tests": n_diff_tests,
        "n_diff_excluding_zero": n_diff_sig,
    }


# --------------------------------------------------------------------------- report


def _pct(v: Any, digits: int = 2) -> str:
    return "—" if v is None else f"{v * 100:+.{digits}f}%"


def _diff_cell(d: dict[str, Any] | None) -> str:
    if not d:
        return "—"
    mark = " †" if d["ci_excludes_zero"] else ""
    return f"{_pct(d['diff'])}{mark} [{_pct(d['ci95'][0], 1)}, {_pct(d['ci95'][1], 1)}]"


def format_report(meta: dict[str, Any], summary: dict[str, Any], cfg: StudyConfig) -> str:
    nt, ns = summary["n_tests_with_ci"], summary.get("n_ci_excluding_zero", 0)
    nd, nds = summary.get("n_diff_tests", 0), summary.get("n_diff_excluding_zero", 0)
    lines = [
        "# FriesTrader Step 2 Signal Event Study (read-only)",
        "",
        f"- Data: {meta['data_start']} → {meta['data_end']} (yfinance, adjusted); event window from {meta['study_start']}; "
        f"halves split at {meta['split_date']}; last_month from {meta['last_month_start']}",
        f"- Symbols: watchlist {meta['n_watchlist']}, inbox {meta['n_inbox']}, control {meta['n_control']} "
        f"(downloaded OK {meta['n_downloaded']}, missing: {', '.join(meta['missing']) or 'none'}); events {meta['n_events']}",
        f"- Thresholds (risk_rules.json, unchanged): move60 ±{cfg.price_move_60d_pct:.0%}, volume ≥{cfg.volume_spike_multiple}x, "
        f"52w extreme ≤{cfg.pct_from_52wk_extreme:.0%}; onset cooldown {cfg.cooldown_trading_days} bars",
        "- Entry next open, exit close after h trading days; xret = stock − QQQ over the same window; "
        f"CI = 95% date-clustered bootstrap (needs ≥{MIN_CI_DATES} distinct dates); MAE = worst low vs entry within h",
        f"- Multiple testing: mean-xret CIs {nt}, {ns} exclude zero (chance alone ≈ {nt * 0.05:.0f}); "
        f"difference CIs {nd}, {nds} exclude zero (chance alone ≈ {nd * 0.05:.0f})",
        "- **Read Δbase first**: the baseline itself beats QQQ in this sample (survivorship + hindsight), so a positive "
        "xret alone is not evidence the signal adds anything.",
        "",
        "> Biases: survivorship (current membership), hindsight selection of watchlist/inbox, no PIT market-cap or "
        "earnings filters, entry_gate without earnings/wash-sale inputs, no costs/slippage.",
        "",
    ]
    for pool in ("core", "control", "all"):
        for period in ("full", "first_half", "second_half", "last_month"):
            rows = [g for g in summary["groups"] if g["pool"] == pool and g["period"] == period]
            if not rows:
                continue
            lines.append(f"## pool={pool} · period={period}")
            lines.append("")
            hdr = "| signal | gate | " + " | ".join(
                f"n h{h} | xret h{h} | Δbase h{h} [CI] | hit h{h}" for h in cfg.horizons
            ) + f" | MAE≤−{cfg.hard_stop_pct:.0%} h{max(cfg.horizons)} |"
            lines.append(hdr)
            lines.append("|" + "---|" * (2 + 4 * len(cfg.horizons) + 1))
            for g in rows:
                cells = [g["signal"], g["gate"]]
                for h in cfg.horizons:
                    s = g["stats"].get(f"h{h}", {}) if g["stats"] else {}
                    star = " *" if s.get("ci_excludes_zero") else ""
                    cells += [
                        str(s.get("n_complete", 0)),
                        _pct(s.get("mean_xret")) + star,
                        "n/a" if g["signal"].startswith("BASELINE") else _diff_cell(s.get("vs_filtered_baseline")),
                        "—" if s.get("hit_rate_vs_qqq") is None else f"{s['hit_rate_vs_qqq']:.0%}",
                    ]
                hmax = g["stats"].get(f"h{max(cfg.horizons)}", {}) if g["stats"] else {}
                cells.append("—" if hmax.get("pct_mae_beyond_hard_stop") is None else f"{hmax['pct_mae_beyond_hard_stop']:.0%}")
                lines.append("| " + " | ".join(cells) + " |")
            lines.append("")
    lines += [
        "## entry_gate: gate_block − gate_pass (phase_a_candidate events)",
        "",
        "| pool | period | " + " | ".join(f"Δ h{h} [CI]" for h in cfg.horizons) + " |",
        "|" + "---|" * (2 + len(cfg.horizons)),
    ]
    for g in summary["groups"]:
        if g["signal"] == PHASE_A and g["gate"] == "gate_block":
            lines.append(
                f"| {g['pool']} | {g['period']} | "
                + " | ".join(_diff_cell(g["stats"].get(f"h{h}", {}).get("vs_gate_pass")) for h in cfg.horizons)
                + " |"
            )
    lines += [
        "",
        "`*` = CI of mean xret excludes zero. `†` = CI of the difference excludes zero. Both remain subject to the "
        "multiple-testing caveat above.",
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- orchestration


def run_study(
    repo_root: Path,
    years: float,
    control_file: Path | None,
    out_dir: Path,
    cfg: StudyConfig,
    end: date | None = None,
    bars: dict[str, Any] | None = None,
    gate_workers: int = 8,
) -> dict[str, Any]:
    _require_pandas()
    repo_root = repo_root.resolve()
    end = end or date.today()
    study_start = end - timedelta(days=int(round(365.25 * years)))
    data_start = study_start - timedelta(days=420)  # 252-bar 52w window + 200-bar trend buffer
    pools = load_pools(repo_root, control_file, asof=end)
    universe = set(pools["watchlist"]) | set(pools["inbox"]) | set(pools["control"]) | {BENCHMARK}
    if bars is None:
        bars = fetch_bars(universe, data_start, end)
    if BENCHMARK not in bars:
        raise RuntimeError("benchmark QQQ bars unavailable")
    data_end = max(df.index.max() for df in bars.values()).date()
    events, baseline = build_events(bars, pools, cfg, pd.Timestamp(study_start))
    events = attach_entry_gate(events, repo_root, cfg, workers=gate_workers)

    last_month_start = (pd.Timestamp(data_end) - pd.Timedelta(days=30)).date().isoformat()
    all_dates = sorted(baseline.date.unique()) if len(baseline) else []
    split_date = all_dates[len(all_dates) // 2] if all_dates else study_start.isoformat()
    summary = build_summary(events, baseline, cfg, last_month_start, split_date)

    meta = {
        "data_start": data_start.isoformat(),
        "data_end": data_end.isoformat(),
        "study_start": study_start.isoformat(),
        "split_date": split_date,
        "last_month_start": last_month_start,
        "n_watchlist": len(pools["watchlist"]),
        "n_inbox": len(pools["inbox"]),
        "n_control": len(pools["control"]),
        "n_downloaded": len([s for s in bars if s != BENCHMARK]),
        "missing": sorted(s for s in universe if s not in bars),
        "n_events": int(len(events)),
        "control_file": str(control_file) if control_file else None,
        "config": {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(cfg).items()},
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    ev_out = events.drop(columns=["ext_closes", "pos"], errors="ignore")
    ev_out.to_csv(out_dir / "events.csv", index=False)
    (out_dir / "summary.json").write_text(json.dumps({"meta": meta, **summary}, indent=1, default=str), encoding="utf-8")
    report = format_report(meta, summary, cfg)
    (out_dir / "report.md").write_text(report, encoding="utf-8")
    return {"meta": meta, "summary": summary, "report_path": str(out_dir / "report.md"), "events": events}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m friestrader.signal_study", description=__doc__.split("\n\n")[0])
    p.add_argument("--repo-root", default=".")
    p.add_argument("--years", type=float, default=2.0, help="Event window length in years (default 2).")
    p.add_argument("--end", default=None, help="Last date YYYY-MM-DD (default today).")
    p.add_argument("--control-file", default=None, help="Whitespace-separated ticker file for the control pool.")
    p.add_argument("--out-dir", default=None, help="Output dir (default reports/signal_study/<end>).")
    p.add_argument("--cooldown", type=int, default=None, help="Onset cooldown in trading days (default 10).")
    p.add_argument("--gate-workers", type=int, default=8)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    rules = json.loads((repo_root / "risk_rules.json").read_text(encoding="utf-8"))
    cfg = load_study_config(rules, cooldown_trading_days=args.cooldown)
    end = date.fromisoformat(args.end) if args.end else date.today()
    out_dir = Path(args.out_dir) if args.out_dir else repo_root / "reports" / "signal_study" / end.isoformat()
    control = Path(args.control_file).resolve() if args.control_file else None
    res = run_study(repo_root, args.years, control, out_dir, cfg, end=end, gate_workers=args.gate_workers)
    print(json.dumps({"report": res["report_path"], "n_events": res["meta"]["n_events"], "missing": res["meta"]["missing"]}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
