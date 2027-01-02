# FriesTrader (Multi-Broker MCP Edition — Moomoo SG Paper-First)

_Forked from [YizhiSong/FriesTrader](https://github.com/YizhiSong/FriesTrader), Copyright (c) 2026 Yizhi Song, MIT License._

An AI trading agent built to run cheap and auditable on its own, adapted from
the original Robinhood MCP pipeline into a **broker-agnostic MCP server**
starting with **Moomoo SG (`FUTUSG`, OpenD paper trading first)** while
keeping a clean plugin boundary for **IBKR Pro, Webull SG, Longbridge SG,
or Alpaca** (see [`docs/ADDING_A_BROKER.md`](docs/ADDING_A_BROKER.md)).

Every trade signal, stop-loss, take-profit, entry gate, ranking, and
position-sizing decision still runs through the original **7 deterministic
stdlib-only Python scripts in [`scripts/`](scripts/)**, and all order
submission is additionally protected by code-level safety gates in
[`src/friestrader/safety.py`](src/friestrader/safety.py).

## Why this is safer than it sounds

- **Deterministic risk math the LLM cannot override** — `stop_loss.py`,
  `take_profit.py`, `conviction_trim.py`, `entry_gate.py`, `pnl_pct.py`,
  `rank_candidates.py`, and `position_sizing.py` remain unchanged and
  compute every threshold mechanically from CLI args.
- **Hard code-level safety gates (`SafetyGuard`)**:
  - **Phase A isolation**: `--phase a` / `FRIESTRADER_READ_ONLY=true` does
    not even register `review_equity_order`, `place_equity_order`, or
    `cancel_equity_order` on the MCP server.
  - **Dry-run by default**: `execution.mode` in `risk_rules.json` starts at
    `"dry_run"` and requires at least `dry_run_min_cycles_before_live`
    distinct validated dates in `trade_log.jsonl`.
  - **Paper vs. Live isolation**: Moomoo defaults to `TrdEnv.SIMULATE`
    (`paper`) and refuses `TrdEnv.REAL` (`live`) unless **all** of
    `risk_rules.json["execution"]["mode"] == "live"`,
    `risk_rules.json["broker"]["environment"] == "live"`,
    `FRIESTRADER_ENV=live`, `FRIESTRADER_ALLOW_LIVE_ORDERS=true`,
    `FRIESTRADER_READ_ONLY=false`, and dry-run cycles >= threshold are
    true simultaneously.
  - **Long-only & whole-share guards**: prevents accidental short selling
    and rounds dollar-sized orders down to whole shares when
    `fractional_shares_enabled` is `false`.
  - **Idempotent `ref_id`**: passes deterministic `uuid5` `ref_id` into
    Moomoo's order `remark` and checks existing orders before placing to
    prevent duplicates on retry.

## Architecture

```mermaid
graph TD
    Claude[Claude Code / Phase A or Phase B] -- MCP stdio --> MCP[friestrader-mcp]
    MCP --> Service[TradingService + SafetyGuard]
    Service --> Reg[BrokerRegistry]
    Reg --> Moomoo[MoomooBroker - FUTUSG OpenD]
    Reg --> Future[IBKR Pro / Webull / Longbridge / Alpaca]
    Service -. fallback & enrichment .-> YF[YFinanceDataProvider]
    Service -. watchlist fallback .-> UNI[universe.json]
    Service -. PnL fallback .-> LOG[trade_log.jsonl]
    RR[risk_rules.json] --> S[scripts/*.py deterministic risk math]
```

## Requirements

- **Moomoo account + Futu/Moomoo OpenD gateway** running locally
  (`127.0.0.1:11111`, paper trading `SIMULATE` is supported with zero
  brokerage commission).
- **Python 3.11+** (Windows, macOS, or Linux).
- **Google Antigravity (AGY Desktop App / `agy` CLI)** or **[Claude Code](https://claude.com/claude-code)** (or any MCP-compatible agent client).

## Quickstart (Moomoo SG Paper Trading)

### 1. Install `friestrader` and optional Moomoo/Market-Data extras

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[moomoo,data,dev]"
```

> Unit tests and the built-in `mock` broker only require core dependencies
> (`pip install -e ".[dev]"`). `moomoo-api`, `pandas`, and `yfinance` are
> optional extras.

### 2. Start OpenD & verify connectivity (zero orders placed)

Launch Moomoo **OpenD** on your machine, sign in (port `11111` by default),
copy `.env.example` to `.env`, review `risk_rules.json` and `universe.json`,
and run the cross-platform clock check + read-only smoke test:

```bash
cp .env.example .env
python -m friestrader.clock
friestrader-smoke --broker moomoo --symbol AAPL
```

You can also verify the full MCP stack without OpenD running using the
in-memory `mock` broker:

```bash
friestrader-smoke --broker mock --symbol AAPL
pytest -v
```

### 2b. Optional: Read-only portfolio correlation & risk check (`quant-trading-math`)

Install the optional `quant` extra (powered by
[`51bodila/quant-trading-math`](https://github.com/51bodila/quant-trading-math))
to inspect portfolio correlation, Ledoit-Wolf shrinkage covariance, PCA factor
concentration, effective independent bets, beta/CAPM alpha vs. `QQQM`, and
95% parametric VaR / Expected Shortfall — **100% read-only (0 orders)**,
leaving `scripts/*.py` and MCP trading tools untouched:

```bash
pip install -e ".[quant]"
# Auto-select live positions -> paper_seed_positions.json -> default watchlist
friestrader-risk-check --broker moomoo --benchmark QQQM
# Explicit sources / JSON output
friestrader-risk-check --broker moomoo --source seed
friestrader-risk-check --broker moomoo --source watchlist --json
```

Read-only **Step 2 signal event study** (yfinance daily bars, no broker, 0 orders;
thresholds read from `risk_rules.json`, `scripts/entry_gate.py` invoked verbatim;
descriptive evidence only — never a basis for changing thresholds without human
approval). Output goes to `reports/signal_study/<end>/` (git-ignored); findings
are summarised in `docs/research/`:

```bash
pip install -e ".[data,quant]"
friestrader-signal-study --years 2 --control-file research/control_pools/nasdaq100_2026-12-21.txt
```

Read-only **shadow book** (forward check of Phase B's gate decisions, 0 orders): groups
`trade_log.jsonl`'s buy-side `risk_check` lines into one candidate per (decision date,
symbol) — approved / gate-blocked / capacity-blocked / ... — and follows each from the
decision-day open to the close 5/10/20 trading days later vs QQQ (MAE from intraday lows).
Unfinished horizons are listed as pending with their due date. It tests the signal study's
two hypotheses (entry_extension blocks keep running; entry_price_gap blocks mostly cut
drawdown) on live data; run it by hand or weekly, never inside a Phase A/B run, and never
change thresholds from it without explicit human approval. Output:
`reports/shadow_book/<asof>/` (git-ignored).

```bash
pip install -e ".[data,quant]"
friestrader-shadow-book                      # as of today's America/Chicago date
friestrader-shadow-book --asof 2027-02-01 --horizons 5,10,20
```

Phase A also reads `is_quad_witching` from `python -m friestrader.clock` (quarterly
Mar/Jun/Sep/Dec expiration, holiday-shifted) and annotates volume-spike signals on those
sessions — annotation only, no threshold or scoring change.

### 2c. Optional: Free/public Substack RSS feeds (`get_substack_posts`)

Track free Substack columns with stdlib-only RSS/Atom parsing (zero extra dependencies, zero login) and expose them to Phase A research via the read-only `get_substack_posts` MCP tool:

```bash
# Accepts homepage URL, /p/... article URL, @handle, or direct /feed URL
friestrader-substack --add https://example.substack.com --tags ai,semis
friestrader-substack --list
friestrader-substack --list-categories
friestrader-substack --days 7 --max-posts 10
# Multilingual soft match (default: tickers + Chinese/English aliases), broad (+ sector keywords), or strict
friestrader-substack --symbols AAPL,QQQ,SOXX,SPY --match-mode soft --days 30
friestrader-substack --symbols AVGO --match-mode broad --days 14
friestrader-substack --categories semiconductors,macro --days 14
```

### 2d. Optional: Research Idea Inbox & mobile forwarding (`get_research_inbox`)

Capture social posts or theme tips into an expiring JSONL inbox (`research_inbox.jsonl`) with zero extra dependencies; Phase A merges active non-expired tickers (`"source": "research_inbox"`, capped at 5) through every Step 1–3 mechanical filter:

```bash
friestrader-idea --list
friestrader-idea --add "Raw social/news note..." --title "Short title" --symbols CRL --counter "Risk 1" --ttl-days 21
friestrader-idea --sync   # Optional: pulls GitHub Secret Gist comments or private Telegram Bot updates
```

### 3a. Connect to Google Antigravity (AGY) — Recommended

This repo includes native AGY workspace rules ([`AGENTS.md`](AGENTS.md)),
three project skills (`.agents/skills/`), plugin scaffolding
(`.agents/plugins/`), and a cross-platform MCP config generator:

```bash
friestrader-agy-setup
```

Then enable the `friestrader` plugin (`agy plugin enable friestrader` or
**Plugins > Installed** in the AGY Desktop App) and configure
**Scheduled Tasks (`/schedule`)** in `America/Chicago` timezone. See the
complete walkthrough in [`docs/RUNNING_WITH_AGY.md`](docs/RUNNING_WITH_AGY.md).

### 3b. Or connect to Claude Code via MCP

Copy [`mcp-config.example.json`](mcp-config.example.json) into your Claude
Code MCP configuration (updating `/path/to/FriesTrader_IBKR` to your local
path):

- **`friestrader-phase-a`**: launches `friestrader-mcp --phase a` (14
  read-only tools only; order tools are completely hidden).
- **`friestrader-phase-b`**: launches `friestrader-mcp --phase b` (17 tools;
  `review_equity_order` works in `dry_run`, while `place_equity_order`
  stays hard-blocked by `SafetyGuard` until you manually enable both
  `execution.mode = "live"` in `risk_rules.json` and
  `FRIESTRADER_ALLOW_PAPER_ORDERS=true`).

## Configuration Guide

- [`risk_rules.json`](risk_rules.json):
  - `broker.provider`: `"moomoo"` (or `"mock"`, or a custom broker you add).
  - `broker.environment`: `"paper"` (`TrdEnv.SIMULATE`) or `"live"` (`TrdEnv.REAL`).
  - `broker.security_firm`: `"FUTUSG"` for Moomoo SG (`FUTUSECURITIES` HK,
    `FUTUINC` US, `FUTUAU` AU, `FUTUCA` CA, `FUTUMY` MY, `FUTUJP` JP).
  - `broker.fractional_shares_enabled`: `false` by default for Moomoo OpenD
    whole-share ordering.
  - `wash_sale_avoidance.enabled`: `false` by default for Singapore /
    non-US residents (set `true` and fill `linked_accounts` if you are a US
    taxpayer).
- [`universe.json`](universe.json): local watchlist mirror used seamlessly
  if a watchlist isn't found in your broker or when plugging in a broker
  without a watchlist API (such as IBKR).
- [`.env.example`](.env.example): runtime secrets/gates
  (`FRIESTRADER_ALLOW_PAPER_ORDERS`, `FRIESTRADER_ALLOW_LIVE_ORDERS`,
  `MOOMOO_HOST`, `MOOMOO_PORT`, `MOOMOO_UNLOCK_PASSWORD`). Never commit
  `.env`.

## Adding IBKR Pro, Webull SG, Longbridge SG, or Alpaca

See [`docs/ADDING_A_BROKER.md`](docs/ADDING_A_BROKER.md) for the exact
`BrokerAdapter` interface, `BrokerCapabilities` flags, `@register_broker`
example, and automatic `TradingService` fallbacks.

## Running Daily Phase A & Phase B

- **Phase A (Screen & Thesis — ~4:30pm US Central after close)**: hand
  Claude Code [`PHASE_A_TASK.md`](PHASE_A_TASK.md) with
  `friestrader-phase-a` attached. Outputs `pending_proposals.jsonl` and
  archives it into the append-only decision journal
  (`journal/decisions-YYYY-MM.jsonl`, via `python -m friestrader.decision_journal archive`).
- **Phase B (Re-verify, Risk Check, Order Execution — ~8:35am US Central
  shortly after open)**: hand Claude Code [`PHASE_B_TASK.md`](PHASE_B_TASK.md)
  with `friestrader-phase-b` attached. Runs [`scripts/*.py`](scripts/)
  verbatim and appends to `trade_log.jsonl` + `trade_log_recent.md`, then
  commits/pushes to the current branch via `python -m friestrader.git_sync`.
- **Heartbeat (read-only, any time)**: `python -m friestrader.heartbeat --format text`
  flags missed Phase A/B runs, unpushed commits, and uncommitted run artifacts.

### Routine prompt templates

#### Phase A prompt

```
You are running the DAILY automated Phase A step (screening & thesis only) against the configured broker in risk_rules.json (using the read-only friestrader-phase-a MCP server). PHASE_A_TASK.md in this checkout is the full source-of-truth spec for what to do (Steps 1-3) — read and follow it exactly.

Do all the work yourself in this session. Don't spawn subagents.

First, call broker_health to confirm active broker and paper/live environment, and determine today's REAL date, day-of-week, and time-of-day in America/Chicago via Bash:
TZ='America/Chicago' date +'%Y-%m-%d'
TZ='America/Chicago' date +'%A'
TZ='America/Chicago' date +'%H:%M:%S'
Use the date as 'date' and time-of-day as 'timestamp' (HH:mm:ss) on every line you write.

Read risk_rules.json fresh from this checkout every run. Follow PHASE_A_TASK.md's Steps 1-3 exactly, overwrite pending_proposals.jsonl, and do NOT touch trade_log.jsonl.

Hard stop: review_equity_order, place_equity_order, and cancel_equity_order must not be used in Phase A.
```

#### Phase B prompt

```
You are running the DAILY automated Phase B step (re-verify, risk enforcement, order review/execution, logging) against the configured broker in risk_rules.json (using the friestrader-phase-b MCP server). PHASE_B_TASK.md in this checkout is the full source-of-truth spec for what to do (Steps 4-9) — read and follow it exactly.

Do all the work yourself in this session. Don't spawn subagents.

First, call broker_health to confirm active broker and paper/live environment, and determine today's REAL date, day-of-week, and time-of-day in America/Chicago via Bash:
TZ='America/Chicago' date +'%Y-%m-%d'
TZ='America/Chicago' date +'%A'
TZ='America/Chicago' date +'%H:%M:%S'

Read risk_rules.json, pending_proposals.jsonl, and trade_log.jsonl fresh from this checkout every run. Follow PHASE_B_TASK.md's Steps 4-9 exactly, never modify execution.mode or any threshold in risk_rules.json, and append every decision + cycle_summary to trade_log.jsonl (plus regenerate trade_log_recent.md).
```

## License

MIT — see [`LICENSE`](LICENSE). Provided as-is, with no warranty.
