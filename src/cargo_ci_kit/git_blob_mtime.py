#!/usr/bin/env python3
"""Deterministic git-blob mtime stamping for immutable trusted-main Cargo seeds.

When a self-hosted runner starts a job from a read-only Copy-on-Write (CoW) seed of
trusted `main`'s `CARGO_TARGET_DIR` (e.g. Docker overlay2), a fresh git checkout gives
every tracked file `mtime = now`, which makes Cargo treat every workspace crate as dirty
even though only a handful of files changed on the PR.

This tool provides a fail-closed 3-step contract using exact Git blob SHA equality:
  1. `prepare-seed`: before building the trusted-`main` seed, stamp every clean tracked
     regular file to a fixed historical epoch (`T_BASE`). Refuses dirty trees.
  2. `finalize-seed --manifest <path>`: after building the seed, record `t_base`,
     `built_at` (`now + 1`), `rustc -vV` SHA-256, `HEAD`, and every tracked file's
     `(blob_sha, rel_path)` atomically into `<path>`.
  3. `apply --manifest <path>`: on a PR/merge_group job, verify header + `rustc -vV`
     match (fail-closed no-op on any mismatch or missing/malformed manifest). For each
     clean tracked file whose `blob_sha` matches the seed manifest exactly, stamp
     `mtime = T_BASE` so Cargo keeps untouched workspace crates and test binaries `Fresh`.
     For any modified, added, or dirty file, ensure `mtime > built_at + 1` (and bump its
     parent directory if needed) so Cargo always rebuilds changed crates even under
     container clock skew.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

MANIFEST_VERSION = "# v1"
DEFAULT_T_BASE = 1_700_000_000  # 2023-11-14T22:13:20Z
STALE_CHANGED_THRESHOLD = 50
ROOT_INVALIDATORS = (
    "Cargo.lock",
    "Cargo.toml",
    "rust-toolchain.toml",
)


def _emit_self_hosted_warning(msg: str) -> None:
    if os.environ.get("RUNNER_ENVIRONMENT") != "self-hosted":
        return
    print(f"::warning::{msg}", file=sys.stderr)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(f"- **Workspace seed drift warning:** {msg}\n")
        except OSError:
            pass


def _root_invalidator_for(rel: str, invalidators: tuple[str, ...] = ROOT_INVALIDATORS) -> str | None:
    for prefix in invalidators:
        if prefix.endswith("/"):
            if rel.startswith(prefix):
                return prefix
        elif rel == prefix:
            return prefix
    return None


def _git_output(repo: Path, args: list[str]) -> bytes:
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return proc.stdout


def _git_tracked_blobs(repo: Path) -> dict[str, str]:
    out = _git_output(repo, ["ls-files", "-s", "-z"])
    blobs: dict[str, str] = {}
    for entry in out.split(b"\0"):
        if not entry:
            continue
        meta, path_b = entry.split(b"\t", 1)
        mode, sha, _stage = meta.decode("ascii").split(" ", 2)
        if mode in ("120000", "160000"):
            # Skip symlinks and gitlinks/submodules.
            continue
        blobs[path_b.decode("utf-8", "surrogateescape")] = sha
    return blobs


def _git_dirty_paths(repo: Path) -> set[str]:
    dirty: set[str] = set()
    for args in (
        ["diff", "--name-only", "-z"],
        ["diff", "--cached", "--name-only", "-z"],
    ):
        out = _git_output(repo, args)
        for item in out.split(b"\0"):
            if item:
                dirty.add(item.decode("utf-8", "surrogateescape"))
    return dirty


def _rustc_vv_hash(repo: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["rustc", "-vV"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    if not proc.stdout:
        return None
    return hashlib.sha256(proc.stdout).hexdigest()


def prepare_seed(repo: Path, t_base: int = DEFAULT_T_BASE) -> int:
    t0 = time.monotonic()
    dirty = _git_dirty_paths(repo)
    if dirty:
        print(
            f"git_blob_mtime: refusing prepare-seed on dirty tree ({len(dirty)} dirty paths)",
            file=sys.stderr,
        )
        return 1
    blobs = _git_tracked_blobs(repo)
    base_ns = t_base * 1_000_000_000
    stamped = 0
    for rel in blobs:
        full = repo / rel
        if full.exists() and not full.is_symlink():
            os.utime(full, ns=(base_ns, base_ns))
            stamped += 1
    ms = (time.monotonic() - t0) * 1000.0
    print(f"git_blob_mtime: prepared seed ({stamped} files stamped to {t_base} in {ms:.0f}ms)")
    return 0


def finalize_seed(repo: Path, manifest: Path, t_base: int = DEFAULT_T_BASE) -> int:
    dirty = _git_dirty_paths(repo)
    if dirty:
        print(
            f"git_blob_mtime: refusing finalize-seed on dirty tree ({len(dirty)} dirty paths)",
            file=sys.stderr,
        )
        return 1
    rustc_hash = _rustc_vv_hash(repo)
    if not rustc_hash:
        print("git_blob_mtime: failed to read `rustc -vV`", file=sys.stderr)
        return 1
    head_sha = _git_output(repo, ["rev-parse", "HEAD"]).decode("ascii").strip()
    blobs = _git_tracked_blobs(repo)
    built_at = int(time.time()) + 1
    if built_at <= t_base:
        print(
            f"git_blob_mtime: system clock ({built_at}) is not past t_base ({t_base})",
            file=sys.stderr,
        )
        return 1

    manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = manifest.with_name(f".{manifest.name}.tmp.{os.getpid()}")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(
            f"{MANIFEST_VERSION}\tt_base={t_base}\tbuilt_at={built_at}"
            f"\trustc_vv={rustc_hash}\thead={head_sha}\n"
        )
        for rel, sha in sorted(blobs.items()):
            fh.write(f"{sha}\t{rel}\n")
    os.replace(tmp_path, manifest)
    print(
        f"git_blob_mtime: wrote {manifest} ({len(blobs)} blobs, head={head_sha[:12]}, built_at={built_at})"
    )
    return 0


def _parse_manifest(manifest: Path) -> tuple[dict[str, str], dict[str, str]] | None:
    try:
        text = manifest.read_text(encoding="utf-8")
    except OSError:
        return None
    lines = text.splitlines()
    if not lines:
        return None
    parts = lines[0].split("\t")
    if parts[0] != MANIFEST_VERSION:
        return None
    header: dict[str, str] = {}
    for kv in parts[1:]:
        if "=" not in kv:
            return None
        k, v = kv.split("=", 1)
        header[k] = v
    if not all(k in header for k in ("t_base", "built_at", "rustc_vv")):
        return None
    seed_blobs: dict[str, str] = {}
    for line in lines[1:]:
        if "\t" not in line:
            return None
        sha, rel = line.split("\t", 1)
        if len(sha) not in (40, 64):
            return None
        seed_blobs[rel] = sha
    return header, seed_blobs


def apply_seed(
    repo: Path,
    manifest: Path,
    root_invalidators: tuple[str, ...] | None = None,
) -> int:
    """Apply deterministic seed mtimes. Always fail-closed (returns 0 without touching mtimes)."""
    invalidators = ROOT_INVALIDATORS if root_invalidators is None else root_invalidators
    t0 = time.monotonic()
    if not manifest.is_file():
        print(f"git_blob_mtime: no manifest at {manifest}; leaving checkout mtimes untouched")
        _emit_self_hosted_warning(f"Workspace seed manifest missing at {manifest}; refresh workspace seed")
        return 0
    parsed = _parse_manifest(manifest)
    if parsed is None:
        print(
            f"git_blob_mtime: invalid manifest at {manifest}; leaving checkout mtimes untouched",
            file=sys.stderr,
        )
        _emit_self_hosted_warning(f"Workspace seed manifest invalid at {manifest}; refresh workspace seed")
        return 0
    header, seed_blobs = parsed
    try:
        t_base = int(header["t_base"])
        built_at = int(header["built_at"])
    except ValueError:
        print("git_blob_mtime: malformed timestamps in manifest; skipping", file=sys.stderr)
        return 0
    if t_base <= 0 or built_at <= t_base:
        print("git_blob_mtime: invalid timestamp bounds in manifest; skipping", file=sys.stderr)
        return 0

    rustc_hash = _rustc_vv_hash(repo)
    if rustc_hash is None or rustc_hash != header["rustc_vv"]:
        print(
            "git_blob_mtime: rustc -vV differs from seed manifest; leaving checkout mtimes untouched"
        )
        _emit_self_hosted_warning("Workspace seed rustc -vV mismatch; refresh workspace seed")
        return 0

    try:
        cur_blobs = _git_tracked_blobs(repo)
        dirty = _git_dirty_paths(repo)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"git_blob_mtime: git index query failed ({exc}); skipping", file=sys.stderr)
        return 0

    base_ns = t_base * 1_000_000_000
    built_at_ns = (built_at + 1) * 1_000_000_000
    fresh_ns = max(int(time.time()), built_at + 2) * 1_000_000_000

    matched = 0
    changed = 0
    changed_roots: set[str] = set()
    bumped_dirs: set[Path] = set()
    for rel, sha in cur_blobs.items():
        full = repo / rel
        if not full.exists() or full.is_symlink():
            continue
        if rel not in dirty and seed_blobs.get(rel) == sha:
            os.utime(full, ns=(base_ns, base_ns))
            matched += 1
        else:
            changed += 1
            root_hit = _root_invalidator_for(rel, invalidators)
            if root_hit is not None:
                changed_roots.add(root_hit)
            st = full.stat()
            if st.st_mtime_ns <= built_at_ns:
                os.utime(full, ns=(fresh_ns, fresh_ns))
            parent = full.parent
            if parent not in bumped_dirs:
                bumped_dirs.add(parent)
                try:
                    if parent.stat().st_mtime_ns <= built_at_ns:
                        os.utime(parent, ns=(fresh_ns, fresh_ns))
                except OSError:
                    pass

    ms = (time.monotonic() - t0) * 1000.0
    head_short = header.get("head", "unknown")[:12]
    print(
        f"git_blob_mtime: applied seed {head_short} (matched={matched} changed={changed} in {ms:.0f}ms)"
    )
    if changed > STALE_CHANGED_THRESHOLD or changed_roots:
        roots_note = f", roots={','.join(sorted(changed_roots))}" if changed_roots else ""
        _emit_self_hosted_warning(
            f"Workspace seed {head_short} is stale (changed={changed}{roots_note}); refresh workspace seed"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Git-blob mtime helper for Cargo seeds")
    parser.add_argument("--repo", type=Path, default=Path("."), help="Git repository root")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare-seed", help="Stamp clean tracked files to T_BASE before seed build")
    p_prep.add_argument("--t-base", type=int, default=DEFAULT_T_BASE)

    p_fin = sub.add_parser("finalize-seed", help="Write seed-blobs.tsv after seed build")
    p_fin.add_argument("--manifest", type=Path, required=True)
    p_fin.add_argument("--t-base", type=int, default=DEFAULT_T_BASE)

    p_app = sub.add_parser("apply", help="Apply seed-blobs.tsv mtimes on a CI job checkout")
    p_app.add_argument("--manifest", type=Path, required=True)
    p_app.add_argument(
        "--root-invalidator",
        action="append",
        default=None,
        help="extra root-invalidator path or directory prefix (repeatable); extends the built-in defaults",
    )

    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    if args.cmd == "prepare-seed":
        return prepare_seed(repo, t_base=args.t_base)
    if args.cmd == "finalize-seed":
        return finalize_seed(repo, manifest=args.manifest, t_base=args.t_base)
    invalidators = (*ROOT_INVALIDATORS, *args.root_invalidator) if args.root_invalidator else None
    return apply_seed(repo, manifest=args.manifest, root_invalidators=invalidators)


if __name__ == "__main__":
    raise SystemExit(main())