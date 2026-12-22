---
name: friestrader-smoke
description: >-
  Run a zero-order read-only smoke test against Moomoo OpenD or the mock
  broker to verify connectivity, account state, watchlists, quotes, daily bars,
  fundamentals enrichment, and MCP server startup. Use before enabling paper
  or live trading, or when troubleshooting OpenD connection issues.
---

# FriesTrader Zero-Order Smoke Test

Verifies broker connectivity, data providers, and MCP health without placing any orders.

## Steps

1. **Confirm local environment:**
   - Ensure OpenD is running and signed in on `127.0.0.1:11111` (when testing `moomoo`).
   - Run `python -m friestrader.clock` in your active venv (or `<venv>/bin/python -m friestrader.clock`, e.g. `.venv` or `moomoo_env`) to check timezone resolution and NYSE trading-day status.
2. **Run CLI smoke check (zero orders):**
   - Against Moomoo OpenD:
     `friestrader-smoke --broker moomoo --symbol AAPL` (or `<venv>/bin/friestrader-smoke --broker moomoo --symbol AAPL`)
   - Offline / OpenD-free sanity check:
     `friestrader-smoke --broker mock --symbol AAPL`
3. **Verify MCP tool discovery inside AGY:**
   - Call `broker_health` via MCP and confirm `ok: true`, `broker: "moomoo"` (or `"mock"`), and `environment: "paper"`.
   - Call `get_portfolio` and `get_equity_quotes` (`["AAPL"]`) to confirm data retrieval works cleanly.
4. **Verify unit tests:**
   - Run `pytest -v` in your active venv (or `<venv>/bin/pytest -v`; Windows: `<venv>\Scripts\pytest.exe -v`) and confirm all tests pass.
