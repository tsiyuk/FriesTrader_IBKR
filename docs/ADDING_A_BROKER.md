# Adding Another Broker Adapter

FriesTrader isolates all brokerage-specific SDK calls behind `BrokerAdapter` ([`src/friestrader/brokers/base.py`](../src/friestrader/brokers/base.py)) and a plugin registry ([`src/friestrader/brokers/registry.py`](../src/friestrader/brokers/registry.py)).

You do **not** need to modify `PHASE_A_TASK.md`, `PHASE_B_TASK.md`, `scripts/*.py`, `SafetyGuard`, or `mcp_server.py` when adding **IBKR Pro**, **Webull SG**, **Longbridge SG**, or **Alpaca**.

## Architecture Boundary

```text
PHASE_A_TASK.md / PHASE_B_TASK.md / scripts/*.py
                     │
                     ▼
        MCPServer (src/friestrader/mcp_server.py)
                     │
                     ▼
       TradingService + SafetyGuard (service.py / safety.py)
        ├── MarketDataProvider fallback (yfinance_provider.py)
        ├── LocalUniverse fallback (universe.json)
        └── BrokerAdapter (@register_broker("<name>"))
              ├── MoomooBroker   ("moomoo")   ✅ implemented
              ├── MockBroker     ("mock")     ✅ implemented
              ├── IBKRBroker     ("ibkr")     🔌 plug in here
              ├── WebullBroker   ("webull")   🔌 plug in here
              └── Longbridge     ("longbridge") 🔌 plug in here
```

## Minimal Checklist to Plug In a New Broker

1. **Create `src/friestrader/brokers/<name>.py`** subclassing `BrokerAdapter`.
2. **Declare `capabilities = BrokerCapabilities(...)`**:
   - Set `supports_watchlists=False` if the broker lacks a watchlist API (e.g., IBKR) — `TradingService` automatically serves `universe.json`.
   - Set `supports_earnings=False` or `supports_fundamentals=False` — `TradingService` automatically enriches via `YFinanceDataProvider`.
   - Set `supports_realized_pnl=False` / `supports_pnl_trade_history=False` — `TradingService` automatically falls back to `LocalTradeLogPnLProvider` (`trade_log.jsonl`).
   - Set `supports_fractional_shares=True` (e.g., Alpaca / Webull if supported) or `False` (e.g., Moomoo OpenD / Longbridge).
3. **Register via decorator**: `@register_broker("<name>")`.
4. **Import in `src/friestrader/brokers/__init__.py`** so it registers automatically.
5. **Add optional SDK dependencies** to `pyproject.toml` under `[project.optional-dependencies]` so core tests stay decoupled.
6. **Redirect any SDK stdout logs to `sys.stderr`** during import/connection so MCP JSON-RPC stdio stays clean.
7. **Select it in `risk_rules.json` or `.env`**:
   ```json
   "broker": { "provider": "<name>", "environment": "paper" }
   ```
   and add tests in `tests/test_<name>_broker.py`.

## Skeleton Template

```python
from friestrader.brokers.base import BrokerAdapter, BrokerCapabilities
from friestrader.brokers.registry import register_broker
from friestrader.models import OrderRecord, OrderRequest, Portfolio, Position


@register_broker("ibkr")
class IBKRBroker(BrokerAdapter):
    name = "ibkr"
    capabilities = BrokerCapabilities(
        supports_paper=True,
        supports_live=True,
        supports_fractional_shares=False,
        supports_watchlists=False,   # Auto-falls back to universe.json
        supports_scanner=True,       # reqScannerData
        supports_quotes=True,
        supports_historicals=True,
        supports_fundamentals=False, # Auto-enriched via YFinanceDataProvider
        supports_earnings=False,     # Auto-enriched via YFinanceDataProvider
        supports_realized_pnl=False, # Auto-falls back to trade_log.jsonl
        supports_pnl_trade_history=False,
        supports_order_preview=True, # whatIfOrder
    )

    def health_check(self) -> dict:
        ...

    def get_portfolio(self, account_number: str | None = None) -> Portfolio:
        ...

    def get_equity_positions(self, account_number: str | None = None) -> list[Position]:
        ...

    def place_equity_order(
        self,
        request: OrderRequest,
        resolved_quantity: float,
        reference_price: float | None = None,
    ) -> OrderRecord:
        ...

    def get_equity_orders(
        self,
        order_id: str | None = None,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        account_number: str | None = None,
    ) -> list[OrderRecord]:
        ...

    def cancel_equity_order(
        self,
        order_id: str,
        account_number: str | None = None,
    ) -> OrderRecord:
        ...
```

## Notes for Specific Brokers

- **IBKR Pro (`ib_async` + TWS / IB Gateway)**: Requires an IBKR Pro account for API order placement (IBKR Lite does not support API trading). Map `paper` to port `7497` / `4002` and `live` to `7496` / `4001`; verify `managedAccounts()` prefix (`DU...` = paper, `U...` = live).
- **Longbridge SG (`longport` SDK)**: Uses App Key / App Secret / Access Token (`OpenApiConfig.from_env()`). Note paper account permissions vary by region; use `SubmitOrderOptions` with `remark` / `outside_rth`.
- **Webull SG**: Check Webull OpenAPI availability in your region and configure App Key/Secret + Trade Token; support whole-share or fractional according to account type.
- **Alpaca (`alpaca-py`)**: Native paper endpoint (`paper-api.alpaca.markets`), native watchlists, native fractional notional buys, native `client_order_id=ref_id` idempotency.
