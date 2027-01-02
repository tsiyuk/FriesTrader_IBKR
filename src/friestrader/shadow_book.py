"""Read-only shadow book: what happened to the candidates Phase B blocked vs the ones it approved?

Phase B already appends one ``"stage": "risk_check"`` line to ``trade_log.jsonl`` per blocking
condition (entry_gate.py keys, capacity/sizing rejections, weekend-news drops, ...). This tool
re-reads those lines, groups them into one observation per (decision date, symbol), and follows
each candidate forward with daily bars:

* entry  = the regular-session **open** on the Phase B decision date (Phase B runs ~5 minutes
  after the open, so the open is the common, comparable proxy for both approved and blocked
  names; a logged ``fresh_ask`` is shown alongside but not used);
* exit   = the close ``h - 1`` NYSE trading days later (same convention as
  :mod:`friestrader.signal_study`: entry session counts as day 1);
* xret   = return minus QQQ over the identical open -> close window; MAE from intraday lows.

Horizons whose exit session hasn't closed yet are reported as *pending* with their due date
(trading-day arithmetic via :func:`friestrader.calendar.add_trading_days`, never by hand).

It exists to test, with forward data, two hypotheses from the 2026-12-31 signal study
(docs/research/signal_study_2026-12-31.md):

1. ``entry_extension``-only blocks tend to be momentum that keeps running (blocked > approved);
2. ``entry_price_gap`` blocks mostly cut drawdown (MAE) rather than change the return.

It is descriptive only: tiny samples, overlapping windows, multiple comparisons. It never places,
reviews or cancels orders, never edits ``trade_log.jsonl``/``risk_rules.json``/``scripts/*.py``, and
its output is never a basis for changing a threshold without explicit human approval.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from friestrader.calendar import add_trading_days, is_nyse_trading_day

try:  # optional extras: pip install -e '.[data,quant]'
    import numpy as np
    import pandas as pd
except ImportError:  # pragma: no cover - exercised only without extras
    np = None  # type: ignore[assignment]
    pd = None  # type: ignore[assignment]

BENCHMARK = "QQQ"
DEFAULT_HORIZONS = (5, 10, 20)
BOOT_ITERS = 2000
BOOT_SEED = 7
MARKET_TZ = "America/Chicago"
SESSION_CLOSE_CT = time(15, 15)  # bars for today count as complete only after this (CT)

GATE_CONDITIONS = (
    "entry_price_gap",
    "entry_extension",
    "wash_sale_avoidance",
    "sell_reentry_lock",
    "earnings_blackout",
    "earnings_since_thesis",
)
CAPACITY_CONDITIONS = ("no_open_slots", "max_concurrent_positions", "cash_buffer", "max_position_pct")
HALT_CONDITIONS = ("entries_halted", "script_failure")
THESIS_CONDITIONS = ("weekend_news",)
SELL_SIDE_CONDITIONS = ("early_exit_guard",)
TOP_UP_CONDITIONS = ("top_up_ineligible",)
KNOWN_CONDITIONS = (
    GATE_CONDITIONS + CAPACITY_CONDITIONS + HALT_CONDITIONS + THESIS_CONDITIONS
    + SELL_SIDE_CONDITIONS + TOP_UP_CONDITIONS + ("other",)
)

# Ordered (first match wins per reason fragment). Patterns follow PHASE_B_TASK.md's reason texts and
# position_sizing.py's messages; lowercase matching.
_REASON_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("early_exit_guard", re.compile(r"early exit guard")),
    ("script_failure", re.compile(r"failed to run")),
    ("entries_halted", re.compile(r"loss limit halt|entries halted")),
    ("entry_price_gap", re.compile(r"gapped .*above thesis|entry_price_gap")),
    ("entry_extension", re.compile(r"above its \d+[- ]day average|entry_extension")),
    ("wash_sale_avoidance", re.compile(r"wash[- ]sale")),
    ("sell_reentry_lock", re.compile(r"re-?entry lock")),
    ("earnings_blackout", re.compile(r"earnings blackout")),
    ("earnings_since_thesis", re.compile(r"earnings reported")),
    ("weekend_news", re.compile(r"weekend news|news invalidated")),
    ("top_up_ineligible", re.compile(r"same-cycle top-up|no top-up|min top-up")),
    ("no_open_slots", re.compile(r"no open slots")),
    ("max_concurrent_positions", re.compile(r"max_concurrent_positions")),
    ("cash_buffer", re.compile(r"min_cash_buffer")),
    ("max_position_pct", re.compile(r"max_position_pct")),
)
_NUM = r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)"
_FRESH_ASK_PATTERNS = (
    re.compile(r"->\s*" + _NUM + r"\s*\)"),
    re.compile(r"current price\s+" + _NUM),
)
_THESIS_PRICE_PATTERN = re.compile(r"thesis-time price\s*\(\s*" + _NUM + r"\s*->")
_PRICE_BEARING_CONDITIONS = {"entry_price_gap", "entry_extension", "sell_reentry_lock"}


def _require_pandas() -> None:
    if pd is None or np is None:
        raise RuntimeError("shadow_book needs pandas + numpy (+ yfinance for bars): pip install -e '.[data,quant]'")


# --------------------------------------------------------------------------- parsing


def classify_reason(reason: str | None) -> list[str]:
    """Map a risk_check ``reason`` text to condition keys (``"; "``-joined sizing reasons split first)."""
    if not reason:
        return ["other"]
    found: list[str] = []
    for frag in re.split(r";\s+", str(reason)):
        low = frag.lower()
        key = next((k for k, pat in _REASON_PATTERNS if pat.search(low)), "other")
        if key not in found:
            found.append(key)
    return found or ["other"]


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(str(value).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def parse_fresh_ask(reason: str | None) -> float | None:
    if not reason:
        return None
    for pat in _FRESH_ASK_PATTERNS:
        m = pat.search(str(reason))
        if m:
            return _to_float(m.group(1))
    return None


def parse_thesis_price(reason: str | None) -> float | None:
    m = _THESIS_PRICE_PATTERN.search(str(reason or ""))
    return _to_float(m.group(1)) if m else None


def line_conditions(line: dict[str, Any]) -> list[str]:
    """Structured ``blocking_condition(s)`` win over reason-text classification (older lines)."""
    structured: list[str] = []
    raw = line.get("blocking_conditions")
    if isinstance(raw, list):
        structured.extend(str(x) for x in raw)
    if line.get("blocking_condition"):
        structured.append(str(line["blocking_condition"]))
    structured = [c for c in dict.fromkeys(structured) if c in KNOWN_CONDITIONS]
    return structured or classify_reason(line.get("reason"))


def load_trade_log(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Return (parsed dict lines, count of unparseable lines). A missing file is an empty log."""
    if not path.exists():
        return [], 0
    lines: list[dict[str, Any]] = []
    bad = 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            bad += 1
            continue
        if isinstance(obj, dict):
            lines.append(obj)
        else:
            bad += 1
    return lines, bad


