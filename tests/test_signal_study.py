"""Offline tests for the read-only Step 2 signal event study (no network, synthetic bars)."""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
np = pytest.importorskip("numpy")

from friestrader import signal_study as ss  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


def _bars(closes, start="2024-01-01", volume=1_000_000, opens=None, lows=None, highs=None):
    idx = pd.bdate_range(start, periods=len(closes))
    closes = np.asarray(closes, dtype=float)
    vol = np.full(len(closes), float(volume)) if np.isscalar(volume) else np.asarray(volume, dtype=float)
    return pd.DataFrame(
        {
            "Open": closes if opens is None else np.asarray(opens, dtype=float),
            "High": closes * 1.001 if highs is None else np.asarray(highs, dtype=float),
            "Low": closes * 0.999 if lows is None else np.asarray(lows, dtype=float),
            "Close": closes,
            "Volume": vol,
        },
        index=idx,
    )


def _cfg(**kw):
    rules = json.loads((REPO / "risk_rules.json").read_text(encoding="utf-8"))
    return ss.load_study_config(rules, bootstrap_iters=200, **kw)


def test_config_reads_risk_rules_unchanged():
    rules = json.loads((REPO / "risk_rules.json").read_text(encoding="utf-8"))
    cfg = ss.load_study_config(rules)
    assert cfg.price_move_60d_pct == rules["signal_thresholds"]["price_move_60d_pct"]
    assert cfg.volume_spike_multiple == rules["signal_thresholds"]["volume_spike_multiple"]
    assert cfg.entry_price_gap_max_pct == rules["entry_price_gap"]["max_pct"]
    assert cfg.hard_stop_pct == rules["stop_loss"]["hard_stop_pct"]


def test_move60_uses_60_calendar_days_and_nan_when_short():
    closes = np.linspace(100, 130, 120)
    f = ss.compute_features(_bars(closes), _cfg())
    # First ~60 calendar days (≈42 business days) have no full window.
    assert np.isnan(f["move60"].iloc[10])
    i = 100
    target = f.index[i] - pd.Timedelta(days=60)
    j = f.index.searchsorted(target)
    assert f["move60"].iloc[i] == pytest.approx(closes[i] / closes[j] - 1)


def test_volume_ratio_uses_prior_30_bars_only():
    vol = np.full(60, 1_000_000.0)
    vol[45] = 3_000_000.0
    f = ss.compute_features(_bars(np.full(60, 50.0), volume=vol), _cfg())
    assert f["vol_ratio"].iloc[45] == pytest.approx(3.0)
    assert bool(f["volume_spike"].iloc[45])
    assert not bool(f["volume_spike"].iloc[44])
    # Day after: the spike is now inside the prior-30 average.
    assert f["avg_vol30"].iloc[46] == pytest.approx((29 * 1e6 + 3e6) / 30)
    assert np.isnan(f["vol_ratio"].iloc[29])  # fewer than 30 prior bars


def test_near_high_and_filters():
    closes = np.concatenate([np.linspace(50, 100, 260), [99.0, 80.0, 4.0]])
    f = ss.compute_features(_bars(closes, volume=600_000), _cfg())
    assert bool(f["near_52w_high"].iloc[260])       # 1% below the high
    assert not bool(f["near_52w_high"].iloc[261])   # 20% below
    assert bool(f["passes_filters"].iloc[259])      # above SMA200, liquid, >$5
    assert not bool(f["passes_filters"].iloc[262])  # penny + below trend
    thin = ss.compute_features(_bars(closes, volume=100_000), _cfg())
    assert not thin["passes_filters"].iloc[259]
    assert not thin[ss.PHASE_A].any()


def test_onset_with_cooldown():
    flags = [0, 1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 0]
    assert ss.onset_days(flags, cooldown=10) == [1, 13]
    assert ss.onset_days(flags, cooldown=1) == [1, 4, 13]


def test_forward_metrics_match_vectorised_and_excess_vs_bench():
    rng = np.random.default_rng(0)
    closes = 100 * np.cumprod(1 + rng.normal(0, 0.02, 80))
    opens = closes * (1 + rng.normal(0, 0.005, 80))
    lows = np.minimum(opens, closes) * 0.99
    stock = _bars(closes, opens=opens, lows=lows)
    bench = _bars(np.linspace(300, 324, 80))
    f = ss.compute_features(stock, _cfg())
    fw = ss.forward_frame(f, bench, (5, 10, 20))
    for i in (0, 17, 50, 59):
        m = ss.forward_metrics(f, bench, i, (5, 10, 20))
        for h in (5, 10, 20):
            assert m[f"ret_{h}"] == pytest.approx(fw[f"ret_{h}"].iloc[i])
            assert m[f"xret_{h}"] == pytest.approx(fw[f"xret_{h}"].iloc[i])
            assert m[f"mae_{h}"] == pytest.approx(fw[f"mae_{h}"].iloc[i])
    i, h = 17, 10
    exp_r = closes[i + h] / opens[i + 1] - 1
    b = bench["Close"].iloc[i + h] / bench["Open"].iloc[i + 1] - 1
    assert ss.forward_metrics(f, bench, i, (h,))[f"xret_{h}"] == pytest.approx(exp_r - b)
    tail = ss.forward_metrics(f, bench, 75, (5, 10))
    assert tail["ret_5"] is None and tail["ret_10"] is None


