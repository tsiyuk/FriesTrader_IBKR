"""Branch-aware, allowlisted commit/push helper for unattended Phase A/B runs.

Replaces the hard-coded ``git push origin HEAD:main`` that failed (exit 128)
when the checkout runs on a feature branch. Behaviour:

1. Stage and commit **only** allowlisted run artifacts (``trade_log.jsonl``,
   ``trade_log_recent.md``, ``pending_proposals.jsonl``,
   ``research_inbox.jsonl``, ``journal/``). ``risk_rules.json``,
   ``scripts/*.py``, ``.env`` etc. can never be committed through this tool.
   Other files the operator may have staged are left out of the commit.
2. Push ``HEAD`` to the current branch's upstream (or same-named branch on
   ``origin``). On a detached HEAD the commit stays local and push is skipped.
3. If the push is rejected, run ``git pull --rebase --autostash`` once and
   retry once. On a rebase conflict it runs ``git rebase --abort`` to restore
   the pre-pull state and reports the error — the commit stays local.

It never runs ``checkout``, ``switch``, ``reset``, ``stash``, ``merge``,
``branch -f`` or any force-push.

CLI::

    python -m friestrader.git_sync --message "Phase B run 2027-01-04 08:41:02" \
        --paths trade_log.jsonl trade_log_recent.md
    python -m friestrader.git_sync --no-push --message "Phase A run ..." \
        --paths pending_proposals.jsonl journal

Exit codes: 0 = committed (or nothing to commit) and pushed/skipped as
requested; 1 = commit done but push failed (commit kept locally);
2 = refused or commit failed (nothing committed).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

ALLOWED_FILES = frozenset(
    {
        "trade_log.jsonl",
        "trade_log_recent.md",
        "pending_proposals.jsonl",
        "research_inbox.jsonl",
    }
)
ALLOWED_DIRS = ("journal",)


def _normalize_rel(path_str: str, repo_root: Path) -> str | None:
    """Return a repo-relative POSIX path, or None if it escapes the repository."""
    p = Path(path_str)
    abs_p = (repo_root / p).resolve() if not p.is_absolute() else p.resolve()
    try:
        rel = abs_p.relative_to(repo_root.resolve())
    except ValueError:
        return None
    return PurePosixPath(*rel.parts).as_posix() if rel.parts else "."


def is_allowed_path(rel: str) -> bool:
    if rel in ALLOWED_FILES:
        return True
    parts = PurePosixPath(rel).parts
    return bool(parts) and parts[0] in ALLOWED_DIRS and ".." not in parts


def _git(repo_root: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _tail(text: str, limit: int = 600) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def resolve_push_target(repo_root: Path) -> dict[str, Any]:
    """Figure out where HEAD should be pushed without changing any state."""
    sym = _git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD")
    if sym.returncode != 0 or not sym.stdout.strip():
        return {"detached": True, "branch": None, "remote": None, "target_branch": None}
    branch = sym.stdout.strip()
    remote_cfg = _git(repo_root, "config", "--get", f"branch.{branch}.remote")
    merge_cfg = _git(repo_root, "config", "--get", f"branch.{branch}.merge")
    remote = remote_cfg.stdout.strip() if remote_cfg.returncode == 0 and remote_cfg.stdout.strip() else "origin"
    if remote == ".":  # local tracking branch — treat as no remote upstream
        remote = "origin"
    target = branch
    merge_ref = merge_cfg.stdout.strip() if merge_cfg.returncode == 0 else ""
    if merge_ref.startswith("refs/heads/"):
        target = merge_ref[len("refs/heads/") :]
    return {"detached": False, "branch": branch, "remote": remote, "target_branch": target}


def sync(
    repo_root: Path,
    paths: list[str],
    message: str,
    push: bool = True,
) -> tuple[int, dict[str, Any]]:
    repo_root = repo_root.resolve()
    result: dict[str, Any] = {
        "committed": False,
        "commit_sha": None,
        "pushed": False,
        "push_skipped_reason": None,
        "branch": None,
        "remote": None,
        "target_branch": None,
        "push_attempts": 0,
        "rebased": False,
        "paths": [],
        "missing_paths": [],
        "error": None,
    }

    inside = _git(repo_root, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        result["error"] = f"not a git work tree: {repo_root}"
        return 2, result
    if not message.strip():
        result["error"] = "commit message must not be empty"
        return 2, result

    rels: list[str] = []
    refused: list[str] = []
    for raw in paths:
        rel = _normalize_rel(raw, repo_root)
        if rel is None or not is_allowed_path(rel):
            refused.append(raw)
        else:
            rels.append(rel)
    if refused:
        result["error"] = (
            f"refusing non-allowlisted path(s) {refused}; allowed: {sorted(ALLOWED_FILES)} and {list(ALLOWED_DIRS)}/"
        )
        return 2, result
    if not rels:
        result["error"] = "no paths given"
        return 2, result

    existing = [r for r in rels if (repo_root / r).exists()]
    result["missing_paths"] = [r for r in rels if r not in existing]
    result["paths"] = existing

    if existing:
        add = _git(repo_root, "add", "--", *existing)
        if add.returncode != 0:
            result["error"] = f"git add failed: {_tail(add.stderr)}"
            return 2, result
        staged = _git(repo_root, "diff", "--cached", "--quiet", "--", *existing)
        if staged.returncode == 1:
            # Pathspec commit: only these paths are committed, even if the
            # operator has other changes staged.
            commit = _git(repo_root, "commit", "-m", message, "--", *existing)
            if commit.returncode != 0:
                result["error"] = f"git commit failed: {_tail(commit.stderr or commit.stdout)}"
                return 2, result
            result["committed"] = True
            head = _git(repo_root, "rev-parse", "HEAD")
            result["commit_sha"] = head.stdout.strip() or None
        elif staged.returncode != 0:
            result["error"] = f"git diff --cached failed: {_tail(staged.stderr)}"
            return 2, result

    target = resolve_push_target(repo_root)
    result.update({k: target[k] for k in ("branch", "remote", "target_branch")})

    if not push:
        result["push_skipped_reason"] = "push disabled (--no-push)"
        return 0, result
    if target["detached"]:
        result["push_skipped_reason"] = "detached HEAD — commit kept local; push manually if needed"
        return 0, result

    remote, tgt = target["remote"], target["target_branch"]
    if _git(repo_root, "remote", "get-url", remote).returncode != 0:
        result["push_skipped_reason"] = f"remote {remote!r} not configured — commit kept local"
        return 0, result

    refspec = f"HEAD:refs/heads/{tgt}"
    result["push_attempts"] = 1
    first = _git(repo_root, "push", remote, refspec)
    if first.returncode == 0:
        result["pushed"] = True
        return 0, result

    first_err = _tail(first.stderr or first.stdout)
    pull = _git(repo_root, "pull", "--rebase", "--autostash", remote, tgt)
    if pull.returncode != 0:
        # Leave the repository exactly as it was before the pull attempt.
        rebase_dir_exists = False
        for state_dir in ("rebase-merge", "rebase-apply"):
            gp = _git(repo_root, "rev-parse", "--git-path", state_dir)
            if gp.returncode == 0 and gp.stdout.strip():
                candidate = Path(gp.stdout.strip())
                if not candidate.is_absolute():
                    candidate = repo_root / candidate
                rebase_dir_exists = rebase_dir_exists or candidate.exists()
        if rebase_dir_exists:
            _git(repo_root, "rebase", "--abort")
        result["error"] = (
            f"push rejected ({first_err}); pull --rebase --autostash failed ({_tail(pull.stderr or pull.stdout)}). "
            "Commit kept local — resolve manually."
        )
        return 1, result
    result["rebased"] = True
    result["push_attempts"] = 2
    second = _git(repo_root, "push", remote, refspec)
    if second.returncode == 0:
        result["pushed"] = True
        head = _git(repo_root, "rev-parse", "HEAD")
        if result["committed"]:
            result["commit_sha"] = head.stdout.strip() or result["commit_sha"]
        return 0, result
    result["error"] = (
        f"push rejected twice (first: {first_err}; second: {_tail(second.stderr or second.stdout)}). "
        "Commit kept local — resolve manually."
    )
    return 1, result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m friestrader.git_sync",
        description="Commit allowlisted FriesTrader run artifacts and push HEAD to the current branch's upstream.",
    )
    parser.add_argument("--repo-root", default=".", help="Repository root (default: current directory).")
    parser.add_argument("--message", "-m", required=True, help="Commit message.")
    parser.add_argument("--paths", nargs="+", required=True, help="Run artifacts to commit (allowlisted only).")
    parser.add_argument("--no-push", action="store_true", help="Commit locally only; skip push.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    code, payload = sync(Path(args.repo_root), args.paths, args.message, push=not args.no_push)
    print(json.dumps(payload, ensure_ascii=False))
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
