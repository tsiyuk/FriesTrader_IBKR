"""Yahoo Finance (yfinance) data provider for enrichment and broker fallback."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from types import ModuleType
from typing import Any

from friestrader.data.base import MarketDataProvider
from friestrader.models import (
    BrokerDataUnavailableError,
    EarningsEntry,
    EquityFundamentals,
    HistoricalBar,
    Quote,
)


def _clean_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _clean_int(value: Any) -> int | None:
    num = _clean_float(value)
    if num is None:
        return None
    return int(round(num))


class YFinanceDataProvider(MarketDataProvider):
    """Broker-agnostic fallback for quotes, daily bars, fundamentals, and earnings."""

    def __init__(self, yf_module: ModuleType | None = None) -> None:
        self._yf = yf_module

    def _get_yf(self) -> Any:
        if self._yf is not None:
            return self._yf
        try:
            import yfinance as yf  # type: ignore[import-not-found]
        except ImportError as exc:
            raise BrokerDataUnavailableError(
                "Optional package 'yfinance' is not installed. Install with: pip install -e '.[data]'"
            ) from exc
        self._yf = yf
        return self._yf

    def get_quotes(self, symbols: list[str]) -> list[Quote]:
        yf = self._get_yf()
        out: list[Quote] = []
        for raw_sym in symbols:
            sym = raw_sym.strip().upper()
            ticker = yf.Ticker(sym)
            info = getattr(ticker, "info", {}) or {}
            fast = getattr(ticker, "fast_info", None)
            last_px = _clean_float(
                info.get("regularMarketPrice")
                or info.get("currentPrice")
                or (getattr(fast, "last_price", None) if fast is not None else None)
            )
            ask_px = _clean_float(info.get("ask"))
            bid_px = _clean_float(info.get("bid"))
            if ask_px is None or ask_px <= 0:
                ask_px = last_px
            if bid_px is None or bid_px <= 0:
                bid_px = last_px
            out.append(
                Quote(
                    symbol=sym,
                    last_trade_price=last_px,
                    ask=ask_px,
                    bid=bid_px,
                    previous_close=_clean_float(info.get("previousClose")),
                    open_price=_clean_float(info.get("open") or info.get("regularMarketOpen")),
                    high_price=_clean_float(info.get("dayHigh") or info.get("regularMarketDayHigh")),
                    low_price=_clean_float(info.get("dayLow") or info.get("regularMarketDayLow")),
                    volume=_clean_int(info.get("regularMarketVolume") or info.get("volume")),
                    timestamp=None,
                    source="yfinance",
                )
            )
        return out

    def get_historicals(
        self,
        symbol: str,
        start_date: str | None = None,
        end_date: str | None = None,
        interval: str = "day",
    ) -> list[HistoricalBar]:
        yf = self._get_yf()
        sym = symbol.strip().upper()
        end_d = date.fromisoformat(end_date) if end_date else date.today()
        start_d = date.fromisoformat(start_date) if start_date else end_d - timedelta(days=300)
        # yfinance end is exclusive, so add 1 day
        yf_end = (end_d + timedelta(days=1)).isoformat()

        yf_interval = "1d" if interval.lower() in {"day", "1d", "d"} else interval
        ticker = yf.Ticker(sym)
        df = ticker.history(start=start_d.isoformat(), end=yf_end, interval=yf_interval, auto_adjust=True)
        if df is None or (hasattr(df, "empty") and df.empty):
            return []

        bars: list[HistoricalBar] = []
        if hasattr(df, "iterrows"):
            for idx, row in df.iterrows():
                ts = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
                close_px = _clean_float(row.get("Close"))
                if close_px is None:
                    continue
                bars.append(
                    HistoricalBar(
                        begins_at=ts,
                        open_price=_clean_float(row.get("Open")) or close_px,
                        high_price=_clean_float(row.get("High")) or close_px,
                        low_price=_clean_float(row.get("Low")) or close_px,
                        close_price=close_px,
                        volume=_clean_int(row.get("Volume")) or 0,
                        interpolated=False,
                        adjusted=True,
                    )
                )
        elif isinstance(df, list):
            for row in df:
                close_px = _clean_float(row.get("Close") or row.get("close"))
                if close_px is None:
                    continue
                begins = str(row.get("Date") or row.get("begins_at") or "")[:10]
                bars.append(
                    HistoricalBar(
                        begins_at=begins,
                        open_price=_clean_float(row.get("Open") or row.get("open")) or close_px,
                        high_price=_clean_float(row.get("High") or row.get("high")) or close_px,
                        low_price=_clean_float(row.get("Low") or row.get("low")) or close_px,
                        close_price=close_px,
                        volume=_clean_int(row.get("Volume") or row.get("volume")) or 0,
                        interpolated=False,
                        adjusted=True,
                    )
                )
        return bars

    def get_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        yf = self._get_yf()
        out: list[EquityFundamentals] = []
        for raw_sym in symbols:
            sym = raw_sym.strip().upper()
            ticker = yf.Ticker(sym)
            info = getattr(ticker, "info", {}) or {}

            summary = info.get("longBusinessSummary") or ""
            short_name = info.get("shortName") or info.get("longName") or ""
            desc_parts = [p for p in (short_name, summary) if p]
            description = " — ".join(desc_parts) if desc_parts else None

            avg_vol_30d: float | None = None
            try:
                hist = self.get_historicals(
                    sym,
                    start_date=(date.today() - timedelta(days=50)).isoformat(),
                    end_date=date.today().isoformat(),
                    interval="day",
                )
                recent_vols = [b.volume for b in hist[-30:] if b.volume > 0]
                if len(recent_vols) >= 10:
                    avg_vol_30d = round(sum(recent_vols) / len(recent_vols), 2)
            except Exception:
                avg_vol_30d = None

            if avg_vol_30d is None:
                avg_vol_30d = _clean_float(info.get("averageVolume") or info.get("averageDailyVolume10Day"))

            out.append(
                EquityFundamentals(
                    symbol=sym,
                    name=short_name or None,
                    description=description,
                    sector=info.get("sector"),
                    industry=info.get("industry"),
                    market_cap=_clean_float(info.get("marketCap")),
                    volume=_clean_int(info.get("regularMarketVolume") or info.get("volume")),
                    average_volume_30_days=avg_vol_30d,
                    high_52_weeks=_clean_float(info.get("fiftyTwoWeekHigh")),
                    low_52_weeks=_clean_float(info.get("fiftyTwoWeekLow")),
                    pe_ratio=_clean_float(info.get("trailingPE")),
                    source="yfinance",
                )
            )
        return out

    def get_earnings_results(self, symbol: str) -> list[EarningsEntry]:
        yf = self._get_yf()
        sym = symbol.strip().upper()
        ticker = yf.Ticker(sym)
        entries: list[EarningsEntry] = []

        earnings_df = getattr(ticker, "earnings_dates", None)
        if earnings_df is not None and hasattr(earnings_df, "iterrows") and not getattr(earnings_df, "empty", False):
            for idx, row in earnings_df.iterrows():
                dt_obj: datetime | None = None
                if hasattr(idx, "to_pydatetime"):
                    dt_obj = idx.to_pydatetime()
                elif isinstance(idx, datetime):
                    dt_obj = idx
                elif isinstance(idx, str):
                    try:
                        dt_obj = datetime.fromisoformat(idx[:19])
                    except ValueError:
                        dt_obj = None
                report_date = dt_obj.date().isoformat() if dt_obj else str(idx)[:10]
                timing: str | None = None
                if dt_obj is not None:
                    if dt_obj.hour < 12:
                        timing = "am"
                    elif dt_obj.hour >= 15:
                        timing = "pm"
                eps_actual = _clean_float(row.get("Reported EPS"))
                eps_estimate = _clean_float(row.get("EPS Estimate"))
                yr = dt_obj.year if dt_obj else None
                qtr = ((dt_obj.month - 1) // 3) + 1 if dt_obj else None
                entries.append(
                    EarningsEntry(
                        year=yr,
                        quarter=qtr,
                        report_date=report_date,
                        timing=timing,
                        verified=eps_actual is not None,
                        eps_actual=eps_actual,
                        eps_estimate=eps_estimate,
                    )
                )

        if not entries:
            # Check calendar fallback (e.g. upcoming Earnings Date without full earnings_dates frame)
            cal = getattr(ticker, "calendar", None)
            if isinstance(cal, dict):
                edates = cal.get("Earnings Date") or []
                for item in edates if isinstance(edates, (list, tuple)) else [edates]:
                    iso = item.isoformat()[:10] if hasattr(item, "isoformat") else str(item)[:10]
                    if iso:
                        entries.append(
                            EarningsEntry(
                                year=None,
                                quarter=None,
                                report_date=iso,
                                timing=None,
                                verified=False,
                                eps_actual=None,
                                eps_estimate=_clean_float(cal.get("Earnings Average")),
                            )
                        )

        entries.sort(key=lambda e: e.report_date or "")
        return entries
