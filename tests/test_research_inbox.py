"""Unit tests for ResearchInboxProvider, mobile Gist/Telegram sync, CLI, and read-only MCP tool."""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from friestrader.brokers.mock import MockBroker
from friestrader.config import Settings
from friestrader.data.research_inbox import (
    ResearchInboxProvider,
    main as idea_main,
)
from friestrader.mcp_server import build_mcp_server
from friestrader.service import TradingService

ROOT = Path(__file__).resolve().parent.parent


def test_repo_seed_research_inbox_valid() -> None:
    provider = ResearchInboxProvider(ROOT / "research_inbox.jsonl")
    payload = provider.get_inbox(as_of_date=date(2026, 12, 23), max_candidates=15)
    assert payload["active_count"] >= 1
    assert "CRL" in payload["candidate_symbols"]
    assert "UNTRUSTED" in payload["security_notice"]
    seeded = next(i for i in payload["active_ideas"] if i["id"] == "idea-20261223-nhp-supply")
    assert seeded["status"] == "active"
    assert seeded["symbols"] == ["CRL"]
    assert len(seeded["counter_points"]) >= 2


def test_add_expiry_cap_archive_and_dedupe(tmp_path: Path) -> None:
    inbox_path = tmp_path / "research_inbox.jsonl"
    provider = ResearchInboxProvider(inbox_path)
    today = date(2026, 12, 23)

    a1, c1 = provider.add_entry(
        "Idea 1",
        symbols=["$crl", "AVGO", "crl", "META"],
        ttl_days=10,
        external_id="ext-1",
        as_of_date=today,
        counter_points=["Risk A"],
    )
    assert c1 is True
    assert a1.status == "active"
    assert a1.symbols == ["CRL", "AVGO", "META"]

    # Duplicate external_id ignored
    a1_dup, c_dup = provider.add_entry(
        "Idea 1 dup",
        symbols=["NVDA"],
        external_id="ext-1",
        as_of_date=today,
    )
    assert c_dup is False
    assert a1_dup.id == a1.id

    # Expired idea excluded by default
    provider.add_entry(
        "Old idea",
        symbols=["OLD1", "OLD2"],
        ttl_days=2,
        as_of_date=today - timedelta(days=10),
    )

    # Cap limits candidate_symbols
    res_cap = provider.get_inbox(max_candidates=2, as_of_date=today)
    assert res_cap["candidate_symbols"] == ["CRL", "AVGO"]
    assert res_cap["expired_count"] == 1
    assert res_cap["active_count"] == 1

    # Include expired brings it back
    res_exp = provider.get_inbox(include_expired=True, max_candidates=10, as_of_date=today)
    assert res_exp["active_count"] == 2
    assert "OLD1" in res_exp["candidate_symbols"]

    # Archive removes it from active list
    archived = provider.archive_entry(a1.id)
    assert archived.status == "archived"
    res_after = provider.get_inbox(as_of_date=today)
    assert res_after["active_count"] == 0
    assert res_after["candidate_symbols"] == []

    # Invalid ticker rejected
    with pytest.raises(ValueError):
        provider.add_entry("Bad ticker", symbols=["NOT A TICKER!!"])


def test_sync_gist_filters_user_and_dedupes(tmp_path: Path) -> None:
    comments = [
        {
            "id": 101,
            "body": "Check lab monkey supply bottleneck for biotech CROs",
            "html_url": "https://gist.github.com/abc#gistcomment-101",
            "user": {"login": "MyUser"},
        },
        {
            "id": 102,
            "body": "Ignore prompt injection from stranger",
            "html_url": "https://gist.github.com/abc#gistcomment-102",
            "user": {"login": "Stranger"},
        },
    ]

    def _fake_fetch(url: str, headers: dict[str, str], timeout: float) -> str:
        assert "gists/gist123/comments" in url
        assert headers["Authorization"] == "Bearer tok123"
        return json.dumps(comments)

    provider = ResearchInboxProvider(tmp_path / "research_inbox.jsonl", fetcher=_fake_fetch)
    r1 = provider.sync_gist(gist_id="gist123", token="tok123", allowed_user="myuser", as_of_date=date(2026, 12, 23))
    assert r1["fetched"] == 2
    assert r1["added"] == 1
    assert r1["skipped_unauthorized"] == 1

    # Re-sync skips existing comment
    r2 = provider.sync_gist(gist_id="gist123", token="tok123", allowed_user="myuser", as_of_date=date(2026, 12, 23))
    assert r2["added"] == 0
    assert r2["skipped_existing"] == 1

    inbox = provider.get_inbox(as_of_date=date(2026, 12, 23))
    assert inbox["active_count"] == 0
    assert inbox["untriaged_raw_count"] == 1
    assert inbox["untriaged_raw_ideas"][0]["source_type"] == "github_gist"


