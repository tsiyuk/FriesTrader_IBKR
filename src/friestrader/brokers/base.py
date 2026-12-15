"""Abstract broker interface that decouples FriesTrader from any single brokerage."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from typing import Any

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
    ScanResult,
    Watchlist,
    WatchlistItem,
)


@dataclass(slots=True)
class BrokerCapabilities:
    supports_paper: bool = True
    supports_live: bool = False
    supports_fractional_shares: bool = False
    supports_watchlists: bool = False
    supports_scanner: bool = False
    supports_quotes: bool = True
    supports_historicals: bool = True
    supports_fundamentals: bool = False
    supports_earnings: bool = False
    supports_realized_pnl: bool = False
    supports_pnl_trade_history: bool = False
    supports_order_preview: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BrokerAdapter(ABC):
    """Contract all brokerage backends must implement (or selectively opt into)."""

    name: str = "base"
    capabilities: BrokerCapabilities = BrokerCapabilities()

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def connect(self) -> None:
        """Open any underlying transport/session if needed (may be lazy)."""

    def close(self) -> None:
        """Close any underlying transport/session cleanly."""

    @abstractmethod
    def health_check(self) -> dict[str, Any]:
        """Return connectivity, environment, account, and capability status without placing orders."""

    @abstractmethod
    def get_portfolio(self, account_number: str | None = None) -> Portfolio:
        """Return total account value, equity value, cash, and buying power."""

    @abstractmethod
    def get_equity_positions(self, account_number: str | None = None) -> list[Position]:
        """Return currently held long equity positions."""

    @abstractmethod
    def place_equity_order(
        self,
        request: OrderRequest,
        resolved_quantity: float,
        reference_price: float | None = None,
    ) -> OrderRecord:
        """Submit an equity order to the broker after SafetyGuard approval."""

    @abstractmethod
    def get_equity_orders(
        self,
        order_id: str | None = None,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        account_number: str | None = None,
    ) -> list[OrderRecord]:
        """Return open and/or recent historical orders."""

    @abstractmethod
    def cancel_equity_order(
        self,
        order_id: str,
        account_number: str | None = None,
    ) -> OrderRecord:
        """Cancel an open order by order_id."""

    # ---- Optional capabilities with explicit BrokerDataUnavailableError defaults ----

    def review_equity_order(
        self,
        request: OrderRequest,
        resolved_quantity: float,
        estimated_price: float | None,
    ) -> list[OrderCheck]:
        """Run broker-native pre-trade checks (e.g., buying power / sellable shares)."""
        return []

    def get_watchlists(self) -> list[Watchlist]:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not implement native watchlists.")

    def get_watchlist_items(self, list_id: str) -> list[WatchlistItem]:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not implement native watchlists.")

    def run_scan(
        self,
        scan_id: str,
        universe_rules: dict[str, Any] | None = None,
        max_candidates: int = 20,
    ) -> ScanResult:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not implement market scanning.")

    def get_equity_quotes(self, symbols: list[str]) -> list[Quote]:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not provide quotes.")

    def get_equity_historicals(
        self,
        symbol: str,
        start_date: str | None = None,
        end_date: str | None = None,
        interval: str = "day",
    ) -> list[HistoricalBar]:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not provide historical bars.")

    def get_equity_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not provide equity fundamentals.")

    def get_earnings_results(self, symbol: str) -> list[EarningsEntry]:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not provide earnings results.")

    def get_realized_pnl(self, span: str = "all", account_number: str | None = None) -> RealizedPnL:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not provide realized PnL.")

    def get_pnl_trade_history(
        self,
        symbol: str | None = None,
        account_number: str | None = None,
        lookback_days: int = 30,
    ) -> list[PnLTrade]:
        raise BrokerDataUnavailableError(f"Broker {self.name!r} does not provide realized PnL trade history.")
