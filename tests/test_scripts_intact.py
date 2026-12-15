"""Sanity tests verifying all 7 original scripts/*.py run intact and emit valid JSON."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"


def _run_script(script_name: str, args: list[str], stdin_data: str | None = None) -> dict | list:
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name), *args],
        input=stdin_data,
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_stop_loss_script() -> None:
    res = _run_script(
        "stop_loss.py",
        [
            "--average-cost",
            "100.0",
            "--current-price",
            "92.0",
            "--mode",
            "fixed",
            "--hard-stop-pct",
            "0.07",
        ],
    )
    assert res["triggered"] is True
    assert res["action"] == "sell_full_position"


def test_take_profit_script() -> None:
    res = _run_script(
        "take_profit.py",
        [
            "--average-cost",
            "100.0",
            "--current-price",
            "132.0",
            "--quantity",
            "40",
            "--tiers",
            "0.15:0.25,0.30:0.25,0.50:0.25",
        ],
    )
    assert res["triggered"] is True
    assert len(res["fired_this_cycle"]) == 2


def test_conviction_trim_script() -> None:
    res = _run_script(
        "conviction_trim.py",
        [
            "--conviction",
            "medium",
            "--current-position-value",
            "2000",
            "--target-size",
            "1200",
            "--overweight-trigger-pct",
            "0.25",
            "--prior-consecutive-overweight-cycles",
            "2",
            "--min-overweight-conviction-cycles",
            "3",
        ],
    )
    assert res["triggered"] is True
    assert res["trim_dollar_amount"] == 800.0


def test_entry_gate_script() -> None:
    res = _run_script(
        "entry_gate.py",
        [
            "--fresh-ask",
            "101.0",
            "--thesis-price",
            "100.0",
            "--entry-price-gap-max-pct",
            "0.03",
            "--daily-closes",
            "98,99,100,101",
            "--max-extension-pct",
            "0.10",
            "--today",
            "2026-08-10",
        ],
    )
    assert res["passed"] is True
    assert res["action"] == "buy_ok"


def test_pnl_pct_script() -> None:
    res = _run_script(
        "pnl_pct.py",
        [
            "--daily-realized-usd",
            "-200",
            "--weekly-realized-usd",
            "-400",
            "--net-deposits-usd",
            "10000",
            "--daily-limit-pct",
            "0.05",
            "--weekly-limit-pct",
            "0.10",
        ],
    )
    assert res["entries_halted"] is False


def test_rank_and_position_sizing_scripts() -> None:
    candidates = json.dumps(
        [
            {"symbol": "AAA", "group": "new", "conviction": "medium", "risk_flags": [], "pct_below_52wk_high": 0.1},
            {"symbol": "BBB", "group": "new", "conviction": "high", "risk_flags": [], "pct_below_52wk_high": 0.2},
        ]
    )
    ranked = _run_script("rank_candidates.py", [], stdin_data=candidates)
    assert [c["symbol"] for c in ranked] == ["BBB", "AAA"]

    sized = _run_script(
        "position_sizing.py",
        [
            "--total-value",
            "10000",
            "--cash-start",
            "10000",
            "--concurrent-positions-start",
            "0",
            "--max-position-pct",
            "0.20",
            "--max-concurrent-positions",
            "4",
            "--min-cash-buffer-pct",
            "0.10",
            "--min-top-up-usd",
            "5",
            "--min-top-up-pct-of-target",
            "0.10",
            "--conviction-pct",
            "high:0.20,medium:0.12,low:0.06",
        ],
        stdin_data=json.dumps(ranked),
    )
    assert len(sized["results"]) == 2
    assert sized["results"][0]["passed"] is True
    assert sized["results"][0]["dollar_amount"] == 2000.0
