"""Paper-only, idempotent CLI to mirror seed long positions into a paper broker account."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from friestrader.brokers.registry import create_broker
from friestrader.config import Settings
from friestrader.models import (
    TERMINAL_ORDER_STATES,
    FriesTraderError,
    OrderRecord,
    OrderRequest,
    Position,
    Quote,
    SafetyViolationError,
)
from friestrader.service import TradingService

_CANCELLED_OR_REJECTED_STATES = frozenset({"cancelled", "rejected", "failed", "voided"})


def load_seed_positions(seed_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load long seed positions and excluded short positions from JSON."""
    data = json.loads(seed_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Seed file {seed_path} must contain a JSON object.")

    raw_positions = data.get("positions", [])
    if not isinstance(raw_positions, list):
        raise ValueError(f"Seed file {seed_path} field 'positions' must be a list.")

    positions: list[dict[str, Any]] = []
    for entry in raw_positions:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid position entry in {seed_path}: {entry!r}")
        symbol = str(entry.get("symbol") or "").strip().upper()
        if not symbol:
            raise ValueError(f"Missing symbol in {seed_path}: {entry!r}")
        qty_raw = entry.get("quantity")
        qty = int(qty_raw) if isinstance(qty_raw, int) else float(qty_raw)
        if qty <= 0:
            raise ValueError(
                f"Seed position {symbol} must have positive quantity for long-only mirroring (got {qty})."
            )
        normalized = dict(entry)
        normalized["symbol"] = symbol
        normalized["quantity"] = qty
        positions.append(normalized)

    excluded = data.get("excluded_short_positions", [])
    if not isinstance(excluded, list):
        excluded = []
    return positions, excluded


def _assert_paper_only(settings: Settings) -> None:
    effective_env = (settings.broker.environment or "").strip().lower()
    rr_broker = settings.reload_risk_rules().get("broker", {})
    rr_env_raw = rr_broker.get("environment") if isinstance(rr_broker, dict) else None
    rr_env = str(rr_env_raw).strip().lower() if rr_env_raw is not None and str(rr_env_raw).strip() else None

    if settings.broker.environment_mismatch or (rr_env and rr_env != effective_env):
        raise SafetyViolationError(
            "LIVE_SYNC_FORBIDDEN",
            f"Refusing paper sync due to environment mismatch "
            f"(risk_rules={rr_env!r}, effective={effective_env!r}).",
        )
    if effective_env != "paper":
        raise SafetyViolationError(
            "LIVE_SYNC_FORBIDDEN",
            f"friestrader-sync-paper is strictly paper-only; refusing environment={effective_env!r}.",
        )


def compute_sync_plan(
    target_positions: list[dict[str, Any]],
    current_positions: list[Position],
    open_orders: list[OrderRecord],
    quotes_by_symbol: dict[str, Quote],
    scale: float = 1.0,
) -> list[dict[str, Any]]:
    """Compute idempotent buy deltas accounting for held shares and pending open buy orders."""
    if scale <= 0:
        raise ValueError(f"scale must be positive (got {scale}).")

    held_by_sym: dict[str, float] = {}
    for pos in current_positions:
        sym = pos.symbol.strip().upper()
        held_by_sym[sym] = held_by_sym.get(sym, 0.0) + float(pos.quantity)

    pending_buy_by_sym: dict[str, float] = {}
    for order in open_orders:
        if order.side.strip().lower() != "buy":
            continue
        if order.state.strip().lower() in TERMINAL_ORDER_STATES:
            continue
        remaining = max(0.0, float(order.quantity) - float(order.cumulative_quantity))
        if remaining > 0:
            sym = order.symbol.strip().upper()
            pending_buy_by_sym[sym] = pending_buy_by_sym.get(sym, 0.0) + remaining

    plan: list[dict[str, Any]] = []
    for item in target_positions:
        sym = item["symbol"].strip().upper()
        target_qty = int(round(float(item["quantity"]) * scale))
        held_qty = held_by_sym.get(sym, 0.0)
        pending_qty = pending_buy_by_sym.get(sym, 0.0)
        buy_delta = max(0, target_qty - int(round(held_qty + pending_qty)))

        est_price: float | None = None
        price_source = "missing"
        quote = quotes_by_symbol.get(sym)
        if quote is not None:
            if quote.ask is not None and quote.ask > 0:
                est_price = float(quote.ask)
                price_source = f"{quote.source}:ask"
            elif quote.last_trade_price is not None and quote.last_trade_price > 0:
                est_price = float(quote.last_trade_price)
                price_source = f"{quote.source}:last"
        if est_price is None:
            fallback_px = item.get("ibkr_last_price")
            if fallback_px is not None and float(fallback_px) > 0:
                est_price = float(fallback_px)
                price_source = "ibkr_snapshot"

        notional = round(buy_delta * est_price, 2) if (buy_delta > 0 and est_price is not None) else 0.0
        plan.append(
            {
                "symbol": sym,
                "target_qty": target_qty,
                "held_qty": held_qty,
                "pending_buy_qty": pending_qty,
                "buy_delta": buy_delta,
                "estimated_price": est_price,
                "price_source": price_source,
                "estimated_notional_usd": notional,
                "action": "BUY" if buy_delta > 0 else "SKIP",
            }
        )
    return plan


def execute_sync_plan(
    service: TradingService,
    plan: list[dict[str, Any]],
    order_type: str = "limit_collar",
    collar_bps: int = 50,
) -> list[dict[str, Any]]:
    """Submit paper-only buy orders for plan rows with buy_delta > 0."""
    _assert_paper_only(service.settings)
    today_iso = date.today().isoformat()
    results: list[dict[str, Any]] = []

    for row in plan:
        buy_delta = int(row["buy_delta"])
        sym = row["symbol"]
        if buy_delta <= 0:
            results.append({"symbol": sym, "status": "skipped", "buy_delta": 0})
            continue

        ref_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"paper-seed|{today_iso}|{sym}|buy|{buy_delta}")
        )
        try:
            existing_orders = service.broker.get_equity_orders(
                symbol=sym,
                start_date=today_iso,
                end_date=today_iso,
            )
            dup = next(
                (
                    o
                    for o in existing_orders
                    if o.ref_id == ref_id and o.state.lower() not in _CANCELLED_OR_REJECTED_STATES
                ),
                None,
            )
            if dup is not None:
                results.append(
                    {
                        "symbol": sym,
                        "status": "duplicate_prevented",
                        "order_id": dup.order_id,
                        "state": dup.state,
                        "buy_delta": buy_delta,
                        "ref_id": ref_id,
                    }
                )
                continue

            est_price = row["estimated_price"]
            if order_type == "limit_collar":
                if est_price is None or est_price <= 0:
                    raise ValueError(f"Cannot compute limit_collar price for {sym}: missing valid quote.")
                limit_price = round(float(est_price) * (1.0 + collar_bps / 10_000.0), 2)
                req = OrderRequest(
                    symbol=sym,
                    side="buy",
                    order_type="limit",
                    quantity=float(buy_delta),
                    limit_price=limit_price,
                    time_in_force="day",
                    ref_id=ref_id,
                )
            else:
                req = OrderRequest(
                    symbol=sym,
                    side="buy",
                    order_type="market",
                    quantity=float(buy_delta),
                    time_in_force="day",
                    ref_id=ref_id,
                )

            rec = service.broker.place_equity_order(
                request=req,
                resolved_quantity=float(buy_delta),
                reference_price=est_price,
            )
            results.append(
                {
                    "symbol": sym,
                    "status": "placed",
                    "order_id": rec.order_id,
                    "state": rec.state,
                    "raw_state": rec.raw_state,
                    "buy_delta": buy_delta,
                    "limit_price": req.limit_price,
                    "ref_id": ref_id,
                }
            )
        except Exception as exc:
            results.append(
                {
                    "symbol": sym,
                    "status": "error",
                    "buy_delta": buy_delta,
                    "ref_id": ref_id,
                    "error": str(exc),
                }
            )
    return results


