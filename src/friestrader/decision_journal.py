"""Append-only FriesTrader decision journal (research memory).

``pending_proposals.jsonl`` is overwritten by every Phase A run, so the full
set of daily decisions (``screened`` / ``thesis`` / ``summary`` lines, including
rejected, ``no_signal`` and ``avoid`` names) would otherwise only survive in git
history. This module archives each Phase A run verbatim into monthly,
append-only shards under ``journal/decisions-YYYY-MM.jsonl`` together with a
point-in-time context header (config hashes, git HEAD, and the research-inbox
ideas that were active that day).

The journal never rewrites or deletes prior lines. Re-archiving identical
content is a no-op (idempotent by content hash); a same-day re-run with
different content is appended as a new run and references the earlier run(s).

Read-only with respect to trading: it never touches ``trade_log.jsonl``,
``risk_rules.json``, ``scripts/*.py`` or any broker/order tool.

CLI::

    python -m friestrader.decision_journal archive        # after Phase A writes pending_proposals.jsonl
    python -m friestrader.decision_journal runs --limit 10
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from friestrader.calendar import parse_iso_date

JOURNAL_VERSION = 1
DEFAULT_PROPOSALS = "pending_proposals.jsonl"
DEFAULT_JOURNAL_DIR = "journal"
SUMMARY_BUCKETS = ("rejected", "no_signal", "avoid", "long", "exit_existing")
KNOWN_PHASE_A_STAGES = {"screened", "thesis", "summary"}
CONTEXT_FILES = {
    "risk_rules_sha256": "risk_rules.json",
    "universe_sha256": "universe.json",
    "research_inbox_sha256": "research_inbox.jsonl",
}


class JournalValidationError(ValueError):
    """Raised when the source file cannot be archived safely."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class ValidationResult:
    run_date: str | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def load_jsonl_strict(path: Path) -> list[dict[str, Any]]:
    """Parse a JSONL file, failing on any non-empty line that isn't a JSON object."""
    if not path.exists():
        raise JournalValidationError([f"{path.name} not found at {path}"])
    records: list[dict[str, Any]] = []
    errors: list[str] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            errors.append(f"line {lineno}: invalid JSON ({exc.msg})")
            continue
        if not isinstance(obj, dict):
            errors.append(f"line {lineno}: expected a JSON object, got {type(obj).__name__}")
            continue
        records.append(obj)
    if errors:
        raise JournalValidationError(errors)
    return records


def validate_phase_a_records(records: list[dict[str, Any]]) -> ValidationResult:
    """Check a Phase A proposals file before archiving.

    Errors block archiving (nothing is written); warnings are reported but the
    run is still archived so the day's record is never lost for a cosmetic gap.
    """
    result = ValidationResult()
    if not records:
        result.errors.append("no records to archive (file is empty)")
        return result

    dates: set[str] = set()
    for idx, rec in enumerate(records, start=1):
        date_str = rec.get("date")
        if not isinstance(date_str, str) or parse_iso_date(date_str) is None:
            result.errors.append(f"record {idx}: missing or invalid 'date' (YYYY-MM-DD)")
        else:
            dates.add(date_str)
        stage = rec.get("stage")
        if not isinstance(stage, str) or not stage:
            result.errors.append(f"record {idx}: missing 'stage'")
        elif stage not in KNOWN_PHASE_A_STAGES:
            result.warnings.append(f"record {idx}: unexpected Phase A stage {stage!r}")
        if stage in {"screened", "thesis"} and not rec.get("symbol"):
            result.errors.append(f"record {idx}: {stage} line missing 'symbol'")
        if stage == "screened" and rec.get("latest_close") is None:
            sym = rec.get("symbol", "?")
            result.warnings.append(f"{sym}: screened line has no 'latest_close' (reference price for later attribution)")

    if len(dates) > 1:
        result.errors.append(f"records span multiple dates {sorted(dates)} — Phase A output must hold a single run date")
    elif len(dates) == 1:
        result.run_date = next(iter(dates))

    present_buckets = {rec.get("decision") for rec in records if rec.get("stage") == "summary"}
    missing = [b for b in SUMMARY_BUCKETS if b not in present_buckets]
    if missing:
        result.warnings.append(f"summary bucket line(s) missing: {', '.join(missing)}")
    return result