@dataclass
class Candidate:
    date: str
    symbol: str
    proposal_date: str | None = None
    conviction: str | None = None
    position_action: str | None = None
    passed_lines: int = 0
    blocked_lines: int = 0
    conditions: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    fresh_ask: float | None = None
    thesis_price: float | None = None
    gap_pct: float | None = None
    extension_pct: float | None = None

    @property
    def outcome(self) -> str:
        return "blocked" if self.blocked_lines else "approved"

    @property
    def group(self) -> str:
        if self.position_action == "top_up":
            return "top_up"
        if not self.blocked_lines:
            return "approved"
        conds = set(self.conditions)
        if conds & set(GATE_CONDITIONS):
            return "gate_blocked"
        if conds & set(THESIS_CONDITIONS):
            return "thesis_blocked"
        if conds & set(CAPACITY_CONDITIONS):
            return "capacity_blocked"
        if conds & set(HALT_CONDITIONS):
            return "halted"
        return "other_blocked"


def build_candidates(lines: Iterable[dict[str, Any]]) -> tuple[list[Candidate], dict[str, int]]:
    """One :class:`Candidate` per (decision date, symbol) from buy-side ``risk_check`` lines."""
    by_key: dict[tuple[str, str], Candidate] = {}
    skipped = {"no_symbol_or_date": 0, "sell_side": 0}
    for line in lines:
        if line.get("stage") != "risk_check":
            continue
        sym = str(line.get("symbol") or "").upper().strip()
        d = str(line.get("date") or "")[:10]
        try:
            date.fromisoformat(d)
        except ValueError:
            d = ""
        if not sym or not d:
            skipped["no_symbol_or_date"] += 1
            continue
        passed = line.get("passed") is True
        conds = [] if passed else line_conditions(line)
        if conds and all(c in SELL_SIDE_CONDITIONS for c in conds):
            skipped["sell_side"] += 1
            continue
        c = by_key.setdefault((d, sym), Candidate(date=d, symbol=sym))
        c.proposal_date = c.proposal_date or line.get("proposal_date")
        c.conviction = c.conviction or line.get("conviction")
        if line.get("position_action") == "top_up":
            c.position_action = "top_up"
        if passed:
            c.passed_lines += 1
        else:
            c.blocked_lines += 1
            for k in conds:
                if k not in c.conditions:
                    c.conditions.append(k)
            if line.get("reason"):
                c.reasons.append(str(line["reason"]))
        reason = line.get("reason") if set(conds) & _PRICE_BEARING_CONDITIONS else None
        c.fresh_ask = c.fresh_ask or _to_float(line.get("fresh_ask")) or parse_fresh_ask(reason)
        c.thesis_price = c.thesis_price or _to_float(line.get("thesis_price")) or parse_thesis_price(reason)
        c.gap_pct = c.gap_pct if c.gap_pct is not None else _to_float(line.get("gap_pct"))
        c.extension_pct = c.extension_pct if c.extension_pct is not None else _to_float(line.get("extension_pct"))
    cands = sorted(by_key.values(), key=lambda c: (c.date, c.symbol))
    return cands, skipped


