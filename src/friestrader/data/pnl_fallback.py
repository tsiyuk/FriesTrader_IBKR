"""Fallback realized PnL and closing trade history derived from trade_log.jsonl."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from friestrader.models import PnLTrade, RealizedPnL


class LocalTradeLogPnLProvider:
    """Best-effort FIFO realized PnL fallback from local trade_log.jsonl."""

    def __init__(self, trade_log_path: Path) -> None:
        self.trade_log_path = trade_log_path

    def _read_live_orders(self) -> list[dict[str, Any]]:
        if not self.trade_log_path.is_file():
            return []
        orders: list[dict[str, Any]] = []
        try:
            lines = self.trade_log_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("stage") == "order" and entry.get("placed") is True:
                orders.append(entry)
        return orders

    def _compute_closing_trades(self) -> list[PnLTrade]:
        lots: dict[str, list[list[float]]] = {}
        closing_trades: list[PnLTrade] = []

        for entry in self._read_live_orders():
            symbol = str(entry.get("symbol") or "").strip().upper()
            action = str(entry.get("action") or "").strip().lower()
            qty = entry.get("fill_quantity") or entry.get("quantity")
            price = entry.get("fill_price") or entry.get("quote_ask") or entry.get("quote_bid")
            trade_date = str(entry.get("date") or "").strip()
            if not symbol or action not in {"buy", "sell"} or not qty or not price or not trade_date:
                continue
            try:
                qty_f = float(qty)
                price_f = float(price)
            except (TypeError, ValueError):
                continue
            if qty_f <= 0 or price_f <= 0:
                continue

            if action == "buy":
                lots.setdefault(symbol, []).append([qty_f, price_f])
                continue

            # FIFO match sell against open buy lots
            remaining = qty_f
            realized = 0.0
            sym_lots = lots.get(symbol, [])
            matched_qty = 0.0
            while remaining > 1e-8 and sym_lots:
                lot_qty, lot_cost = sym_lots[0]
                take = min(remaining, lot_qty)
                realized += (price_f - lot_cost) * take
                matched_qty += take
                remaining -= take
                if lot_qty - take <= 1e-8:
                    sym_lots.pop(0)
                else:
                    sym_lots[0][0] = lot_qty - take

            if matched_qty > 0:
                closing_trades.append(
                    PnLTrade(
                        symbol=symbol,
                        side="sell",
                        quantity=round(matched_qty, 4),
                        price=round(price_f, 4),
                        realized_pnl=round(realized, 2),
                        close_date=trade_date,
                        trade_id=str(entry.get("order_id") or "") or None,
                    )
                )
        return closing_trades

    def get_realized_pnl(self, span: str = "all", account_number: str = "LOCAL") -> RealizedPnL:
        norm_span = span.strip().lower()
        today = date.today()
        total = 0.0
        gains = 0.0
        losses = 0.0
        count = 0

        for trade in self._compute_closing_trades():
            try:
                t_date = date.fromisoformat(trade.close_date)
            except ValueError:
                continue
            if norm_span == "day" and t_date != today:
                continue
            if norm_span == "week":
                week_start = today - timedelta(days=today.weekday())
                if t_date < week_start:
                    continue
            total += trade.realized_pnl
            if trade.realized_pnl >= 0:
                gains += trade.realized_pnl
            else:
                losses += trade.realized_pnl
            count += 1

        return RealizedPnL(
            account_number=account_number,
            span=norm_span,
            total_returns=round(total, 2),
            realized_gains=round(gains, 2),
            realized_losses=round(losses, 2),
            trade_count=count,
            source="trade_log_fallback",
        )

    def get_pnl_trade_history(
        self,
        symbol: str | None = None,
        lookback_days: int = 30,
    ) -> list[PnLTrade]:
        cutoff = date.today() - timedelta(days=lookback_days)
        sym_filter = symbol.strip().upper() if symbol else None
        results: list[PnLTrade] = []
        for trade in self._compute_closing_trades():
            try:
                t_date = date.fromisoformat(trade.close_date)
            except ValueError:
                continue
            if t_date < cutoff:
                continue
            if sym_filter and trade.symbol != sym_filter:
                continue
            results.append(trade)
        return results
