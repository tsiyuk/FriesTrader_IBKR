---
name: friestrader-phase-b
description: >-
  Run FriesTrader Phase B post-open re-verification, deterministic risk
  enforcement via scripts/*.py, safety-gated order review/execution, and audit
  logging. Use when executing PHASE_B_TASK.md or a scheduled Phase B run.
---

# FriesTrader Phase B (Risk Enforcement & Gated Execution)

Performs **Steps 0 and 4–9** of [PHASE_B_TASK.md](../../../PHASE_B_TASK.md).

## Hard Rules

- **NEVER** modify `execution.mode`, `broker.environment`, or any threshold in [risk_rules.json](../../../risk_rules.json).
- **NEVER** hand-compute stop-loss, take-profit, conviction trim, entry gate, drawdown, rank, or sizing math — run `scripts/*.py` and read JSON stdout verbatim.
- **NEVER** call `place_equity_order` unless the live-order gate in `PHASE_B_TASK.md` Step 6/8 is open AND `SafetyGuard` permits transmission.

## Procedure

1. **Get real `America/Chicago` date, weekday, and time:**
   - Use the project's active/configured Python environment: `python -m friestrader.clock` (or `<venv>/bin/python -m friestrader.clock` such as `.venv/bin/python` or `moomoo_env/bin/python`; `<venv>\Scripts\python.exe -m friestrader.clock` on Windows; fallback `python3 -m friestrader.clock`).
   - Record `date`, `timestamp` (`HH:mm:ss`), and `is_monday` (for Step 7's weekend-gap search).
2. **Confirm broker state & load fresh files (Step 0):**
   - Call `broker_health` first via MCP and inspect `environment`, `execution_mode`, `default_order_type`, `limit_collar_bps`, `order_transmission_allowed`, and `skip_dry_run_cycle_check_in_paper`.
   - Read [risk_rules.json](../../../risk_rules.json), `pending_proposals.jsonl`, and `trade_log.jsonl` fresh from disk.
   - Enforce `proposal_date` idempotency and compute distinct `cycle_summary` `dry_run` date count.
3. **Classify & enforce sell-side risk (Steps 4–6):**
   - Snapshot `get_equity_positions`, run `early_exit_guard` on `exit_existing`, run `stop_loss.py`, `take_profit.py`, and `conviction_trim.py` (computing `target_size = position_sizing.conviction_tier_pct[conviction] * total_value` fresh from `risk_rules.json`, defaulting to `0.20/0.12/0.06` if absent).
   - Execute any triggered sells in Step 6 priority order via `review_equity_order` -> live-order gate (respecting `broker_health().order_transmission_allowed` and the paper-only `skip_dry_run_cycle_check_in_paper` bypass; never bypass in `environment == "live"`) -> `place_equity_order` (with deterministic `uuid5` `ref_id`; when `default_order_type == "limit_collar"`, the broker adapter automatically applies ±`limit_collar_bps` bps protective limits) -> `get_equity_orders` confirmation.
   - Re-pull `get_portfolio` and `get_equity_positions` after Step 6 sells.
4. **Enforce buy-side gate, ranking, sizing & execution (Steps 7–8):**
   - Run Monday weekend-gap news check if `is_monday` is true.
   - Run `entry_gate.py` per candidate using `get_earnings_results`'s deterministic `trading_days_to_next_earnings` (or `python -m friestrader.clock --trading-days-to <date>`) instead of counting trading days by hand, and run `pnl_pct.py` for daily/weekly drawdown halt checks.
   - On every buy-gate block, each `risk_check` `passed: false` line also carries the structured fields from PHASE_B_TASK.md Step 7 — `blocking_condition` (the entry_gate key), `fresh_ask`, `thesis_price`, and `gap_pct` / `extension_pct` / `moving_avg` copied **verbatim** from `entry_gate.py`'s JSON (never recomputed). They feed the read-only `friestrader-shadow-book` review; never run that review inside a trading run or let it influence this cycle's decisions.
   - Pipe candidates through `rank_candidates.py | position_sizing.py` verbatim, passing `--conviction-pct` from `broker_health.conviction_pct_arg` (or `risk_rules.json` `position_sizing.conviction_tier_pct` read fresh; defaults `"high:0.20,medium:0.12,low:0.06"`).
   - Execute approved buys via `review_equity_order` -> live-order gate (`order_transmission_allowed` + paper-only `skip_dry_run_cycle_check_in_paper`) -> `place_equity_order` -> `get_equity_orders`. Handle `INSUFFICIENT_FOR_WHOLE_SHARE` and `INSUFFICIENT_PAPER_BUDGET` alerts verbatim as rejected (`"placed": false`).
5. **Log & verify (Step 9):**
   - Append all stage entries and one final `cycle_summary` line to `trade_log.jsonl`.
   - Regenerate `trade_log_recent.md` summarizing only what actually occurred this cycle.
   - Commit & push (when the checkout is a git repo): `python -m friestrader.git_sync --message "Phase B run <date> <timestamp>" --paths trade_log.jsonl trade_log_recent.md pending_proposals.jsonl journal`. It pushes `HEAD` to the **current branch's upstream** (never hard-coded `main`), retries once via `pull --rebase --autostash`, keeps the commit local on detached HEAD, and never force-pushes. Report its JSON (`committed`, `pushed`, `target_branch`, `error`) verbatim; exit 1 = stop and report, don't retry with raw git.
   - Finish with `python -m friestrader.heartbeat --format text` (read-only) and include its Overall line plus any `WARNING:` lines (stale phase, unpushed commits, uncommitted run artifacts) in the final summary.