def _print_plan(plan: list[dict[str, Any]], excluded: list[dict[str, Any]]) -> None:
    if excluded:
        print("Excluded short positions (long-only):")
        for item in excluded:
            print(f"  - {item.get('symbol')}: qty={item.get('quantity')} ({item.get('reason', 'short excluded')})")
        print()

    header = f"{'SYMBOL':<8} {'TARGET':>6} {'HELD':>6} {'PEND':>6} {'BUY':>6} {'EST_PX':>10} {'EST_USD':>12} {'ACTION':<6} SOURCE"
    print(header)
    print("-" * len(header))
    total_usd = 0.0
    for row in plan:
        total_usd += float(row["estimated_notional_usd"])
        px_str = f"{row['estimated_price']:.2f}" if row["estimated_price"] is not None else "N/A"
        print(
            f"{row['symbol']:<8} {row['target_qty']:>6} {row['held_qty']:>6.0f} "
            f"{row['pending_buy_qty']:>6.0f} {row['buy_delta']:>6} {px_str:>10} "
            f"{row['estimated_notional_usd']:>12,.2f} {row['action']:<6} {row['price_source']}"
        )
    print("-" * len(header))
    print(f"Total estimated BUY notional: ${total_usd:,.2f}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="friestrader-sync-paper",
        description="Mirror seed long positions into a paper broker account (dry-run preview by default).",
    )
    parser.add_argument("--seed-file", default=None, help="Path to seed JSON (default: <repo-root>/paper_seed_positions.json).")
    parser.add_argument("--repo-root", default=".", help="Path to repository root (default: current directory).")
    parser.add_argument("--broker", default=None, help="Broker provider override (e.g. moomoo, mock).")
    parser.add_argument("--scale", type=float, default=1.0, help="Quantity multiplier (default: 1.0).")
    parser.add_argument(
        "--order-type",
        choices=["limit_collar", "market"],
        default="limit_collar",
        help="Order type for --execute (default: limit_collar).",
    )
    parser.add_argument("--collar-bps", type=int, default=50, help="Limit collar bps above ask/price (default: 50).")
    parser.add_argument("--execute", action="store_true", help="Actually submit BUY orders to the PAPER account.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = Settings.load(
        repo_root=args.repo_root,
        read_only_override=not args.execute,
        broker_override=args.broker,
    )

    if args.execute:
        try:
            _assert_paper_only(settings)
        except SafetyViolationError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    seed_path = Path(args.seed_file).resolve() if args.seed_file else (settings.repo_root / "paper_seed_positions.json")
    target_positions, excluded = load_seed_positions(seed_path)
    symbols = [item["symbol"] for item in target_positions]

    broker = create_broker(settings)
    service = TradingService(settings=settings, broker=broker)

    try:
        current_positions = service.get_equity_positions()
        today_iso = date.today().isoformat()
        open_orders = service.get_equity_orders(start_date=today_iso, end_date=today_iso)

        quotes_by_symbol: dict[str, Quote] = {}
        try:
            for quote in service.get_equity_quotes(symbols):
                quotes_by_symbol[quote.symbol.upper()] = quote
        except FriesTraderError as exc:
            print(f"WARN: quote fetch fell back to snapshot prices ({exc})", file=sys.stderr)

        plan = compute_sync_plan(
            target_positions=target_positions,
            current_positions=current_positions,
            open_orders=open_orders,
            quotes_by_symbol=quotes_by_symbol,
            scale=args.scale,
        )
        print(
            f"Paper sync target: broker={broker.name} env={settings.broker.environment} "
            f"order_type={args.order_type} collar_bps={args.collar_bps} scale={args.scale}\n"
        )
        _print_plan(plan, excluded)

        if not args.execute:
            print("\nDry-run preview complete (0 orders placed). Pass --execute to submit paper orders.")
            return 0

        print("\nExecuting paper BUY orders...")
        results = execute_sync_plan(
            service=service,
            plan=plan,
            order_type=args.order_type,
            collar_bps=args.collar_bps,
        )
        errors = 0
        for res in results:
            if res["status"] == "placed":
                px_note = f" limit={res['limit_price']}" if res.get("limit_price") is not None else ""
                print(
                    f"  [PLACED] {res['symbol']}: qty={res['buy_delta']}{px_note} "
                    f"order_id={res['order_id']} state={res['state']}"
                )
            elif res["status"] == "duplicate_prevented":
                print(
                    f"  [DUP_SKIP] {res['symbol']}: existing order_id={res['order_id']} "
                    f"state={res['state']}"
                )
            elif res["status"] == "skipped":
                print(f"  [SKIP] {res['symbol']}: already at target")
            else:
                errors += 1
                print(f"  [ERROR] {res['symbol']}: {res.get('error')}", file=sys.stderr)

        return 1 if errors else 0
    except SafetyViolationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        broker.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