def test_run_entry_gate_invokes_real_script():
    cfg = _cfg()
    calm = {"next_open": 100.5, "close": 100.0, "ext_closes": [100.0] * 20, "next_date": "2026-06-02"}
    assert ss.run_entry_gate(REPO, cfg, calm)["gate_passed"] is True
    stretched = dict(calm, next_open=125.0, close=124.0)  # 25% above the 20d MA, gap <1%
    out = ss.run_entry_gate(REPO, cfg, stretched)
    assert out["gate_passed"] is False and "entry_extension" in out["gate_blocking"]
    gapped = dict(calm, next_open=106.0)  # +6% gap vs thesis close
    assert "entry_price_gap" in ss.run_entry_gate(REPO, cfg, gapped)["gate_blocking"]
    assert ss.run_entry_gate(REPO, cfg, dict(calm, next_open=None))["gate_passed"] is None
    nan = float("nan")  # pandas turns None into NaN inside a DataFrame (last bar of the data)
    assert ss.run_entry_gate(REPO, cfg, dict(calm, next_open=nan, next_date=nan))["gate_passed"] is None


def test_clustered_bootstrap_is_deterministic_and_clusters_dates():
    vals = np.r_[np.full(10, 0.05), np.full(10, -0.01)]
    dates = np.r_[["2026-01-05"] * 10, [f"2026-02-{d:02d}" for d in range(1, 11)]]
    a = ss.clustered_bootstrap_ci(vals, dates, 300, 7)
    b = ss.clustered_bootstrap_ci(vals, dates, 300, 7)
    assert a == b and a[0] < a[1]
    assert ss.clustered_bootstrap_ci(vals[:3], dates[:3], 300, 7) == (None, None)
    # 10 events but all on a single date -> fewer than MIN_CI_DATES clusters -> no CI.
    assert ss.clustered_bootstrap_ci(vals[:10], dates[:10], 300, 7) == (None, None)


def test_diff_bootstrap_ci_detects_shift_and_not_noise():
    rng = np.random.default_rng(1)
    dates = np.array([f"2026-{m:02d}-{d:02d}" for m in range(1, 7) for d in range(1, 21)])
    base = rng.normal(0.0, 0.02, len(dates))
    shifted = ss.diff_bootstrap_ci(base + 0.03, dates, base, dates, 500, 7)
    assert shifted["diff"] == pytest.approx(0.03) and shifted["ci_excludes_zero"]
    same = ss.diff_bootstrap_ci(rng.normal(0, 0.02, len(dates)), dates, base, dates, 500, 7)
    assert same["ci95"][0] < same["diff"] < same["ci95"][1]
    assert ss.diff_bootstrap_ci(base[:3], dates[:3], base, dates, 500, 7) is None


def _tmp_repo(tmp_path: Path, watch, inbox_syms, control_text):
    shutil.copy(REPO / "risk_rules.json", tmp_path / "risk_rules.json")
    (tmp_path / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "entry_gate.py", tmp_path / "scripts" / "entry_gate.py")
    (tmp_path / "universe.json").write_text(
        json.dumps({"watchlists": [{"list_id": "local:FriesTrader", "display_name": "FriesTrader", "symbols": watch}]}),
        encoding="utf-8",
    )
    rows = [
        {"id": "a", "status": "active", "expires_date": "2027-01-10", "symbols": inbox_syms},
        {"id": "b", "status": "active", "expires_date": "2026-01-01", "symbols": ["OLD"]},
        {"id": "c", "status": "dismissed", "expires_date": "2027-06-01", "symbols": ["NOPE"]},
    ]
    (tmp_path / "research_inbox.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    ctrl = tmp_path / "ctrl.txt"
    ctrl.write_text(control_text, encoding="utf-8")
    return ctrl


def test_load_pools_dedupes_and_respects_expiry(tmp_path):
    ctrl = _tmp_repo(tmp_path, ["AAA", "QQQ"], ["BBB", "AAA"], "# header\nAAA BBB CCC QQQ\nDDD  # note\nccc\n")
    pools = ss.load_pools(tmp_path, ctrl, asof=date(2026, 12, 31))
    assert pools["watchlist"] == ["AAA", "QQQ"]
    assert pools["inbox"] == ["BBB"]
    assert pools["control"] == ["CCC", "DDD"]


def test_run_study_end_to_end_offline(tmp_path):
    ctrl = _tmp_repo(tmp_path, ["UPP"], ["VOL"], "FLAT\n")
    n = 700
    rng = np.random.default_rng(3)
    up = np.concatenate([np.full(400, 50.0), np.linspace(50, 90, 300)]) * (1 + rng.normal(0, 0.003, n))
    vol = np.full(n, 1_000_000.0)
    vol[[450, 520, 600]] = 4_000_000.0
    bars = {
        "QQQ": _bars(np.linspace(300, 420, n)),
        "UPP": _bars(up, volume=800_000),
        "VOL": _bars(40 + rng.normal(0, 0.2, n), volume=vol),
        "FLAT": _bars(np.full(n, 30.0), volume=900_000),
    }
    end = bars["QQQ"].index[-1].date()
    out_dir = tmp_path / "out"
    res = ss.run_study(tmp_path, 1.5, ctrl, out_dir, _cfg(), end=end, bars=bars, gate_workers=2)
    assert (out_dir / "report.md").exists() and (out_dir / "events.csv").exists()
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["meta"]["n_watchlist"] == 1 and summary["meta"]["n_control"] == 1
    ev = res["events"]
    assert set(ev.pool) <= {"watchlist", "inbox", "control"}
    assert {"price_up_60d", "volume_spike", ss.PHASE_A} <= set(ev.signal)
    assert ev.gate_passed.notna().any()
    sigs = {(g["pool"], g["period"], g["signal"], g["gate"]) for g in summary["groups"]}
    assert ("core", "full", "BASELINE_filtered_days", "n/a") in sigs
    assert ("core", "full", ss.PHASE_A, "gate_pass") in sigs
    report = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "Multiple testing" in report and "gate_block − gate_pass" in report and "Δbase" in report
    assert summary["n_diff_tests"] >= 1
