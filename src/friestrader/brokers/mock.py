"""Deterministic in-memory mock broker adapter for smoke tests and unit testing."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

from friestrader.brokers.base import BrokerAdapter, BrokerCapabilities
from friestrader.brokers.registry import register_broker
from friestrader.config import Settings
from friestrader.models import (
    BrokerDataUnavailableError,
    EarningsEntry,
    EquityFundamentals,
    HistoricalBar,
    OrderCheck,
    OrderRecord,
    OrderRequest,
    PnLTrade,
    Portfolio,
    Position,
    Quote,
    RealizedPnL,
    ScanCandidate,
    ScanResult,
    Watchlist,
    WatchlistItem,
)

DEFAULT_SEED_QUOTES: dict[str, dict[str, Any]] = {
    "AAPL": {
        "last": 225.00,
        "bid": 224.95,
        "ask": 225.05,
        "market_cap": 3_400_000_000_000.0,
        "high_52": 237.00,
        "low_52": 164.00,
        "avg_vol": 48_000_000.0,
        "vol": 51_000_000,
        "name": "Apple Inc.",
        "description": "Designs, manufactures, and markets consumer electronics and software.",
    },
    "NVDA": {
        "last": 135.00,
        "bid": 134.95,
        "ask": 135.05,
        "market_cap": 3_300_000_000_000.0,
        "high_52": 149.00,
        "low_52": 75.00,
        "avg_vol": 210_000_000.0,
        "vol": 230_000_000,
        "name": "NVIDIA Corporation",
        "description": "Provides graphics and accelerated computing platforms.",
    },
    "MSFT": {
        "last": 420.00,
        "bid": 419.90,
        "ask": 420.10,
        "market_cap": 3_100_000_000_000.0,
        "high_52": 468.00,
        "low_52": 366.00,
        "avg_vol": 21_000_000.0,
        "vol": 22_500_000,
        "name": "Microsoft Corporation",
        "description": "Develops software, cloud infrastructure, and productivity services.",
    },
    "AMD": {
        "last": 150.00,
        "bid": 149.90,
        "ask": 150.10,
        "market_cap": 240_000_000_000.0,
        "high_52": 211.00,
        "low_52": 120.00,
        "avg_vol": 42_000_000.0,
        "vol": 45_000_000,
        "name": "Advanced Micro Devices, Inc.",
        "description": "Operates as a semiconductor company worldwide.",
    },
}


@register_broker("mock")
class MockBroker(BrokerAdapter):
    """In-memory paper broker for local development, smoke testing, and pytest."""

    name = "mock"
    capabilities = BrokerCapabilities(
        supports_paper=True,
        supports_live=False,
        supports_fractional_shares=True,
        supports_watchlists=True,
        supports_scanner=True,
        supports_quotes=True,
        supports_historicals=True,
        supports_fundamentals=True,
        supports_earnings=True,
        supports_realized_pnl=True,
        supports_pnl_trade_history=True,
        supports_order_preview=True,
    )

    def __init__(self, settings: Settings, initial_cash: float = 100_000.0) -> None:
        super().__init__(settings)
        self.connected = False
        self.account_number = (
            settings.account_number
            if settings.account_number not in {"AUTO", "YOUR_ACCOUNT_NUMBER_HERE"}
            else "MOCK-PAPER-001"
        )
        self.cash = float(initial_cash)
        self.positions: dict[str, Position] = {}
        self.quotes: dict[str, dict[str, Any]] = {k: dict(v) for k, v in DEFAULT_SEED_QUOTES.items()}
        self.orders: dict[str, OrderRecord] = {}
        self.pnl_trades: list[PnLTrade] = []

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def health_check(self) -> dict[str, Any]:
        return {
            "ok": True,
            "broker": self.name,
            "environment": self.settings.broker.environment,
            "read_only": self.settings.safety.read_only,
            "account_number": self.account_number,
            "market": self.settings.broker.market,
            "currency": self.settings.broker.currency,
            "capabilities": self.capabilities.to_dict(),
        }

    def get_portfolio(self, account_number: str | None = None) -> Portfolio:
        equity_val = sum((p.market_value or 0.0) for p in self.positions.values())
        unrealized = sum((p.unrealized_pnl or 0.0) for p in self.positions.values())
        realized = sum(t.realized_pnl for t in self.pnl_trades)
        return Portfolio(
            account_number=account_number or self.account_number,
            broker=self.name,
            environment=self.settings.broker.environment,
            currency=self.settings.broker.currency,
            total_value=round(self.cash + equity_val, 2),
            equity_value=round(equity_val, 2),
            cash=round(self.cash, 2),
            buying_power=round(self.cash, 2),
            unrealized_pnl=round(unrealized, 2),
            realized_pnl=round(realized, 2),
        )

    def get_equity_positions(self, account_number: str | None = None) -> list[Position]:
        return [p for p in self.positions.values() if p.quantity > 0]

    def get_watchlists(self) -> list[Watchlist]:
        wl_name = (
            self.settings.risk_rules.get("universe", {}).get("watchlist_name")
            or "FriesTrader"
        )
        return [Watchlist(list_id="mock-default", display_name=wl_name, source="mock")]

    def get_watchlist_items(self, list_id: str) -> list[WatchlistItem]:
        return [
            WatchlistItem(symbol=sym, name=data.get("name", sym))
            for sym, data in self.quotes.items()
        ]

    def run_scan(
        self,
        scan_id: str,
        universe_rules: dict[str, Any] | None = None,
        max_candidates: int = 20,
    ) -> ScanResult:
        items = [
            ScanCandidate(
                symbol=sym,
                name=data.get("name"),
                last_trade_price=data["last"],
                market_cap=data["market_cap"],
                volume_ratio=1.5,
                source="market_scan",
            )
            for sym, data in list(self.quotes.items())[:max_candidates]
        ]
        return ScanResult(scan_id=scan_id, items=items, source="mock")

    def get_equity_quotes(self, symbols: list[str]) -> list[Quote]:
        out: list[Quote] = []
        for raw_sym in symbols:
            sym = raw_sym.strip().upper()
            data = self.quotes.get(sym)
            if data is None:
                # Provide deterministic synthetic quote for arbitrary symbols during smoke tests
                data = {
                    "last": 100.0,
                    "bid": 99.95,
                    "ask": 100.05,
                    "market_cap": 10_000_000_000.0,
                    "high_52": 120.0,
                    "low_52": 80.0,
                    "avg_vol": 2_000_000.0,
                    "vol": 2_200_000,
                    "name": sym,
                    "description": f"Mock equity {sym}",
                }
            out.append(
                Quote(
                    symbol=sym,
                    last_trade_price=float(data["last"]),
                    ask=float(data["ask"]),
                    bid=float(data["bid"]),
                    previous_close=float(data["last"]) * 0.99,
                    open_price=float(data["last"]) * 0.995,
                    high_price=float(data["last"]) * 1.01,
                    low_price=float(data["last"]) * 0.985,
                    volume=int(data["vol"]),
                    timestamp=f"{date.today().isoformat()}T15:55:00-05:00",
                    source="mock",
                )
            )
        return out

    def get_equity_historicals(
        self,
        symbol: str,
        start_date: str | None = None,
        end_date: str | None = None,
        interval: str = "day",
    ) -> list[HistoricalBar]:
        sym = symbol.strip().upper()
        base = float(self.quotes.get(sym, {}).get("last", 100.0))
        end_d = date.fromisoformat(end_date) if end_date else date.today()
        start_d = date.fromisoformat(start_date) if start_date else end_d - timedelta(days=300)

        bars: list[HistoricalBar] = []
        cursor = start_d
        idx = 0
        while cursor <= end_d:
            if cursor.weekday() < 5:
                drift = 0.85 + 0.15 * (idx / 210.0)
                close_px = round(base * min(1.05, drift), 2)
                bars.append(
                    HistoricalBar(
                        begins_at=cursor.isoformat(),
                        open_price=round(close_px * 0.995, 2),
                        high_price=round(close_px * 1.01, 2),
                        low_price=round(close_px * 0.99, 2),
                        close_price=close_px,
                        volume=2_000_000 + (idx % 5) * 100_000,
                        interpolated=False,
                        adjusted=True,
                    )
                )
                idx += 1
            cursor += timedelta(days=1)
        return bars

    def get_equity_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        out: list[EquityFundamentals] = []
        for raw_sym in symbols:
            sym = raw_sym.strip().upper()
            data = self.quotes.get(sym)
            if data is None:
                raise BrokerDataUnavailableError(f"Unknown mock fundamentals symbol {sym}")
            out.append(
                EquityFundamentals(
                    symbol=sym,
                    name=data.get("name", sym),
                    description=data.get("description", ""),
                    market_cap=float(data["market_cap"]),
                    volume=int(data["vol"]),
                    average_volume_30_days=float(data["avg_vol"]),
                    high_52_weeks=float(data["high_52"]),
                    low_52_weeks=float(data["low_52"]),
                    pe_ratio=25.0,
                    source="mock",
                )
            )
        return out

    def get_earnings_results(self, symbol: str) -> list[EarningsEntry]:
        today = date.today()
        return [
            EarningsEntry(
                year=today.year,
                quarter=max(1, (today.month - 1) // 3),
                report_date=(today - timedelta(days=40)).isoformat(),
                timing="pm",
                verified=True,
                eps_actual=1.64,
                eps_estimate=1.58,
            ),
            EarningsEntry(
                year=today.year,
                quarter=min(4, ((today.month - 1) // 3) + 1),
                report_date=(today + timedelta(days=45)).isoformat(),
                timing="pm",
                verified=False,
                eps_actual=None,
                eps_estimate=1.70,
            ),
        ]

    def review_equity_order(
        self,
        request: OrderRequest,
        resolved_quantity: float,
        estimated_price: float | None,
    ) -> list[OrderCheck]:
        checks: list[OrderCheck] = []
        if request.side.lower() == "buy" and estimated_price:
            need = resolved_quantity * estimated_price
            if need > self.cash:
                checks.append(
                    OrderCheck(
                        code="INSUFFICIENT_CASH",
                        severity="blocking",
                        message=f"Required ${need:.2f} exceeds mock cash ${self.cash:.2f}.",
                    )
                )
        return checks

    def place_equity_order(
        self,
        request: OrderRequest,
        resolved_quantity: float,
        reference_price: float | None = None,
    ) -> OrderRecord:
        sym = request.symbol.strip().upper()
        side = request.side.strip().lower()
        quote = self.get_equity_quotes([sym])[0]
        fill_price = float(
            request.limit_price
            or reference_price
            or (quote.ask if side == "buy" else quote.bid)
            or quote.last_trade_price
            or 100.0
        )

        if side == "buy":
            cost = resolved_quantity * fill_price
            self.cash -= cost
            existing = self.positions.get(sym)
            if existing is None:
                self.positions[sym] = Position(
                    symbol=sym,
                    quantity=resolved_quantity,
                    can_sell_quantity=resolved_quantity,
                    average_buy_price=fill_price,
                    current_price=fill_price,
                    market_value=round(cost, 2),
                    unrealized_pnl=0.0,
                    currency=self.settings.broker.currency,
                    account_number=self.account_number,
                )
            else:
                new_qty = existing.quantity + resolved_quantity
                new_avg = ((existing.quantity * existing.average_buy_price) + cost) / new_qty
                existing.quantity = new_qty
                existing.can_sell_quantity = new_qty
                existing.average_buy_price = round(new_avg, 4)
                existing.current_price = fill_price
                existing.market_value = round(new_qty * fill_price, 2)
        else:
            existing = self.positions[sym]
            realized = (fill_price - existing.average_buy_price) * resolved_quantity
            self.cash += resolved_quantity * fill_price
            self.pnl_trades.append(
                PnLTrade(
                    symbol=sym,
                    side="sell",
                    quantity=resolved_quantity,
                    price=fill_price,
                    realized_pnl=round(realized, 2),
                    close_date=date.today().isoformat(),
                    trade_id=str(uuid.uuid4()),
                    account_number=self.account_number,
                )
            )
            remaining = existing.quantity - resolved_quantity
            if remaining <= 1e-8:
                del self.positions[sym]
            else:
                existing.quantity = remaining
                existing.can_sell_quantity = remaining
                existing.market_value = round(remaining * fill_price, 2)

        order_id = f"mock-{uuid.uuid4().hex[:12]}"
        today_iso = date.today().isoformat()
        rec = OrderRecord(
            order_id=order_id,
            ref_id=request.ref_id,
            symbol=sym,
            side=side,
            order_type=request.order_type.lower(),
            state="filled",
            raw_state="FILLED_ALL",
            quantity=resolved_quantity,
            cumulative_quantity=resolved_quantity,
            limit_price=request.limit_price,
            average_price=fill_price,
            created_at=f"{today_iso}T09:35:00",
            updated_at=f"{today_iso}T09:35:01",
            broker=self.name,
            environment=self.settings.broker.environment,
        )
        self.orders[order_id] = rec
        return rec

    def get_equity_orders(
        self,
        order_id: str | None = None,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        account_number: str | None = None,
    ) -> list[OrderRecord]:
        results = list(self.orders.values())
        if order_id:
            results = [o for o in results if o.order_id == order_id]
        if symbol:
            sym = symbol.strip().upper()
            results = [o for o in results if o.symbol.upper() == sym]
        return results

    def cancel_equity_order(
        self,
        order_id: str,
        account_number: str | None = None,
    ) -> OrderRecord:
        existing = self.orders.get(order_id)
        if existing is None:
            raise BrokerDataUnavailableError(f"Order {order_id} not found.")
        if existing.state in {"filled", "cancelled"}:
            return existing
        existing.state = "cancelled"
        existing.raw_state = "CANCELLED_ALL"
        return existing

    def get_realized_pnl(self, span: str = "all", account_number: str | None = None) -> RealizedPnL:
        today = date.today()
        total = 0.0
        gains = 0.0
        losses = 0.0
        count = 0
        for trade in self.pnl_trades:
            t_date = date.fromisoformat(trade.close_date)
            if span == "day" and t_date != today:
                continue
            if span == "week" and (today - t_date).days > today.weekday():
                continue
            total += trade.realized_pnl
            if trade.realized_pnl >= 0:
                gains += trade.realized_pnl
            else:
                losses += trade.realized_pnl
            count += 1
        return RealizedPnL(
            account_number=account_number or self.account_number,
            span=span,
            total_returns=round(total, 2),
            realized_gains=round(gains, 2),
            realized_losses=round(losses, 2),
            trade_count=count,
            source="mock",
        )

    def get_pnl_trade_history(
        self,
        symbol: str | None = None,
        account_number: str | None = None,
        lookback_days: int = 30,
    ) -> list[PnLTrade]:
        cutoff = date.today() - timedelta(days=lookback_days)
        out = [t for t in self.pnl_trades if date.fromisoformat(t.close_date) >= cutoff]
        if symbol:
            sym = symbol.strip().upper()
            out = [t for t in out if t.symbol.upper() == sym]
        return out
