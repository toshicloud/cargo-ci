#!/usr/bin/env python3
"""Atomically refresh a persistent CoW Cargo target seed from a trusted base ref."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

try:
    from .worker_context import (
        BUILD_JOBS_ENV,
        SEED_CURRENT_NAME,
        SEED_GENERATIONS_DIR,
        SEED_MANIFEST_NAME,
        SEED_READER_LOCK_NAME,
        SEED_TARGET_ENV,
        copy_seed_tree,
        default_seed_dir,
        seed_pair_in_dir,
    )
except ImportError:  # standalone script execution
    from worker_context import (
        BUILD_JOBS_ENV,
        SEED_CURRENT_NAME,
        SEED_GENERATIONS_DIR,
        SEED_MANIFEST_NAME,
        SEED_READER_LOCK_NAME,
        SEED_TARGET_ENV,
        copy_seed_tree,
        default_seed_dir,
        seed_pair_in_dir,
    )

DEFAULT_CARGO_BUILD_JOBS = 8
GIT_BLOB_MTIME = Path(__file__).resolve().with_name("git_blob_mtime.py")
WORKTREE_PREFIX = ".refresh-wt-"
STAGING_PREFIX = ".staging-"
METADATA_NAME = "metadata.json"
REFRESH_LOCK_NAME = ".refresh.lock"
REFLINK_FILESYSTEMS = {"btrfs", "bcachefs", "xfs"}


def cargo_build_jobs(environ: Mapping[str, str] | None = None) -> str:
    """Return the bounded Cargo job count, preserving explicit caller overrides."""
    source = os.environ if environ is None else environ
    for key in ("CARGO_BUILD_JOBS", BUILD_JOBS_ENV):
        value = (source.get(key) or "").strip()
        if value:
            return value
    return str(DEFAULT_CARGO_BUILD_JOBS)


def resolve_seed_paths(
    seed_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    seed_name: str | None = None,
) -> tuple[Path, Path, Path]:
    """Return (seed_dir, active target, active manifest) using documented precedence."""
    source = os.environ if environ is None else environ
    raw = str(seed_dir or "").strip()
    if raw:
        base = Path(raw).expanduser().resolve()
        target, manifest = seed_pair_in_dir(base)
        return base, target, manifest
    env_target = (source.get(SEED_TARGET_ENV) or "").strip()
    if env_target:
        target = Path(env_target).expanduser().resolve()
        base = target.parent
        if (base / SEED_CURRENT_NAME).exists():
            target, manifest = seed_pair_in_dir(base)
            return base, target, manifest
        return base, target, base / SEED_MANIFEST_NAME
    base = default_seed_dir(source, seed_name).expanduser().resolve()
    target, manifest = seed_pair_in_dir(base)
    return base, target, manifest


def build_command(
    packages: str | None = None, profile: str | None = None, cmd: str | None = None
) -> list[str]:
    """Build the cargo test --no-run command without touching RUSTFLAGS."""
    if cmd and cmd.strip():
        return shlex.split(cmd)
    command = ["cargo", "test", "--no-run", "--locked"]
    names = [name.strip() for name in (packages or "").split(",") if name.strip()]
    if names:
        for name in names:
            command.extend(["-p", name])
    else:
        command.append("--workspace")
    if profile and profile.strip():
        command.extend(["--profile", profile.strip()])
    return command


def git_output(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout.strip()


def read_manifest_base(manifest: Path) -> str | None:
    try:
        lines = manifest.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if not lines:
        return None
    for field in lines[0].split("\t"):
        if field.startswith("head="):
            value = field[len("head=") :]
            return value or None
    return None


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _overlaps(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root) or root.is_relative_to(path)


def validate_seed_destination(repo_root: Path, seed_dir: Path, target: Path) -> None:
    """Fail closed when a seed destination overlaps any registered git worktree."""
    roots = [
        Path(line[len("worktree ") :]).resolve()
        for line in git_output(repo_root, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    for candidate in (seed_dir.expanduser().resolve(), target.expanduser().resolve()):
        for root in roots:
            if _overlaps(candidate, root):
                raise RuntimeError(f"seed destination {candidate} overlaps worktree {root}")


def _existing_anchor(path: Path) -> Path:
    anchor = path
    while not anchor.exists() and anchor != anchor.parent:
        anchor = anchor.parent
    return anchor


def _mount_fs_type(anchor: Path) -> str | None:
    if sys.platform == "darwin":
        return "apfs"
    try:
        lines = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    anchor_str = str(anchor)
    best_mount = ""
    best_type = None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mount = parts[1].replace("\\040", " ")
        if anchor_str == mount or anchor_str.startswith(mount.rstrip("/") + "/"):
            if len(mount) >= len(best_mount):
                best_mount = mount
                best_type = parts[2]
    return best_type


def reflink_supported(path: Path) -> bool:
    """Read-only filesystem check; --status never creates temp probe files."""
    anchor = _existing_anchor(path)
    if not anchor.is_dir():
        return False
    return _mount_fs_type(anchor) in REFLINK_FILESYSTEMS


def _prune_generation(entry: Path) -> None:
    try:
        with open(entry / SEED_READER_LOCK_NAME, "a+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return
            _remove_path(entry)
    except OSError:
        return


def _cleanup_generations(seed_dir: Path, current_gen: Path) -> None:
    gens = seed_dir / SEED_GENERATIONS_DIR
    if not gens.is_dir():
        return
    for entry in gens.iterdir():
        try:
            if entry.resolve() != current_gen:
                _prune_generation(entry)
        except OSError:
            pass


def publish_generation(seed_dir: Path, staging: Path, gen_id: str) -> tuple[Path, Path]:
    """Rename staging into generations/<gen_id> and atomically flip current."""
    gens = seed_dir / SEED_GENERATIONS_DIR
    generation = gens / gen_id
    tmp_link = seed_dir / f".current-{gen_id}"
    with open(seed_dir / REFRESH_LOCK_NAME, "a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            gens.mkdir(parents=True, exist_ok=True)
            (staging / SEED_READER_LOCK_NAME).touch()
            os.rename(staging, generation)
            try:
                _remove_path(tmp_link)
                os.symlink(str(Path(SEED_GENERATIONS_DIR) / gen_id), tmp_link)
                os.replace(tmp_link, seed_dir / SEED_CURRENT_NAME)
            except BaseException:
                _remove_path(tmp_link)
                _remove_path(generation)
                raise
            current_gen = (seed_dir / SEED_CURRENT_NAME).resolve()
            _cleanup_generations(seed_dir, current_gen)
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    return generation / "target", generation / SEED_MANIFEST_NAME


def refresh_seed(
    repo_root: Path, base_sha: str, seed_dir: Path, args: argparse.Namespace
) -> tuple[Path, Path]:
    """Build base_sha in a temporary linked worktree and publish a generation."""
    token = secrets.token_hex(4)
    gen_id = f"{base_sha[:12]}-{token}"
    seed_dir.mkdir(parents=True, exist_ok=True)
    temp_wt = seed_dir / f"{WORKTREE_PREFIX}{token}"
    staging = seed_dir / f"{STAGING_PREFIX}{token}"
    staging_target = staging / "target"
    staging_manifest = staging / SEED_MANIFEST_NAME
    worktree_added = False
    try:
        add_cmd = [
            "git", "-C", str(repo_root), "worktree", "add", "--detach", str(temp_wt), base_sha
        ]
        proc = subprocess.run(add_cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {proc.stderr.strip()}")
        worktree_added = True
        staging.mkdir(parents=True, exist_ok=True)
        full_workspace = not (args.packages or "").strip() and not (
            args.cmd or ""
        ).strip()
        active_target, _ = seed_pair_in_dir(seed_dir)
        if full_workspace and active_target.is_dir() and not active_target.is_symlink():
            # Incremental CoW refresh is safe only for full workspace builds.
            copy_seed_tree(active_target, staging_target, allow_full_copy=False)
        command = build_command(args.packages, args.profile, args.cmd)
        env = os.environ.copy()
        env["CARGO_TARGET_DIR"] = str(staging_target)
        env["CARGO_BUILD_JOBS"] = cargo_build_jobs(env)
        proc = subprocess.run(
            command,
            cwd=temp_wt,
            env=env,
            check=False,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"build command failed with exit {proc.returncode}: {' '.join(command)}"
            )
        finalize = subprocess.run(
            [
                sys.executable,
                str(GIT_BLOB_MTIME),
                "--repo",
                str(temp_wt),
                "finalize-seed",
                "--manifest",
                str(staging_manifest),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if finalize.returncode != 0 or not staging_manifest.is_file():
            detail = (finalize.stderr or finalize.stdout).strip()
            raise RuntimeError(f"finalize-seed failed: {detail}")
        if not staging_target.is_dir():
            raise RuntimeError("build produced no target directory")
        metadata = {
            "base_sha": base_sha,
            "generation": gen_id,
            "full_workspace": full_workspace,
            "published_at": int(time.time()),
        }
        (staging / METADATA_NAME).write_text(
            json.dumps(metadata, indent=2), encoding="utf-8"
        )
        return publish_generation(seed_dir, staging, gen_id)
    finally:
        if worktree_added or temp_wt.exists():
            remove_cmd = [
                "git", "-C", str(repo_root), "worktree", "remove", "--force", str(temp_wt)
            ]
            subprocess.run(remove_cmd, capture_output=True, text=True, check=False)
            if temp_wt.exists():
                shutil.rmtree(temp_wt, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--seed-dir", default="",
        help=f"seed base dir (default: {SEED_TARGET_ENV} parent or cache dir)",
    )
    parser.add_argument(
        "--seed-name", default="",
        help="default seed directory name under the cache dir (default: cargo-ci-seed)",
    )
    parser.add_argument("--base", default="origin/main", help="base ref to build")
    parser.add_argument("--packages", default="", help="comma-separated cargo packages")
    parser.add_argument("--profile", default="", help="optional cargo --profile")
    parser.add_argument("--cmd", default="", help="override the cargo build command")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="resolve paths and base SHA without building or creating a worktree",
    )
    parser.add_argument(
        "--status", action="store_true",
        help="report active seed presence, manifest metadata and reflink support",
    )
    args = parser.parse_args(argv)
    start = time.monotonic()
    seed_dir, target, manifest = resolve_seed_paths(
        args.seed_dir, os.environ, (args.seed_name or "").strip() or None
    )
    if args.status:
        exists = target.is_dir() and not target.is_symlink()
        manifest_exists = manifest.is_file()
        manifest_mtime = (
            round(manifest.stat().st_mtime, 3) if manifest_exists else None
        )
        summary = {
            "seed_dir": str(seed_dir),
            "seed_target": str(target),
            "seed_manifest": str(manifest),
            "exists": exists,
            "manifest_exists": manifest_exists,
            "manifest_mtime": manifest_mtime,
            "manifest_base": read_manifest_base(manifest) if manifest_exists else None,
            "reflink_supported": reflink_supported(seed_dir),
            "elapsed_s": round(time.monotonic() - start, 3),
            "status": "present" if exists else "missing",
        }
        print(json.dumps(summary, indent=2))
        return 0
    try:
        repo_root = Path(
            git_output(Path.cwd(), "rev-parse", "--show-toplevel")
        ).resolve()
        base_sha = git_output(
            repo_root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{args.base}^{{commit}}",
        )
        validate_seed_destination(repo_root, seed_dir, target)
    except RuntimeError as exc:
        print(f"seed_refresh: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        summary = {
            "seed_target": str(target),
            "seed_manifest": str(manifest),
            "base_sha": base_sha,
            "elapsed_s": round(time.monotonic() - start, 3),
            "status": "dry_run",
        }
        print(json.dumps(summary, indent=2))
        return 0
    try:
        published_target, published_manifest = refresh_seed(
            repo_root, base_sha, seed_dir, args
        )
    except Exception as exc:
        print(f"seed_refresh: {exc}", file=sys.stderr)
        summary = {
            "seed_target": str(target),
            "seed_manifest": str(manifest),
            "base_sha": base_sha,
            "elapsed_s": round(time.monotonic() - start, 3),
            "status": "failed",
        }
        print(json.dumps(summary, indent=2))
        return 1
    summary = {
        "seed_target": str(published_target),
        "seed_manifest": str(published_manifest),
        "base_sha": base_sha,
        "elapsed_s": round(time.monotonic() - start, 3),
        "status": "ok",
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
