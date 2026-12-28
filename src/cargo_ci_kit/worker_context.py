#!/usr/bin/env python3
"""Prepare an explicitly assigned, already-landed worker checkout without discarding local work."""

import argparse
import ctypes
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

DEFAULT_CARGO_BUILD_JOBS = 8
GIT_BLOB_MTIME = Path(__file__).resolve().with_name("git_blob_mtime.py")
SEED_MANIFEST_NAME = "seed-blobs.tsv"
SEED_DIR_NAME = "cargo-ci-seed"
SEED_NAME_ENV = "CARGO_CI_SEED_NAME"
SEED_TARGET_ENV = "CARGO_SEED_TARGET_DIR"
BUILD_JOBS_ENV = "CARGO_CI_BUILD_JOBS"
SEED_CURRENT_NAME = "current"
SEED_GENERATIONS_DIR = "generations"
SEED_READER_LOCK_NAME = ".reader.lock"


class SeedError(RuntimeError):
    """Raised when a seed target cannot be used safely."""


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def cargo_build_jobs(environ: Mapping[str, str] | None = None) -> str:
    """Return the bounded Cargo job count, preserving explicit caller overrides."""
    source = os.environ if environ is None else environ
    for key in ("CARGO_BUILD_JOBS", BUILD_JOBS_ENV):
        value = (source.get(key) or "").strip()
        if value:
            return value
    return str(DEFAULT_CARGO_BUILD_JOBS)


