#!/usr/bin/env python3
"""Local integration landing train.

Merges candidate branches onto a base ref in one throwaway detached
worktree, filters out candidates that conflict textually, runs the
verification gates once on the combined tree, and -- when the combined
tree fails -- isolates the offending candidates with a recursive
O(log N) bisection. The final train is then re-assembled incrementally
so the resulting commit is guaranteed to pass every gate.

Invariants:
  1. The main clone and any existing worktrees are never touched; all
     merging happens in a single detached throwaway worktree that is
     always removed in a finally block.
  2. A candidate that conflicts textually is recorded in "conflicted"
     and never blocks its compatible neighbours.
  3. The gates run once per tested group, not once per candidate, on
     the fast path.
  4. Candidates that break the gates alone, or only in combination,
     are recorded in "failed"; the final train HEAD always passes.
  5. --dry-run resolves refs and prints a plan without creating
     worktrees, running gates, or updating refs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

try:
    from .rust_affected import load_config as _load_affected_config
    from .rust_affected import plan_waves as _plan_waves
    from .worker_context import SEED_TARGET_ENV, SeedError, cargo_build_jobs, seed_cargo_target
except ImportError:  # standalone script execution
    from rust_affected import load_config as _load_affected_config
    from rust_affected import plan_waves as _plan_waves
    from worker_context import SEED_TARGET_ENV, SeedError, cargo_build_jobs, seed_cargo_target

DEFAULT_VERIFY_CMD = "cargo check --workspace"
LANDING_ROOT_ENV = "CARGO_CI_LANDING_ROOT"


def _git_env() -> dict[str, str]:
    """Environment for git, with committer/author fallbacks for bare repos."""
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "landing-train")
    env.setdefault("GIT_AUTHOR_EMAIL", "landing-train@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "landing-train")
    env.setdefault("GIT_COMMITTER_EMAIL", "landing-train@example.invalid")
    env.setdefault("GIT_MERGE_AUTOEDIT", "no")
    return env


def _bounded_cargo_env(env: dict[str, str]) -> dict[str, str]:
    """Bound Cargo, nextest and mold concurrency without mutating RUSTFLAGS."""
    jobs = cargo_build_jobs(env)
    env["CARGO_BUILD_JOBS"] = jobs
    for key in ("NEXTEST_TEST_THREADS", "MOLD_THREADS"):
        if not (env.get(key) or "").strip():
            env[key] = jobs
    return env


def _git(
    repo: str, *args: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _rev_parse(repo: str, rev: str, env: dict[str, str]) -> str | None:
    proc = _git(repo, "rev-parse", "--verify", "-q", f"{rev}^{{commit}}", env=env)
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    return out or None


def _head_sha(wt: str, env: dict[str, str]) -> str:
    proc = _git(wt, "rev-parse", "HEAD", env=env)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _resolve_repo(repo_arg: str, env: dict[str, str]) -> str | None:
    cwd = repo_arg if repo_arg else "."
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    if not out:
        return None
    return str(Path(out).resolve())


def _has_origin(repo: str, env: dict[str, str]) -> bool:
    return _git(repo, "remote", "get-url", "origin", env=env).returncode == 0


def _resolve_pr_ref_dry(
    repo: str, number: str, env: dict[str, str]
) -> tuple[str, str] | None:
    """Resolve a PR ref read-only, without fetching or writing refs."""
    if _has_origin(repo, env):
        proc = _git(
            repo, "ls-remote", "origin", f"refs/pull/{number}/head", env=env
        )
        if proc.returncode == 0 and proc.stdout.strip():
            sha = proc.stdout.split()[0]
            return (f"pr/{number}", sha)
    for ref in (f"refs/pull/{number}/head", f"refs/remotes/origin/pr/{number}"):
        sha = _rev_parse(repo, ref, env)
        if sha is not None:
            return (f"pr/{number}", sha)
    return None


def _resolve_pr_ref_fresh(
    repo: str, number: str, env: dict[str, str]
) -> tuple[str, str] | None:
    """Fetch the PR head fresh from origin, then resolve it locally."""
    if _has_origin(repo, env):
        fetch_ref = f"refs/remotes/origin/pr/{number}"
        proc = _git(
            repo,
            "fetch",
            "origin",
            f"+refs/pull/{number}/head:{fetch_ref}",
            env=env,
        )
        if proc.returncode != 0:
            return None
        sha = _rev_parse(repo, fetch_ref, env)
        return (f"pr/{number}", sha) if sha is not None else None
    for ref in (f"refs/pull/{number}/head", f"refs/remotes/origin/pr/{number}"):
        sha = _rev_parse(repo, ref, env)
        if sha is not None:
            return (f"pr/{number}", sha)
    return None


def _resolve_candidates(
    repo: str,
    branches: list[str],
    prs: list[str],
    env: dict[str, str],
    resolver: Callable[[str, str, dict[str, str]], tuple[str, str] | None],
) -> tuple[list[dict[str, str]], str | None]:
    candidates: list[dict[str, str]] = []
    for branch in branches:
        sha = _rev_parse(repo, branch, env)
        if sha is None:
            return [], f"cannot resolve branch ref: {branch}"
        candidates.append({"label": branch, "ref": branch, "sha": sha})
    for raw in prs:
        number = raw.strip().lstrip("#")
        if not number.isdigit():
            return [], f"invalid PR number: {raw}"
        resolved = resolver(repo, number, env)
        if resolved is None:
            return [], f"cannot resolve PR: {raw}"
        label, sha = resolved
        candidates.append({"label": label, "ref": label, "sha": sha})
    return candidates, None


def _reset_to(wt: str, sha: str, env: dict[str, str]) -> None:
    _git(wt, "merge", "--abort", env=env)
    _git(wt, "reset", "--hard", sha, env=env)
    _git(wt, "clean", "-fdx", env=env)


def _try_merge_one(wt: str, candidate: dict[str, str], env: dict[str, str]) -> bool:
    proc = _git(
        wt,
        "merge",
        "--no-ff",
        "--no-edit",
        "-m",
        f"landing train merge {candidate['label']}",
        candidate["sha"],
        env=env,
    )
    if proc.returncode == 0:
        return True
    _git(wt, "merge", "--abort", env=env)
    _git(wt, "clean", "-fdx", env=env)
    return False


def _run_gates(
    wt: str,
    gate_cmds: list[str],
    env: dict[str, str],
    details: list[str],
) -> bool:
    for cmd in dict.fromkeys(gate_cmds):
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=wt,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stdout + proc.stderr).strip().splitlines()
            suffix = f": {tail[-1]}" if tail else ""
            details.append(f"gate failed (exit {proc.returncode}): {cmd}{suffix}")
            return False
    proc = _git(wt, "status", "--porcelain", "--untracked-files=no", env=env)
    if proc.returncode != 0:
        details.append("cannot verify post-gate worktree status")
        return False
    if proc.stdout.strip():
        details.append(
            "gate modified tracked files; published HEAD would differ "
            "from validated tree"
        )
        return False
    return True


def _new_result(args: argparse.Namespace) -> dict[str, object]:
    return {
        "base": args.base,
        "base_sha": "",
        "train_branch": args.train_branch or "",
        "train_sha": "",
        "landed": [],
        "conflicted": [],
        "failed": [],
        "gate_runs": 0,
        "elapsed_ms": 0,
        "dry_run": bool(args.dry_run),
        "seeded": False,
        "seed_status": "not_configured",
        "details": [],
    }


def _mark_failed(result: dict[str, object], label: str) -> None:
    failed = result["failed"]
    if isinstance(failed, list) and label not in failed:
        failed.append(label)


_MIN_TMP_FREE_BYTES = 8 * 1024**3


def _uses_cargo_or_mise(cmds: list[str]) -> bool:
    """Return True when any gate command invokes cargo or mise."""
    return any(re.search(r"\b(?:cargo|mise)\b", cmd) for cmd in cmds)


def _is_under_tmp(path: Path) -> bool:
    """Return True when path resolves inside /tmp."""
    tmp_root = Path("/tmp").resolve()
    resolved = path.resolve()
    return resolved == tmp_root or tmp_root in resolved.parents


def run_train(args: argparse.Namespace) -> tuple[dict[str, object], int]:
    result = _new_result(args)
    details = result["details"]
    if not isinstance(details, list):
        return result, 1
    env = _bounded_cargo_env(_git_env())

    repo = _resolve_repo(args.repo, env)
    if repo is None:
        details.append("cannot resolve repository toplevel")
        return result, 1

    base_sha = _rev_parse(repo, args.base, env)
    if base_sha is None:
        details.append(f"cannot resolve base ref: {args.base}")
        return result, 1
    result["base_sha"] = base_sha

    resolver = _resolve_pr_ref_dry if args.dry_run else _resolve_pr_ref_fresh
    candidates, error = _resolve_candidates(
        repo, args.branches, args.prs, env, resolver
    )
    if error is not None:
        details.append(error)
        return result, 1
    if not candidates:
        details.append("no candidate branches or PRs given")
        return result, 1

    try:
        affected_config = _load_affected_config(
            (getattr(args, "affected_config", "") or "").strip() or None, Path(repo)
        )
        plan = _plan_waves(repo, base_sha, candidates, config=affected_config)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        details.append(f"cannot plan landing waves: {exc}")
        return result, 1
    result["waves"] = plan
    for wave in plan:
        reasons = wave.get("inputs") or wave.get("overlap")
        suffix = f" ({', '.join(reasons)})" if reasons else ""
        details.append(f"{wave['kind']}: {', '.join(wave['branches'])}{suffix}")

    if args.dry_run:
        details.append(f"base {args.base} at {base_sha}")
        for candidate in candidates:
            details.append(f"candidate {candidate['label']} at {candidate['sha']}")
        details.append("dry run: no worktree created, no gates run, no refs updated")
        return result, 0

    if len(candidates) > 1 and any(w["kind"] == "isolate" for w in plan):
        details.append("land global inputs separately, refresh the base and re-plan")
        return result, 1
    gate_cmds = list(args.gate_cmd)
    if args.verify:
        verify_cmds = [cmd for cmd in (getattr(args, "verify_cmd", None) or []) if cmd]
        gate_cmds.extend(verify_cmds or [DEFAULT_VERIFY_CMD])
    if args.train_branch and not gate_cmds:
        details.append("publishing a train branch requires --verify or --gate-cmd")
        return result, 1

    seed_target = (
        (getattr(args, "seed_target", "") or "").strip()
        or os.environ.get(SEED_TARGET_ENV, "").strip()
        or None
    )
    seed_manifest = (getattr(args, "seed_manifest", "") or "").strip() or None
    allow_full_copy = bool(getattr(args, "allow_full_copy", False))
    worktree_root = (
        (args.worktree_root or "").strip()
        or os.environ.get(LANDING_ROOT_ENV, "").strip()
        or None
    )
    if worktree_root:
        Path(worktree_root).mkdir(parents=True, exist_ok=True)
        owned_dir = Path(
            tempfile.mkdtemp(prefix="landing-train-", dir=worktree_root)
        )
    else:
        owned_dir = Path(tempfile.mkdtemp(prefix="landing-train-"))
    wt = str(owned_dir / "wt")
    # Keep one private target through resets/bisection, outside git clean -fdx.
    env["CARGO_TARGET_DIR"] = str(owned_dir.resolve() / "target")
    worktree_added = False

    def test_group(group: list[dict[str, str]]) -> bool:
        _reset_to(wt, base_sha, env)
        for candidate in group:
            if not _try_merge_one(wt, candidate, env):
                _reset_to(wt, base_sha, env)
                return False
        result["gate_runs"] = int(result["gate_runs"]) + 1  # type: ignore[arg-type]
        return _run_gates(wt, gate_cmds, env, details)

    def bisect(group: list[dict[str, str]]) -> list[dict[str, str]]:
        if len(group) == 1:
            _mark_failed(result, group[0]["label"])
            return []
        mid = len(group) // 2
        left = group[:mid]
        right = group[mid:]
        passing_left = left if test_group(left) else bisect(left)
        passing_right = right if test_group(right) else bisect(right)
        return passing_left + passing_right

    def assemble(
        passing: list[dict[str, str]],
    ) -> tuple[list[str], str]:
        _reset_to(wt, base_sha, env)
        good_sha = base_sha
        landed_labels: list[str] = []
        for candidate in passing:
            if not _try_merge_one(wt, candidate, env):
                _mark_failed(result, candidate["label"])
                _reset_to(wt, good_sha, env)
                continue
            result["gate_runs"] = int(result["gate_runs"]) + 1  # type: ignore[arg-type]
            if _run_gates(wt, gate_cmds, env, details):
                landed_labels.append(candidate["label"])
                good_sha = _head_sha(wt, env)
            else:
                _mark_failed(result, candidate["label"])
                _reset_to(wt, good_sha, env)
        return landed_labels, good_sha

    try:
        if (
            not worktree_root
            and _is_under_tmp(owned_dir)
            and _uses_cargo_or_mise(gate_cmds)
            and shutil.disk_usage(owned_dir).free < _MIN_TMP_FREE_BYTES
        ):
            details.append(
                "refusing to place CARGO_TARGET_DIR under /tmp with < 8 GiB free; "
                f"pass --worktree-root (or set {LANDING_ROOT_ENV}) on a disk filesystem"
            )
            return result, 1
        proc = _git(repo, "worktree", "add", "--detach", wt, base_sha, env=env)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            details.append(f"cannot create worktree: {detail}")
            return result, 1
        worktree_added = True

        _reset_to(wt, base_sha, env)
        try:
            seeded, seed_status = seed_cargo_target(
                Path(wt),
                Path(env["CARGO_TARGET_DIR"]),
                seed_target,
                seed_manifest,
                allow_full_copy,
            )
        except SeedError as exc:
            details.append(f"seed target invalid: {exc}")
            return result, 1
        result["seeded"] = seeded
        result["seed_status"] = seed_status
        if seed_status != "not_configured":
            details.append(f"seed target: {seed_status}")
        compatible: list[dict[str, str]] = []
        conflicted = result["conflicted"]
        for candidate in candidates:
            if _try_merge_one(wt, candidate, env):
                compatible.append(candidate)
            elif isinstance(conflicted, list):
                conflicted.append(candidate["label"])

        if not compatible:
            _reset_to(wt, base_sha, env)
            result["train_sha"] = base_sha
        else:
            result["gate_runs"] = int(result["gate_runs"]) + 1  # type: ignore[arg-type]
            if _run_gates(wt, gate_cmds, env, details):
                landed = result["landed"]
                if isinstance(landed, list):
                    landed.extend(candidate["label"] for candidate in compatible)
                result["train_sha"] = _head_sha(wt, env)
            else:
                passing = bisect(compatible)
                if passing:
                    landed_labels, final_sha = assemble(passing)
                    landed = result["landed"]
                    if isinstance(landed, list):
                        landed.extend(landed_labels)
                    result["train_sha"] = final_sha
                else:
                    _reset_to(wt, base_sha, env)
                    result["train_sha"] = base_sha

        landed = result["landed"]
        has_landed = isinstance(landed, list) and len(landed) > 0
        if args.train_branch and has_landed:
            train_sha = str(result["train_sha"])
            proc = _git(repo, "branch", "-f", args.train_branch, train_sha, env=env)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip()
                details.append(f"cannot update train branch: {detail}")
                return result, 1

        failed = result["failed"]
        ok = not (isinstance(conflicted, list) and conflicted) and not (
            isinstance(failed, list) and failed
        )
        return result, 0 if ok else 1
    except Exception as exc:
        details.append(f"landing train failed: {exc}")
        return result, 1
    finally:
        try:
            if worktree_added:
                _git(repo, "worktree", "remove", "--force", wt, env=env)
            shutil.rmtree(owned_dir, ignore_errors=True)
        except Exception:
            pass


def _emit(result: dict[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2))
        return
    print(f"base: {result['base']} ({result['base_sha']})")
    print(f"train_branch: {result['train_branch'] or '(none)'}")
    print(f"train_sha: {result['train_sha'] or '(none)'}")
    for key in ("landed", "conflicted", "failed"):
        values = result[key]
        rendered = ", ".join(str(v) for v in values) if isinstance(values, list) else ""
        print(f"{key}: {rendered or '(none)'}")
    print(f"gate_runs: {result['gate_runs']}")
    print(f"elapsed_ms: {result['elapsed_ms']}")
    print(f"dry_run: {result['dry_run']}")
    print(f"seeded: {result.get('seeded', False)} ({result.get('seed_status', 'not_configured')})")
    details = result["details"]
    if isinstance(details, list):
        for line in details:
            print(f"- {line}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local integration landing train with conflict filtering and gate bisection."
    )
    parser.add_argument("--base", default="origin/main", help="base git ref to integrate onto")
    parser.add_argument(
        "--branches",
        nargs="+",
        default=[],
        help="candidate branch refs to integrate",
    )
    parser.add_argument(
        "--prs",
        nargs="+",
        default=[],
        help="candidate PR numbers to fetch and integrate",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help=f"run the verification command once on the integrated tree (default: {DEFAULT_VERIFY_CMD!r})",
    )
    parser.add_argument(
        "--verify-cmd",
        action="append",
        default=[],
        help=f"command run by --verify, repeatable (default: {DEFAULT_VERIFY_CMD!r})",
    )
    parser.add_argument(
        "--affected-config",
        default="",
        help="path to affected.toml for wave planning (default: <repo>/affected.toml if present)",
    )
    parser.add_argument(
        "--gate-cmd",
        action="append",
        default=[],
        help="verification gate command to run in the throwaway worktree, repeatable",
    )
    parser.add_argument(
        "--worktree-root",
        default="",
        help="directory for the throwaway worktree, defaults to a temporary directory",
    )
    parser.add_argument(
        "--seed-target",
        default="",
        help=f"trusted CoW seed target/ directory (or {SEED_TARGET_ENV})",
    )
    parser.add_argument(
        "--seed-manifest",
        default="",
        help="git_blob_mtime manifest; defaults to <seed-target>/../seed-blobs.tsv",
    )
    parser.add_argument(
        "--allow-full-copy",
        action="store_true",
        help="allow a full byte copy when reflink is unsupported",
    )
    parser.add_argument(
        "--train-branch",
        default="",
        help="local branch name to update to the final passing train commit",
    )
    parser.add_argument(
        "--repo",
        default="",
        help="repo path, defaults to the git toplevel of the current directory",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve refs and emit a plan without creating worktrees or updating refs",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit a structured JSON result",
    )
    args = parser.parse_args(argv)
    started = time.monotonic()
    result, code = run_train(args)
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    _emit(result, bool(args.json))
    return code


if __name__ == "__main__":
    sys.exit(main())
