"""Canonical broker-agnostic domain models and exceptions for FriesTrader."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

TERMINAL_ORDER_STATES: frozenset[str] = frozenset(
    {
        "filled",
        "partially_filled",
        "cancelled",
        "rejected",
        "failed",
        "voided",
    }
)


class FriesTraderError(Exception):
    """Base exception for all FriesTrader broker and service errors."""


class SafetyViolationError(FriesTraderError):
    """Raised when a code-level trading safety gate blocks an operation."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class BrokerUnavailableError(FriesTraderError):
    """Raised when the configured broker client or gateway is unavailable."""


class BrokerDataUnavailableError(FriesTraderError):
    """Raised when a broker cannot serve a specific data query (eligible for fallback)."""


@dataclass(slots=True)
class Watchlist:
    list_id: str
    display_name: str
    source: str = "broker"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class WatchlistItem:
    symbol: str
    name: str | None = None
    lot_size: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ScanCandidate:
    symbol: str
    name: str | None = None
    last_trade_price: float | None = None
    market_cap: float | None = None
    volume_ratio: float | None = None
    source: str = "market_scan"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ScanResult:
    scan_id: str
    items: list[ScanCandidate] = field(default_factory=list)
    source: str = "broker"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scan_id": self.scan_id,
            "source": self.source,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(slots=True)
class Quote:
    symbol: str
    last_trade_price: float | None
    ask: float | None
    bid: float | None
    previous_close: float | None = None
    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    volume: int | None = None
    timestamp: str | None = None
    source: str = "broker"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class HistoricalBar:
    begins_at: str
    open_price: float
    high_price: float
    low_price: float
    close_price: float
    volume: int
    interpolated: bool = False
    adjusted: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class EquityFundamentals:
    symbol: str
    name: str | None = None
    description: str | None = None
    sector: str | None = None
    industry: str | None = None
    market_cap: float | None = None
    volume: int | None = None
    average_volume_30_days: float | None = None
    high_52_weeks: float | None = None
    low_52_weeks: float | None = None
    pe_ratio: float | None = None
    source: str = "broker"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class EarningsEntry:
    year: int | None
    quarter: int | None
    report_date: str | None
    timing: str | None
    verified: bool
    eps_actual: float | None
    eps_estimate: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "quarter": self.quarter,
            "report": {
                "date": self.report_date,
                "timing": self.timing,
                "verified": self.verified,
            },
            "eps": {
                "actual": self.eps_actual,
                "estimate": self.eps_estimate,
            },
        }


@dataclass(slots=True)
class Position:
    symbol: str
    quantity: float
    can_sell_quantity: float
    average_buy_price: float
    current_price: float | None
    market_value: float | None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    currency: str = "USD"
    account_number: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Portfolio:
    account_number: str
    broker: str
    environment: str
    currency: str
    total_value: float
    equity_value: float
    cash: float
    buying_power: float | None = None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    paper_capital_usd: float | None = None
    raw_total_value: float | None = None
    raw_cash: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.paper_capital_usd is None:
            data.pop("paper_capital_usd", None)
            data.pop("raw_total_value", None)
            data.pop("raw_cash", None)
        return data


@dataclass(slots=True)
class RealizedPnL:
    account_number: str
    span: str
    total_returns: float
    realized_gains: float = 0.0
    realized_losses: float = 0.0
    trade_count: int = 0
    source: str = "broker"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PnLTrade:
    symbol: str
    side: str
    quantity: float
    price: float
    realized_pnl: float
    close_date: str
    trade_id: str | None = None
    account_number: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class OrderRequest:
    symbol: str
    side: str
    order_type: str = "market"
    quantity: float | None = None
    dollar_amount: float | None = None
    limit_price: float | None = None
    time_in_force: str = "day"
    account_number: str | None = None
    ref_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class OrderCheck:
    code: str
    severity: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class OrderReviewResult:
    symbol: str
    side: str
    order_type: str
    resolved_quantity: float
    estimated_price: float | None
    estimated_notional_usd: float | None
    fractional_used: bool
    blocking: bool
    order_checks: list[OrderCheck] = field(default_factory=list)
    broker: str = ""
    environment: str = ""
    account_number: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "order_type": self.order_type,
            "resolved_quantity": self.resolved_quantity,
            "estimated_price": self.estimated_price,
            "estimated_notional_usd": self.estimated_notional_usd,
            "fractional_used": self.fractional_used,
            "blocking": self.blocking,
            "order_checks": [check.to_dict() for check in self.order_checks],
            "broker": self.broker,
            "environment": self.environment,
            "account_number": self.account_number,
        }


@dataclass(slots=True)
class OrderRecord:
    order_id: str
    ref_id: str | None
    symbol: str
    side: str
    order_type: str
    state: str
    raw_state: str
    quantity: float
    cumulative_quantity: float
    limit_price: float | None = None
    average_price: float | None = None
    created_at: str | None = None
    updated_at: str | None = None
    error_message: str | None = None
    broker: str | None = None
    environment: str | None = None
    duplicate_prevented: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
