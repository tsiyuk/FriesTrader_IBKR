# Running FriesTrader with Google Antigravity (AGY)

This repository includes native support for **Google Antigravity (AGY Desktop App and `agy` CLI)** across **Windows, macOS, and Linux**, tailored for **Moomoo SG (`FUTUSG`) OpenD paper trading** first.

## Included AGY Customizations

- [`AGENTS.md`](../AGENTS.md): Automatically enforced workspace safety rules (`risk_rules.json` immutability, deterministic `scripts/*.py`, `broker_health` startup check, cross-platform clock helper).
- **Project Skills (`.agents/skills/`)**:
  - [`friestrader-phase-a`](../.agents/skills/friestrader-phase-a/SKILL.md): Steps 1–3 after-close screening & thesis generation.
  - [`friestrader-phase-b`](../.agents/skills/friestrader-phase-b/SKILL.md): Steps 0 & 4–9 post-open risk enforcement, gated execution, and logging.
  - [`friestrader-smoke`](../.agents/skills/friestrader-smoke/SKILL.md): Zero-order OpenD & data connectivity check.
  - [`friestrader-idea-triage`](../.agents/skills/friestrader-idea-triage/SKILL.md): Fact-check pasted URLs/notes/screenshots and save expiring US tickers into `research_inbox.jsonl` (also usable as a pinned `/friestrader-idea-triage` intake session).
