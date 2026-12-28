"""Unified broker-agnostic TradingService combining broker, safety, and data fallbacks."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from friestrader.brokers.base import BrokerAdapter
from friestrader.config import (
    Settings,
    format_conviction_pct_arg,
    resolve_conviction_tier_pct,
    resolve_paper_capital_settings,
)
from friestrader.data.base import MarketDataProvider
from friestrader.data.local_universe import LocalUniverseProvider
from friestrader.data.pnl_fallback import LocalTradeLogPnLProvider
from friestrader.data.research_inbox import ResearchInboxProvider
from friestrader.data.substack import SubstackFeedProvider
from friestrader.data.yfinance_provider import YFinanceDataProvider
from friestrader.models import (
    BrokerDataUnavailableError,
    EarningsEntry,
    EquityFundamentals,
    HistoricalBar,
    OrderCheck,
    OrderRecord,
    OrderRequest,
    OrderReviewResult,
    PnLTrade,
    Portfolio,
    Position,
    Quote,
    RealizedPnL,
    SafetyViolationError,
    ScanCandidate,
    ScanResult,
    Watchlist,
    WatchlistItem,
)
from friestrader.safety import SafetyGuard, count_dry_run_cycles

_CANCELLED_OR_REJECTED_STATES = frozenset({"cancelled", "rejected", "failed", "voided"})


class TradingService:
    """Facade exposed via MCP tools and CLI smoke checks across all broker adapters."""

    def __init__(
        self,
        settings: Settings,
        broker: BrokerAdapter,
        data_provider: MarketDataProvider | None = None,
        local_universe: LocalUniverseProvider | None = None,
        pnl_fallback: LocalTradeLogPnLProvider | None = None,
        substack_provider: SubstackFeedProvider | None = None,
        research_inbox_provider: ResearchInboxProvider | None = None,
    ) -> None:
        self.settings = settings
        self.broker = broker
        self.safety = SafetyGuard(settings)
        self.data_provider: MarketDataProvider | None = (
            data_provider
            if data_provider is not None
            else (YFinanceDataProvider() if settings.broker.use_data_provider_fallback else None)
        )
        self.local_universe = (
            local_universe
            if local_universe is not None
            else LocalUniverseProvider(settings.universe_path)
        )
        self.pnl_fallback = (
            pnl_fallback
            if pnl_fallback is not None
            else LocalTradeLogPnLProvider(settings.trade_log_path)
        )
        self.substack_provider = (
            substack_provider
            if substack_provider is not None
            else SubstackFeedProvider(settings.substack_feeds_path or (settings.repo_root / "substack_feeds.json"))
        )
        self.research_inbox_provider = (
            research_inbox_provider
            if research_inbox_provider is not None
            else ResearchInboxProvider(settings.research_inbox_path or (settings.repo_root / "research_inbox.jsonl"))
        )

    def broker_health(self) -> dict[str, Any]:
        health = self.broker.health_check()
        risk_rules = self.settings.reload_risk_rules()
        health.setdefault("broker", self.broker.name)
        health.setdefault("environment", self.settings.broker.environment)
        health.setdefault("read_only", self.settings.safety.read_only)
        exec_block = risk_rules.get("execution", {}) if isinstance(risk_rules.get("execution"), dict) else {}
        broker_block = risk_rules.get("broker", {}) if isinstance(risk_rules.get("broker"), dict) else {}
        health["execution_mode"] = exec_block.get("mode", "dry_run")
        health["dry_run_cycles"] = count_dry_run_cycles(self.settings.trade_log_path)
        health["dry_run_min_cycles_before_live"] = int(exec_block.get("dry_run_min_cycles_before_live", 10))
        health["default_order_type"] = str(
            broker_block.get("default_order_type", self.settings.broker.default_order_type)
        ).strip().lower() or self.settings.broker.default_order_type
        raw_collar_bps = broker_block.get("limit_collar_bps", self.settings.broker.limit_collar_bps)
        health["limit_collar_bps"] = (
            self.settings.broker.limit_collar_bps
            if raw_collar_bps is None
            else int(raw_collar_bps) if float(raw_collar_bps).is_integer() else float(raw_collar_bps)
        )
        health["allow_paper_orders"] = bool(self.settings.safety.allow_paper_orders)
        health["allow_live_orders"] = bool(self.settings.safety.allow_live_orders)
        health["skip_dry_run_cycle_check_in_paper"] = bool(
            self.settings.safety.skip_dry_run_cycle_check_in_paper
            and self.settings.broker.environment.lower() == "paper"
        )
        try:
            self.safety.assert_order_transmission_allowed(
                risk_rules=risk_rules,
                trade_log_path=self.settings.trade_log_path,
            )
            health["order_transmission_allowed"] = True
            health["order_transmission_block_code"] = None
            health["order_transmission_block_reason"] = None
        except SafetyViolationError as exc:
            health["order_transmission_allowed"] = False
            health["order_transmission_block_code"] = exc.code
            health["order_transmission_block_reason"] = exc.message
        health["use_local_watchlist_fallback"] = self.settings.broker.use_local_watchlist_fallback
        health["use_data_provider_fallback"] = self.settings.broker.use_data_provider_fallback
        paper_cap, _init_cash = resolve_paper_capital_settings(
            risk_rules=risk_rules,
            broker_name=self.broker.name,
            environment=self.settings.broker.environment,
        )
        health["paper_capital_usd"] = paper_cap
        health["conviction_tier_pct"] = resolve_conviction_tier_pct(risk_rules)
        health["conviction_pct_arg"] = format_conviction_pct_arg(risk_rules)
        return health

    def get_watchlists(self) -> list[Watchlist]:
        watchlists: list[Watchlist] = []
        if self.broker.capabilities.supports_watchlists:
            try:
                watchlists.extend(self.broker.get_watchlists())
            except BrokerDataUnavailableError:
                if not self.settings.broker.use_local_watchlist_fallback:
                    raise

        if self.settings.broker.use_local_watchlist_fallback:
            existing_names = {w.display_name for w in watchlists}
            for local_wl in self.local_universe.get_watchlists():
                if local_wl.display_name not in existing_names:
                    watchlists.append(local_wl)
        return watchlists

    def get_watchlist_items(self, list_id: str) -> list[WatchlistItem]:
        if list_id.startswith("local:"):
            return self.local_universe.get_watchlist_items(list_id)

        if self.broker.capabilities.supports_watchlists:
            try:
                items = self.broker.get_watchlist_items(list_id)
                if items:
                    return items
            except BrokerDataUnavailableError:
                if not self.settings.broker.use_local_watchlist_fallback:
                    raise

        if self.settings.broker.use_local_watchlist_fallback:
            return self.local_universe.get_watchlist_items(list_id)
        return []

    def run_scan(self, scan_id: str, max_candidates: int = 5) -> ScanResult:
        risk_rules = self.settings.reload_risk_rules()
        universe_rules = risk_rules.get("universe", {}) if isinstance(risk_rules.get("universe"), dict) else {}
        cap = max(1, int(max_candidates or universe_rules.get("supplementary_scan_max_candidates", 5)))
        try:
            return self.broker.run_scan(scan_id=scan_id, universe_rules=universe_rules, max_candidates=cap)
        except BrokerDataUnavailableError:
            # Graceful fallback to local universe scan candidate list if broker scan unavailable
            if not self.settings.broker.use_local_watchlist_fallback:
                raise
            items: list[ScanCandidate] = []
            for wl in self.local_universe.get_watchlists():
                for witem in self.local_universe.get_watchlist_items(wl.list_id):
                    items.append(ScanCandidate(symbol=witem.symbol, name=witem.name, source="local_fallback"))
                    if len(items) >= cap:
                        return ScanResult(scan_id=scan_id, items=items, source="local_fallback")
            return ScanResult(scan_id=scan_id, items=items, source="local_fallback")

    def get_equity_quotes(self, symbols: list[str]) -> list[Quote]:
        norm_syms = [s.strip().upper() for s in symbols if s and s.strip()]
        if not norm_syms:
            return []

        by_sym: dict[str, Quote] = {}
        try:
            for q in self.broker.get_equity_quotes(norm_syms):
                by_sym[q.symbol.upper()] = q
        except BrokerDataUnavailableError:
            if not (self.settings.broker.use_data_provider_fallback and self.data_provider is not None):
                raise

        missing = [
            s
            for s in norm_syms
            if s not in by_sym or by_sym[s].last_trade_price is None or by_sym[s].last_trade_price <= 0
        ]
        if missing and self.settings.broker.use_data_provider_fallback and self.data_provider is not None:
            for fb_q in self.data_provider.get_quotes(missing):
                existing = by_sym.get(fb_q.symbol.upper())
                if existing is None or existing.last_trade_price is None or existing.last_trade_price <= 0:
                    by_sym[fb_q.symbol.upper()] = fb_q

        return [by_sym[s] for s in norm_syms if s in by_sym]

    def get_equity_historicals(
        self,
        symbol: str,
        start_time: str | None = None,
        end_time: str | None = None,
        interval: str = "day",
    ) -> list[HistoricalBar]:
        start_s = start_time[:10] if start_time else None
        end_s = end_time[:10] if end_time else None
        try:
            bars = self.broker.get_equity_historicals(
                symbol=symbol.strip().upper(),
                start_date=start_s,
                end_date=end_s,
                interval=interval,
            )
            if bars:
                return bars
        except BrokerDataUnavailableError:
            if not (self.settings.broker.use_data_provider_fallback and self.data_provider is not None):
                raise

        if self.settings.broker.use_data_provider_fallback and self.data_provider is not None:
            return self.data_provider.get_historicals(
                symbol=symbol.strip().upper(),
                start_date=start_s,
                end_date=end_s,
                interval=interval,
            )
        return []

    def get_equity_fundamentals(self, symbols: list[str]) -> list[EquityFundamentals]:
        norm_syms = [s.strip().upper() for s in symbols if s and s.strip()]
        if not norm_syms:
            return []

        by_sym: dict[str, EquityFundamentals] = {}
        try:
            for item in self.broker.get_equity_fundamentals(norm_syms):
                by_sym[item.symbol.upper()] = item
        except BrokerDataUnavailableError:
            if not (self.settings.broker.use_data_provider_fallback and self.data_provider is not None):
                raise

        need_enrichment = [
            s
            for s in norm_syms
            if (
                s not in by_sym
                or by_sym[s].description is None
                or by_sym[s].average_volume_30_days is None
                or by_sym[s].high_52_weeks is None
                or by_sym[s].low_52_weeks is None
                or by_sym[s].market_cap is None
                or by_sym[s].volume is None
            )
        ]

        if need_enrichment and self.settings.broker.use_data_provider_fallback and self.data_provider is not None:
            try:
                fb_list = self.data_provider.get_fundamentals(need_enrichment)
            except BrokerDataUnavailableError:
                fb_list = []
            for fb in fb_list:
                sym = fb.symbol.upper()
                cur = by_sym.get(sym)
                if cur is None:
                    by_sym[sym] = fb
                    continue
                if cur.name is None:
                    cur.name = fb.name
                if cur.description is None:
                    cur.description = fb.description
                if cur.sector is None:
                    cur.sector = fb.sector
                if cur.industry is None:
                    cur.industry = fb.industry
                if cur.market_cap is None:
                    cur.market_cap = fb.market_cap
                if cur.volume is None:
                    cur.volume = fb.volume
                if cur.average_volume_30_days is None:
                    cur.average_volume_30_days = fb.average_volume_30_days
                if cur.high_52_weeks is None:
                    cur.high_52_weeks = fb.high_52_weeks
                if cur.low_52_weeks is None:
                    cur.low_52_weeks = fb.low_52_weeks
                if cur.pe_ratio is None:
                    cur.pe_ratio = fb.pe_ratio
                if cur.source != fb.source:
                    cur.source = f"{cur.source}+{fb.source}"

        # Final 30d avg volume computation from historical bars if still missing
        for s in norm_syms:
            fund = by_sym.get(s)
            if fund is not None and fund.average_volume_30_days is None:
                try:
                    hist = self.get_equity_historicals(
                        s,
                        start_time=(date.today() - timedelta(days=50)).isoformat(),
                        end_time=date.today().isoformat(),
                        interval="day",
                    )
                    vols = [b.volume for b in hist[-30:] if b.volume > 0]
                    if vols:
                        fund.average_volume_30_days = round(sum(vols) / len(vols), 2)
                except Exception:
                    pass

        return [by_sym[s] for s in norm_syms if s in by_sym]

    def get_earnings_results(self, symbol: str) -> list[EarningsEntry]:
        norm_sym = symbol.strip().upper()
        if self.broker.capabilities.supports_earnings:
            try:
                return self.broker.get_earnings_results(norm_sym)
            except BrokerDataUnavailableError:
                if not (self.settings.broker.use_data_provider_fallback and self.data_provider is not None):
                    raise
        if self.data_provider is not None:
            return self.data_provider.get_earnings_results(norm_sym)
        return []

    def get_substack_posts(
        self,
        symbols: list[str] | None = None,
        categories: list[str] | None = None,
        match_mode: str = "soft",
        query: str | None = None,
        lookback_days: int = 14,
        max_posts: int = 15,
        include_excerpt: bool = True,
        max_chars: int = 1500,
    ) -> dict[str, Any]:
        return self.substack_provider.get_posts(
            symbols=symbols,
            categories=categories,
            match_mode=match_mode,
            query=query,
            lookback_days=lookback_days,
            max_posts=max_posts,
            include_excerpt=include_excerpt,
            max_chars=max_chars,
        )

    def get_research_inbox(
        self,
        include_expired: bool = False,
        include_raw: bool = True,
        max_candidates: int | None = None,
        sync_remote: bool = True,
    ) -> dict[str, Any]:
        if max_candidates is None:
            risk_rules = self.settings.reload_risk_rules()
            universe_rules = risk_rules.get("universe", {}) if isinstance(risk_rules.get("universe"), dict) else {}
            raw_cap = universe_rules.get("research_inbox_max_candidates", 15)
            eff_cap = 15 if raw_cap is None else int(raw_cap)
        else:
            eff_cap = int(max_candidates)
        return self.research_inbox_provider.get_inbox(
            include_expired=include_expired,
            include_raw=include_raw,
            max_candidates=eff_cap,
            sync_remote=sync_remote,
        )

    def get_equity_positions(self, account_number: str | None = None) -> list[Position]:
        return self.broker.get_equity_positions(account_number=account_number)

    def _apply_paper_capital_budget(self, portfolio: Portfolio) -> Portfolio:
        risk_rules = self.settings.reload_risk_rules()
        if (
            self.settings.broker.environment.strip().lower() != "paper"
            or portfolio.environment.strip().lower() != "paper"
        ):
            return portfolio

        paper_cap, initial_cash = resolve_paper_capital_settings(
            risk_rules=risk_rules,
            broker_name=self.broker.name,
            environment=self.settings.broker.environment,
        )
        if paper_cap is None:
            return portfolio

        if initial_cash is not None:
            offset = max(0.0, float(initial_cash) - float(paper_cap))
        else:
            offset = max(0.0, float(portfolio.total_value) - float(paper_cap))
        if offset <= 0.0:
            return portfolio

        raw_total = float(portfolio.total_value)
        raw_cash = float(portfolio.cash)
        adj_cash = round(max(0.0, raw_cash - offset), 2)
        adj_total = round(max(float(portfolio.equity_value), raw_total - offset), 2)
        if portfolio.buying_power is not None:
            adj_bp = round(max(0.0, min(float(portfolio.buying_power) - offset, adj_cash)), 2)
        else:
            adj_bp = adj_cash

        return Portfolio(
            account_number=portfolio.account_number,
            broker=portfolio.broker,
            environment=portfolio.environment,
            currency=portfolio.currency,
            total_value=adj_total,
            equity_value=portfolio.equity_value,
            cash=adj_cash,
            buying_power=adj_bp,
            unrealized_pnl=portfolio.unrealized_pnl,
            realized_pnl=portfolio.realized_pnl,
            paper_capital_usd=round(float(paper_cap), 2),
            raw_total_value=round(raw_total, 2),
            raw_cash=round(raw_cash, 2),
        )

    def get_portfolio(self, account_number: str | None = None) -> Portfolio:
        return self._apply_paper_capital_budget(self.broker.get_portfolio(account_number=account_number))

    def get_realized_pnl(self, span: str = "all", account_number: str | None = None) -> RealizedPnL:
        if self.broker.capabilities.supports_realized_pnl:
            try:
                return self.broker.get_realized_pnl(span=span, account_number=account_number)
            except BrokerDataUnavailableError:
                pass
        return self.pnl_fallback.get_realized_pnl(
            span=span,
            account_number=account_number or self.settings.account_number,
        )

    def get_pnl_trade_history(
        self,
        symbol: str | None = None,
        account_number: str | None = None,
        lookback_days: int = 30,
    ) -> list[PnLTrade]:
        if self.broker.capabilities.supports_pnl_trade_history:
            try:
                return self.broker.get_pnl_trade_history(
                    symbol=symbol,
                    account_number=account_number,
                    lookback_days=lookback_days,
                )
            except BrokerDataUnavailableError:
                pass
        return self.pnl_fallback.get_pnl_trade_history(symbol=symbol, lookback_days=lookback_days)

    def _estimate_order_price(self, request: OrderRequest) -> float | None:
        if request.limit_price is not None and request.limit_price > 0:
            return float(request.limit_price)
        quotes = self.get_equity_quotes([request.symbol])
        if not quotes:
            return None
        q = quotes[0]
        if request.side.strip().lower() == "buy":
            return q.ask if (q.ask is not None and q.ask > 0) else q.last_trade_price
        return q.bid if (q.bid is not None and q.bid > 0) else q.last_trade_price

    def review_equity_order(self, request: OrderRequest) -> OrderReviewResult:
        self.safety.assert_not_read_only()
        self.settings.reload_risk_rules()
        estimated_price = self._estimate_order_price(request)

        resolved_qty, fractional_used, checks = self.safety.resolve_order_quantity(
            req=request,
            estimated_price=estimated_price,
            fractional_enabled=self.settings.broker.fractional_shares_enabled,
        )

        positions = self.broker.get_equity_positions(account_number=request.account_number)
        if resolved_qty > 0:
            checks.extend(
                self.safety.check_long_only(
                    symbol=request.symbol,
                    side=request.side,
                    resolved_quantity=resolved_qty,
                    positions=positions,
                )
            )
            checks.extend(
                self.broker.review_equity_order(
                    request=request,
                    resolved_quantity=resolved_qty,
                    estimated_price=estimated_price,
                )
            )

        notional = (
            round(resolved_qty * estimated_price, 2)
            if (resolved_qty > 0 and estimated_price is not None and estimated_price > 0)
            else None
        )
        portfolio = self.get_portfolio(account_number=request.account_number)
        if (
            request.side.strip().lower() == "buy"
            and portfolio.paper_capital_usd is not None
            and notional is not None
            and notional > portfolio.cash
        ):
            checks.append(
                OrderCheck(
                    code="INSUFFICIENT_PAPER_BUDGET",
                    severity="blocking",
                    message=(
                        f"Estimated buy notional ${notional:.2f} exceeds remaining paper capital cash "
                        f"${portfolio.cash:.2f} (paper_capital_usd=${portfolio.paper_capital_usd:.2f})."
                    ),
                )
            )
        blocking = any(c.severity == "blocking" for c in checks)
        return OrderReviewResult(
            symbol=request.symbol.strip().upper(),
            side=request.side.strip().lower(),
            order_type=request.order_type.strip().lower(),
            resolved_quantity=resolved_qty,
            estimated_price=estimated_price,
            estimated_notional_usd=notional,
            fractional_used=fractional_used,
            blocking=blocking,
            order_checks=checks,
            broker=self.broker.name,
            environment=self.settings.broker.environment,
            account_number=request.account_number or portfolio.account_number,
        )

    def place_equity_order(self, request: OrderRequest) -> OrderRecord:
        risk_rules = self.settings.reload_risk_rules()
        self.safety.assert_order_transmission_allowed(
            risk_rules=risk_rules,
            trade_log_path=self.settings.trade_log_path,
        )

        # Idempotency check on ref_id before re-evaluating/placing
        if request.ref_id:
            today_iso = date.today().isoformat()
            existing_orders = self.broker.get_equity_orders(
                symbol=request.symbol.strip().upper(),
                start_date=today_iso,
                end_date=today_iso,
                account_number=request.account_number,
            )
            for existing in existing_orders:
                if existing.ref_id == request.ref_id and existing.state not in _CANCELLED_OR_REJECTED_STATES:
                    existing.duplicate_prevented = True
                    return existing

        review = self.review_equity_order(request)
        if review.blocking:
            reasons = "; ".join(c.message for c in review.order_checks if c.severity == "blocking")
            raise SafetyViolationError(
                "ORDER_REVIEW_BLOCKED",
                f"Order blocked by pre-trade review: {reasons}",
            )

        return self.broker.place_equity_order(
            request=request,
            resolved_quantity=review.resolved_quantity,
            reference_price=review.estimated_price,
        )

    def get_equity_orders(
        self,
        order_id: str | None = None,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        account_number: str | None = None,
    ) -> list[OrderRecord]:
        return self.broker.get_equity_orders(
            order_id=order_id,
            symbol=symbol.strip().upper() if symbol else None,
            start_date=start_date,
            end_date=end_date,
            account_number=account_number,
        )

    def cancel_equity_order(
        self,
        order_id: str,
        account_number: str | None = None,
    ) -> OrderRecord:
        risk_rules = self.settings.reload_risk_rules()
        self.safety.assert_order_transmission_allowed(
            risk_rules=risk_rules,
            trade_log_path=self.settings.trade_log_path,
        )
        return self.broker.cancel_equity_order(order_id=order_id, account_number=account_number)
