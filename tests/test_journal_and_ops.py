"""Tests for the append-only decision journal, branch-aware git sync, and run heartbeat."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from friestrader.decision_journal import (
    JournalValidationError,
    archive_phase_a,
    list_runs,
    main as journal_main,
)
from friestrader.git_sync import is_allowed_path, sync
from friestrader.heartbeat import build_heartbeat, expected_run_date


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _phase_a_rows(day: str = "2026-12-31", extra_symbol: str | None = None) -> list[dict]:
    rows = [
        {"date": day, "timestamp": "16:31:00", "symbol": "CRWD", "stage": "screened", "passed_filters": True,
         "source": "research_inbox", "avg_volume": 3_000_000, "market_cap": 7.0e10, "latest_close": 274.0},
        {"date": day, "timestamp": "16:32:00", "symbol": "AMC", "stage": "screened", "passed_filters": False,
         "source": "market_scan", "reason": "below 200-day MA", "latest_close": 3.1},
        {"date": day, "timestamp": "16:40:00", "symbol": "CRWD", "stage": "thesis", "direction": "long",
         "conviction": "medium", "thesis": "x", "invalidation": "y", "risk_flags": [], "sources": []},
    ]
    if extra_symbol:
        rows.append({"date": day, "timestamp": "16:33:00", "symbol": extra_symbol, "stage": "screened",
                     "passed_filters": True, "latest_close": 10.0})
    for bucket, syms in (("rejected", ["AMC"]), ("no_signal", []), ("avoid", []), ("long", ["CRWD (medium)"]),
                         ("exit_existing", [])):
        rows.append({"date": day, "timestamp": "16:45:00", "stage": "summary", "decision": bucket, "symbols": syms})
    return rows


def _seed_repo_files(root: Path) -> None:
    (root / "risk_rules.json").write_text('{"x": 1}', encoding="utf-8")
    (root / "universe.json").write_text('{"w": []}', encoding="utf-8")
    _write_jsonl(
        root / "research_inbox.jsonl",
        [
            {"id": "idea-a", "status": "active", "created_date": "2026-12-20", "expires_date": "2027-01-30",
             "symbols": ["CRWD"]},
            {"id": "idea-expired", "status": "active", "created_date": "2026-11-01", "expires_date": "2026-12-01",
             "symbols": ["OLD"]},
            {"id": "idea-raw", "status": "raw", "created_date": "2026-12-20", "expires_date": "2027-01-30"},
        ],
    )


# --------------------------------------------------------------------------- journal


def test_archive_is_append_only_and_idempotent(tmp_path: Path) -> None:
    _seed_repo_files(tmp_path)
    _write_jsonl(tmp_path / "pending_proposals.jsonl", _phase_a_rows())
    now = datetime(2026, 12, 31, 16, 50)

    first = archive_phase_a(tmp_path, now=now)
    assert first["status"] == "archived"
    assert first["run_date"] == "2026-12-31"
    assert first["research_inbox_active_ids"] == ["idea-a"]
    assert first["warnings"] == []
    shard = tmp_path / "journal" / "decisions-2026-12.jsonl"
    lines = [json.loads(x) for x in shard.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["kind"] == "run_header"
    assert lines[0]["context"]["risk_rules_sha256"]
    assert [ln["record"]["stage"] for ln in lines[1:4]] == ["screened", "screened", "thesis"]
    assert len(lines) == 1 + len(_phase_a_rows())

    again = archive_phase_a(tmp_path, now=now)
    assert again["status"] == "already_archived"
    assert shard.read_text(encoding="utf-8").count("\n") == len(lines)

    # Same-day re-run with different content is appended, never overwriting.
    _write_jsonl(tmp_path / "pending_proposals.jsonl", _phase_a_rows(extra_symbol="NET"))
    third = archive_phase_a(tmp_path, now=now)
    assert third["status"] == "archived"
    assert third["supersedes_same_day_runs"] == [first["run_id"]]
    runs = list_runs(tmp_path / "journal")
    assert [r["run_id"] for r in runs] == [first["run_id"], third["run_id"]]

    # Next month goes to a new shard; older shard untouched.
    before = shard.read_bytes()
    _write_jsonl(tmp_path / "pending_proposals.jsonl", _phase_a_rows(day="2027-01-04"))
    archive_phase_a(tmp_path, now=datetime(2027, 1, 4, 16, 50))
    assert shard.read_bytes() == before
    assert (tmp_path / "journal" / "decisions-2027-01.jsonl").exists()


def test_archive_rejects_invalid_input_without_writing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "pending_proposals.jsonl").write_text('{"date": "2026-12-31", "stage": "screened"\n', encoding="utf-8")
    with pytest.raises(JournalValidationError):
        archive_phase_a(tmp_path)
    assert not (tmp_path / "journal").exists()

    code = journal_main(["--repo-root", str(tmp_path), "archive"])
    assert code == 2
    assert json.loads(capsys.readouterr().out)["archived"] is False

    mixed = _phase_a_rows() + [{"date": "2026-12-30", "timestamp": "16:00:00", "stage": "summary",
                                "decision": "long", "symbols": []}]
    _write_jsonl(tmp_path / "pending_proposals.jsonl", mixed)
    with pytest.raises(JournalValidationError, match="multiple dates"):
        archive_phase_a(tmp_path)


def test_archive_warns_on_missing_reference_price_and_buckets(tmp_path: Path) -> None:
    rows = [r for r in _phase_a_rows() if r.get("decision") != "avoid"]
    rows[0] = {k: v for k, v in rows[0].items() if k != "latest_close"}
    _write_jsonl(tmp_path / "pending_proposals.jsonl", rows)
    result = archive_phase_a(tmp_path, now=datetime(2026, 12, 31, 17, 0))
    assert result["status"] == "archived"
    joined = " | ".join(result["warnings"])
    assert "CRWD" in joined and "latest_close" in joined
    assert "avoid" in joined


# --------------------------------------------------------------------------- git sync


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, val in {
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
    }.items():
        monkeypatch.setenv(key, val)


def _make_remote_and_clone(tmp_path: Path, branch: str = "feat/x") -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(remote), str(work))
    _git(work, "checkout", "-b", branch)
    (work / "README.md").write_text("hi\n", encoding="utf-8")
    (work / "trade_log.jsonl").write_text("", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", branch)
    return remote, work


def test_allowlist() -> None:
    assert is_allowed_path("trade_log.jsonl")
    assert is_allowed_path("journal/decisions-2027-01.jsonl")
    assert not is_allowed_path("risk_rules.json")
    assert not is_allowed_path("scripts/stop_loss.py")
    assert not is_allowed_path(".env")


def test_git_sync_pushes_to_current_branch_not_main(tmp_path: Path, git_env: None) -> None:
    remote, work = _make_remote_and_clone(tmp_path)
    (work / "trade_log.jsonl").write_text('{"stage": "cycle_summary"}\n', encoding="utf-8")
    (work / "README.md").write_text("operator edit\n", encoding="utf-8")
    _git(work, "add", "README.md")  # operator's staged change must NOT ride along

    code, res = sync(work, ["trade_log.jsonl", "trade_log_recent.md"], "Phase B run test")
    assert code == 0, res
    assert res["committed"] and res["pushed"]
    assert res["target_branch"] == "feat/x"
    assert res["missing_paths"] == ["trade_log_recent.md"]
    assert _git(remote, "rev-parse", "refs/heads/feat/x") == _git(work, "rev-parse", "HEAD")
    assert subprocess.run(["git", "rev-parse", "--verify", "refs/heads/main"], cwd=remote,
                          capture_output=True).returncode != 0
    assert _git(work, "show", "--name-only", "--format=", "HEAD") == "trade_log.jsonl"
    assert "README.md" in _git(work, "diff", "--cached", "--name-only")

    # Nothing new to commit -> still succeeds, no new commit.
    code2, res2 = sync(work, ["trade_log.jsonl"], "noop")
    assert code2 == 0 and res2["committed"] is False


def test_git_sync_refuses_protected_paths(tmp_path: Path, git_env: None) -> None:
    _, work = _make_remote_and_clone(tmp_path)
    (work / "risk_rules.json").write_text("{}", encoding="utf-8")
    code, res = sync(work, ["trade_log.jsonl", "risk_rules.json"], "bad")
    assert code == 2 and "refusing" in res["error"]
    assert "risk_rules.json" not in _git(work, "diff", "--cached", "--name-only")


def test_git_sync_rebases_once_when_remote_moved(tmp_path: Path, git_env: None) -> None:
    remote, work = _make_remote_and_clone(tmp_path)
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-b", "feat/x", str(remote), str(other))
    (other / "research_inbox.jsonl").write_text('{"id": "idea"}\n', encoding="utf-8")
    _git(other, "add", "research_inbox.jsonl")
    _git(other, "commit", "-m", "inbox from cloud session")
    _git(other, "push", "origin", "feat/x")

    (work / "trade_log.jsonl").write_text('{"stage": "cycle_summary"}\n', encoding="utf-8")
    (work / "pending_proposals.jsonl").write_text('{"uncommitted": true}\n', encoding="utf-8")  # untracked, preserved
    code, res = sync(work, ["trade_log.jsonl"], "Phase B run test")
    assert code == 0, res
    assert res["rebased"] and res["pushed"] and res["push_attempts"] == 2
    assert (work / "research_inbox.jsonl").exists()
    assert (work / "pending_proposals.jsonl").read_text(encoding="utf-8") == '{"uncommitted": true}\n'
    assert _git(remote, "rev-parse", "refs/heads/feat/x") == _git(work, "rev-parse", "HEAD")


def test_git_sync_detached_head_keeps_commit_local(tmp_path: Path, git_env: None) -> None:
    remote, work = _make_remote_and_clone(tmp_path)
    _git(work, "checkout", "--detach")
    remote_before = _git(remote, "rev-parse", "refs/heads/feat/x")
    (work / "trade_log.jsonl").write_text('{"stage": "cycle_summary"}\n', encoding="utf-8")
    code, res = sync(work, ["trade_log.jsonl"], "Phase B detached")
    assert code == 0
    assert res["committed"] and not res["pushed"]
    assert "detached" in res["push_skipped_reason"]
    assert _git(remote, "rev-parse", "refs/heads/feat/x") == remote_before


# --------------------------------------------------------------------------- heartbeat


def test_expected_run_date_respects_holidays_and_slots() -> None:
    from datetime import time

    # 2027-01-01 is an NYSE holiday -> last Phase A/B expected on 2026-12-31.
    assert expected_run_date(datetime(2027, 1, 1, 9, 0), time(16, 30), 90).isoformat() == "2026-12-31"
    # Monday 2027-01-04 before Phase B deadline -> still 2026-12-31 expected.
    assert expected_run_date(datetime(2027, 1, 4, 9, 0), time(8, 35), 90).isoformat() == "2026-12-31"
    # After deadline -> today.
    assert expected_run_date(datetime(2027, 1, 4, 10, 30), time(8, 35), 90).isoformat() == "2027-01-04"


def test_heartbeat_flags_stale_and_unarchived(tmp_path: Path) -> None:
    _write_jsonl(tmp_path / "pending_proposals.jsonl", _phase_a_rows(day="2026-12-31"))
    _write_jsonl(tmp_path / "trade_log.jsonl", [
        {"date": "2026-12-30", "timestamp": "08:40:00", "stage": "cycle_summary", "mode": "live"},
        {"date": "2026-12-31", "timestamp": "08:40:00", "stage": "order", "symbol": "CRWD"},
    ])
    hb = build_heartbeat(tmp_path, now=datetime(2027, 1, 1, 9, 0), include_git=False)
    assert hb["phase_a"]["status"] == "ok"
    assert hb["phase_b"]["status"] == "stale"
    assert hb["status"] == "stale"
    assert any("not archived" in w for w in hb["warnings"])

    _write_jsonl(tmp_path / "trade_log.jsonl", [
        {"date": "2026-12-31", "timestamp": "08:40:00", "stage": "cycle_summary", "mode": "live"},
    ])
    archive_phase_a(tmp_path, now=datetime(2026, 12, 31, 17, 0))
    hb2 = build_heartbeat(tmp_path, now=datetime(2027, 1, 1, 9, 0), include_git=False)
    assert hb2["status"] == "ok"
    assert hb2["warnings"] == []


def test_heartbeat_missing_files(tmp_path: Path) -> None:
    hb = build_heartbeat(tmp_path, now=datetime(2027, 1, 4, 18, 30), include_git=False)
    assert hb["phase_a"]["status"] == "missing"
    assert hb["phase_b"]["status"] == "missing"


# --------------------------------------------------------------------------- task docs regression


def test_task_docs_no_longer_push_to_main_and_use_helpers() -> None:
    root = Path(__file__).resolve().parent.parent
    phase_b = (root / "PHASE_B_TASK.md").read_text(encoding="utf-8")
    phase_a = (root / "PHASE_A_TASK.md").read_text(encoding="utf-8")
    assert "HEAD:main" not in phase_b
    assert "pull --rebase origin main" not in phase_b
    assert "python -m friestrader.git_sync" in phase_b
    assert "python -m friestrader.decision_journal archive" in phase_a
    assert "--no-push" in phase_a
    skill_a = (root / ".agents/skills/friestrader-phase-a/SKILL.md").read_text(encoding="utf-8")
    skill_b = (root / ".agents/skills/friestrader-phase-b/SKILL.md").read_text(encoding="utf-8")
    assert "friestrader.decision_journal archive" in skill_a
    assert "friestrader.git_sync" in skill_b and "friestrader.heartbeat" in skill_b