- **AGY Plugins (`.agents/plugins/`)**: Pre-bundled plugin manifests (shipped `"disabled": true` on clean clones until you install `.venv` and run `friestrader-agy-setup`).
- **Research memory & ops helpers (stdlib, zero orders)**:
  - `python -m friestrader.decision_journal archive` (`friestrader-journal`): Phase A archives every day's full `pending_proposals.jsonl` (incl. `rejected` / `no_signal` / `avoid`, each with a point-in-time `latest_close`) plus config hashes, git HEAD and the research-inbox ideas active that day into append-only `journal/decisions-YYYY-MM.jsonl`. `... runs --limit 10` lists archived runs.
  - `python -m friestrader.git_sync` (`friestrader-git-sync`): branch-aware commit/push used by Phase A (local commit) and Phase B (push to the current branch's upstream, never hard-coded `main`; allowlisted run artifacts only; one `pull --rebase --autostash` retry; no force/reset).
  - `python -m friestrader.heartbeat --format text` (`friestrader-heartbeat`): read-only check that the scheduled Phase A (16:30 CT) / Phase B (08:35 CT) runs produced output for the latest NYSE trading day, plus unpushed commits / uncommitted run artifacts. Exit code 1 = stale.

---

## Step 1 — Install Python Dependencies & Moomoo Extras

Run on **the same local machine where Moomoo OpenD is running** (required because OpenD listens on `127.0.0.1:11111`):

**Linux / macOS:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[moomoo,data,dev]"
cp .env.example .env
```

**Windows (PowerShell):**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[moomoo,data,dev]"
copy .env.example .env
```

---

## Step 2 — Generate AGY MCP Configuration Automatically

Run the cross-platform setup generator instead of hand-editing JSON paths:

```bash
# Recommended default: generates .agents/plugins/friestrader/mcp_config.json
friestrader-agy-setup
```

What flags are available:
- `--mode single` *(default)*: Registers a unified `"friestrader"` MCP server (`--phase b`) so your AGY session has one clean tool namespace; `SafetyGuard` still hard-blocks any order unless `execution.mode` and `FRIESTRADER_ALLOW_PAPER_ORDERS` / `FRIESTRADER_ALLOW_LIVE_ORDERS` are explicitly opened, while `AGENTS.md` and `friestrader-phase-a` enforce Phase A's read-only boundary.
- `--mode split`: Generates two separate plugins (`friestrader-phase-a` read-only and `friestrader-phase-b` gated) if you prefer toggling order tools on/off at the plugin level.
- `--target plugin | global | both`:
  - `plugin` *(default)*: Writes gitignored `.agents/plugins/<name>/mcp_config.json` scoped strictly to this repository.
  - `global` (or `--global`): Safely merges into `~/.gemini/config/mcp_config.json` (creating `mcp_config.json.bak` first and keeping all existing MCP servers untouched).
- `--dry-run`: Prints the generated JSON to inspect without writing files.

### Enable the Plugin in AGY

Shipped plugins start `"disabled": true` so a fresh clone never errors before `.venv` exists. After running `friestrader-agy-setup`:
- **AGY Desktop App**: Open **Plugins > Installed**, enable **`friestrader`**, then check **Additional Options (...) > MCP Servers** to verify `friestrader` shows its tools (`broker_health`, `get_watchlists`, etc.). Restart the app once if an newly configured MCP server does not appear immediately.
- **AGY CLI (`agy`)**: Run `agy plugin enable friestrader`.

---

## Step 3 — Verify Connectivity & Cross-Platform Clock (Zero Orders)

1. Start and sign in to **Moomoo OpenD** (`127.0.0.1:11111`).
2. Test the cross-platform `America/Chicago` clock helper:
   ```bash
   python -m friestrader.clock
   ```
3. Run the read-only smoke test (zero orders placed):
   ```bash
   friestrader-smoke --broker moomoo --symbol AAPL
   ```
   *(You can also test without OpenD via `friestrader-smoke --broker mock --symbol AAPL`.)*

---

## Step 4 — Configure AGY Permissions for Smooth Daily Runs

In **AGY Settings (Project-Level Settings for this repository)**:
1. **Internet Access Policy**: Set to **`allow`** so Phase A & Monday Phase B weekend-gap news searches work unattended.
2. **Tool Execution Policy / Command Allowlist**: Allow `python -m friestrader.clock`, `python3 scripts/*.py` (or `.venv` Python), and `git` if you run automated commits.
3. **App Settings** *(for unattended scheduled runs)*: Enable **Keep computer awake** and **Run in background** (note that local OpenD also needs to stay running and logged in at US market close/open).

---

## Step 5 — Set Up Recurring Jobs (`/automation` vs `/schedule`)

In Desktop Antigravity App, use **`/automation`** for persistent standing background jobs that keep running across sessions (saved under `~/.gemini/config/sidecars/`, runs while your computer is awake with **Settings > Preferences > General > Prevent sleep** enabled); **`/schedule`** is scoped to the current active conversation.

Create two recurring jobs using **`time_zone: "America/Chicago"`** so US Daylight Saving Time transitions are handled automatically even though your machine is in **Singapore (`Asia/Singapore`)**:

| Task | Cron (`America/Chicago`) | Approximate Singapore Time | Skill / Prompt |
| :--- | :--- | :--- | :--- |
| **Phase A** (Screen & Thesis) | `30 16 * * 1-5` | Tue–Sat 05:30 (Summer) / 06:30 (Winter) | Invokes `friestrader-phase-a` |
| **Phase B** (Risk Check & Orders) | `35 8 * * 1-5` | Mon–Fri 21:35 (Summer) / 22:35 (Winter) | Invokes `friestrader-phase-b` |

### Recommended Scheduled Task Prompts

**Phase A Prompt (`30 16 * * 1-5`, `America/Chicago`):**
> Use the `friestrader-phase-a` skill to run today's Phase A screening and thesis generation against this workspace. Verify `broker_health` first, obtain the real `America/Chicago` date/time via `python -m friestrader.clock`, follow `PHASE_A_TASK.md` Steps 1–3 verbatim, overwrite `pending_proposals.jsonl`, and summarize screened and thesis candidates without touching `trade_log.jsonl` or calling any order tools.

**Phase B Prompt (`35 8 * * 1-5`, `America/Chicago`):**
> Use the `friestrader-phase-b` skill to run today's Phase B re-verification, risk enforcement, and logging against this workspace. Verify `broker_health` first, obtain the real `America/Chicago` date/weekday/time via `python -m friestrader.clock`, read `risk_rules.json` / `pending_proposals.jsonl` / `trade_log.jsonl` fresh, run all required `scripts/*.py` engines verbatim, enforce the live-order gate without altering `risk_rules.json`, append to `trade_log.jsonl`, and regenerate `trade_log_recent.md`.

---

## Step 6 — Progression: Dry-Run -> Moomoo Paper -> Live

1. **Dry-Run Validation (`dry_run`)**: Keep `risk_rules.json["execution"]["mode"] = "dry_run"` for at least `dry_run_min_cycles_before_live` (10) cycles and audit `trade_log.jsonl` before enabling real-money trading.
2. **Moomoo Paper Execution (`TrdEnv.SIMULATE`)**:
   - Manually change `risk_rules.json["execution"]["mode"]` from `"dry_run"` to `"live"` while keeping `"broker": { "environment": "paper" }` (recommended `"default_order_type": "limit_collar"` with `"limit_collar_bps": 30`).
   - Re-run `friestrader-agy-setup --target global --allow-paper-orders` (or append `--skip-dry-run-cycle-check` — strictly rejected for `env=live` — to test paper orders before 10 dry-run days accumulate). For plugin-local config, omit `--target global`.
   - Restart **AGY Desktop App** so MCP reloads the updated environment variables, then verify `broker_health` reports `environment: "paper"`, `default_order_type: "limit_collar"`, and `order_transmission_allowed: true`.
3. **Real Money (`TrdEnv.REAL`)**: Requires ALL gates opened manually (`broker.environment = "live"`, `FRIESTRADER_ENV=live`, `FRIESTRADER_ALLOW_LIVE_ORDERS=true`, `execution.mode = "live"`, 10+ dry-run cycles with **zero bypass**, and `MOOMOO_UNLOCK_PASSWORD`).

---

## Optional — Read-Only Portfolio Correlation & Risk Check (`friestrader-risk-check`)

Install the optional `quant` extra (pulls `numpy`, `scipy`, and [`51bodila/quant-trading-math`](https://github.com/51bodila/quant-trading-math)):

```bash
pip install -e ".[quant]"
# Or directly: pip install git+https://github.com/51bodila/quant-trading-math.git
```

Run the zero-order diagnostic against live positions, `paper_seed_positions.json`, or your watchlist (`--benchmark QQQM` default):

```bash
friestrader-risk-check --broker moomoo --source auto --benchmark QQQM
friestrader-risk-check --broker moomoo --source seed
friestrader-risk-check --broker moomoo --source watchlist --json
```

This CLI always forces `read_only=True`, places **0 orders**, and does not touch `scripts/*.py` or the MCP server tools.

---

## Optional — Free/Public Substack RSS Feeds (`get_substack_posts` / `friestrader-substack`)

Track public Substack writers using stdlib-only RSS/Atom parsing (zero extra dependencies, zero login):

```bash
# Paste any homepage URL, /p/... article URL, @handle, or direct /feed URL
friestrader-substack --add https://example.substack.com --tags ai,semis
friestrader-substack --list
friestrader-substack --list-categories
friestrader-substack --days 7 --max-posts 10
# match-mode: soft (default: tickers + Chinese/English aliases), broad (+ sector keywords), strict (exact ticker)
friestrader-substack --symbols AAPL,QQQ,SOXX,SPY --match-mode soft --days 30
friestrader-substack --symbols AVGO --match-mode broad --days 14
friestrader-substack --categories semiconductors,macro --days 14
```

Configured feeds live in `substack_feeds.json` (which also accepts optional custom `symbol_profiles` and `category_keywords` overrides) and are exposed via the read-only MCP tool **`get_substack_posts`**. Phase A Step 3 calls `get_substack_posts(lookback_days=7, max_posts=10)` once per cycle for macro/sector commentary and counter-evidence (auto-tagged with `matched_categories`). Restart AGY Desktop once after pulling so MCP reloads the updated tool schema.

---

## Paper Capital Budget & Configurable Conviction Sizing (`risk_rules.json`)

Moomoo's standard US paper account starts with a fixed `$1,000,000` virtual balance. To simulate a smaller account without modifying `scripts/*.py`, configure `risk_rules.json` (reloaded fresh on every MCP call, no restart needed):

- **`broker.paper_capital_usd`** (default `30000`, strictly ignored when `environment == "live"`): subtracts `(paper_broker_initial_cash_usd - paper_capital_usd)` from raw broker cash/total value inside `get_portfolio()`. Set to `null` (or env `FRIESTRADER_PAPER_CAPITAL_USD=0`) to use raw broker balance. `FRIESTRADER_PAPER_CAPITAL_USD` and `FRIESTRADER_PAPER_BROKER_INITIAL_CASH_USD` can override the JSON values.
- **`position_sizing.conviction_tier_pct`** (default `{"high": 0.20, "medium": 0.12, "low": 0.06}`): passed verbatim to `scripts/position_sizing.py --conviction-pct` via `broker_health.conviction_pct_arg` and used as `target_size` in `scripts/conviction_trim.py`. At `$30,000`, defaults yield `$6,000 / $3,600 / $1,800`; to target ~`$4,000 / $2,400 / $1,200` on `$30,000`, set `{"high": 0.1333, "medium": 0.08, "low": 0.04}`.

---

## Optional — Research Idea Inbox & Mobile Forwarding (`get_research_inbox` / `friestrader-idea`)

Capture ad-hoc themes or social tips into `research_inbox.jsonl` (stdlib-only, auto-expiring TTL, default 21 days):

```bash
friestrader-idea --list
friestrader-idea --add "Raw note..." --title "Theme title" --symbols CRL --excluded "Private Co" --counter "Key risk" --ttl-days 21
friestrader-idea --archive <idea_id>
friestrader-idea --sync   # Syncs configured GitHub Secret Gist / Telegram Bot updates into status="raw"
```

Mobile forwarding options (set in `.env`, never commit real tokens):
- **GitHub Secret Gist comments (recommended — never expires):** create a Secret Gist, add comments via the GitHub mobile app or an iPhone Shortcut, and set `FRIESTRADER_GIST_ID`, `FRIESTRADER_GIST_TOKEN` (gist-only fine-grained/classic token), and `FRIESTRADER_GIST_ALLOWED_USER`.
- **Private Telegram Bot (fastest mobile share):** create a bot via `@BotFather`, send yourself a message, and set `FRIESTRADER_TELEGRAM_BOT_TOKEN` plus **required** whitelist `FRIESTRADER_TELEGRAM_ALLOWED_CHAT_ID`. Note Telegram's `getUpdates` holds unpolled messages for ~24 hours.

Phase A calls `get_research_inbox(sync_remote=True)` in Step 1. Active non-expired tickers merge additively (`"source": "research_inbox"`, capped at `risk_rules.json` `universe.research_inbox_max_candidates`, default `15`, max `30`) with **zero filter exemptions**; raw mobile notes surface in the report for triage via the `friestrader-idea-triage` skill.

### Dedicated Research Intake Session (`/friestrader-idea-triage`)

Pin one dedicated conversation so you can forward `x.com` links, screenshots, or raw notes anytime without cluttering Phase A/B threads:

- **Option A — Local WSL Desktop Session + Mobile QR `Remote Control` (Recommended, zero git conflicts):** Open a new conversation in AGY Desktop on the `FriesTrader_IBKR` workspace, rename/pin it (e.g. `📥 FriesTrader Research Inbox`), and send `/friestrader-idea-triage` once with a note that this session is dedicated to research intake. Pair your phone via **Remote Control** QR code to paste links/screenshots from mobile straight into local `research_inbox.jsonl` while the laptop is awake.
- **Option B — Cloud Remote Agent Session (Laptop closed / mobile anywhere):** Open a dedicated remote conversation attached to the GitHub repo and send `/friestrader-idea-triage`; it commits and pushes `research_inbox.jsonl` to GitHub. Before the next local Phase A run on WSL, sync safely with `git pull --autostash` so local uncommitted `trade_log.jsonl` / `pending_proposals.jsonl` are preserved.