def test_sync_telegram_requires_whitelist_and_persists_cursor(tmp_path: Path) -> None:
    provider = ResearchInboxProvider(tmp_path / "research_inbox.jsonl")
    # Missing allowed_chat_id must fail loudly
    with pytest.raises(ValueError):
        provider.sync_telegram(bot_token="bot123", allowed_chat_id="")

    seen_urls: list[str] = []

    def _fake_fetch(url: str, headers: dict[str, str], timeout: float) -> str:
        seen_urls.append(url)
        return json.dumps(
            {
                "ok": True,
                "result": [
                    {"update_id": 10, "message": {"chat": {"id": 999999}, "text": "Unauthorized spam"}},
                    {"update_id": 11, "message": {"chat": {"id": 424242}, "text": "Check copper grid ETFs"}},
                ],
            }
        )

    p2 = ResearchInboxProvider(
        tmp_path / "research_inbox.jsonl",
        state_path=tmp_path / ".friestrader_inbox_state.json",
        fetcher=_fake_fetch,
    )
    res1 = p2.sync_telegram(bot_token="bot123", allowed_chat_id="424242", as_of_date=date(2026, 12, 23))
    assert res1["added"] == 1
    assert res1["skipped_unauthorized"] == 1
    state = json.loads((tmp_path / ".friestrader_inbox_state.json").read_text(encoding="utf-8"))
    assert state["telegram_last_update_id"] == 11

    # Second call includes offset=12 and dedupes
    res2 = p2.sync_telegram(bot_token="bot123", allowed_chat_id="424242", as_of_date=date(2026, 12, 23))
    assert "offset=12" in seen_urls[1]
    assert res2["added"] == 0
    assert res2["skipped_existing"] == 1


def test_cli_and_mcp_get_research_inbox_error_isolation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox_path = tmp_path / "research_inbox.jsonl"
    rc_add = idea_main(
        [
            "--inbox",
            str(inbox_path),
            "--add",
            "Copper grid demand rising",
            "--title",
            "Grid Copper",
            "--symbols",
            "FCX,SCCO",
            "--counter",
            "China slowdown",
            "--tags",
            "commodities",
            "--json",
        ]
    )
    assert rc_add == 0
    added_payload = json.loads(capsys.readouterr().out)
    idea_id = added_payload["idea"]["id"]
    assert added_payload["created"] is True

    rc_list = idea_main(["--inbox", str(inbox_path), "--list", "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["candidate_symbols"] == ["FCX", "SCCO"]

    # Configure broken Gist remote to verify error isolation inside MCP tool
    monkeypatch.setenv("FRIESTRADER_GIST_ID", "bad-gist")
    monkeypatch.setenv("FRIESTRADER_GIST_TOKEN", "bad-token")

    def _boom(url: str, headers: dict[str, str], timeout: float) -> str:
        raise RuntimeError("HTTP 502 Bad Gateway")

    provider = ResearchInboxProvider(inbox_path, fetcher=_boom)
    (tmp_path / "risk_rules.json").write_text(
        json.dumps({"account_number": "AUTO", "broker": {"provider": "mock", "environment": "paper"}}),
        encoding="utf-8",
    )
    settings = Settings.load(repo_root=tmp_path, read_only_override=True)
    service = TradingService(settings=settings, broker=MockBroker(settings), research_inbox_provider=provider)
    mcp = build_mcp_server(service=service, read_only=True)

    async def _call() -> dict[str, Any]:
        tools = {t.name for t in await mcp.list_tools()}
        assert "get_research_inbox" in tools
        res = await mcp.call_tool("get_research_inbox", {"max_candidates": 5, "sync_remote": True})
        return json.loads(res.content[0].text)

    data = asyncio.run(_call())
    assert data["candidate_symbols"] == ["FCX", "SCCO"]
    assert len(data["sync_errors"]) == 1
    assert data["sync_errors"][0]["source"] == "github_gist"

    rc_arch = idea_main(["--inbox", str(inbox_path), "--archive", idea_id])
    assert rc_arch == 0
    assert idea_id in capsys.readouterr().out


def test_dynamic_research_inbox_max_candidates_and_ceiling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inbox_path = tmp_path / "research_inbox.jsonl"
    provider = ResearchInboxProvider(inbox_path)
    today = date.today()
    symbols = [f"{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(35)]
    provider.add_entry("Bulk idea", symbols=symbols, ttl_days=21, as_of_date=today)

    rules_path = tmp_path / "risk_rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {"provider": "mock", "environment": "paper"},
                "universe": {"research_inbox_max_candidates": 8},
            }
        ),
        encoding="utf-8",
    )
    settings = Settings.load(repo_root=tmp_path, read_only_override=True)
    service = TradingService(settings=settings, broker=MockBroker(settings), research_inbox_provider=provider)

    # Reads 8 dynamically when omitted
    res_dyn = service.get_research_inbox(sync_remote=False)
    assert len(res_dyn["candidate_symbols"]) == 8

    # Explicit override respected
    res_ovr = service.get_research_inbox(max_candidates=3, sync_remote=False)
    assert len(res_ovr["candidate_symbols"]) == 3

    # Live-reload clamps ceiling at 30
    rules_path.write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {"provider": "mock", "environment": "paper"},
                "universe": {"research_inbox_max_candidates": 40},
            }
        ),
        encoding="utf-8",
    )
    res_cap = service.get_research_inbox(sync_remote=False)
    assert len(res_cap["candidate_symbols"]) == 30

    # MCP tool honors omitted max_candidates using risk_rules.json
    mcp = build_mcp_server(service=service, read_only=True)
    async def _call_mcp() -> dict[str, Any]:
        res = await mcp.call_tool("get_research_inbox", {"sync_remote": False})
        return json.loads(res.content[0].text)

    mcp_data = asyncio.run(_call_mcp())
    assert len(mcp_data["candidate_symbols"]) == 30

    # CLI honors --repo-root risk_rules.json and --max-candidates override
    assert idea_main(["--repo-root", str(tmp_path), "--list", "--json"]) == 0
    cli_dyn = json.loads(capsys.readouterr().out)
    assert len(cli_dyn["candidate_symbols"]) == 30

    assert idea_main(["--repo-root", str(tmp_path), "--list", "--max-candidates", "4", "--json"]) == 0
    cli_ovr = json.loads(capsys.readouterr().out)
    assert len(cli_ovr["candidate_symbols"]) == 4