def _git_head(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and out else None


def _active_inbox_ideas(repo_root: Path, run_date: str) -> list[dict[str, Any]]:
    """Snapshot research-inbox ideas active on ``run_date`` (id, symbols, expiry)."""
    path = repo_root / "research_inbox.jsonl"
    if not path.exists():
        return []
    active: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or str(obj.get("status", "")).lower() != "active":
            continue
        expires = str(obj.get("expires_date") or "")
        created = str(obj.get("created_date") or "")
        if expires and expires < run_date:
            continue
        if created and created > run_date:
            continue
        active.append(
            {
                "id": obj.get("id"),
                "symbols": list(obj.get("symbols") or []),
                "created_date": created or None,
                "expires_date": expires or None,
            }
        )
    return active


def journal_path_for(journal_dir: Path, run_date: str) -> Path:
    return journal_dir / f"decisions-{run_date[:7]}.jsonl"


def iter_journal_lines(journal_dir: Path) -> list[dict[str, Any]]:
    """Return all parseable journal lines across shards, in file/line order."""
    lines: list[dict[str, Any]] = []
    if not journal_dir.exists():
        return lines
    for shard in sorted(journal_dir.glob("decisions-*.jsonl")):
        for raw in shard.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                lines.append(obj)
    return lines


def list_runs(journal_dir: Path) -> list[dict[str, Any]]:
    return [ln for ln in iter_journal_lines(journal_dir) if ln.get("kind") == "run_header"]


def archive_phase_a(
    repo_root: Path,
    proposals_path: Path | None = None,
    journal_dir: Path | None = None,
    now: datetime | None = None,
    tz_name: str = "America/Chicago",
) -> dict[str, Any]:
    """Archive the current Phase A proposals file into the append-only journal."""
    repo_root = repo_root.resolve()
    proposals_path = proposals_path or (repo_root / DEFAULT_PROPOSALS)
    journal_dir = journal_dir or (repo_root / DEFAULT_JOURNAL_DIR)

    records = load_jsonl_strict(proposals_path)
    validation = validate_phase_a_records(records)
    if validation.errors:
        raise JournalValidationError(validation.errors)
    run_date = validation.run_date
    assert run_date is not None

    canonical = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in records)
    content_sha = _sha256_bytes(canonical.encode("utf-8"))
    run_id = f"A-{run_date}-{content_sha[:12]}"

    same_day_runs = [h for h in list_runs(journal_dir) if h.get("phase") == "A" and h.get("run_date") == run_date]
    shard = journal_path_for(journal_dir, run_date)
    if any(h.get("run_id") == run_id for h in same_day_runs):
        return {
            "status": "already_archived",
            "run_id": run_id,
            "run_date": run_date,
            "journal_file": str(shard),
            "record_count": len(records),
            "warnings": validation.warnings,
        }

    now = now or datetime.now(ZoneInfo(tz_name))
    timestamps = sorted(str(r["timestamp"]) for r in records if r.get("timestamp"))
    context: dict[str, Any] = {key: _sha256_file(repo_root / fname) for key, fname in CONTEXT_FILES.items()}
    context["git_head"] = _git_head(repo_root)
    context["research_inbox_active"] = _active_inbox_ideas(repo_root, run_date)

    header = {
        "journal_version": JOURNAL_VERSION,
        "kind": "run_header",
        "phase": "A",
        "run_id": run_id,
        "run_date": run_date,
        "first_timestamp": timestamps[0] if timestamps else None,
        "last_timestamp": timestamps[-1] if timestamps else None,
        "archived_at": now.isoformat(timespec="seconds"),
        "source_file": proposals_path.name,
        "record_count": len(records),
        "content_sha256": content_sha,
        "supersedes_same_day_runs": [h.get("run_id") for h in same_day_runs],
        "validation_warnings": validation.warnings,
        "context": context,
    }
    out_lines = [json.dumps(header, ensure_ascii=False)]
    for seq, rec in enumerate(records, start=1):
        out_lines.append(
            json.dumps(
                {
                    "journal_version": JOURNAL_VERSION,
                    "kind": "decision",
                    "phase": "A",
                    "run_id": run_id,
                    "run_date": run_date,
                    "seq": seq,
                    "record": rec,
                },
                ensure_ascii=False,
            )
        )

    journal_dir.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(out_lines) + "\n"
    # Guarantee we start on a fresh line even if a previous writer was interrupted.
    needs_newline = shard.exists() and shard.stat().st_size > 0 and not shard.read_bytes().endswith(b"\n")
    with shard.open("a", encoding="utf-8") as fh:
        if needs_newline:
            fh.write("\n")
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())

    return {
        "status": "archived",
        "run_id": run_id,
        "run_date": run_date,
        "journal_file": str(shard),
        "record_count": len(records),
        "supersedes_same_day_runs": header["supersedes_same_day_runs"],
        "research_inbox_active_ids": [i.get("id") for i in context["research_inbox_active"]],
        "warnings": validation.warnings,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m friestrader.decision_journal",
        description="Append-only FriesTrader decision journal (archives Phase A pending_proposals.jsonl).",
    )
    parser.add_argument("--repo-root", default=".", help="Repository root (default: current directory).")
    parser.add_argument(
        "--journal-dir", default=None, help=f"Journal directory (default: <repo-root>/{DEFAULT_JOURNAL_DIR})."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_arch = sub.add_parser("archive", help="Archive the current pending_proposals.jsonl (idempotent).")
    p_arch.add_argument(
        "--proposals", default=None, help=f"Proposals file (default: <repo-root>/{DEFAULT_PROPOSALS})."
    )
    p_arch.add_argument("--tz", default="America/Chicago", help="Timezone for archived_at (default America/Chicago).")

    p_runs = sub.add_parser("runs", help="List archived run headers (most recent last).")
    p_runs.add_argument("--limit", type=int, default=10, help="Show at most N most recent runs (default 10).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    journal_dir = Path(args.journal_dir).resolve() if args.journal_dir else repo_root / DEFAULT_JOURNAL_DIR

    if args.command == "archive":
        proposals = Path(args.proposals).resolve() if args.proposals else None
        try:
            result = archive_phase_a(repo_root, proposals, journal_dir, tz_name=args.tz)
        except JournalValidationError as exc:
            print(json.dumps({"status": "error", "errors": exc.errors, "archived": False}, ensure_ascii=False))
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0

    runs = list_runs(journal_dir)
    limit = max(0, int(args.limit))
    summary = [
        {
            "run_id": h.get("run_id"),
            "phase": h.get("phase"),
            "run_date": h.get("run_date"),
            "record_count": h.get("record_count"),
            "archived_at": h.get("archived_at"),
            "supersedes_same_day_runs": h.get("supersedes_same_day_runs") or [],
        }
        for h in (runs[-limit:] if limit else [])
    ]
    print(json.dumps({"total_runs": len(runs), "runs": summary}, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
