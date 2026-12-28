#!/usr/bin/env python3
"""External-package Cargo.lock hashing and diff classification. Standard library only.

Workspace-internal Cargo.lock changes (adding or removing dependency edges between already-locked
workspace crates) download nothing from crates.io/git and do not invalidate external crate graphs.
This module extracts the canonical external-package set from Cargo.lock so affected-crate
planning and registry cache keys stay stable across workspace-internal lockfile edits.

Every helper fails closed on missing files, git errors, malformed TOML, lockfile format bumps,
external package changes, or added/removed/version-changed workspace members.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

ExternalPkg = tuple[str, str, str, str, tuple[str, ...]]
WorkspaceMap = dict[tuple[str, str], tuple[str, ...]]

REGISTRY_KEY_VERSION = "v2-external-cargo-lock"


def parse_cargo_lock(text: str) -> tuple[int | None, tuple[ExternalPkg, ...], WorkspaceMap]:
    """Parse Cargo.lock into `(lock_version, sorted_external_pkgs, workspace_pkg_deps)`.

    Raises `ValueError` on malformed TOML or unexpected structure so callers fail closed.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid Cargo.lock TOML: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Cargo.lock root is not a table")

    version = data.get("version")
    if version is not None and not isinstance(version, int):
        raise ValueError(f"invalid Cargo.lock version: {version!r}")

    packages = data.get("package")
    if not isinstance(packages, list) or not packages:
        raise ValueError("Cargo.lock missing non-empty [[package]] list")

    externals: list[ExternalPkg] = []
    workspace: WorkspaceMap = {}

    for pkg in packages:
        if not isinstance(pkg, dict):
            raise ValueError("Cargo.lock [[package]] entry is not a table")
        name = pkg.get("name")
        pkg_ver = pkg.get("version")
        if not isinstance(name, str) or not name or not isinstance(pkg_ver, str) or not pkg_ver:
            raise ValueError(f"Cargo.lock package missing name/version: {pkg!r}")
        raw_deps = pkg.get("dependencies", [])
        if not isinstance(raw_deps, list) or not all(isinstance(d, str) for d in raw_deps):
            raise ValueError(f"Cargo.lock package {name} has invalid dependencies")
        deps = tuple(sorted(raw_deps))

        source = pkg.get("source")
        checksum = pkg.get("checksum")
        if source is not None or checksum is not None:
            if source is not None and not isinstance(source, str):
                raise ValueError(f"Cargo.lock package {name} has invalid source")
            if checksum is not None and not isinstance(checksum, str):
                raise ValueError(f"Cargo.lock package {name} has invalid checksum")
            externals.append((name, pkg_ver, source or "", checksum or "", deps))
        else:
            key = (name, pkg_ver)
            if key in workspace:
                raise ValueError(f"duplicate workspace package in Cargo.lock: {key!r}")
            workspace[key] = deps

    externals.sort()
    return version, tuple(externals), workspace


def external_registry_key(
    root: Path = Path("."), extra_locks: Sequence[str] = ()
) -> str | None:
    """Compute a SHA-256 key over external Cargo.lock packages, optional extra locks, and rust-toolchain.toml."""
    root_lock = root / "Cargo.lock"
    toolchain = root / "rust-toolchain.toml"
    try:
        root_text = root_lock.read_text(encoding="utf-8")
        tc_bytes = toolchain.read_bytes()
        root_ver, root_ext, _ = parse_cargo_lock(root_text)
    except (OSError, UnicodeDecodeError, ValueError):
        return None

    h = hashlib.sha256()
    h.update(f"{REGISTRY_KEY_VERSION}\n".encode("ascii"))
    root_payload = json.dumps([root_ver, root_ext], separators=(",", ":")).encode("utf-8")
    h.update(f"Cargo.lock:{len(root_payload)}\n".encode("ascii"))
    h.update(root_payload)

    for extra in extra_locks:
        extra_path = Path(extra)
        if not extra_path.is_absolute():
            extra_path = root / extra_path
        if not extra_path.is_file():
            continue
        try:
            ex_text = extra_path.read_text(encoding="utf-8")
            ex_ver, ex_ext, _ = parse_cargo_lock(ex_text)
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        ex_payload = json.dumps([ex_ver, ex_ext], separators=(",", ":")).encode("utf-8")
        rel_extra = extra_path.relative_to(root).as_posix() if extra_path.is_relative_to(root) else str(extra_path)
        h.update(f"\n{rel_extra}:{len(ex_payload)}\n".encode("ascii"))
        h.update(ex_payload)

    h.update(f"\nrust-toolchain.toml:{len(tc_bytes)}\n".encode("ascii"))
    h.update(tc_bytes)
    return h.hexdigest()


def _git_show_text(repo_root: Path, ref: str, rel_path: str) -> str | None:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{ref}:{rel_path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def inspect_lock_diff(
    repo_root: Path,
    lock_path: str,
    base: str | None,
    head: str | None = None,
) -> tuple[bool, set[str]]:
    """Classify a `base..head` lockfile diff as `(is_global_or_external, touched_workspace_pkg_names)`.

    Returns `(True, set())` (fail-closed global) whenever `base` is missing, either revision cannot
    be read or parsed, lockfile `version` changed, any external package changed, or any workspace
    package was added, removed, or changed version.

    Returns `(False, touched_ws)` only when every external package and workspace `(name, version)`
    set is identical and only workspace-internal `dependencies` lists changed.
    """
    if not base:
        return True, set()

    base_text = _git_show_text(repo_root, base, lock_path)
    if base_text is None:
        return True, set()

    if head is not None:
        head_text = _git_show_text(repo_root, head, lock_path)
    else:
        try:
            head_text = (repo_root / lock_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            head_text = None
    if head_text is None:
        return True, set()

    try:
        base_ver, base_ext, base_ws = parse_cargo_lock(base_text)
        head_ver, head_ext, head_ws = parse_cargo_lock(head_text)
    except ValueError:
        return True, set()

    if base_ver != head_ver or base_ext != head_ext:
        return True, set()
    if set(base_ws) != set(head_ws):
        return True, set()

    touched_ws = {name for (name, _ver), deps in head_ws.items() if base_ws[(name, _ver)] != deps}
    return False, touched_ws


def lock_is_workspace_only(
    repo_root: Path,
    lock_path: str,
    base: str | None,
    head: str | None = None,
) -> bool:
    """Return True iff `lock_path` changed only workspace-internal dependency edges."""
    is_global, _ = inspect_lock_diff(repo_root, lock_path, base, head)
    return not is_global


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lock-diff",
        description="Hash external Cargo.lock packages or classify a Cargo.lock diff.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="repository root")
    parser.add_argument("--lock", default="Cargo.lock", help="lockfile path relative to root")
    parser.add_argument("--base", help="base git ref for diff classification")
    parser.add_argument("--head", default=None, help="head git ref (default: working tree lockfile)")
    parser.add_argument(
        "--extra-lock",
        action="append",
        default=[],
        help="additional lockfile to include in the registry key (repeatable)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    if args.base:
        is_global, touched = inspect_lock_diff(root, args.lock, args.base, args.head)
        print(json.dumps({"global": is_global, "touched_workspace_packages": sorted(touched)}))
        return 0
    key = external_registry_key(root, args.extra_lock)
    if key is None:
        print(f"lock-diff: cannot compute registry key in {root}", file=sys.stderr)
        return 1
    print(key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())