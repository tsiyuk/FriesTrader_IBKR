"""Read-only run heartbeat: did today's scheduled Phase A / Phase B actually run?

Compares the latest dates recorded on disk against the NYSE calendar and the
scheduled run times (``America/Chicago``):

* Phase A — newest ``date`` in ``pending_proposals.jsonl`` (and newest
  ``run_date`` in ``journal/``), expected on the latest trading day whose
  Phase A slot (default 16:30 CT) + grace has passed.
* Phase B — newest ``cycle_summary`` ``date`` in ``trade_log.jsonl``,
  expected on the latest trading day whose Phase B slot (default 08:35 CT)
  + grace has passed.

Also reports local git hygiene (current branch / detached HEAD, commits not
yet pushed to the upstream per the last fetch, and uncommitted run
artifacts). It never fetches, commits, calls a broker, or edits any file.

Exit codes: 0 = all phases fresh; 1 = at least one phase is stale/missing.

CLI::

    python -m friestrader.heartbeat            # JSON
    python -m friestrader.heartbeat --format text
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from friestrader.calendar import is_nyse_trading_day, parse_iso_date
from friestrader.decision_journal import DEFAULT_JOURNAL_DIR, list_runs

RUN_ARTIFACTS = (
    "trade_log.jsonl",
    "trade_log_recent.md",
    "pending_proposals.jsonl",
    "research_inbox.jsonl",
    DEFAULT_JOURNAL_DIR,
)


def _parse_hhmm(value: str) -> time:
    hh, mm = value.strip().split(":", 1)
    return time(int(hh), int(mm))


def expected_run_date(now: datetime, slot: time, grace_minutes: int) -> date:
    """Latest NYSE trading day whose scheduled slot + grace is at or before ``now``."""
    deadline_today = (datetime.combine(now.date(), slot) + timedelta(minutes=grace_minutes)).time()
    d = now.date()
    if not (is_nyse_trading_day(d) and now.time() >= deadline_today):
        d -= timedelta(days=1)
        while not is_nyse_trading_day(d):
            d -= timedelta(days=1)
    return d


def _iter_jsonl(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _max_date(values: list[Any]) -> date | None:
    parsed = [parse_iso_date(str(v)) for v in values if v]
    parsed = [p for p in parsed if p is not None]
    return max(parsed) if parsed else None


def latest_phase_a_date(repo_root: Path) -> dict[str, Any]:
    proposals = _iter_jsonl(repo_root / "pending_proposals.jsonl")
    journal_runs = list_runs(repo_root / DEFAULT_JOURNAL_DIR)
    p_date = _max_date([r.get("date") for r in proposals])
    j_date = _max_date([h.get("run_date") for h in journal_runs if h.get("phase") == "A"])
    return {
        "pending_proposals_date": p_date.isoformat() if p_date else None,
        "journal_latest_run_date": j_date.isoformat() if j_date else None,
    }


def latest_phase_b_date(repo_root: Path) -> date | None:
    rows = _iter_jsonl(repo_root / "trade_log.jsonl")
    return _max_date([r.get("date") for r in rows if r.get("stage") == "cycle_summary"])


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=repo_root, capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None


def git_hygiene(repo_root: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "is_repo": False,
        "branch": None,
        "detached": None,
        "upstream": None,
        "ahead": None,
        "behind": None,
        "dirty_run_artifacts": [],
    }
    inside = _git(repo_root, "rev-parse", "--is-inside-work-tree")
    if inside is None or inside.returncode != 0:
        return info
    info["is_repo"] = True
    sym = _git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD")
    if sym is not None and sym.returncode == 0 and sym.stdout.strip():
        info["branch"] = sym.stdout.strip()
        info["detached"] = False
    else:
        info["detached"] = True
    up = _git(repo_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if up is not None and up.returncode == 0 and up.stdout.strip():
        info["upstream"] = up.stdout.strip()
        counts = _git(repo_root, "rev-list", "--left-right", "--count", "@{u}...HEAD")
        if counts is not None and counts.returncode == 0:
            parts = counts.stdout.split()
            if len(parts) == 2:
                info["behind"], info["ahead"] = int(parts[0]), int(parts[1])
    status = _git(repo_root, "status", "--porcelain", "--", *RUN_ARTIFACTS)
    if status is not None and status.returncode == 0:
        info["dirty_run_artifacts"] = sorted(
            {line[3:].strip() for line in status.stdout.splitlines() if len(line) > 3}
        )
    return info


def build_heartbeat(
    repo_root: Path,
    now: datetime | None = None,
    tz_name: str = "America/Chicago",
    phase_a_time: str = "16:30",
    phase_b_time: str = "08:35",
    grace_minutes: int = 90,
    include_git: bool = True,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    tz = ZoneInfo(tz_name)
    now = now.astimezone(tz) if now and now.tzinfo else (now.replace(tzinfo=tz) if now else datetime.now(tz))
    naive_now = now.replace(tzinfo=None)

    exp_a = expected_run_date(naive_now, _parse_hhmm(phase_a_time), grace_minutes)
    exp_b = expected_run_date(naive_now, _parse_hhmm(phase_b_time), grace_minutes)

    a_info = latest_phase_a_date(repo_root)
    a_dates = [parse_iso_date(v) for v in a_info.values() if v]
    a_latest = max((d for d in a_dates if d), default=None)
    b_latest = latest_phase_b_date(repo_root)

    def _phase(latest: date | None, expected: date, slot: str) -> dict[str, Any]:
        fresh = latest is not None and latest >= expected
        return {
            "expected_date": expected.isoformat(),
            "latest_date": latest.isoformat() if latest else None,
            "scheduled_time_ct": slot,
            "status": "ok" if fresh else ("missing" if latest is None else "stale"),
        }

    phase_a = _phase(a_latest, exp_a, phase_a_time)
    phase_a.update(a_info)
    phase_b = _phase(b_latest, exp_b, phase_b_time)

    warnings: list[str] = []
    if a_info["pending_proposals_date"] and a_info["journal_latest_run_date"] != a_info["pending_proposals_date"]:
        warnings.append(
            f"pending_proposals.jsonl ({a_info['pending_proposals_date']}) not archived in journal/ "
            f"(latest journal run {a_info['journal_latest_run_date']}) — run `python -m friestrader.decision_journal archive`"
        )

    git_info: dict[str, Any] | None = None
    if include_git:
        git_info = git_hygiene(repo_root)
        if git_info["is_repo"]:
            if git_info["detached"]:
                warnings.append("detached HEAD — run commits cannot be pushed automatically")
            if git_info["ahead"]:
                warnings.append(f"{git_info['ahead']} local commit(s) not pushed to {git_info['upstream']} (as of last fetch)")
            if git_info["behind"]:
                warnings.append(f"{git_info['behind']} upstream commit(s) not pulled — consider `git pull --autostash`")
            if git_info["dirty_run_artifacts"]:
                warnings.append(f"uncommitted run artifacts: {', '.join(git_info['dirty_run_artifacts'])}")

    overall = "ok" if phase_a["status"] == "ok" and phase_b["status"] == "ok" else "stale"
    return {
        "checked_at": now.isoformat(timespec="seconds"),
        "timezone": tz_name,
        "is_nyse_trading_day": is_nyse_trading_day(now.date()),
        "grace_minutes": grace_minutes,
        "status": overall,
        "phase_a": phase_a,
        "phase_b": phase_b,
        "git": git_info,
        "warnings": warnings,
    }


def format_text(hb: dict[str, Any]) -> str:
    lines = [
        "=== FriesTrader Run Heartbeat (read-only) ===",
        f"Checked at:   {hb['checked_at']} ({hb['timezone']}), trading day: {hb['is_nyse_trading_day']}",
        f"Overall:      {hb['status'].upper()}",
    ]
    for key, label in (("phase_a", "Phase A"), ("phase_b", "Phase B")):
        p = hb[key]
        lines.append(
            f"{label}:      {p['status'].upper():8s} latest={p['latest_date']} expected>={p['expected_date']} "
            f"(slot {p['scheduled_time_ct']} CT + {hb['grace_minutes']}m)"
        )
    g = hb.get("git")
    if g and g.get("is_repo"):
        head = "DETACHED" if g["detached"] else g["branch"]
        lines.append(f"Git:          {head} upstream={g['upstream']} ahead={g['ahead']} behind={g['behind']}")
    for w in hb["warnings"]:
        lines.append(f"WARNING: {w}")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m friestrader.heartbeat",
        description="Read-only check that scheduled Phase A / Phase B runs actually produced output.",
    )
    parser.add_argument("--repo-root", default=".", help="Repository root (default: current directory).")
    parser.add_argument("--tz", default="America/Chicago")
    parser.add_argument("--phase-a-time", default="16:30", help="Phase A scheduled time HH:MM (default 16:30).")
    parser.add_argument("--phase-b-time", default="08:35", help="Phase B scheduled time HH:MM (default 08:35).")
    parser.add_argument("--grace-minutes", type=int, default=90, help="Allowed run duration after slot (default 90).")
    parser.add_argument("--no-git", action="store_true", help="Skip local git hygiene checks.")
    parser.add_argument("--format", choices=("json", "text"), default="json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    hb = build_heartbeat(
        Path(args.repo_root),
        tz_name=args.tz,
        phase_a_time=args.phase_a_time,
        phase_b_time=args.phase_b_time,
        grace_minutes=args.grace_minutes,
        include_git=not args.no_git,
    )
    print(format_text(hb) if args.format == "text" else json.dumps(hb, ensure_ascii=False))
    return 0 if hb["status"] == "ok" else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