# --------------------------------------------------------------------------- forward outcomes


def last_complete_session(asof: date, now_ct: datetime | None) -> date:
    """Latest session whose close is final: ``asof`` itself unless it's today and before the close."""
    d = asof
    if now_ct is not None and now_ct.date() == asof and now_ct.time() < SESSION_CLOSE_CT:
        d = asof - timedelta(days=1)
    while not is_nyse_trading_day(d):
        d -= timedelta(days=1)
    return d


def _bar(df: Any, d: date, col: str) -> float | None:
    if df is None:
        return None
    ts = pd.Timestamp(d)
    if ts not in df.index:
        return None
    v = df.at[ts, col]
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def forward_outcome(
    df: Any, bench: Any, decision: date, horizons: Iterable[int], complete_through: date
) -> dict[str, Any]:
    """Entry = open on ``decision``; exit = close of ``add_trading_days(decision, h - 1)``."""
    out: dict[str, Any] = {"entry_open": _bar(df, decision, "Open")}
    entry = out["entry_open"]
    b_entry = _bar(bench, decision, "Open")
    for h in horizons:
        exit_d = add_trading_days(decision, h - 1)
        rec: dict[str, Any] = {"exit_date": exit_d.isoformat(), "status": "pending", "ret": None, "xret": None, "mae": None}
        if exit_d > complete_through:
            out[str(h)] = rec
            continue
        exit_close = _bar(df, exit_d, "Close")
        if entry is None or exit_close is None:
            rec["status"] = "no_data"
            out[str(h)] = rec
            continue
        window = df.loc[pd.Timestamp(decision) : pd.Timestamp(exit_d)]
        ret = exit_close / entry - 1.0
        b_exit = _bar(bench, exit_d, "Close")
        rec.update(
            status="matured",
            ret=ret,
            xret=(ret - (b_exit / b_entry - 1.0)) if b_entry and b_exit else None,
            mae=float(window["Low"].min()) / entry - 1.0 if len(window) else None,
        )
        out[str(h)] = rec
    return out


