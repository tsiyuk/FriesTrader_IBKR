"""Offline tests for the read-only shadow book (synthetic bars, no network)."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from friestrader.shadow_book import (
    build_candidates,
    classify_reason,
    last_complete_session,
    load_trade_log,
    main,
    parse_fresh_ask,
    run_shadow_book,
)

GAP_REASON = (
    "price gapped 6.20% above thesis-time price ($100.00 -> $106.20), exceeds entry_price_gap.max_pct (0.05) "
    "-- buy skipped this cycle"
)
EXT_REASON = (
    "price 14.10% above its 20-day average ($93.00 -> $106.11), exceeds entry_extension.max_extension_pct (0.12) "
    "-- buy skipped this cycle"
)


def test_classify_reason_texts() -> None:
    assert classify_reason(GAP_REASON) == ["entry_price_gap"]
    assert classify_reason(EXT_REASON) == ["entry_extension"]
    assert classify_reason("wash sale guard -- X was sold at a loss within the 30-day wash-sale window (2026-12-01)") == [
        "wash_sale_avoidance"
    ]
    assert classify_reason("sell re-entry lock — current price 51.2 is above the 50 it was sold at") == ["sell_reentry_lock"]
    assert classify_reason("earnings blackout -- next earnings 2027-01-20 (amc) is 2 trading days away") == [
        "earnings_blackout"
    ]
    assert classify_reason("earnings reported 2026-12-20 (bmo) after the 2026-12-18 thesis") == ["earnings_since_thesis"]
    assert classify_reason("no open slots this cycle (6 of 6 max already held/approved)") == ["no_open_slots"]
    assert classify_reason(
        "concurrent_positions_after (7) exceeds max_concurrent_positions (6) — cap filled; "
        "cash_remaining after trade ($10.00) would fall below min_cash_buffer_pct ($3000.00) of total_value"
    ) == ["max_concurrent_positions", "cash_buffer"]
    assert classify_reason("loss limit halt — daily/weekly drawdown breached") == ["entries_halted"]
    assert classify_reason("entry_gate.py failed to run — buy skipped this cycle") == ["script_failure"]
    assert classify_reason("weekend news invalidated thesis: guidance cut") == ["weekend_news"]
    assert classify_reason("early exit guard -- exit_existing within 5 trading days") == ["early_exit_guard"]
    assert classify_reason("something new") == ["other"]
    assert classify_reason(None) == ["other"]


def test_parse_fresh_ask() -> None:
    assert parse_fresh_ask(GAP_REASON) == pytest.approx(106.20)
    assert parse_fresh_ask(EXT_REASON) == pytest.approx(106.11)
    assert parse_fresh_ask("sell re-entry lock — current price $1,051.20 is above") == pytest.approx(1051.20)
    assert parse_fresh_ask("nothing here") is None


def _rc(d: str, sym: str, passed: bool, **kw: object) -> dict:
    return {"date": d, "timestamp": "08:38:00", "symbol": sym, "stage": "risk_check", "passed": passed,
            "proposal_date": kw.pop("proposal_date", "2026-12-01"), **kw}


def test_build_candidates_groups_lines() -> None:
    lines = [
        _rc("2026-12-02", "AAA", False, reason=GAP_REASON, conviction="high"),
        _rc("2026-12-02", "AAA", False, reason=EXT_REASON),
        _rc("2026-12-02", "BBB", True, conviction="medium", position_size_usd=3000),
        _rc("2026-12-02", "CCC", False, blocking_condition="entry_extension", fresh_ask=55.5, extension_pct=0.15,
            reason="free text"),
        _rc("2026-12-02", "DDD", False, reason="no open slots this cycle (6 of 6 max already held/approved)"),
        _rc("2026-12-02", "EEE", False, reason="position size $110.00 exceeds max_position_pct_of_account (0.20 -> cap $100.00)"),
        _rc("2026-12-02", "HELD", False, position_action="top_up", reason="already at or above target size — no top-up"),
        _rc("2026-12-02", "SOLD", False, reason="early exit guard -- exit_existing within 5 trading days"),
        {"date": "2026-12-02", "stage": "order", "symbol": "BBB"},
        _rc("2026-12-02", "", False, reason="no symbol"),
    ]
    cands, skipped = build_candidates(lines)
    by = {c.symbol: c for c in cands}
    assert set(by) == {"AAA", "BBB", "CCC", "DDD", "EEE", "HELD"}
    assert by["AAA"].group == "gate_blocked" and by["AAA"].conditions == ["entry_price_gap", "entry_extension"]
    assert by["AAA"].fresh_ask == pytest.approx(106.20) and by["AAA"].thesis_price == pytest.approx(100.0)
    assert by["AAA"].conviction == "high"
    assert by["BBB"].group == "approved" and by["BBB"].outcome == "approved"
    assert by["CCC"].conditions == ["entry_extension"] and by["CCC"].fresh_ask == pytest.approx(55.5)
    assert by["CCC"].extension_pct == pytest.approx(0.15)
    assert by["DDD"].group == "capacity_blocked"
    assert by["EEE"].group == "capacity_blocked" and by["EEE"].fresh_ask is None  # "-> cap $100" is not a price
    assert by["HELD"].group == "top_up"
    assert skipped == {"no_symbol_or_date": 1, "sell_side": 1}


def test_load_trade_log_tolerates_missing_and_bad(tmp_path: Path) -> None:
    assert load_trade_log(tmp_path / "nope.jsonl") == ([], 0)
    p = tmp_path / "t.jsonl"
    p.write_text('{"a": 1}\nnot json\n\n[1,2]\n', encoding="utf-8")
    lines, bad = load_trade_log(p)
    assert lines == [{"a": 1}] and bad == 2


def test_last_complete_session() -> None:
    ct = ZoneInfo("America/Chicago")
    assert last_complete_session(date(2026, 12, 28), datetime(2026, 12, 28, 9, 0, tzinfo=ct)) == date(2026, 12, 24)
    assert last_complete_session(date(2026, 12, 28), datetime(2026, 12, 28, 16, 0, tzinfo=ct)) == date(2026, 12, 28)
    assert last_complete_session(date(2026, 12, 27), None) == date(2026, 12, 24)  # Sunday -> last session


# ------------------------------------------------------------------ forward outcomes (needs pandas)


def _bars(days: list[date], start: float, step: float, low_dip: float = 0.0):
    pd = pytest.importorskip("pandas")
    rows = []
    px = start
    for _ in days:
        rows.append({"Open": px, "High": px * 1.01, "Low": px * (1 - low_dip), "Close": px * (1 + step), "Volume": 1e6})
        px = px * (1 + step)
    return pd.DataFrame(rows, index=pd.to_datetime(days))


def _sessions(start: date, n: int) -> list[date]:
    from friestrader.calendar import add_trading_days

    return [add_trading_days(start, i) for i in range(n)]


def test_forward_outcomes_pending_and_matured_across_holiday(tmp_path: Path) -> None:
    pytest.importorskip("pandas")
    days = _sessions(date(2026, 12, 18), 12)  # spans Christmas and New Year
    bars = {
        "QQQ": _bars(days, 500.0, 0.0),  # flat benchmark: xret == ret
        "RUN": _bars(days, 100.0, 0.01, low_dip=0.02),
        "FLAT": _bars(days, 50.0, 0.0, low_dip=0.05),
    }
    log = tmp_path / "trade_log.jsonl"
    log.write_text(
        "\n".join(json.dumps(x) for x in [
            _rc("2026-12-18", "RUN", False, reason=EXT_REASON),
            _rc("2026-12-18", "FLAT", True),
        ]) + "\n",
        encoding="utf-8",
    )
    asof = days[-1]  # 12 sessions in: 5d and 10d matured, 20d pending
    res = run_shadow_book(log, tmp_path / "out", asof, [5, 10, 20], bars=bars)
    rows = {r["symbol"]: r for r in res["rows"]}
    run5 = rows["RUN"]["forward"]["5"]
    # 5d exit = close of add_trading_days(12-18, 4) = 2026-12-24 (Christmas skipped later, not before)
    assert run5["exit_date"] == "2026-12-24" and run5["status"] == "matured"
    assert run5["ret"] == pytest.approx(1.01**5 - 1)
    assert run5["xret"] == pytest.approx(run5["ret"])
    assert run5["mae"] == pytest.approx(-0.02)
    assert rows["RUN"]["forward"]["10"]["exit_date"] == "2027-01-04"  # skips 12-25 and 01-01
    assert rows["RUN"]["forward"]["20"]["status"] == "pending"
    assert rows["FLAT"]["forward"]["5"]["mae"] == pytest.approx(-0.05)
    assert res["meta"]["matured"] == {"5": 2, "10": 2, "20": 0}
    assert res["meta"]["pending"] == {"5": 0, "10": 0, "20": 2}
    md = Path(res["report_path"]).read_text(encoding="utf-8")
    assert "Shadow book" in md and "pending (" in md and "entry_extension (only gate block)" in md
    data = json.loads((tmp_path / "out" / "shadow_book.json").read_text(encoding="utf-8"))
    assert data["meta"]["n_candidates"] == 2
    # fewer than 5 decision dates -> comparison reported as insufficient, not a fake CI
    assert all(c["result"] is None for c in data["comparisons"])


def test_comparison_ci_with_enough_dates(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")
    days = _sessions(date(2026, 11, 2), 40)
    bars = {"QQQ": _bars(days, 500.0, 0.0), "UP": _bars(days, 100.0, 0.01), "DN": _bars(days, 100.0, -0.005)}
    lines = []
    for d in days[:8]:
        lines.append(_rc(d.isoformat(), "UP", False, reason=EXT_REASON))
        lines.append(_rc(d.isoformat(), "DN", True))
    log = tmp_path / "trade_log.jsonl"
    log.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    res = run_shadow_book(log, tmp_path / "out", days[-1], [5], bars=bars)
    comp = next(c for c in res["summary"]["comparisons"]
                if c["a"] == "entry_extension (only gate block)" and c["metric"] == "xret")
    assert comp["n_a"] == 8 and comp["n_b"] == 8
    assert comp["result"]["diff"] > 0 and comp["result"]["ci_excludes_zero"]
    assert pd is not None


def test_main_with_missing_trade_log_is_empty_not_a_crash(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--repo-root", str(tmp_path), "--asof", "2027-01-04", "--out-dir", str(tmp_path / "o")])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["n_candidates"] == 0 and out["trade_log_found"] is False
    assert "nothing to review" in (tmp_path / "o" / "shadow_book.md").read_text(encoding="utf-8")


def test_template_example_block_line_parses() -> None:
    template = Path(__file__).resolve().parents[1] / "trade_log_template.jsonl"
    lines, bad = load_trade_log(template)
    assert bad == 0
    cands, _ = build_candidates(lines)
    gapper = next(c for c in cands if c.symbol == "GAPPER")
    assert gapper.group == "gate_blocked" and gapper.conditions == ["entry_price_gap"]
    assert gapper.fresh_ask == pytest.approx(89.0) and gapper.thesis_price == pytest.approx(84.1)
    assert gapper.gap_pct == pytest.approx(0.058264)
