"""Configuration loading for FriesTrader (risk_rules.json + environment variables)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _parse_bool(value: str | bool | None, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_int(value: str | int | None, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_optional_float(value: str | float | int | None, default: float | None) -> float | None:
    if value is None or str(value).strip() == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load_dotenv_if_present(dotenv_path: Path) -> None:
    """Load simple KEY=VALUE pairs from a .env file without overriding os.environ."""
    if not dotenv_path.is_file():
        return
    try:
        lines = dotenv_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and (
            (value[0] == '"' and value[-1] == '"')
            or (value[0] == "'" and value[-1] == "'")
        ):
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value


_DEFAULT_CONVICTION_TIER_PCT: dict[str, float] = {
    "high": 0.20,
    "medium": 0.12,
    "low": 0.06,
}


def _parse_optional_positive_float(value: Any, default: float | None = None) -> float | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return None
    text = str(value).strip().lower()
    if text in {"", "none", "null", "off", "false", "0"}:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else None


def resolve_paper_capital_settings(
    risk_rules: dict[str, Any],
    broker_name: str,
    environment: str,
) -> tuple[float | None, float | None]:
    """Return (paper_capital_usd, initial_cash_usd) strictly for paper env; (None, None) in live."""
    if (environment or "").strip().lower() != "paper":
        return None, None

    broker_block = risk_rules.get("broker", {}) if isinstance(risk_rules, dict) else {}
    if not isinstance(broker_block, dict):
        broker_block = {}

    env_cap = os.environ.get("FRIESTRADER_PAPER_CAPITAL_USD")
    if env_cap is not None and env_cap.strip() != "":
        paper_cap = _parse_optional_positive_float(env_cap, None)
    else:
        paper_cap = _parse_optional_positive_float(broker_block.get("paper_capital_usd"), None)

    if paper_cap is None:
        return None, None

    env_init = os.environ.get("FRIESTRADER_PAPER_BROKER_INITIAL_CASH_USD")
    if env_init is not None and env_init.strip() != "":
        initial_cash = _parse_optional_positive_float(env_init, None)
    elif (broker_name or "").strip().lower() == "mock":
        initial_cash = 100_000.0
    else:
        initial_cash = _parse_optional_positive_float(broker_block.get("paper_broker_initial_cash_usd"), None)

    return paper_cap, initial_cash


def resolve_conviction_tier_pct(risk_rules: dict[str, Any]) -> dict[str, float]:
    """Return configurable conviction-tier target fractions with safe defaults."""
    ps_block = risk_rules.get("position_sizing", {}) if isinstance(risk_rules, dict) else {}
    raw_map = ps_block.get("conviction_tier_pct", {}) if isinstance(ps_block, dict) else {}
    if not isinstance(raw_map, dict):
        raw_map = {}

    resolved: dict[str, float] = {}
    for tier, fallback in _DEFAULT_CONVICTION_TIER_PCT.items():
        val = _parse_optional_positive_float(raw_map.get(tier), fallback)
        resolved[tier] = val if val is not None else fallback
    return resolved


def format_conviction_pct_arg(risk_rules: dict[str, Any]) -> str:
    """Format conviction_tier_pct as --conviction-pct argument string for position_sizing.py."""
    tiers = resolve_conviction_tier_pct(risk_rules)

    def _fmt(v: float) -> str:
        return f"{v:.6f}".rstrip("0").rstrip(".") or "0"

    return f"high:{_fmt(tiers['high'])},medium:{_fmt(tiers['medium'])},low:{_fmt(tiers['low'])}"


@dataclass(slots=True)
class BrokerConfig:
    provider: str = "moomoo"
    environment: str = "paper"
    security_firm: str = "FUTUSG"
    market: str = "US"
    currency: str = "USD"
    fractional_shares_enabled: bool = False
    default_order_type: str = "market"
    limit_collar_bps: int = 30
    max_order_usd: float | None = None
    paper_capital_usd: float | None = None
    paper_broker_initial_cash_usd: float | None = None
    use_local_watchlist_fallback: bool = True
    use_data_provider_fallback: bool = True
    moomoo_host: str = "127.0.0.1"
    moomoo_port: int = 11111
    moomoo_account_id: int = 0
    moomoo_unlock_password: str | None = None
    moomoo_unlock_password_md5: str | None = None
    risk_rules_environment: str | None = None
    env_var_environment: str | None = None
    environment_mismatch: bool = False


@dataclass(slots=True)
class SafetyConfig:
    read_only: bool = True
    allow_paper_orders: bool = False
    allow_live_orders: bool = False
    skip_dry_run_cycle_check_in_paper: bool = False


@dataclass(slots=True)
class Settings:
    repo_root: Path
    risk_rules_path: Path
    trade_log_path: Path
    universe_path: Path
    account_number: str
    broker: BrokerConfig
    safety: SafetyConfig
    risk_rules: dict[str, Any] = field(default_factory=dict)
    substack_feeds_path: Path | None = None
    research_inbox_path: Path | None = None

    @classmethod
    def load(
        cls,
        repo_root: str | Path | None = None,
        read_only_override: bool | None = None,
        broker_override: str | None = None,
    ) -> Settings:
        root_str = str(repo_root) if repo_root is not None else os.environ.get("FRIESTRADER_REPO_ROOT")
        root = Path(root_str).resolve() if root_str else Path.cwd().resolve()

        load_dotenv_if_present(root / ".env")

        risk_rules_path = root / "risk_rules.json"
        risk_rules: dict[str, Any] = {}
        if risk_rules_path.is_file():
            risk_rules = json.loads(risk_rules_path.read_text(encoding="utf-8"))

        broker_block = risk_rules.get("broker", {})
        if not isinstance(broker_block, dict):
            broker_block = {}

        universe_block = risk_rules.get("universe", {})
        if not isinstance(universe_block, dict):
            universe_block = {}

        account_number = str(risk_rules.get("account_number", "AUTO")).strip() or "AUTO"

        provider = (
            (broker_override or os.environ.get("FRIESTRADER_BROKER") or broker_block.get("provider") or "moomoo")
            .strip()
            .lower()
        )

        rr_env_raw = broker_block.get("environment")
        rr_env = str(rr_env_raw).strip().lower() if rr_env_raw is not None and str(rr_env_raw).strip() else None
        env_var_raw = os.environ.get("FRIESTRADER_ENV")
        env_var = env_var_raw.strip().lower() if env_var_raw is not None and env_var_raw.strip() else None

        env_mismatch = bool(rr_env and env_var and rr_env != env_var)
        effective_env = env_var or rr_env or "paper"

        security_firm = (
            os.environ.get("MOOMOO_SECURITY_FIRM")
            or str(broker_block.get("security_firm", "FUTUSG"))
        ).strip().upper()

        market = (
            os.environ.get("MOOMOO_TRD_MARKET")
            or str(broker_block.get("market", "US"))
        ).strip().upper()

        currency = str(broker_block.get("currency", "USD")).strip().upper() or "USD"
        fractional_shares_enabled = _parse_bool(
            broker_block.get("fractional_shares_enabled"),
            default=False,
        )
        default_order_type = str(broker_block.get("default_order_type", "market")).strip().lower() or "market"
        limit_collar_bps = _parse_int(broker_block.get("limit_collar_bps"), default=30)

        max_order_usd = _parse_optional_float(
            os.environ.get("FRIESTRADER_MAX_ORDER_USD"),
            _parse_optional_float(broker_block.get("max_order_usd"), None),
        )
        use_local_watchlist_fallback = _parse_bool(
            broker_block.get("use_local_watchlist_fallback"),
            default=True,
        )
        use_data_provider_fallback = _parse_bool(
            broker_block.get("use_data_provider_fallback"),
            default=True,
        )

        moomoo_host = (os.environ.get("MOOMOO_HOST") or "127.0.0.1").strip() or "127.0.0.1"
        moomoo_port = _parse_int(os.environ.get("MOOMOO_PORT"), default=11111)

        env_acc_id = os.environ.get("MOOMOO_ACCOUNT_ID")
        if env_acc_id is not None and env_acc_id.strip():
            moomoo_account_id = _parse_int(env_acc_id, default=0)
        elif account_number.isdigit() and int(account_number) > 0:
            moomoo_account_id = int(account_number)
        else:
            moomoo_account_id = 0

        moomoo_unlock_password = os.environ.get("MOOMOO_UNLOCK_PASSWORD") or None
        moomoo_unlock_password_md5 = os.environ.get("MOOMOO_UNLOCK_PASSWORD_MD5") or None

        paper_capital_usd, paper_broker_initial_cash_usd = resolve_paper_capital_settings(
            risk_rules=risk_rules,
            broker_name=provider,
            environment=effective_env,
        )

        broker_cfg = BrokerConfig(
            provider=provider,
            environment=effective_env,
            security_firm=security_firm,
            market=market,
            currency=currency,
            fractional_shares_enabled=fractional_shares_enabled,
            default_order_type=default_order_type,
            limit_collar_bps=limit_collar_bps,
            max_order_usd=max_order_usd,
            paper_capital_usd=paper_capital_usd,
            paper_broker_initial_cash_usd=paper_broker_initial_cash_usd,
            use_local_watchlist_fallback=use_local_watchlist_fallback,
            use_data_provider_fallback=use_data_provider_fallback,
            moomoo_host=moomoo_host,
            moomoo_port=moomoo_port,
            moomoo_account_id=moomoo_account_id,
            moomoo_unlock_password=moomoo_unlock_password,
            moomoo_unlock_password_md5=moomoo_unlock_password_md5,
            risk_rules_environment=rr_env,
            env_var_environment=env_var,
            environment_mismatch=env_mismatch,
        )

        read_only_env = _parse_bool(os.environ.get("FRIESTRADER_READ_ONLY"), default=True)
        read_only = read_only_override if read_only_override is not None else read_only_env

        safety_cfg = SafetyConfig(
            read_only=read_only,
            allow_paper_orders=_parse_bool(os.environ.get("FRIESTRADER_ALLOW_PAPER_ORDERS"), default=False),
            allow_live_orders=_parse_bool(os.environ.get("FRIESTRADER_ALLOW_LIVE_ORDERS"), default=False),
            skip_dry_run_cycle_check_in_paper=_parse_bool(
                os.environ.get("FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK"),
                default=False,
            ),
        )

        fallback_file = str(universe_block.get("fallback_file", "universe.json")).strip() or "universe.json"
        universe_path = Path(fallback_file)
        if not universe_path.is_absolute():
            universe_path = root / universe_path

        return cls(
            repo_root=root,
            risk_rules_path=risk_rules_path,
            trade_log_path=root / "trade_log.jsonl",
            universe_path=universe_path,
            account_number=account_number,
            broker=broker_cfg,
            safety=safety_cfg,
            risk_rules=risk_rules,
            substack_feeds_path=root / "substack_feeds.json",
            research_inbox_path=root / "research_inbox.jsonl",
        )

    def reload_risk_rules(self) -> dict[str, Any]:
        """Reload risk_rules.json fresh from disk (never trust cached execution.mode)."""
        if not self.risk_rules_path.is_file():
            self.risk_rules = {}
            return self.risk_rules
        self.risk_rules = json.loads(self.risk_rules_path.read_text(encoding="utf-8"))
        return self.risk_rules
