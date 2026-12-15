"""Abstract interface for broker-agnostic market data, fundamentals, and earnings enrichment."""

from __future__ import annotations

from abc import ABC, abstractmethod

from friestrader.models import EarningsEntry, EquityFundamentals, HistoricalBar, Quote


class MarketDataProvider(ABC):
    """Supplies supplementary market data when a broker API omits fields or permissions."""

    @abstractmethod
    def get_quotes(self, symbols: list[str]) -> list[Quote]:
        """Return latest quotes for the given equity symbols."""

    @abstractmethod
    def get_historicals(
        self,
        symbol: str,
        start_date: str | None = None,
        end_date: str | None = None,
        interval: str = "day",
    ) -> list[HistoricalBar]:
        """Return daily split-adjusted OHLCV bars."""

    @abstractmethod
    def get_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        """Return fundamentals (market_cap, description, avg vol 30d, 52wk high/low)."""

    @abstractmethod
    def get_earnings_results(self, symbol: str) -> list[EarningsEntry]:
        """Return recent reported and upcoming earnings entries for a symbol."""
