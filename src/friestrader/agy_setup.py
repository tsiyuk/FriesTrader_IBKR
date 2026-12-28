"""Cross-platform Antigravity (AGY) MCP configuration generator for FriesTrader."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any


def resolve_mcp_command(repo_root: Path) -> tuple[str, list[str]]:
    """Resolve the .venv friestrader-mcp executable (Unix or Windows), or fall back to python -m."""
    root = repo_root.resolve()
    win_exe = root / ".venv" / "Scripts" / "friestrader-mcp.exe"
    unix_bin = root / ".venv" / "bin" / "friestrader-mcp"

    candidates = [win_exe, unix_bin] if os.name == "nt" else [unix_bin, win_exe]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate), []

    venv_py_win = root / ".venv" / "Scripts" / "python.exe"
    venv_py_unix = root / ".venv" / "bin" / "python"
    for py_candidate in ([venv_py_win, venv_py_unix] if os.name == "nt" else [venv_py_unix, venv_py_win]):
        if py_candidate.is_file():
            return str(py_candidate), ["-m", "friestrader.mcp_server"]

    return sys.executable, ["-m", "friestrader.mcp_server"]


def build_mcp_config(
    repo_root: Path,
    mode: str = "single",
    broker: str = "moomoo",
    env: str = "paper",
    security_firm: str = "FUTUSG",
    host: str = "127.0.0.1",
    port: int = 11111,
    allow_paper_orders: bool = False,
    skip_dry_run_cycle_check: bool = False,
) -> dict[str, Any]:
    """Build an AGY-compatible mcp_config.json dictionary for single or split mode."""
    norm_env = env.strip().lower()
    if skip_dry_run_cycle_check and norm_env != "paper":
        raise ValueError("--skip-dry-run-cycle-check is strictly allowed only when env='paper'.")

    resolved_root = repo_root.resolve()
    cmd, base_args = resolve_mcp_command(resolved_root)

    common_env = {
        "FRIESTRADER_BROKER": broker,
        "FRIESTRADER_ENV": env,
        "FRIESTRADER_ALLOW_LIVE_ORDERS": "false",
        "MOOMOO_HOST": host,
        "MOOMOO_PORT": str(port),
        "MOOMOO_SECURITY_FIRM": security_firm,
    }
    allow_paper_str = "true" if allow_paper_orders else "false"
    phase_b_extra: dict[str, str] = {}
    if skip_dry_run_cycle_check:
        phase_b_extra["FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK"] = "true"

    norm_mode = mode.strip().lower()
    if norm_mode == "single":
        return {
            "mcpServers": {
                "friestrader": {
                    "command": cmd,
                    "args": [*base_args, "--phase", "b", "--repo-root", str(resolved_root)],
                    "env": {
                        **common_env,
                        "FRIESTRADER_READ_ONLY": "false",
                        "FRIESTRADER_ALLOW_PAPER_ORDERS": allow_paper_str,
                        **phase_b_extra,
                    },
                }
            }
        }

    if norm_mode == "split":
        return {
            "mcpServers": {
                "friestrader-phase-a": {
                    "command": cmd,
                    "args": [*base_args, "--phase", "a", "--repo-root", str(resolved_root)],
                    "env": {
                        **common_env,
                        "FRIESTRADER_READ_ONLY": "true",
                        "FRIESTRADER_ALLOW_PAPER_ORDERS": "false",
                    },
                },
                "friestrader-phase-b": {
                    "command": cmd,
                    "args": [*base_args, "--phase", "b", "--repo-root", str(resolved_root)],
                    "env": {
                        **common_env,
                        "FRIESTRADER_READ_ONLY": "false",
                        "FRIESTRADER_ALLOW_PAPER_ORDERS": allow_paper_str,
                        **phase_b_extra,
                    },
                },
            }
        }

    raise ValueError(f"Unsupported mode {mode!r}; expected 'single' or 'split'.")


def merge_mcp_config_file(
    target_path: Path,
    servers: dict[str, Any],
    backup: bool = True,
) -> dict[str, Any]:
    """Merge servers into target_path['mcpServers'] without clobbering existing entries."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}

    if target_path.is_file():
        raw_text = target_path.read_text(encoding="utf-8")
        if backup:
            backup_path = target_path.with_name(f"{target_path.name}.bak")
            backup_path.write_text(raw_text, encoding="utf-8")
        if raw_text.strip():
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError(f"Existing MCP config at {target_path} is not a JSON object.")
            existing = parsed

    mcp_servers = existing.get("mcpServers")
    if mcp_servers is None:
        mcp_servers = {}
    elif not isinstance(mcp_servers, dict):
        raise ValueError(f"Existing 'mcpServers' in {target_path} is not a JSON object.")

    merged_servers = {**mcp_servers, **servers}
    result = {**existing, "mcpServers": merged_servers}
    target_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def write_plugin_configs(
    repo_root: Path,
    config: dict[str, Any],
    mode: str,
) -> list[Path]:
    """Write generated mcp_config.json into .agents/plugins/*/ without touching plugin.json."""
    resolved_root = repo_root.resolve()
    plugins_dir = resolved_root / ".agents" / "plugins"
    written: list[Path] = []
    servers = config["mcpServers"]

    if mode == "single":
        target = plugins_dir / "friestrader" / "mcp_config.json"
        merge_mcp_config_file(target, {"friestrader": servers["friestrader"]}, backup=False)
        written.append(target)
    else:
        mapping = {
            "friestrader-phase-a": plugins_dir / "friestrader-phase-a" / "mcp_config.json",
            "friestrader-phase-b": plugins_dir / "friestrader-phase-b" / "mcp_config.json",
        }
        for name, target in mapping.items():
            merge_mcp_config_file(target, {name: servers[name]}, backup=False)
            written.append(target)
    return written


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="friestrader-agy-setup",
        description="Generate Antigravity (AGY) MCP configs for FriesTrader.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the FriesTrader repository root (default: current directory).",
    )
    parser.add_argument(
        "--mode",
        choices=["single", "split"],
        default="single",
        help="single: unified 'friestrader' server (recommended for AGY); split: separate phase-a and phase-b servers.",
    )
    parser.add_argument(
        "--target",
        choices=["plugin", "global", "both"],
        default="plugin",
        help="Where to write config: project-local .agents/plugins/, ~/.gemini/config/mcp_config.json, or both.",
    )
    parser.add_argument(
        "--global",
        dest="global_flag",
        action="store_true",
        help="Shortcut for --target global (merges into ~/.gemini/config/mcp_config.json with backup).",
    )
    parser.add_argument(
        "--global-config",
        default=None,
        help="Override global mcp_config.json path (defaults to ~/.gemini/config/mcp_config.json).",
    )
    parser.add_argument("--broker", default="moomoo", help="Broker provider (default: moomoo).")
    parser.add_argument("--env", default="paper", choices=["paper", "live"], help="Trading environment (default: paper).")
    parser.add_argument("--security-firm", default="FUTUSG", help="Moomoo security firm (default: FUTUSG).")
    parser.add_argument("--host", default="127.0.0.1", help="OpenD host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=11111, help="OpenD port (default: 11111).")
    parser.add_argument(
        "--allow-paper-orders",
        action="store_true",
        help="Set FRIESTRADER_ALLOW_PAPER_ORDERS=true (execution.mode in risk_rules.json still gates orders).",
    )
    parser.add_argument(
        "--skip-dry-run-cycle-check",
        action="store_true",
        help="Paper-only: set FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK=true so paper orders can run before 10 dry-run cycles (rejected for env=live).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print generated JSON configuration without writing any files.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    target = "global" if (args.global_flag and args.target == "plugin") else args.target

    config = build_mcp_config(
        repo_root=repo_root,
        mode=args.mode,
        broker=args.broker,
        env=args.env,
        security_firm=args.security_firm,
        host=args.host,
        port=args.port,
        allow_paper_orders=args.allow_paper_orders,
        skip_dry_run_cycle_check=args.skip_dry_run_cycle_check,
    )

    if args.dry_run:
        print(json.dumps(config, indent=2))
        return 0

    written: list[Path] = []
    if target in {"plugin", "both"}:
        written.extend(write_plugin_configs(repo_root=repo_root, config=config, mode=args.mode))

    if target in {"global", "both"}:
        global_path = (
            Path(args.global_config).expanduser().resolve()
            if args.global_config
            else (Path.home() / ".gemini" / "config" / "mcp_config.json")
        )
        merge_mcp_config_file(global_path, config["mcpServers"], backup=True)
        written.append(global_path)

    print("Generated Antigravity (AGY) MCP configuration:")
    for path in written:
        print(f"  - {path}")

    print("\nNext steps:")
    if target in {"plugin", "both"}:
        if args.mode == "single":
            print("  1. Enable the local plugin in AGY: `agy plugin enable friestrader` (or Plugins > Installed UI).")
        else:
            print("  1. Enable the split plugins in AGY as needed: `agy plugin enable friestrader-phase-a` / `friestrader-phase-b`.")
        print("  2. Run a zero-order connectivity check: `friestrader-smoke --broker moomoo --symbol AAPL`.")
        print("  3. Review docs/RUNNING_WITH_AGY.md to configure Permissions & Scheduled Tasks (/schedule).")
    else:
        print("  1. Restart AGY App (if running) so it reloads ~/.gemini/config/mcp_config.json.")
        print("  2. Run a zero-order connectivity check: `friestrader-smoke --broker moomoo --symbol AAPL`.")
        print("  3. Review docs/RUNNING_WITH_AGY.md to configure Permissions & Scheduled Tasks (/schedule).")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
