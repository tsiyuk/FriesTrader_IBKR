# FriesTrader Workspace Rules (Antigravity / AGY)

These rules govern every automated and interactive trading session inside this repository.

## Non-Negotiable Safety Rules

1. **Never modify `risk_rules.json` or `scripts/*.py` during trading runs.** Only a human operator may change `execution.mode`, `broker.environment`, or any numeric threshold.
2. **Never hand-compute risk math.** Always invoke the 7 deterministic stdlib scripts under `scripts/` (`stop_loss.py`, `take_profit.py`, `conviction_trim.py`, `entry_gate.py`, `pnl_pct.py`, `rank_candidates.py`, `position_sizing.py`) and read their JSON stdout verbatim.
3. **Always verify broker & environment first.** Call `broker_health` at the start of every Phase A or Phase B run to confirm the active `broker` (`moomoo`, etc.) and `environment` (`paper` vs `live`).
4. **Use the cross-platform clock helper for real dates/times and trading-day math.** Run the project's active/configured Python environment (`python -m friestrader.clock` when a venv is active, or `<venv>/bin/python -m friestrader.clock` such as `.venv/bin/python` or `moomoo_env/bin/python`; on Windows `<venv>\Scripts\python.exe -m friestrader.clock`; fallback `python3 -m friestrader.clock`) to get the real `America/Chicago` `date`, `weekday`, `timestamp`, `is_monday`, and `is_nyse_trading_day` rather than guessing. For earnings trading-day counts, use `get_earnings_results`'s `trading_days_to_next_earnings` / `trading_days_since_last_earnings` fields or pass `--trading-days-to YYYY-MM-DD` to `friestrader.clock` instead of counting by hand.
5. **Phase A hard stop:** During Phase A (`PHASE_A_TASK.md`), NEVER call `review_equity_order`, `place_equity_order`, or `cancel_equity_order`, NEVER check or alter `execution.mode`, and NEVER modify `trade_log.jsonl`.
6. **Respect `SafetyGuard` errors:** If `place_equity_order` returns `{"blocked": true, ...}` from `SafetyGuard`, log the exact block reason and stop — never try to bypass safety environment variables.

## Project Skills

Use these project skills when executing workflows:
- **`friestrader-phase-a`**: Daily after-close universe screening & thesis generation (`PHASE_A_TASK.md`, Steps 1–3).
- **`friestrader-phase-b`**: Daily post-open re-verification, deterministic risk enforcement, gated execution, and logging (`PHASE_B_TASK.md`, Steps 0 & 4–9).
- **`friestrader-idea-triage`**: Fact-check pasted or mobile-forwarded social/news tips and save expiring US-listed candidate ideas into `research_inbox.jsonl`.
- **`friestrader-smoke`**: Zero-order OpenD / broker connectivity and market-data health check (`friestrader-smoke`).
