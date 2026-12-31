"""Tests for Antigravity (AGY) native setup: clock helper, agy_setup CLI, and .agents/ files."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from friestrader.agy_setup import build_mcp_config, main as agy_setup_main, resolve_mcp_command

ROOT = Path(__file__).resolve().parent.parent


def test_clock_module_outputs_valid_json() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "friestrader.clock", "--tz", "America/Chicago"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["timezone"] == "America/Chicago"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload["date"])
    assert re.fullmatch(r"\d{2}:\d{2}:\d{2}", payload["timestamp"])
    assert payload["weekday"] in {
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
    }
    assert payload["is_monday"] is (payload["weekday"] == "Monday")


def test_resolve_mcp_command_prefers_venv_binaries(tmp_path: Path) -> None:
    # Fallback when no .venv exists
    cmd, args = resolve_mcp_command(tmp_path)
    assert cmd == sys.executable
    assert args == ["-m", "friestrader.mcp_server"]

    # Unix binary
    unix_bin = tmp_path / ".venv" / "bin" / "friestrader-mcp"
    unix_bin.parent.mkdir(parents=True)
    unix_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    cmd_u, args_u = resolve_mcp_command(tmp_path)
    assert cmd_u == str(unix_bin.resolve())
    assert args_u == []


def test_build_mcp_config_single_and_split_safe_defaults(tmp_path: Path) -> None:
    single = build_mcp_config(repo_root=tmp_path, mode="single")
    assert list(single["mcpServers"].keys()) == ["friestrader"]
    env_single = single["mcpServers"]["friestrader"]["env"]
    assert env_single["FRIESTRADER_ALLOW_PAPER_ORDERS"] == "false"
    assert env_single["FRIESTRADER_ALLOW_LIVE_ORDERS"] == "false"
    assert env_single["FRIESTRADER_ENV"] == "paper"
    assert env_single["MOOMOO_SECURITY_FIRM"] == "FUTUSG"

    split = build_mcp_config(repo_root=tmp_path, mode="split", allow_paper_orders=True)
    assert set(split["mcpServers"].keys()) == {"friestrader-phase-a", "friestrader-phase-b"}
    assert split["mcpServers"]["friestrader-phase-a"]["env"]["FRIESTRADER_READ_ONLY"] == "true"
    assert split["mcpServers"]["friestrader-phase-a"]["env"]["FRIESTRADER_ALLOW_PAPER_ORDERS"] == "false"
    assert split["mcpServers"]["friestrader-phase-b"]["env"]["FRIESTRADER_READ_ONLY"] == "false"
    assert split["mcpServers"]["friestrader-phase-b"]["env"]["FRIESTRADER_ALLOW_PAPER_ORDERS"] == "true"
    assert split["mcpServers"]["friestrader-phase-b"]["env"]["FRIESTRADER_ALLOW_LIVE_ORDERS"] == "false"


def test_agy_setup_plugin_global_backup_and_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Dry-run writes nothing
    assert agy_setup_main(["--repo-root", str(tmp_path), "--dry-run"]) == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert "friestrader" in parsed["mcpServers"]
    assert not (tmp_path / ".agents").exists()

    # Plugin single mode
    assert agy_setup_main(["--repo-root", str(tmp_path), "--mode", "single", "--target", "plugin"]) == 0
    single_file = tmp_path / ".agents" / "plugins" / "friestrader" / "mcp_config.json"
    assert single_file.is_file()
    assert "friestrader" in json.loads(single_file.read_text(encoding="utf-8"))["mcpServers"]

    # Plugin split mode
    assert agy_setup_main(["--repo-root", str(tmp_path), "--mode", "split", "--target", "plugin"]) == 0
    assert (tmp_path / ".agents" / "plugins" / "friestrader-phase-a" / "mcp_config.json").is_file()
    assert (tmp_path / ".agents" / "plugins" / "friestrader-phase-b" / "mcp_config.json").is_file()

    # Global merge preserves unrelated servers and creates .bak
    global_cfg = tmp_path / "global_mcp_config.json"
    global_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "other-server": {"command": "node", "args": ["server.js"]},
                }
            }
        ),
        encoding="utf-8",
    )
    assert (
        agy_setup_main(
            [
                "--repo-root",
                str(tmp_path),
                "--target",
                "global",
                "--global-config",
                str(global_cfg),
            ]
        )
        == 0
    )
    backup_cfg = tmp_path / "global_mcp_config.json.bak"
    assert backup_cfg.is_file()
    merged = json.loads(global_cfg.read_text(encoding="utf-8"))
    assert "other-server" in merged["mcpServers"]
    assert "friestrader" in merged["mcpServers"]


def test_skip_dry_run_cycle_check_paper_only_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Default config omits FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK
    default_single = build_mcp_config(repo_root=tmp_path, mode="single")
    assert "FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK" not in default_single["mcpServers"]["friestrader"]["env"]

    # Paper single mode sets it
    paper_single = build_mcp_config(
        repo_root=tmp_path, mode="single", env="paper", allow_paper_orders=True, skip_dry_run_cycle_check=True
    )
    assert paper_single["mcpServers"]["friestrader"]["env"]["FRIESTRADER_ALLOW_PAPER_ORDERS"] == "true"
    assert paper_single["mcpServers"]["friestrader"]["env"]["FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK"] == "true"
    assert paper_single["mcpServers"]["friestrader"]["env"]["FRIESTRADER_ALLOW_LIVE_ORDERS"] == "false"

    # Paper split mode sets it on phase-b ONLY (never phase-a)
    paper_split = build_mcp_config(
        repo_root=tmp_path, mode="split", env="paper", allow_paper_orders=True, skip_dry_run_cycle_check=True
    )
    assert "FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK" not in paper_split["mcpServers"]["friestrader-phase-a"]["env"]
    assert paper_split["mcpServers"]["friestrader-phase-b"]["env"]["FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK"] == "true"

    # Live env strictly rejects --skip-dry-run-cycle-check
    with pytest.raises(ValueError, match="strictly allowed only when env='paper'"):
        build_mcp_config(repo_root=tmp_path, mode="single", env="live", skip_dry_run_cycle_check=True)

    # CLI --dry-run emits the paper-only flags safely
    assert (
        agy_setup_main(
            [
                "--repo-root",
                str(tmp_path),
                "--target",
                "global",
                "--allow-paper-orders",
                "--skip-dry-run-cycle-check",
                "--dry-run",
            ]
        )
        == 0
    )
    parsed = json.loads(capsys.readouterr().out)
    env_out = parsed["mcpServers"]["friestrader"]["env"]
    assert env_out["FRIESTRADER_ENV"] == "paper"
    assert env_out["FRIESTRADER_ALLOW_PAPER_ORDERS"] == "true"
    assert env_out["FRIESTRADER_SKIP_DRY_RUN_CYCLE_CHECK"] == "true"
    assert env_out["FRIESTRADER_ALLOW_LIVE_ORDERS"] == "false"


def test_workspace_agy_customizations_valid() -> None:
    agents_md = ROOT / "AGENTS.md"
    assert agents_md.is_file()
    assert agents_md.stat().st_size < 24_000

    for skill_name in ("friestrader-phase-a", "friestrader-phase-b", "friestrader-smoke", "friestrader-idea-triage"):
        skill_path = ROOT / ".agents" / "skills" / skill_name / "SKILL.md"
        assert skill_path.is_file()
        text = skill_path.read_text(encoding="utf-8")
        assert text.startswith("---\n")
        fm = text.split("---\n", 2)[1]
        assert f"name: {skill_name}" in fm
        assert "description:" in fm

    for plugin_name in ("friestrader", "friestrader-phase-a", "friestrader-phase-b"):
        plugin_json = ROOT / ".agents" / "plugins" / plugin_name / "plugin.json"
        example_json = ROOT / ".agents" / "plugins" / plugin_name / "mcp_config.example.json"
        assert plugin_json.is_file()
        assert example_json.is_file()
        p_data = json.loads(plugin_json.read_text(encoding="utf-8"))
        assert p_data["name"] == plugin_name
        assert p_data["disabled"] is True
        ex_data = json.loads(example_json.read_text(encoding="utf-8"))
        assert plugin_name in ex_data["mcpServers"]
