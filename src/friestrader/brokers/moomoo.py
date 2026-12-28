"""Moomoo / Futu OpenD broker adapter (Singapore FUTUSG & paper-first default)."""

from __future__ import annotations

import contextlib
import logging
import math
import sys
from datetime import date, timedelta
from typing import Any

from friestrader.brokers.base import BrokerAdapter, BrokerCapabilities
from friestrader.brokers.registry import register_broker
from friestrader.config import Settings
from friestrader.models import (
    BrokerDataUnavailableError,
    BrokerUnavailableError,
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

logger = logging.getLogger("friestrader.brokers.moomoo")

_KNOWN_MARKET_PREFIXES = frozenset({"US", "HK", "SG", "SH", "SZ", "JP", "AU", "CA", "MY", "FX"})


def _is_likely_otc_symbol(symbol: str) -> bool:
    """Heuristically detect 5-letter FINRA OTC ADRs/foreign ordinaries/bankruptcy tickers (Y/F/Q)."""
    sym = symbol.strip().upper()
    return len(sym) == 5 and sym.isalpha() and sym[-1] in {"Y", "F", "Q"}

_ORDER_STATUS_MAP: dict[str, str] = {
    "FILLED_ALL": "filled",
    "FILLED_PART": "partially_filled",
    "CANCELLED_PART": "partially_filled",
    "CANCELLED_ALL": "cancelled",
    "DELETED": "cancelled",
    "DISABLED": "cancelled",
    "FAILED": "rejected",
    "SUBMIT_FAILED": "rejected",
    "FILL_CANCELLED": "voided",
    "SUBMITTED": "open",
    "CANCELLING_PART": "open",
    "CANCELLING_ALL": "open",
    "UNSUBMITTED": "unconfirmed",
    "WAITING_SUBMIT": "unconfirmed",
    "SUBMITTING": "unconfirmed",
    "TIMEOUT": "unconfirmed",
    "NONE": "unconfirmed",
    "N/A": "unconfirmed",
    "": "unconfirmed",
}


def to_moomoo_code(symbol: str, market: str = "US") -> str:
    """Convert 'AAPL' or 'BRK.B' to 'US.AAPL' / 'US.BRK.B' without duplicating existing prefixes."""
    clean = symbol.strip().upper()
    if "." in clean:
        prefix, _rest = clean.split(".", 1)
        if prefix in _KNOWN_MARKET_PREFIXES:
            return clean
    return f"{market.strip().upper()}.{clean}"


def from_moomoo_code(code: str) -> str:
    """Convert 'US.AAPL' or 'US.BRK.B' back to canonical symbol 'AAPL' / 'BRK.B'."""
    clean = code.strip().upper()
    if "." in clean:
        prefix, rest = clean.split(".", 1)
        if prefix in _KNOWN_MARKET_PREFIXES and rest:
            return rest
    return clean


def _safe_float(value: Any, default: float | None = None) -> float | None:
    if value is None:
        return default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.upper() in {"N/A", "NA", "NONE", "NULL", "NAN"}:
            return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(num) or math.isinf(num):
        return default
    return num


def _safe_int(value: Any, default: int | None = None) -> int | None:
    num = _safe_float(value, default=None)
    if num is None:
        return default
    return int(round(num))


def map_moomoo_order_status(raw_status: Any) -> str:
    """Normalize Moomoo OrderStatus enum strings to canonical FriesTrader order states."""
    if raw_status is None:
        return "unconfirmed"
    key = str(raw_status).strip().upper()
    return _ORDER_STATUS_MAP.get(key, key.lower() if key else "unconfirmed")


def _df_to_records(data: Any) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if hasattr(data, "to_dict"):
        records = data.to_dict(orient="records")
        return list(records) if isinstance(records, list) else []
    return []


@register_broker("moomoo")
class MoomooBroker(BrokerAdapter):
    """Moomoo / Futu OpenD broker adapter supporting SG (FUTUSG) paper and live trading."""

    name = "moomoo"
    capabilities = BrokerCapabilities(
        supports_paper=True,
        supports_live=True,
        supports_fractional_shares=False,
        supports_watchlists=True,
        supports_scanner=True,
        supports_quotes=True,
        supports_historicals=True,
        supports_fundamentals=True,
        supports_earnings=False,
        supports_realized_pnl=True,
        supports_pnl_trade_history=True,
        supports_order_preview=True,
    )

    def __init__(
        self,
        settings: Settings,
        sdk_module: Any | None = None,
        quote_ctx: Any | None = None,
        trade_ctx: Any | None = None,
    ) -> None:
        super().__init__(settings)
        self._sdk = sdk_module
        self._quote_ctx = quote_ctx
        self._trade_ctx = trade_ctx
        self._resolved_acc_id: int | None = None
        self._unlocked_live = False

    def _load_sdk(self) -> Any:
        if self._sdk is not None:
            return self._sdk
        try:
            with contextlib.redirect_stdout(sys.stderr):
                import moomoo as ft  # type: ignore[import-not-found]
        except ImportError as exc:
            raise BrokerUnavailableError(
                "Optional package 'moomoo-api' is not installed. "
                "Install it with: pip install -e '.[moomoo]'"
            ) from exc
        self._sdk = ft
        return ft

    def _trd_env(self) -> Any:
        ft = self._load_sdk()
        if self.settings.broker.environment.lower() == "live":
            return ft.TrdEnv.REAL
        return ft.TrdEnv.SIMULATE

    def _trd_market(self) -> Any:
        ft = self._load_sdk()
        market_key = (self.settings.broker.market or "US").strip().upper()
        if hasattr(ft.TrdMarket, market_key):
            return getattr(ft.TrdMarket, market_key)
        return ft.TrdMarket.US

    def _qot_market(self) -> Any:
        ft = self._load_sdk()
        market_key = (self.settings.broker.market or "US").strip().upper()
        if hasattr(ft.Market, market_key):
            return getattr(ft.Market, market_key)
        return ft.Market.US

    def _security_firm(self) -> Any:
        ft = self._load_sdk()
        firm_key = (self.settings.broker.security_firm or "FUTUSG").strip().upper()
        if hasattr(ft.SecurityFirm, firm_key):
            return getattr(ft.SecurityFirm, firm_key)
        return ft.SecurityFirm.FUTUSG

    def _currency(self) -> Any:
        ft = self._load_sdk()
        curr_key = (self.settings.broker.currency or "USD").strip().upper()
        if hasattr(ft.Currency, curr_key):
            return getattr(ft.Currency, curr_key)
        return ft.Currency.USD

    def _ret_ok(self) -> Any:
        ft = self._load_sdk()
        return getattr(ft, "RET_OK", 0)

    def _ensure_quote_ctx(self) -> Any:
        if self._quote_ctx is not None:
            return self._quote_ctx
        ft = self._load_sdk()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                self._quote_ctx = ft.OpenQuoteContext(
                    host=self.settings.broker.moomoo_host,
                    port=self.settings.broker.moomoo_port,
                )
        except Exception as exc:
            raise BrokerUnavailableError(
                f"Failed to connect Moomoo OpenQuoteContext at "
                f"{self.settings.broker.moomoo_host}:{self.settings.broker.moomoo_port}: {exc}"
            ) from exc
        return self._quote_ctx

    def _ensure_trade_ctx(self) -> Any:
        if self._trade_ctx is None:
            ft = self._load_sdk()
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    self._trade_ctx = ft.OpenSecTradeContext(
                        filter_trdmarket=self._trd_market(),
                        host=self.settings.broker.moomoo_host,
                        port=self.settings.broker.moomoo_port,
                        security_firm=self._security_firm(),
                    )
            except Exception as exc:
                raise BrokerUnavailableError(
                    f"Failed to connect Moomoo OpenSecTradeContext at "
                    f"{self.settings.broker.moomoo_host}:{self.settings.broker.moomoo_port}: {exc}"
                ) from exc

        if self._resolved_acc_id is None:
            self._resolved_acc_id = self._resolve_account_id()

        if self.settings.broker.environment.lower() == "live" and not self._unlocked_live:
            self._unlock_live_trade()

        return self._trade_ctx

    def _resolve_account_id(self) -> int:
        assert self._trade_ctx is not None
        ret, data = self._trade_ctx.get_acc_list()
        if ret != self._ret_ok():
            raise BrokerUnavailableError(f"Moomoo get_acc_list failed: {data}")

        records = _df_to_records(data)
        target_env = self._trd_env()
        matching = [r for r in records if str(r.get("trd_env")) == str(target_env)]
        if not matching:
            raise BrokerUnavailableError(
                f"No Moomoo account available for trd_env={target_env}, "
                f"security_firm={self.settings.broker.security_firm}, "
                f"market={self.settings.broker.market}."
            )

        configured_id = self.settings.broker.moomoo_account_id
        if configured_id and configured_id > 0:
            for row in matching:
                if _safe_int(row.get("acc_id")) == configured_id:
                    return configured_id
            raise BrokerUnavailableError(
                f"Configured Moomoo account_id={configured_id} not found in {target_env} accounts."
            )

        selected = _safe_int(matching[0].get("acc_id"), 0)
        if not selected:
            raise BrokerUnavailableError("Resolved Moomoo acc_id was 0 / missing.")
        return selected

    def _unlock_live_trade(self) -> None:
        """Unlock real-money trading only when running in live environment."""
        if self.settings.broker.environment.lower() != "live":
            return
        assert self._trade_ctx is not None
        pwd = self.settings.broker.moomoo_unlock_password
        pwd_md5 = self.settings.broker.moomoo_unlock_password_md5
        if not pwd and not pwd_md5:
            return
        kwargs: dict[str, Any] = {}
        if pwd_md5:
            kwargs["password_md5"] = pwd_md5
        else:
            kwargs["password"] = pwd
        ret, msg = self._trade_ctx.unlock_trade(**kwargs)
        if ret != self._ret_ok():
            raise BrokerUnavailableError(f"Moomoo unlock_trade failed: {msg}")
        self._unlocked_live = True

    def connect(self) -> None:
        self._ensure_trade_ctx()
        self._ensure_quote_ctx()

    def close(self) -> None:
        for attr in ("_quote_ctx", "_trade_ctx"):
            ctx = getattr(self, attr, None)
            if ctx is not None and hasattr(ctx, "close"):
                try:
                    ctx.close()
                except Exception:
                    pass
            setattr(self, attr, None)

    def health_check(self) -> dict[str, Any]:
        status: dict[str, Any] = {
            "ok": False,
            "broker": self.name,
            "environment": self.settings.broker.environment,
            "read_only": self.settings.safety.read_only,
            "host": self.settings.broker.moomoo_host,
            "port": self.settings.broker.moomoo_port,
            "security_firm": self.settings.broker.security_firm,
            "market": self.settings.broker.market,
            "currency": self.settings.broker.currency,
            "capabilities": self.capabilities.to_dict(),
        }
        try:
            self._ensure_trade_ctx()
            status["account_number"] = str(self._resolved_acc_id)
            status["trade_connected"] = True
        except Exception as exc:
            status["trade_connected"] = False
            status["trade_error"] = str(exc)

        try:
            self._ensure_quote_ctx()
            status["quote_connected"] = True
        except Exception as exc:
            status["quote_connected"] = False
            status["quote_error"] = str(exc)

        status["ok"] = bool(status.get("trade_connected")) and bool(status.get("quote_connected"))
        return status

    def get_portfolio(self, account_number: str | None = None) -> Portfolio:
        ctx = self._ensure_trade_ctx()
        acc_id = _safe_int(account_number, self._resolved_acc_id) if account_number else self._resolved_acc_id
        ret, data = ctx.accinfo_query(
            trd_env=self._trd_env(),
            acc_id=acc_id or 0,
            currency=self._currency(),
        )
        if ret != self._ret_ok():
            raise BrokerUnavailableError(f"Moomoo accinfo_query failed: {data}")
        rows = _df_to_records(data)
        if not rows:
            raise BrokerUnavailableError("Moomoo accinfo_query returned empty table.")

        row = rows[0]
        cash = _safe_float(row.get("cash"))
        if cash is None:
            cash = _safe_float(row.get("us_cash"), 0.0)
        equity_val = _safe_float(row.get("market_val"))
        if equity_val is None:
            equity_val = _safe_float(row.get("long_mv"))
        if equity_val is None:
            equity_val = _safe_float(row.get("securities_assets"), 0.0)
        total_val = _safe_float(row.get("total_assets"))
        if total_val is None:
            total_val = (cash or 0.0) + (equity_val or 0.0)
        buying_power = _safe_float(row.get("available_funds"))
        if buying_power is None:
            buying_power = _safe_float(row.get("power"), cash)

        return Portfolio(
            account_number=str(acc_id or self._resolved_acc_id or ""),
            broker=self.name,
            environment=self.settings.broker.environment,
            currency=self.settings.broker.currency,
            total_value=round(total_val or 0.0, 2),
            equity_value=round(equity_val or 0.0, 2),
            cash=round(cash or 0.0, 2),
            buying_power=round(buying_power or 0.0, 2) if buying_power is not None else None,
            unrealized_pnl=_safe_float(row.get("unrealized_pl")),
            realized_pnl=_safe_float(row.get("realized_pl")),
        )

    def get_equity_positions(self, account_number: str | None = None) -> list[Position]:
        ctx = self._ensure_trade_ctx()
        acc_id = _safe_int(account_number, self._resolved_acc_id) if account_number else self._resolved_acc_id
        ret, data = ctx.position_list_query(
            trd_env=self._trd_env(),
            acc_id=acc_id or 0,
            position_market=self._trd_market(),
        )
        if ret != self._ret_ok():
            raise BrokerUnavailableError(f"Moomoo position_list_query failed: {data}")

        positions: list[Position] = []
        for row in _df_to_records(data):
            qty = _safe_float(row.get("qty"), 0.0) or 0.0
            if qty <= 0:
                continue
            can_sell = _safe_float(row.get("can_sell_qty"))
            if can_sell is None:
                can_sell = qty
            avg_cost = _safe_float(row.get("average_cost"))
            if avg_cost is None or avg_cost <= 0:
                avg_cost = _safe_float(row.get("cost_price"))
            if avg_cost is None or avg_cost <= 0:
                avg_cost = _safe_float(row.get("diluted_cost"), 0.0)
            unrealized = _safe_float(row.get("unrealized_pl"))
            if unrealized is None:
                unrealized = _safe_float(row.get("pl_val"))

            positions.append(
                Position(
                    symbol=from_moomoo_code(str(row.get("code", ""))),
                    quantity=qty,
                    can_sell_quantity=can_sell,
                    average_buy_price=avg_cost or 0.0,
                    current_price=_safe_float(row.get("nominal_price")),
                    market_value=_safe_float(row.get("market_val")),
                    unrealized_pnl=unrealized,
                    realized_pnl=_safe_float(row.get("realized_pl")),
                    currency=str(row.get("currency") or self.settings.broker.currency),
                    account_number=str(acc_id or self._resolved_acc_id or ""),
                )
            )
        return positions

    def get_watchlists(self) -> list[Watchlist]:
        ft = self._load_sdk()
        qot = self._ensure_quote_ctx()
        ret, data = qot.get_user_security_group(group_type=ft.UserSecurityGroupType.ALL)
        if ret != self._ret_ok():
            raise BrokerDataUnavailableError(f"Moomoo get_user_security_group failed: {data}")

        watchlists: list[Watchlist] = []
        for row in _df_to_records(data):
            group_name = str(row.get("group_name") or "").strip()
            if group_name:
                watchlists.append(Watchlist(list_id=group_name, display_name=group_name, source="moomoo"))
        return watchlists

    def get_watchlist_items(self, list_id: str) -> list[WatchlistItem]:
        qot = self._ensure_quote_ctx()
        ret, data = qot.get_user_security(list_id)
        if ret != self._ret_ok():
            raise BrokerDataUnavailableError(f"Moomoo get_user_security({list_id!r}) failed: {data}")

        prefix = f"{self.settings.broker.market.strip().upper()}."
        items: list[WatchlistItem] = []
        for row in _df_to_records(data):
            code = str(row.get("code") or "").strip().upper()
            if not code or not code.startswith(prefix):
                continue
            items.append(
                WatchlistItem(
                    symbol=from_moomoo_code(code),
                    name=str(row.get("name") or "") or None,
                    lot_size=_safe_int(row.get("lot_size"), 1) or 1,
                )
            )
        return items

    def run_scan(
        self,
        scan_id: str,
        universe_rules: dict[str, Any] | None = None,
        max_candidates: int = 20,
    ) -> ScanResult:
        ft = self._load_sdk()
        qot = self._ensure_quote_ctx()
        rules = universe_rules or {}

        base_filters: list[Any] = []
        min_price = _safe_float(rules.get("penny_stock_price_threshold_usd"), 5.0)
        if rules.get("penny_stock_filter_enabled", True) and min_price is not None:
            price_filter = ft.SimpleFilter()
            price_filter.stock_field = ft.StockField.CUR_PRICE
            price_filter.filter_min = float(min_price)
            price_filter.is_no_filter = False
            base_filters.append(price_filter)

        min_cap = _safe_float(rules.get("min_market_cap_usd"))
        max_cap = _safe_float(rules.get("max_market_cap_usd"))
        if min_cap is not None or max_cap is not None:
            cap_filter = ft.SimpleFilter()
            cap_filter.stock_field = ft.StockField.MARKET_VAL
            if min_cap is not None:
                cap_filter.filter_min = float(min_cap)
            if max_cap is not None:
                cap_filter.filter_max = float(max_cap)
            cap_filter.is_no_filter = False
            base_filters.append(cap_filter)

        vol_filter = ft.SimpleFilter()
        vol_filter.stock_field = ft.StockField.VOLUME_RATIO
        vol_filter.filter_min = 1.0
        vol_filter.sort = ft.SortDir.DESCEND
        vol_filter.is_no_filter = False
        base_filters.append(vol_filter)

        filters = list(base_filters)
        used_acc_filter = False
        raw_min_avg_vol = (
            rules.get("min_avg_daily_volume")
            if rules.get("min_avg_daily_volume") is not None
            else rules.get("min_avg_volume_30d")
        )
        min_avg_vol = _safe_float(raw_min_avg_vol, 1_000_000.0)
        if (
            min_avg_vol is not None
            and min_avg_vol > 0
            and hasattr(ft, "AccumulateFilter")
            and hasattr(ft.StockField, "VOLUME")
        ):
            # AccumulateField_Volume represents daily average volume (20 trading days ~= 30 calendar days).
            avg_vol_filter = ft.AccumulateFilter()
            avg_vol_filter.stock_field = ft.StockField.VOLUME
            avg_vol_filter.days = 20
            avg_vol_filter.filter_min = float(min_avg_vol)
            avg_vol_filter.is_no_filter = False
            filters.append(avg_vol_filter)
            used_acc_filter = True

        fetch_num = max(25, min(int(max_candidates) * 5, 200))
        ret, data = qot.get_stock_filter(
            market=self._qot_market(),
            filter_list=filters,
            num=fetch_num,
        )
        if ret != self._ret_ok() and used_acc_filter:
            logger.warning(
                "Moomoo get_stock_filter with AccumulateFilter failed (%s); retrying with base filters.",
                data,
            )
            ret, data = qot.get_stock_filter(
                market=self._qot_market(),
                filter_list=base_filters,
                num=fetch_num,
            )
        if ret != self._ret_ok():
            raise BrokerDataUnavailableError(f"Moomoo get_stock_filter failed: {data}")

        stock_items = []
        if isinstance(data, tuple) and len(data) == 3:
            _last_page, _all_count, stock_items = data
        elif isinstance(data, list):
            stock_items = data

        is_us_market = self.settings.broker.market.strip().upper() == "US"
        candidates: list[ScanCandidate] = []
        seen: set[str] = set()
        for entry in stock_items:
            code = getattr(entry, "stock_code", None)
            if not code:
                continue
            sym = from_moomoo_code(str(code))
            if sym in seen:
                continue
            if is_us_market and _is_likely_otc_symbol(sym):
                continue
            seen.add(sym)
            candidates.append(
                ScanCandidate(
                    symbol=sym,
                    name=getattr(entry, "stock_name", None),
                    last_trade_price=_safe_float(getattr(entry, "cur_price", None)),
                    market_cap=_safe_float(getattr(entry, "market_val", None)),
                    volume_ratio=_safe_float(getattr(entry, "volume_ratio", None)),
                    source="market_scan",
                )
            )
            if len(candidates) >= max_candidates:
                break
        return ScanResult(scan_id=scan_id, items=candidates, source="moomoo")

    def _fetch_snapshots(self, symbols: list[str]) -> list[dict[str, Any]]:
        qot = self._ensure_quote_ctx()
        market = self.settings.broker.market
        codes = [to_moomoo_code(s, market=market) for s in symbols]
        all_rows: list[dict[str, Any]] = []
        for idx in range(0, len(codes), 400):
            chunk = codes[idx : idx + 400]
            ret, data = qot.get_market_snapshot(chunk)
            if ret != self._ret_ok():
                raise BrokerDataUnavailableError(f"Moomoo get_market_snapshot failed: {data}")
            all_rows.extend(_df_to_records(data))
        return all_rows

    def get_equity_quotes(self, symbols: list[str]) -> list[Quote]:
        rows = self._fetch_snapshots(symbols)
        quotes: list[Quote] = []
        for row in rows:
            last_px = _safe_float(row.get("last_price"))
            ask_px = _safe_float(row.get("ask_price"))
            bid_px = _safe_float(row.get("bid_price"))
            if ask_px is None or ask_px <= 0:
                ask_px = last_px
            if bid_px is None or bid_px <= 0:
                bid_px = last_px

            quotes.append(
                Quote(
                    symbol=from_moomoo_code(str(row.get("code", ""))),
                    last_trade_price=last_px,
                    ask=ask_px,
                    bid=bid_px,
                    previous_close=_safe_float(row.get("prev_close_price")),
                    open_price=_safe_float(row.get("open_price")),
                    high_price=_safe_float(row.get("high_price")),
                    low_price=_safe_float(row.get("low_price")),
                    volume=_safe_int(row.get("volume")),
                    timestamp=str(row.get("update_time") or "") or None,
                    source="moomoo",
                )
            )
        return quotes

    def get_equity_historicals(
        self,
        symbol: str,
        start_date: str | None = None,
        end_date: str | None = None,
        interval: str = "day",
    ) -> list[HistoricalBar]:
        ft = self._load_sdk()
        qot = self._ensure_quote_ctx()
        code = to_moomoo_code(symbol, market=self.settings.broker.market)
        end_s = end_date or date.today().isoformat()
        start_s = start_date or (date.fromisoformat(end_s) - timedelta(days=300)).isoformat()

        ktype = ft.KLType.K_DAY if interval.lower() in {"day", "1d", "d"} else ft.KLType.K_DAY
        bars: list[HistoricalBar] = []
        page_key = None

        while True:
            ret, data, next_key = qot.request_history_kline(
                code,
                start=start_s,
                end=end_s,
                ktype=ktype,
                autype=ft.AuType.QFQ,
                max_count=1000,
                page_req_key=page_key,
            )
            if ret != self._ret_ok():
                raise BrokerDataUnavailableError(f"Moomoo request_history_kline({code}) failed: {data}")
            for row in _df_to_records(data):
                close_px = _safe_float(row.get("close"))
                if close_px is None:
                    continue
                bars.append(
                    HistoricalBar(
                        begins_at=str(row.get("time_key") or "")[:10],
                        open_price=_safe_float(row.get("open"), close_px) or close_px,
                        high_price=_safe_float(row.get("high"), close_px) or close_px,
                        low_price=_safe_float(row.get("low"), close_px) or close_px,
                        close_price=close_px,
                        volume=_safe_int(row.get("volume"), 0) or 0,
                        interpolated=False,
                        adjusted=True,
                    )
                )
            if not next_key:
                break
            page_key = next_key

        return bars

    def get_equity_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        rows = self._fetch_snapshots(symbols)
        out: list[EquityFundamentals] = []
        for row in rows:
            out.append(
                EquityFundamentals(
                    symbol=from_moomoo_code(str(row.get("code", ""))),
                    name=row.get("name") or row.get("stock_name"),
                    description=None,  # Enriched by MarketDataProvider
                    market_cap=_safe_float(row.get("total_market_val")),
                    volume=_safe_int(row.get("volume")),
                    average_volume_30_days=None,  # Enriched by MarketDataProvider or historicals
                    high_52_weeks=_safe_float(row.get("highest52weeks_price")),
                    low_52_weeks=_safe_float(row.get("lowest52weeks_price")),
                    pe_ratio=_safe_float(row.get("pe_ratio")),
                    source="moomoo",
                )
            )
        return out

    def _resolve_moomoo_order_params(
        self,
        request: OrderRequest,
        reference_price: float | None,
    ) -> tuple[Any, float]:
        ft = self._load_sdk()
        req_type = request.order_type.strip().lower()
        side = request.side.strip().lower()
        broker_rules = self.settings.risk_rules.get("broker", {}) if isinstance(self.settings.risk_rules.get("broker"), dict) else {}
        default_type = (
            str(broker_rules.get("default_order_type", self.settings.broker.default_order_type)).strip().lower()
            or self.settings.broker.default_order_type.lower()
        )
        raw_collar_bps = broker_rules.get("limit_collar_bps", self.settings.broker.limit_collar_bps)
        collar_bps = (
            float(self.settings.broker.limit_collar_bps)
            if raw_collar_bps is None
            else float(raw_collar_bps)
        )

        if req_type == "limit":
            if request.limit_price is None or request.limit_price <= 0:
                raise BrokerUnavailableError("Limit order requires a positive limit_price.")
            return ft.OrderType.NORMAL, round(float(request.limit_price), 2)

        if req_type == "limit_collar":
            if not reference_price or reference_price <= 0:
                raise BrokerUnavailableError("Limit collar order requires a positive reference price.")
            bps = collar_bps / 10_000.0
            factor = (1.0 + bps) if side == "buy" else max(0.01, 1.0 - bps)
            return ft.OrderType.NORMAL, round(float(reference_price) * factor, 2)

        if default_type == "limit_collar" and reference_price and reference_price > 0:
            bps = collar_bps / 10_000.0
            factor = (1.0 + bps) if side == "buy" else max(0.01, 1.0 - bps)
            return ft.OrderType.NORMAL, round(float(reference_price) * factor, 2)

        return ft.OrderType.MARKET, float(reference_price or 0.0)

    def review_equity_order(
        self,
        request: OrderRequest,
        resolved_quantity: float,
        estimated_price: float | None,
    ) -> list[OrderCheck]:
        if resolved_quantity <= 0:
            return []
        ctx = self._ensure_trade_ctx()
        code = to_moomoo_code(request.symbol, market=self.settings.broker.market)
        moomoo_order_type, eff_price = self._resolve_moomoo_order_params(request, estimated_price)
        acc_id = _safe_int(request.account_number, self._resolved_acc_id) if request.account_number else self._resolved_acc_id

        ret, data = ctx.acctradinginfo_query(
            order_type=moomoo_order_type,
            code=code,
            price=float(eff_price or estimated_price or 0.0),
            trd_env=self._trd_env(),
            acc_id=acc_id or 0,
        )
        if ret != self._ret_ok():
            return [
                OrderCheck(
                    code="BROKER_PREVIEW_FAILED",
                    severity="blocking",
                    message=f"Moomoo acctradinginfo_query failed: {data}",
                )
            ]

        rows = _df_to_records(data)
        if not rows:
            return []
        row = rows[0]
        checks: list[OrderCheck] = []
        side = request.side.strip().lower()
        if side == "buy":
            max_cash_buy = _safe_float(row.get("max_cash_buy"))
            if max_cash_buy is not None and resolved_quantity > max_cash_buy + 1e-6:
                checks.append(
                    OrderCheck(
                        code="INSUFFICIENT_BUYING_POWER",
                        severity="blocking",
                        message=(
                            f"Order quantity {resolved_quantity} exceeds Moomoo max_cash_buy "
                            f"({max_cash_buy})."
                        ),
                    )
                )
        else:
            max_sell = _safe_float(row.get("max_position_sell"))
            if max_sell is not None and resolved_quantity > max_sell + 1e-6:
                checks.append(
                    OrderCheck(
                        code="INSUFFICIENT_SELLABLE_SHARES",
                        severity="blocking",
                        message=(
                            f"Sell quantity {resolved_quantity} exceeds Moomoo max_position_sell "
                            f"({max_sell})."
                        ),
                    )
                )
        return checks

    def _row_to_order_record(self, row: dict[str, Any]) -> OrderRecord:
        raw_status = str(row.get("order_status") or "NONE")
        return OrderRecord(
            order_id=str(row.get("order_id") or ""),
            ref_id=str(row.get("remark") or "") or None,
            symbol=from_moomoo_code(str(row.get("code") or "")),
            side=str(row.get("trd_side") or "").strip().lower(),
            order_type=str(row.get("order_type") or "").strip().lower(),
            state=map_moomoo_order_status(raw_status),
            raw_state=raw_status,
            quantity=_safe_float(row.get("qty"), 0.0) or 0.0,
            cumulative_quantity=_safe_float(row.get("dealt_qty"), 0.0) or 0.0,
            limit_price=_safe_float(row.get("price")),
            average_price=_safe_float(row.get("dealt_avg_price")),
            created_at=str(row.get("create_time") or "") or None,
            updated_at=str(row.get("updated_time") or "") or None,
            error_message=str(row.get("last_err_msg") or "") or None,
            broker=self.name,
            environment=self.settings.broker.environment,
        )

    def place_equity_order(
        self,
        request: OrderRequest,
        resolved_quantity: float,
        reference_price: float | None = None,
    ) -> OrderRecord:
        ft = self._load_sdk()
        ctx = self._ensure_trade_ctx()
        code = to_moomoo_code(request.symbol, market=self.settings.broker.market)
        trd_side = ft.TrdSide.BUY if request.side.strip().lower() == "buy" else ft.TrdSide.SELL
        moomoo_order_type, eff_price = self._resolve_moomoo_order_params(request, reference_price)
        tif = ft.TimeInForce.GTC if request.time_in_force.strip().lower() == "gtc" else ft.TimeInForce.DAY
        remark = (request.ref_id or "")[:64] or None
        acc_id = _safe_int(request.account_number, self._resolved_acc_id) if request.account_number else self._resolved_acc_id

        ret, data = ctx.place_order(
            price=float(eff_price),
            qty=float(resolved_quantity),
            code=code,
            trd_side=trd_side,
            order_type=moomoo_order_type,
            trd_env=self._trd_env(),
            acc_id=acc_id or 0,
            remark=remark,
            time_in_force=tif,
        )
        if ret != self._ret_ok():
            raise BrokerUnavailableError(f"Moomoo place_order failed: {data}")

        rows = _df_to_records(data)
        if not rows:
            return OrderRecord(
                order_id="",
                ref_id=remark,
                symbol=from_moomoo_code(code),
                side=request.side.strip().lower(),
                order_type=request.order_type.strip().lower(),
                state="unconfirmed",
                raw_state="SUBMITTED",
                quantity=resolved_quantity,
                cumulative_quantity=0.0,
                limit_price=eff_price if moomoo_order_type == ft.OrderType.NORMAL else request.limit_price,
                broker=self.name,
                environment=self.settings.broker.environment,
            )
        return self._row_to_order_record(rows[0])

    def get_equity_orders(
        self,
        order_id: str | None = None,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        account_number: str | None = None,
    ) -> list[OrderRecord]:
        ctx = self._ensure_trade_ctx()
        acc_id = _safe_int(account_number, self._resolved_acc_id) if account_number else self._resolved_acc_id
        code = to_moomoo_code(symbol, market=self.settings.broker.market) if symbol else ""

        records_by_id: dict[str, OrderRecord] = {}
        ret, data = ctx.order_list_query(
            order_id=order_id or "",
            code=code,
            start=start_date or "",
            end=end_date or "",
            trd_env=self._trd_env(),
            acc_id=acc_id or 0,
        )
        if ret != self._ret_ok():
            raise BrokerUnavailableError(f"Moomoo order_list_query failed: {data}")

        for row in _df_to_records(data):
            rec = self._row_to_order_record(row)
            if rec.order_id:
                records_by_id[rec.order_id] = rec

        should_check_history = bool(start_date or end_date or (order_id and order_id not in records_by_id))
        if should_check_history and hasattr(ctx, "history_order_list_query"):
            try:
                h_ret, h_data = ctx.history_order_list_query(
                    code=code,
                    start=start_date or "",
                    end=end_date or "",
                    trd_env=self._trd_env(),
                    acc_id=acc_id or 0,
                )
                if h_ret == self._ret_ok():
                    for row in _df_to_records(h_data):
                        rec = self._row_to_order_record(row)
                        if order_id and rec.order_id != order_id:
                            continue
                        if rec.order_id and rec.order_id not in records_by_id:
                            records_by_id[rec.order_id] = rec
            except Exception:
                # Paper/SIMULATE accounts often restrict historical order queries; ignore gracefully.
                pass

        return list(records_by_id.values())

    def cancel_equity_order(
        self,
        order_id: str,
        account_number: str | None = None,
    ) -> OrderRecord:
        ft = self._load_sdk()
        ctx = self._ensure_trade_ctx()
        acc_id = _safe_int(account_number, self._resolved_acc_id) if account_number else self._resolved_acc_id

        ret, data = ctx.modify_order(
            ft.ModifyOrderOp.CANCEL,
            order_id=order_id,
            qty=0,
            price=0,
            trd_env=self._trd_env(),
            acc_id=acc_id or 0,
        )
        if ret != self._ret_ok():
            raise BrokerUnavailableError(f"Moomoo modify_order(CANCEL, {order_id}) failed: {data}")

        matches = self.get_equity_orders(order_id=order_id, account_number=account_number)
        if matches:
            return matches[0]
        return OrderRecord(
            order_id=order_id,
            ref_id=None,
            symbol="",
            side="",
            order_type="",
            state="cancelled",
            raw_state="CANCELLED_ALL",
            quantity=0.0,
            cumulative_quantity=0.0,
            broker=self.name,
            environment=self.settings.broker.environment,
        )

    def get_realized_pnl(self, span: str = "all", account_number: str | None = None) -> RealizedPnL:
        norm_span = span.strip().lower()
        portfolio = self.get_portfolio(account_number=account_number)
        if norm_span == "all" and portfolio.realized_pnl is not None:
            return RealizedPnL(
                account_number=portfolio.account_number,
                span="all",
                total_returns=round(portfolio.realized_pnl, 2),
                realized_gains=round(max(0.0, portfolio.realized_pnl), 2),
                realized_losses=round(min(0.0, portfolio.realized_pnl), 2),
                trade_count=0,
                source="moomoo_accinfo",
            )
        raise BrokerDataUnavailableError(
            f"Moomoo does not directly expose pre-aggregated {norm_span!r} realized PnL; falling back to local trade log."
        )

    def get_pnl_trade_history(
        self,
        symbol: str | None = None,
        account_number: str | None = None,
        lookback_days: int = 30,
    ) -> list[PnLTrade]:
        raise BrokerDataUnavailableError(
            "Moomoo OpenD deals API does not pair FIFO realized gain/loss per closing lot; falling back to local trade log."
        )
