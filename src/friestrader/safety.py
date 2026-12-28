"""Code-level trading safety guards independent of LLM reasoning."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from friestrader.config import Settings
from friestrader.models import OrderCheck, OrderRequest, Position, SafetyViolationError


def count_dry_run_cycles(trade_log_path: Path) -> int:
    """Count distinct calendar dates with a dry_run cycle_summary entry."""
    if not trade_log_path.is_file():
        return 0
    distinct_dates: set[str] = set()
    try:
        lines = trade_log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0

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
        if entry.get("stage") == "cycle_summary" and entry.get("mode") == "dry_run":
            date_str = entry.get("date")
            if isinstance(date_str, str) and date_str.strip():
                distinct_dates.add(date_str.strip())
    return len(distinct_dates)


class SafetyGuard:
    """Enforces read-only mode, paper/live gates, share rounding, and long-only rules."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def assert_not_read_only(self) -> None:
        if self.settings.safety.read_only:
            raise SafetyViolationError(
                "READ_ONLY_MODE",
                "Server is running in read-only mode (FRIESTRADER_READ_ONLY=true or --read-only). "
                "Order review, placement, and cancellation are disabled.",
            )

    def assert_order_transmission_allowed(
        self,
        risk_rules: dict[str, Any],
        trade_log_path: Path,
    ) -> None:
        self.assert_not_read_only()

        broker_block = risk_rules.get("broker", {}) if isinstance(risk_rules.get("broker"), dict) else {}
        rr_env_raw = broker_block.get("environment")
        rr_env = str(rr_env_raw).strip().lower() if rr_env_raw is not None and str(rr_env_raw).strip() else None
        env_var_env = self.settings.broker.env_var_environment

        if self.settings.broker.environment_mismatch or (rr_env and env_var_env and rr_env != env_var_env):
            raise SafetyViolationError(
                "ENVIRONMENT_MISMATCH",
                f"Environment mismatch between risk_rules.json ({rr_env!r}) and "
                f"FRIESTRADER_ENV ({env_var_env!r}). Refusing to transmit orders.",
            )

        effective_env = (self.settings.broker.environment or "paper").strip().lower()
        if effective_env not in {"paper", "live"}:
            raise SafetyViolationError(
                "INVALID_ENVIRONMENT",
                f"Unsupported broker environment {effective_env!r}; expected 'paper' or 'live'.",
            )

        exec_block = risk_rules.get("execution", {}) if isinstance(risk_rules.get("execution"), dict) else {}
        exec_mode = str(exec_block.get("mode", "dry_run")).strip().lower()
        if exec_mode != "live":
            raise SafetyViolationError(
                "EXECUTION_MODE_DRY_RUN",
                f"risk_rules.json execution.mode is {exec_mode!r}; must be 'live' to transmit orders.",
            )

        min_cycles = int(exec_block.get("dry_run_min_cycles_before_live", 10))
        dry_run_cycles = count_dry_run_cycles(trade_log_path)

        if effective_env == "paper":
            if not self.settings.safety.allow_paper_orders:
                raise SafetyViolationError(
                    "PAPER_ORDERS_DISABLED",
                    "Paper order transmission requires FRIESTRADER_ALLOW_PAPER_ORDERS=true.",
                )
            if not self.settings.safety.skip_dry_run_cycle_check_in_paper and dry_run_cycles < min_cycles:
                raise SafetyViolationError(
                    "INSUFFICIENT_DRY_RUN_CYCLES",
                    f"Dry-run cycle count is {dry_run_cycles}, below required {min_cycles} "
                    f"(set FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK=true to test paper orders earlier).",
                )
            return

        # Real-money live environment: all explicit gates must open, no cycle-check bypass allowed.
        if not self.settings.safety.allow_live_orders:
            raise SafetyViolationError(
                "LIVE_ORDERS_DISABLED",
                "Real-money live order transmission requires FRIESTRADER_ALLOW_LIVE_ORDERS=true.",
            )
        if env_var_env != "live":
            raise SafetyViolationError(
                "LIVE_ENV_NOT_EXPLICIT",
                "Real-money live trading requires FRIESTRADER_ENV=live to be explicitly set.",
            )
        if dry_run_cycles < min_cycles:
            raise SafetyViolationError(
                "INSUFFICIENT_DRY_RUN_CYCLES",
                f"Live trading blocked: dry-run cycle count is {dry_run_cycles}, below required {min_cycles}.",
            )

    def resolve_order_quantity(
        self,
        req: OrderRequest,
        estimated_price: float | None,
        fractional_enabled: bool,
    ) -> tuple[float, bool, list[OrderCheck]]:
        checks: list[OrderCheck] = []
        side = req.side.strip().lower()
        order_type = req.order_type.strip().lower()

        if side not in {"buy", "sell"}:
            checks.append(
                OrderCheck(
                    code="INVALID_SIDE",
                    severity="blocking",
                    message=f"Unsupported order side {req.side!r}; must be 'buy' or 'sell'.",
                )
            )
        if order_type not in {"market", "limit", "limit_collar"}:
            checks.append(
                OrderCheck(
                    code="INVALID_ORDER_TYPE",
                    severity="blocking",
                    message=(
                        f"Unsupported order type {req.order_type!r}; "
                        "must be 'market', 'limit', or 'limit_collar'."
                    ),
                )
            )
        if order_type == "limit" and (req.limit_price is None or req.limit_price <= 0):
            checks.append(
                OrderCheck(
                    code="INVALID_LIMIT_PRICE",
                    severity="blocking",
                    message="Limit orders require a positive limit_price.",
                )
            )

        resolved_qty = 0.0
        fractional_used = False

        if req.quantity is not None:
            if req.quantity <= 0:
                checks.append(
                    OrderCheck(
                        code="INVALID_QUANTITY",
                        severity="blocking",
                        message=f"Order quantity must be positive (got {req.quantity}).",
                    )
                )
            elif not fractional_enabled and abs(req.quantity - round(req.quantity)) > 1e-6:
                floored = float(math.floor(req.quantity))
                if floored <= 0:
                    checks.append(
                        OrderCheck(
                            code="INSUFFICIENT_FOR_WHOLE_SHARE",
                            severity="blocking",
                            message=(
                                f"Quantity {req.quantity} rounds down to 0 whole shares with "
                                "fractional_shares_enabled=false."
                            ),
                        )
                    )
                else:
                    resolved_qty = floored
                    checks.append(
                        OrderCheck(
                            code="FRACTIONAL_ROUNDED_DOWN",
                            severity="warning",
                            message=(
                                f"Rounded fractional quantity {req.quantity} down to {floored:.0f} "
                                "whole shares because fractional_shares_enabled=false."
                            ),
                        )
                    )
            else:
                resolved_qty = float(req.quantity)
                fractional_used = abs(resolved_qty - round(resolved_qty)) > 1e-6
        elif req.dollar_amount is not None:
            if req.dollar_amount <= 0:
                checks.append(
                    OrderCheck(
                        code="INVALID_DOLLAR_AMOUNT",
                        severity="blocking",
                        message=f"dollar_amount must be positive (got {req.dollar_amount}).",
                    )
                )
            elif estimated_price is None or estimated_price <= 0:
                checks.append(
                    OrderCheck(
                        code="MISSING_ESTIMATED_PRICE",
                        severity="blocking",
                        message=f"Cannot size dollar_amount without a valid price for {req.symbol}.",
                    )
                )
            elif fractional_enabled:
                resolved_qty = math.floor((req.dollar_amount / estimated_price) * 10000.0) / 10000.0
                fractional_used = abs(resolved_qty - round(resolved_qty)) > 1e-6
                if resolved_qty <= 0:
                    checks.append(
                        OrderCheck(
                            code="INVALID_QUANTITY",
                            severity="blocking",
                            message=(
                                f"dollar_amount ${req.dollar_amount:.2f} at price ${estimated_price:.2f} "
                                "resolved to 0 shares."
                            ),
                        )
                    )
            else:
                resolved_qty = float(math.floor(req.dollar_amount / estimated_price))
                fractional_used = False
                if resolved_qty <= 0:
                    checks.append(
                        OrderCheck(
                            code="INSUFFICIENT_FOR_WHOLE_SHARE",
                            severity="blocking",
                            message=(
                                f"dollar_amount ${req.dollar_amount:.2f} at price ${estimated_price:.2f} "
                                "is less than 1 whole share (fractional_shares_enabled=false)."
                            ),
                        )
                    )
        else:
            checks.append(
                OrderCheck(
                    code="MISSING_QUANTITY_OR_DOLLAR_AMOUNT",
                    severity="blocking",
                    message="Either quantity or dollar_amount must be specified.",
                )
            )

        max_order_usd = self.settings.broker.max_order_usd
        if (
            max_order_usd is not None
            and resolved_qty > 0
            and estimated_price is not None
            and estimated_price > 0
            and resolved_qty * estimated_price > max_order_usd + 1e-6
        ):
            notional = resolved_qty * estimated_price
            checks.append(
                OrderCheck(
                    code="MAX_ORDER_USD_EXCEEDED",
                    severity="blocking",
                    message=(
                        f"Estimated order notional ${notional:.2f} exceeds "
                        f"max_order_usd (${max_order_usd:.2f})."
                    ),
                )
            )

        return resolved_qty, fractional_used, checks

    @staticmethod
    def check_long_only(
        symbol: str,
        side: str,
        resolved_quantity: float,
        positions: list[Position],
    ) -> list[OrderCheck]:
        if side.strip().lower() != "sell":
            return []

        norm_symbol = symbol.strip().upper()
        matched = next((p for p in positions if p.symbol.strip().upper() == norm_symbol), None)
        if matched is None or matched.can_sell_quantity <= 0:
            return [
                OrderCheck(
                    code="LONG_ONLY_VIOLATION",
                    severity="blocking",
                    message=f"Cannot sell {norm_symbol}: no sellable long position held (short selling blocked).",
                )
            ]
        if resolved_quantity > matched.can_sell_quantity + 1e-6:
            return [
                OrderCheck(
                    code="LONG_ONLY_VIOLATION",
                    severity="blocking",
                    message=(
                        f"Cannot sell {resolved_quantity} shares of {norm_symbol}: "
                        f"exceeds sellable long quantity {matched.can_sell_quantity}."
                    ),
                )
            ]
        return []
