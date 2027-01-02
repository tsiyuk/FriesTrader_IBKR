---
name: friestrader-phase-a
description: >-
  Run FriesTrader Phase A daily equity screening and thesis generation against
  the active MCP broker without placing or reviewing orders. Use when executing
  PHASE_A_TASK.md or a scheduled Phase A screening task.
---

# FriesTrader Phase A (Screen & Thesis Only)

Performs **only Steps 1–3** of [PHASE_A_TASK.md](../../../PHASE_A_TASK.md).

## Hard Stop

- **NEVER** call `review_equity_order`, `place_equity_order`, or `cancel_equity_order`.
- **NEVER** read or rely on `execution.mode` to place trades or modify `risk_rules.json` / `trade_log.jsonl`.

## Procedure

1. **Get real `America/Chicago` date and time** via shell (works on Windows, macOS, and Linux):
   - Use the project's active/configured Python environment: `python -m friestrader.clock` (or `<venv>/bin/python -m friestrader.clock` such as `.venv/bin/python` or `moomoo_env/bin/python`; `<venv>\Scripts\python.exe -m friestrader.clock` on Windows; fallback `python3 -m friestrader.clock`).
   - Use its `date` (`YYYY-MM-DD`) and `timestamp` (`HH:mm:ss`) on every JSONL line written.
   - Keep its `is_quad_witching` flag: when `true`, annotate every `volume_spike` `signal_check` with ` [quad_witching: expiry/index-rebalance volume]` and never cite that volume as catalyst evidence (PHASE_A_TASK.md Step 2/3). Thresholds and the magnitude score are unchanged.
2. **Confirm broker state:** Call `broker_health` via MCP and verify the active `broker` and `environment` (`paper` vs `live`).
3. **Read rules fresh:** Read [risk_rules.json](../../../risk_rules.json) fresh from disk (do not cache across runs).
4. **Execute Steps 1–3 of `PHASE_A_TASK.md` in full:**
   - **Step 1 (Universe):** Pull `universe.watchlist_name` via `get_watchlists` + `get_watchlist_items` (automatically falls back to [universe.json](../../../universe.json) if configured), merge additive `run_scan`, call `get_research_inbox(sync_remote=True)` to merge active non-expired user research ideas (`"source": "research_inbox"`, capped at `universe.research_inbox_max_candidates`, currently 15, zero filter exemptions), always include open positions from `get_equity_positions`, pull `get_equity_fundamentals`, `get_equity_quotes`, and ~300 calendar days of `get_equity_historicals`, and apply every universe filter mechanically.
   - **Step 2 (Signals):** Check 60-calendar-day move, volume spike, and 52-week extreme distance against `signal_thresholds`; cap searches at `cadence.news_search_budget_per_cycle` by magnitude score; always research held positions separately (pulling each held symbol's immediately prior thesis first) plus check litigation and governance history.
   - **Step 3 (Thesis):** Rate `conviction` (`high`/`medium`/`low`) strictly per rubric, include `get_earnings_results` EPS comparison (using its deterministic `trading_days_since_last_earnings` or `python -m friestrader.clock --trading-days-to <date>` instead of hand-counting NYSE trading days), `risk_flags`, `pct_below_52wk_high` (for `long`), `sources`, and `new_fact_date` when required by `early_exit_guard`. If `substack_feeds.json` has public feeds configured, **always** call read-only `get_substack_posts(lookback_days=7, max_posts=10)` once to review the past 7 days of relevant blogger macro/market/sector commentary (posts are auto-tagged with `matched_categories`), and optionally call `get_substack_posts(symbols=[...], match_mode="soft"|"broad", categories=[...], lookback_days=30)` for multilingual alias or sector-level deep-dives on qualifying candidates/holdings. Evaluate any `counter_points` from `research_inbox` ideas too. Secondary commentary & inbox notes never satisfy `high`'s primary/wire source requirement alone and never override mechanical filters, official EPS data, `risk_rules.json`, or `scripts/*.py`.
5. **Overwrite `pending_proposals.jsonl` & report:** Write all `screened` (each with this run's own `latest_close` reference price), `thesis`, and the 5 ordered `summary` bucket lines (`rejected`, `no_signal`, `avoid`, `long`, `exit_existing`). Verify every line parses as valid JSON. Include a 1-line **Substack RSS check** (feeds fetched, 7d post count, whether cited) and a 1-line **Research Inbox check** (active symbols merged, untriaged raw notes if any) in your run summary.
6. **Archive to the append-only decision journal:** run `python -m friestrader.decision_journal archive` (same interpreter as the clock helper) and report its `status`, `run_id`, and any `warnings` verbatim. Never edit `journal/` by hand; on `"status": "error"` fix this run's `pending_proposals.jsonl` and retry once.
7. **Commit locally (only when the checkout is a git repo):**
   - `python -m friestrader.git_sync --no-push --message "Phase A run <date> <timestamp>" --paths pending_proposals.jsonl journal` (allowlisted artifacts only; never run checkout/reset/stash/force-push). Phase B's commit step pushes it.