# --------------------------------------------------------------------------- summary


def _diff_ci(a: list[tuple[float, str]], b: list[tuple[float, str]]) -> dict[str, Any] | None:
    from friestrader.signal_study import diff_bootstrap_ci

    if not a or not b:
        return None
    return diff_bootstrap_ci(
        [v for v, _ in a], [d for _, d in a], [v for v, _ in b], [d for _, d in b], BOOT_ITERS, BOOT_SEED
    )


def _stats(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0, "mean": None, "median": None, "hit_rate": None}
    s = sorted(vals)
    mid = len(s) // 2
    median = s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2
    return {"n": len(vals), "mean": sum(vals) / len(vals), "median": median, "hit_rate": sum(v > 0 for v in vals) / len(vals)}


def _subsets(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    subsets: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        subsets.setdefault(r["group"], []).append(r)
    for cond in GATE_CONDITIONS + CAPACITY_CONDITIONS:
        hit = [r for r in rows if r["group"] != "top_up" and cond in r["conditions"]]
        if hit:
            subsets[f"{cond} (any)"] = hit
    ext_only = [r for r in rows if r["group"] == "gate_blocked" and set(r["conditions"]) & set(GATE_CONDITIONS) == {"entry_extension"}]
    if ext_only:
        subsets["entry_extension (only gate block)"] = ext_only
    return subsets


COMPARISONS = (
    ("gate_blocked", "approved"),
    ("entry_extension (only gate block)", "approved"),
    ("entry_price_gap (any)", "approved"),
    ("capacity_blocked", "approved"),
)


def summarize(rows: list[dict[str, Any]], horizons: Iterable[int]) -> dict[str, Any]:
    subsets = _subsets(rows)
    groups: dict[str, Any] = {}
    for name, sub in subsets.items():
        per_h: dict[str, Any] = {"n_candidates": len(sub)}
        for h in horizons:
            fw = [r["forward"][str(h)] for r in sub]
            xr = [f["xret"] for f in fw if f["status"] == "matured" and f["xret"] is not None]
            mae = [f["mae"] for f in fw if f["status"] == "matured" and f["mae"] is not None]
            st = _stats(xr)
            per_h[str(h)] = {
                "matured": sum(f["status"] == "matured" for f in fw),
                "pending": sum(f["status"] == "pending" for f in fw),
                "no_data": sum(f["status"] == "no_data" for f in fw),
                "xret": st,
                "mae_mean": (sum(mae) / len(mae)) if mae else None,
            }
        groups[name] = per_h
    comps: list[dict[str, Any]] = []
    for a_name, b_name in COMPARISONS:
        if a_name not in subsets or b_name not in subsets:
            continue
        for h in horizons:
            for metric in ("xret", "mae"):
                def pts(sub: list[dict[str, Any]]) -> list[tuple[float, str]]:
                    return [
                        (r["forward"][str(h)][metric], r["date"])
                        for r in sub
                        if r["forward"][str(h)]["status"] == "matured" and r["forward"][str(h)][metric] is not None
                    ]

                a, b = pts(subsets[a_name]), pts(subsets[b_name])
                res = _diff_ci(a, b) if (np is not None) else None
                comps.append({
                    "a": a_name, "b": b_name, "horizon": h, "metric": metric,
                    "n_a": len(a), "n_b": len(b),
                    "result": res,
                    "note": None if res else "insufficient (needs >= 5 distinct decision dates per side)",
                })
    return {"groups": groups, "comparisons": comps}


# --------------------------------------------------------------------------- report


def _pct(v: Any) -> str:
    return "—" if v is None else f"{v * 100:+.2f}%"


def format_report(meta: dict[str, Any], summary: dict[str, Any], rows: list[dict[str, Any]], horizons: list[int]) -> str:
    L: list[str] = []
    L.append(f"# Shadow book — gate-blocked vs approved candidates (as of {meta['asof']})\n\n")
    L.append(
        "> Read-only, descriptive. Entry = open on the Phase B decision date, exit = close h−1 trading days later, "
        "xret = minus QQQ over the same window. Small n, overlapping windows, several comparisons: treat any "
        "difference as a hypothesis, **never** as grounds to change `risk_rules.json` without explicit human approval.\n\n"
    )
    L.append(
        f"- trade log: `{meta['trade_log']}` ({meta['lines']} lines, {meta['bad_lines']} unparseable)\n"
        f"- candidates: {meta['n_candidates']} (by group: {json.dumps(meta['by_group'], ensure_ascii=False)})\n"
        f"- bars complete through: {meta['complete_through']}; missing bars: {', '.join(meta['missing_bars']) or 'none'}\n"
    )
    if not rows:
        L.append("\nNo buy-side `risk_check` lines found yet — nothing to review.\n")
        return "".join(L)

    L.append("\n## Groups\n\n")
    head = "| group | n | " + " | ".join(f"{h}d matured / pending | {h}d mean xret | {h}d hit | {h}d MAE" for h in horizons) + " |"
    L.append(head + "\n|" + "---|" * (2 + 4 * len(horizons)) + "\n")
    for name, g in summary["groups"].items():
        cells = [name, str(g["n_candidates"])]
        for h in horizons:
            s = g[str(h)]
            hit = s["xret"]["hit_rate"]
            cells += [f"{s['matured']} / {s['pending']}", _pct(s["xret"]["mean"]), "—" if hit is None else f"{hit:.0%}", _pct(s["mae_mean"])]
        L.append("| " + " | ".join(cells) + " |\n")

    L.append("\n## Hypothesis checks (a − b, 95% CI, bootstrap clustered by decision date)\n\n")
    L.append("| a | b | h | metric | n_a / n_b | a − b | 95% CI |\n|---|---|---|---|---|---|---|\n")
    for c in summary["comparisons"]:
        r = c["result"]
        diff = _pct(r["diff"]) if r else "—"
        ci = f"[{_pct(r['ci95'][0])}, {_pct(r['ci95'][1])}]" + (" *" if r["ci_excludes_zero"] else "") if r else c["note"]
        L.append(f"| {c['a']} | {c['b']} | {c['horizon']} | {c['metric']} | {c['n_a']} / {c['n_b']} | {diff} | {ci} |\n")
    L.append(
        "\nStudy hypotheses being tested: (1) `entry_extension (only gate block)` − approved xret > 0 "
        "(blocked momentum keeps running); (2) `entry_price_gap (any)` − approved MAE < 0 with xret ≈ 0 "
        "(gap block mostly cuts drawdown). `*` = CI excludes zero — still only descriptive.\n"
    )

    L.append("\n## Candidates\n\n")
    L.append("| date | symbol | conviction | group | conditions | open | fresh_ask | " + " | ".join(f"{h}d xret" for h in horizons) + " |\n")
    L.append("|" + "---|" * (7 + len(horizons)) + "\n")
    for r in rows:
        cells = [r["date"], r["symbol"], str(r.get("conviction") or "—"), r["group"], ", ".join(r["conditions"]) or "—",
                 "—" if r["forward"].get("entry_open") is None else f"{r['forward']['entry_open']:.2f}",
                 "—" if r.get("fresh_ask") is None else f"{r['fresh_ask']:.2f}"]
        for h in horizons:
            f = r["forward"][str(h)]
            cells.append(_pct(f["xret"]) if f["status"] == "matured" else f"{f['status']} ({f['exit_date']})")
        L.append("| " + " | ".join(cells) + " |\n")
    return "".join(L)


# --------------------------------------------------------------------------- orchestration


def run_shadow_book(
    trade_log: Path,
    out_dir: Path,
    asof: date,
    horizons: list[int],
    bars: dict[str, Any] | None = None,
    now_ct: datetime | None = None,
) -> dict[str, Any]:
    lines, bad = load_trade_log(trade_log)
    cands, skipped = build_candidates(lines)
    cands = [c for c in cands if c.date <= asof.isoformat()]
    complete_through = last_complete_session(asof, now_ct)

    missing: list[str] = []
    rows: list[dict[str, Any]] = []
    if cands:
        _require_pandas()
        if bars is None:
            from friestrader.signal_study import fetch_bars

            start = date.fromisoformat(cands[0].date) - timedelta(days=7)
            bars = fetch_bars({c.symbol for c in cands} | {BENCHMARK}, start, asof)
        bench = bars.get(BENCHMARK)
        if bench is None:
            missing.append(BENCHMARK)
        for c in cands:
            df = bars.get(c.symbol)
            if df is None and c.symbol not in missing:
                missing.append(c.symbol)
            fw = forward_outcome(df, bench, date.fromisoformat(c.date), horizons, complete_through)
            rows.append({
                "date": c.date, "symbol": c.symbol, "proposal_date": c.proposal_date, "conviction": c.conviction,
                "position_action": c.position_action, "outcome": c.outcome, "group": c.group,
                "conditions": c.conditions, "reasons": c.reasons, "fresh_ask": c.fresh_ask,
                "thesis_price": c.thesis_price, "gap_pct": c.gap_pct, "extension_pct": c.extension_pct,
                "forward": fw,
            })

    summary = summarize(rows, horizons)
    by_group: dict[str, int] = {}
    for r in rows:
        by_group[r["group"]] = by_group.get(r["group"], 0) + 1
    meta = {
        "asof": asof.isoformat(),
        "complete_through": complete_through.isoformat(),
        "trade_log": str(trade_log),
        "lines": len(lines),
        "bad_lines": bad,
        "skipped": skipped,
        "n_candidates": len(rows),
        "by_group": by_group,
        "horizons": horizons,
        "missing_bars": sorted(missing),
        "matured": {str(h): sum(r["forward"][str(h)]["status"] == "matured" for r in rows) for h in horizons},
        "pending": {str(h): sum(r["forward"][str(h)]["status"] == "pending" for r in rows) for h in horizons},
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "shadow_book.json").write_text(
        json.dumps({"meta": meta, **summary, "candidates": rows}, indent=1, default=str), encoding="utf-8"
    )
    report_path = out_dir / "shadow_book.md"
    report_path.write_text(format_report(meta, summary, rows, horizons), encoding="utf-8")
    return {"meta": meta, "summary": summary, "rows": rows, "report_path": str(report_path)}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m friestrader.shadow_book", description=__doc__.split("\n\n")[0])
    p.add_argument("--repo-root", default=".")
    p.add_argument("--trade-log", default=None, help="Path to trade_log.jsonl (default <repo-root>/trade_log.jsonl).")
    p.add_argument("--asof", default=None, help="YYYY-MM-DD (default: today's America/Chicago date from friestrader.clock).")
    p.add_argument("--horizons", default=",".join(str(h) for h in DEFAULT_HORIZONS), help="Comma list, default 5,10,20.")
    p.add_argument("--out-dir", default=None, help="Default <repo-root>/reports/shadow_book/<asof>.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    trade_log = Path(args.trade_log).resolve() if args.trade_log else repo_root / "trade_log.jsonl"
    now_ct: datetime | None = None
    if args.asof:
        asof = date.fromisoformat(args.asof)
    else:
        now_ct = datetime.now(ZoneInfo(MARKET_TZ))
        asof = now_ct.date()
    horizons = sorted({int(h) for h in str(args.horizons).split(",") if h.strip()})
    if not horizons or min(horizons) < 1:
        print(json.dumps({"error": "--horizons must be positive integers"}), file=sys.stderr)
        return 2
    out_dir = Path(args.out_dir) if args.out_dir else repo_root / "reports" / "shadow_book" / asof.isoformat()
    try:
        res = run_shadow_book(trade_log, out_dir, asof, horizons, now_ct=now_ct)
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    m = res["meta"]
    print(json.dumps({
        "report": res["report_path"], "asof": m["asof"], "complete_through": m["complete_through"],
        "n_candidates": m["n_candidates"], "by_group": m["by_group"], "matured": m["matured"],
        "pending": m["pending"], "missing_bars": m["missing_bars"], "trade_log_found": trade_log.exists(),
    }))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