def worker_env(
    seeded: bool,
    warm: bool,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Recommended Cargo env for the prepared checkout; incremental/scache only when warm."""
    source = os.environ if environ is None else environ
    env = {"CARGO_BUILD_JOBS": cargo_build_jobs(source)}
    if seeded or warm:
        for key, default in (("CARGO_INCREMENTAL", "1"), ("SCCACHE_DISABLE", "1")):
            env[key] = (source.get(key) or "").strip() or default
    return env


def default_seed_manifest(seed_target: Path) -> Path:
    """Return <base>/target paired with <base>/seed-blobs.tsv."""
    return seed_target.resolve().parent / SEED_MANIFEST_NAME


def default_seed_dir(
    environ: Mapping[str, str] | None = None, seed_name: str | None = None
) -> Path:
    """Portable default CoW seed base: ${XDG_CACHE_HOME:-~/.cache}/<seed-name>."""
    source = os.environ if environ is None else environ
    xdg = (source.get("XDG_CACHE_HOME") or "").strip()
    if xdg:
        base = Path(xdg).expanduser()
    else:
        home = (source.get("HOME") or "").strip()
        base = (Path(home).expanduser() if home else Path.home()) / ".cache"
    name = (seed_name or source.get(SEED_NAME_ENV) or SEED_DIR_NAME).strip() or SEED_DIR_NAME
    return base / name


def seed_pair_in_dir(seed_dir: Path) -> tuple[Path, Path]:
    """Resolve <seed_dir>/current once so target and manifest pin one generation."""
    current = seed_dir / SEED_CURRENT_NAME
    if current.exists():
        gen_dir = current.resolve()
        return gen_dir / "target", gen_dir / SEED_MANIFEST_NAME
    return seed_dir / "target", seed_dir / SEED_MANIFEST_NAME


def default_seed_paths(
    environ: Mapping[str, str] | None = None, seed_name: str | None = None
) -> tuple[Path, Path]:
    """Return the default (target, manifest) pair from one pinned resolution."""
    return seed_pair_in_dir(default_seed_dir(environ, seed_name))


def default_seed_target(
    environ: Mapping[str, str] | None = None, seed_name: str | None = None
) -> Path:
    """Return the default persistent seed target directory."""
    return default_seed_paths(environ, seed_name)[0]


def resolve_seed_source(
    seed_target: str | Path, seed_manifest: str | Path | None = None
) -> tuple[Path, Path]:
    """Resolve an explicit seed target, preferring <seed_dir>/current when present."""
    seed = Path(str(seed_target)).expanduser().resolve()
    manifest = Path(str(seed_manifest)).expanduser() if seed_manifest else None
    if manifest is None:
        current = seed.parent / SEED_CURRENT_NAME
        if seed.name == "target" and current.exists():
            gen_dir = current.resolve()
            return gen_dir / "target", gen_dir / SEED_MANIFEST_NAME
        manifest = default_seed_manifest(seed)
    return seed, manifest


def reflink_copy_commands(src: Path, dest: Path) -> list[list[str]]:
    """Linux CoW copy command; macOS uses libc clonefile() directly."""
    return [["cp", "-a", "--reflink=always", str(src), str(dest)]]


def full_copy_command(src: Path, dest: Path) -> list[str]:
    return ["cp", "-a", str(src), str(dest)]


def _remove_copy_dest(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _clonefile(src: Path, dest: Path) -> bool:
    """Call libc clonefile(src, dest, 0); non-zero (EXDEV/ENOTSUP) fails closed."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        clonefile = getattr(libc, "clonefile", None)
        if clonefile is None:
            return False
        clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        clonefile.restype = ctypes.c_int
        return clonefile(os.fsencode(str(src)), os.fsencode(str(dest)), 0) == 0
    except (OSError, AttributeError):
        return False


def copy_seed_tree(
    src: Path,
    dest: Path,
    allow_full_copy: bool = False,
    platform_name: str | None = None,
) -> bool:
    """CoW-copy a seed tree, falling back to a full copy only when explicitly allowed."""
    platform = sys.platform if platform_name is None else platform_name
    _remove_copy_dest(dest)
    if platform == "darwin":
        if _clonefile(src, dest):
            return True
        _remove_copy_dest(dest)
        if not allow_full_copy:
            return False
        proc = subprocess.run(
            full_copy_command(src, dest), capture_output=True, text=True, check=False
        )
        if proc.returncode == 0 and dest.exists():
            return True
        _remove_copy_dest(dest)
        return False
    commands = reflink_copy_commands(src, dest)
    if allow_full_copy:
        commands.append(full_copy_command(src, dest))
    for command in commands:
        _remove_copy_dest(dest)
        proc = subprocess.run(command, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and dest.exists():
            return True
        _remove_copy_dest(dest)
    return False


def _is_generation_target(seed: Path) -> bool:
    return seed.parent.parent.name == SEED_GENERATIONS_DIR


def _open_reader_lock(gen_dir: Path):
    lock_path = gen_dir / SEED_READER_LOCK_NAME
    if not lock_path.exists() and not (gen_dir / SEED_MANIFEST_NAME).is_file():
        return None
    try:
        handle = open(lock_path, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
    except OSError:
        handle.close()
        return None
    return handle


def _release_reader_lock(handle) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def seed_cargo_target(
    root: Path,
    target: Path,
    seed_target: str | Path | None,
    seed_manifest: str | Path | None = None,
    allow_full_copy: bool = False,
    platform_name: str | None = None,
) -> tuple[bool, str]:
    """CoW-seed an absent or empty target/ from a trusted seed target.

    Never symlinks or shares target/. Copies into a unique staging directory and
    publishes it only after git_blob_mtime confirms the seed mtimes were applied;
    any failure cleans the staging directory and leaves target/ untouched.
    """
    seed_raw = str(seed_target or "").strip()
    if not seed_raw:
        return False, "not_configured"
    target_abs = target if target.is_absolute() else (root / target)
    if target_abs.is_symlink():
        raise SeedError("target/ must be a real directory, not a symlink")
    if target_abs.exists() and not target_abs.is_dir():
        raise SeedError("target/ must be a real directory, not a file")
    seed, manifest = resolve_seed_source(seed_target, seed_manifest)
    if target_abs.is_dir() and any(target_abs.iterdir()):
        return False, "already_warm"
    if not seed.is_dir():
        return False, "seed_missing"
    if target_abs.resolve() == seed:
        raise SeedError("seed target must differ from the worktree target")
    if not manifest.is_file():
        return False, "seed_manifest_missing"

    reader_lock = None
    if _is_generation_target(seed):
        reader_lock = _open_reader_lock(seed.parent)
        if reader_lock is None:
            return False, "seed_missing" if not seed.is_dir() else "seed_manifest_missing"
        if not seed.is_dir():
            _release_reader_lock(reader_lock)
            return False, "seed_missing"
        if not manifest.is_file():
            _release_reader_lock(reader_lock)
            return False, "seed_manifest_missing"
    try:
        target_abs.parent.mkdir(parents=True, exist_ok=True)
        staging_parent = Path(
            tempfile.mkdtemp(prefix=".target-seed-", dir=target_abs.parent)
        )
        staged = staging_parent / "target"
        try:
            if not copy_seed_tree(
                seed,
                staged,
                allow_full_copy=allow_full_copy,
                platform_name=platform_name,
            ):
                return False, "reflink_unsupported"
            apply = subprocess.run(
                [
                    sys.executable,
                    str(GIT_BLOB_MTIME),
                    "--repo",
                    str(root),
                    "apply",
                    "--manifest",
                    str(manifest),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if (
                apply.returncode != 0
                or "git_blob_mtime: applied seed " not in apply.stdout
            ):
                return False, "mtime_apply_failed"
            if target_abs.is_dir():
                target_abs.rmdir()
            os.rename(staged, target_abs)
            return True, "seeded"
        finally:
            shutil.rmtree(staging_parent, ignore_errors=True)
    finally:
        _release_reader_lock(reader_lock)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", help="create a fresh branch here; without this, inspect only")
    parser.add_argument("--base", default="origin/main", help="already fetched landing ref")
    parser.add_argument(
        "--seed-target",
        default="",
        help=f"trusted CoW seed target/ directory (or {SEED_TARGET_ENV})",
    )
    parser.add_argument(
        "--seed-name",
        default="",
        help=f"default seed directory name under the cache dir (default {SEED_DIR_NAME!r}, or {SEED_NAME_ENV})",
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
        "--no-seed",
        action="store_true",
        help="disable automatic discovery of the default cache seed",
    )
    args = parser.parse_args(argv)
    root = Path(git("rev-parse", "--show-toplevel")).resolve()
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    main_root = common.parent
    base = git("rev-parse", "--verify", "--end-of-options", f"{args.base}^{{commit}}")
    target = root / "target"
    seed_target = (
        (args.seed_target or "").strip()
        or os.environ.get(SEED_TARGET_ENV, "").strip()
        or None
    )
    seed_manifest = args.seed_manifest or None
    if seed_target is None and not args.no_seed:
        candidate, candidate_manifest = default_seed_paths(
            os.environ, (args.seed_name or "").strip() or None
        )
        if candidate.is_dir() and candidate_manifest.is_file():
            seed_target = str(candidate)
            seed_manifest = seed_manifest or str(candidate_manifest)
    if args.branch:
        if root == main_root or not (root / ".git").is_file():
            parser.error("run inside an assigned linked worktree, not the main clone")
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            parser.error("target/ must be a real directory, not a symlink or file")
        if git("status", "--porcelain", "--untracked-files=normal"):
            parser.error("worktree has changes; finish or preserve them first")
        if subprocess.call(["git", "merge-base", "--is-ancestor", "HEAD", base]):
            parser.error("HEAD is not integrated into the requested base")
        subprocess.run(["git", "switch", "--no-overwrite-ignore", "--no-track", "-c", args.branch, base], check=True)
    elif seed_target and (target.is_symlink() or (target.exists() and not target.is_dir())):
        parser.error("target/ must be a real directory, not a symlink or file")
    try:
        seeded, seed_status = seed_cargo_target(
            root,
            target,
            seed_target,
            seed_manifest,
            args.allow_full_copy,
        )
    except SeedError as exc:
        parser.error(str(exc))
    warm = target.is_dir() and not target.is_symlink()
    env = worker_env(seeded, warm, os.environ)
    # Only use the main index for the identical tree. With new edits it is a baseline,
    # never evidence that a worker-local call site is absent.
    same = (git("rev-parse", "HEAD^{tree}") == git("-C", str(main_root), "rev-parse", "HEAD^{tree}")
            and not git("status", "--porcelain")
            and not git("-C", str(main_root), "status", "--porcelain", "--untracked-files=no"))
    print(json.dumps({"worktree": str(root), "CARGO_TARGET_DIR": str(target),
                      "warm": warm,
                      "index_repo": str(main_root if same else root), "baseline_repo": str(main_root),
                      "base": base, "head": git("rev-parse", "HEAD"),
                      "seeded": seeded, "seed_status": seed_status, "env": env}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
