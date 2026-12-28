"""Plan the Rust workspace crates a change affects.

A changed file runs the workspace member whose folder contains it, plus every
member that builds on it through normal/build edges, plus every member with a
dev-dependency on any of those. A file under a member's `tests/` that nothing
else compiles runs that member alone. Changes to configured root invalidators
(default: `Cargo.toml`, `Cargo.lock`, `rust-toolchain.toml`), unowned Rust
paths, or configured fail-closed paths run every member. Files outside the Rust
tree leave `rust` false and the CI Rust job skipped.

Repository-specific paths live in `affected.toml` (see README) or `AffectedConfig`,
never in hardcoded defaults.

    cargo-ci-kit rust-affected --all
    cargo-ci-kit rust-affected --base <sha> [--head <sha>] [--diff-only]

Prints {"rust": bool, "scope": "all"|"some"|"none"|"undecided", "crates": [names]}.
`--ci` emits GitHub step outputs.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from . import examples as example_plan
from . import graph
from .inputs import (
    AffectedConfig,
    _job_at,
    _job_by_line,
    is_fail_closed,
    is_non_rust,
    is_root_invalidator,
    is_rust_path,
    load_config,
)
from .inputs import _is_non_rust as _is_non_rust

ROOT = Path.cwd()
CONFIG = AffectedConfig()
UNDECIDED = "undecided"
INCLUDE = re.compile(r'\binclude_(?:str|bytes)\s*!\s*[([{]\s*(?:r#*)?"([^"]+)"')
EMBED = re.compile(
    r'\binclude(_str|_bytes)?\s*!\s*[([{]\s*(?:(?:r#*)?"([^"]+)"|(?=[^\s"]))|\bpath\s*=\s*"([^"]+\.rs)"'
)


def _effective_config(config: AffectedConfig | None) -> AffectedConfig:
    return CONFIG if config is None else config


def _root(root: Path | None = None) -> Path:
    base = ROOT if root is None else root
    return base if isinstance(base, Path) else Path(base)


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=_root(),
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
    ).stdout


def _changed(base: str, head: str) -> list[str] | None:
    try:
        out = _git(
            "diff",
            "--no-renames",
            "--ignore-submodules=none",
            "--name-only",
            "-z",
            f"{base}...{head}",
        )
    except subprocess.CalledProcessError as error:
        print(f"rust-affected: cannot diff {base}...{head}: {error.stderr.strip()}", file=sys.stderr)
        return None
    return [path for path in out.split("\0") if path]


def _metadata(root: Path | None = None) -> dict:
    """Run `cargo metadata` once at the workspace root."""
    base = _root(root)
    out = subprocess.run(
        ["cargo", "metadata", "--format-version", "1"],
        cwd=base,
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode:
        raise SystemExit(f"rust-affected: cargo metadata failed: {out.stderr.strip()}")
    return json.loads(out.stdout)


def _members(meta: dict, root: Path | None = None) -> dict[str, dict]:
    return graph.metadata_members(meta, _root(root))


def _dependents(meta: dict, members: dict[str, dict], root: Path | None = None) -> graph.Dependents:
    return graph.metadata_dependents(meta, members, _root(root))


def _workspace_graph_py(root: Path | None = None) -> tuple[dict[str, dict], graph.Dependents]:
    return graph.workspace_graph(_root(root))


def _rust_sources(folders, root: Path | None = None):
    """Read current Rust sources under `folders`, computing the relative path once per directory."""
    base = _root(root)
    for folder in folders:
        start = base / folder
        if not start.is_dir():
            continue
        for here, dirs, files in os.walk(start):
            dirs[:] = sorted(d for d in dirs if d not in {"target", ".git"})
            rel = os.path.relpath(here, base).replace(os.sep, "/")
            for name in sorted(files):
                if name.endswith(".rs"):
                    with open(os.path.join(here, name), encoding="utf-8", errors="surrogateescape") as source:
                        yield posixpath.join(rel, name), source.read()


def _member_sources(members: dict[str, dict], root: Path | None = None):
    return _rust_sources((member["dir"] for member in members.values()), root)


def _sources(members: dict[str, dict], root: Path | None = None) -> dict[str, str]:
    return dict(_member_sources(members, root))


@lru_cache(maxsize=256)
def _include_literals(text: str) -> tuple[str, ...]:
    return tuple(INCLUDE.findall(text))


def _including_files(paths, sources):
    for rel, text in sources:
        if "include_" not in text:
            continue
        for literal in _include_literals(text):
            target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), literal))
            if target in paths:
                yield rel
                break


def _include_readers(paths, members: dict[str, dict], root: Path | None = None):
    """Members whose Rust sources include a changed file by literal path."""
    for rel in _including_files(paths, _member_sources(members, root)):
        yield graph.owner(rel, members)


@lru_cache(maxsize=256)
def _embed_literals(text: str) -> tuple[tuple[str, bool], ...]:
    """Each file a source compiles by name ("" for one it computes), and whether as Rust."""
    return tuple((data or module, not kind) for kind, data, module in EMBED.findall(text))


def _stays_in_tests(rel: str, text: str, owner, members, root: Path | None = None) -> bool:
    if owner is None or not graph.is_leaf_test(rel, members[owner], _root(root)):
        return False
    depth = posixpath.dirname(rel).count("/") - members[owner]["dir"].as_posix().count("/")
    return "env!" not in text and text.count("../") < depth


def _embeds(members: dict[str, dict], root: Path | None = None):
    """(source, file, folder) for files each member's sources compile by name."""
    for rel, text in _member_sources(members, root):
        if "include" not in text and "path" not in text:
            continue
        here = posixpath.dirname(rel)
        for literal, is_rust in _embed_literals(text):
            climbs = "../" in literal and "tests/" in literal
            owner = graph.owner(rel, members) if climbs or not literal else None
            tests = f"{members[owner]['dir'].as_posix()}/tests/" if owner is not None else None
            if not literal:
                yield rel, None, tests if _stays_in_tests(rel, text, owner, members, root) else ""
                continue
            targets = {posixpath.join(here, literal)}
            if is_rust:
                targets.add(posixpath.join(posixpath.splitext(rel)[0], literal))
                if tests is not None:
                    targets.add(tests + literal.partition("tests/")[2])
            for target in map(posixpath.normpath, targets):
                yield rel, target, posixpath.dirname(target) + "/" if is_rust else None


def _test_embedders(paths, members: dict[str, dict], root: Path | None = None):
    """Members reached by a change to test files embedded by name, and whether built outside tests/."""
    embeds = list(_embeds(members, root))
    followed, queue = set(paths), list(paths)
    while queue:
        path = queue.pop()
        for rel, target, folder in embeds:
            if rel in followed or not (path == target or folder is not None and path.startswith(folder)):
                continue
            followed.add(rel)
            owner = graph.owner(rel, members)
            leaf = owner is not None and graph.is_leaf_test(rel, members[owner], _root(root))
            yield owner, not leaf
            if leaf:
                queue.append(rel)


def _has_tree_include_reader(paths: set[str], root: Path | None = None) -> bool:
    """Whether any Rust source in the repository includes one of `paths` by literal path."""
    if not paths:
        return False
    base = _root(root)
    for here, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in {"target", ".git", "node_modules"})
        rel_dir = os.path.relpath(here, base).replace(os.sep, "/")
        for name in sorted(files):
            if not name.endswith(".rs"):
                continue
            rel = name if rel_dir == "." else posixpath.join(rel_dir, name)
            try:
                with open(os.path.join(here, name), encoding="utf-8", errors="surrogateescape") as fh:
                    text = fh.read()
            except OSError:
                continue
            if "include_" not in text:
                continue
            for literal in _include_literals(text):
                target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), literal))
                if target in paths:
                    return True
    return False


def _resolve_plan_args(first=None, second=None, *, base=None, head=None, paths=None):
    """(changed paths, base, head) for `plan`/`diff_plan`, in either calling shape."""
    if paths is not None:
        return list(paths), base, head or "HEAD"
    if isinstance(first, (list, tuple, set, frozenset)):
        if base is not None:
            return list(first), base, head or (second if isinstance(second, str) else "HEAD")
        return list(first), second if isinstance(second, str) else None, head or "HEAD"
    if first is None or isinstance(first, str):
        return None, base if base is not None else first, head or (second if isinstance(second, str) else "HEAD")
    raise TypeError(f"expected a base ref or a list of paths, got {type(first).__name__}")


def _workflow_touches_rust(base: str, head: str, config: AffectedConfig) -> bool:
    """Whether an edit to the configured workflow file touches Rust jobs or top-level config."""
    workflow = config.workflow_file
    if not workflow:
        return True
    try:
        old_text = _git("show", f"{base}:{workflow}")
        new_text = _git("show", f"{head}:{workflow}")
        diff = _git("diff", "--unified=0", "--no-color", f"{base}...{head}", "--", workflow)
    except subprocess.CalledProcessError:
        return True
    old_jobs = _job_by_line(old_text)
    new_jobs = _job_by_line(new_text)
    old_line = new_line = 0
    saw_hunk = saw_change = False
    try:
        for line in diff.splitlines():
            if line.startswith("@@"):
                match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
                if not match:
                    return True
                old_line, new_line = int(match.group(1)), int(match.group(2))
                saw_hunk = True
            elif line.startswith(("+++", "---", "diff ", "index ")):
                continue
            elif line.startswith("-"):
                saw_change = True
                job = _job_at(old_jobs, old_line)
                if job is None or job in config.rust_jobs:
                    return True
                old_line += 1
            elif line.startswith("+"):
                saw_change = True
                job = _job_at(new_jobs, new_line)
                if job is None or job in config.rust_jobs:
                    return True
                new_line += 1
            elif line.startswith("\\"):
                continue
            elif line.startswith(" "):
                old_line += 1
                new_line += 1
    except Exception:
        return True
    return not (saw_hunk and saw_change)


def _workflow_scope_all(changed: list[str], base, head, config: AffectedConfig) -> bool:
    workflow = config.workflow_file
    if not workflow or workflow not in changed:
        return False
    if base is None:
        return True
    return _workflow_touches_rust(base, head or "HEAD", config)


def _cargo_lock_scope_all(
    changed: list[str], base, head, config: AffectedConfig, root: Path | None = None
) -> tuple[bool, set[str]]:
    """Whether the lockfile forces scope `all`, or which workspace packages changed edges."""
    lockfile = config.lockfile
    if lockfile not in changed:
        return False, set()
    if base is None:
        return True, set()
    from ..cargo_lock_diff import inspect_lock_diff

    return inspect_lock_diff(_root(root), lockfile, base, head)


def diff_plan(
    first=None,
    second=None,
    *,
    base=None,
    head=None,
    paths=None,
    config: AffectedConfig | None = None,
    prepare_sources=None,
) -> dict:
    """Plan from the diff alone, without invoking `cargo metadata`.

    Returns scope `undecided` when only `cargo metadata` can decide which members own
    the changed paths. Calls `prepare_sources` when include-reader scanning needs a
    full source tree.
    """
    changed, base, head = _resolve_plan_args(first, second, base=base, head=head, paths=paths)
    cfg = _effective_config(config)
    if changed is None:
        changed = _changed(base, head)
    if changed is None:
        return {"rust": True, "scope": "all", "crates": []}
    if _workflow_scope_all(changed, base, head, cfg):
        return {"rust": True, "scope": "all", "crates": []}
    if cfg.workflow_file and cfg.workflow_file in changed:
        changed = [path for path in changed if path != cfg.workflow_file]
    lock_all, lock_ws = _cargo_lock_scope_all(changed, base, head, cfg)
    if lock_all:
        return {"rust": True, "scope": "all", "crates": []}
    if cfg.lockfile in changed:
        changed = [path for path in changed if path != cfg.lockfile]
    if any(is_root_invalidator(path, cfg) or is_fail_closed(path, cfg) for path in changed):
        return {"rust": True, "scope": "all", "crates": []}
    changed = [path for path in changed if not is_non_rust(path, cfg)]
    if lock_ws:
        return {"rust": True, "scope": UNDECIDED, "crates": []}
    if not changed:
        return {"rust": False, "scope": "none", "crates": []}
    if any(
        is_rust_path(path, cfg) or cfg.extra_owners_for(path) is not None
        for path in changed
    ):
        return {"rust": True, "scope": UNDECIDED, "crates": []}
    if prepare_sources is not None:
        prepare_sources()
    if _has_tree_include_reader(set(changed)):
        return {"rust": True, "scope": UNDECIDED, "crates": []}
    # A non-.rs file can still be a build input of a member (for example read by
    # build.rs via std::fs). Discover member folders from Cargo.toml manifests
    # without requiring a Rust toolchain; fail closed if discovery fails.
    try:
        members, _dependents = _workspace_graph_py()
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return {"rust": True, "scope": UNDECIDED, "crates": []}
    if any(graph.owner(path, members) is not None for path in changed):
        return {"rust": True, "scope": UNDECIDED, "crates": []}
    return {"rust": False, "scope": "none", "crates": []}


def plan(
    first=None,
    second=None,
    *,
    base=None,
    head=None,
    paths=None,
    pure_python: bool = False,
    config: AffectedConfig | None = None,
    root: Path | None = None,
) -> dict:
    """The affected-crate plan for a diff or explicit changed paths."""
    changed, base, head = _resolve_plan_args(first, second, base=base, head=head, paths=paths)
    return _plan(changed, base, head, pure_python, config=config, root=root)[0]


def _plan(
    changed: list[str] | None,
    base,
    head,
    pure_python: bool,
    config: AffectedConfig | None = None,
    root: Path | None = None,
) -> tuple[dict, set[str]]:
    cfg = _effective_config(config)
    ws_root = _root(root)
    everything: tuple[dict, set[str]] = {"rust": True, "scope": "all", "crates": []}, set()
    nothing: tuple[dict, set[str]] = {"rust": False, "scope": "none", "crates": []}, set()
    if changed is None:
        changed = _changed(base, head)
    if changed is None:
        return everything
    if _workflow_scope_all(changed, base, head, cfg):
        return everything
    if cfg.workflow_file and cfg.workflow_file in changed:
        changed = [path for path in changed if path != cfg.workflow_file]
    lock_all, lock_ws = _cargo_lock_scope_all(changed, base, head, cfg, ws_root)
    if lock_all:
        return everything
    if cfg.lockfile in changed:
        changed = [path for path in changed if path != cfg.lockfile]
    if any(
        is_root_invalidator(path, cfg) or is_fail_closed(path, cfg)
        for path in changed
    ):
        return everything
    changed = [path for path in changed if not is_non_rust(path, cfg)]
    if not changed and not lock_ws:
        return nothing
    if pure_python:
        members, dependents = _workspace_graph_py(ws_root)
    else:
        meta = _metadata(ws_root)
        members = _members(meta, ws_root)
        dependents = _dependents(meta, members, ws_root)
    touched: set[str] = set()
    tested: set[str] = set()
    test_paths: set[str] = set()
    if lock_ws:
        by_name = {member["name"]: pid for pid, member in members.items()}
        for pkg_name in lock_ws:
            pid = by_name.get(pkg_name)
            if pid is None:
                return everything
            touched.add(pid)
    include_targets: set[str] = set()
    for path in changed:
        if is_root_invalidator(path, cfg) or is_fail_closed(path, cfg):
            return everything
        if is_non_rust(path, cfg):
            continue
        owner = graph.owner(path, members)
        configured = cfg.extra_owners_for(path)
        if configured is not None:
            by_name = {member["name"]: pid for pid, member in members.items()}
            if any(name not in by_name for name in configured):
                return everything
            touched.update(by_name[name] for name in configured)
            if owner is not None:
                touched.add(owner)
            include_targets.add(path)
            continue
        if owner is not None and graph.is_leaf_test(path, members[owner], ws_root):
            tested.add(owner)
            test_paths.add(path)
        elif owner is not None:
            touched.add(owner)
            include_targets.add(path)
        elif is_rust_path(path, cfg):
            return everything
        else:
            include_targets.add(path)
    if include_targets:
        for reader in _include_readers(include_targets, members, ws_root):
            if reader is None:
                return everything
            touched.add(reader)
    if test_paths:
        for reader, is_built in _test_embedders(test_paths, members, ws_root):
            if reader is None:
                return everything
            (touched if is_built else tested).add(reader)
    if not touched and not tested:
        return nothing
    crates = sorted(members[pid]["name"] for pid in graph.reach(touched, tested, dependents))
    return {"rust": True, "scope": "some", "crates": crates}, {members[pid]["name"] for pid in touched}


def _example_inputs(config: AffectedConfig | None = None, root: Path | None = None) -> set[str]:
    cfg = _effective_config(config)
    if not cfg.examples_path:
        return set()
    return example_plan.example_inputs(_root(root), cfg.examples_path)


def _all_example_names(root: Path | None = None, config: AffectedConfig | None = None) -> list[str]:
    cfg = _effective_config(config)
    if not cfg.examples_path:
        return []
    return example_plan.all_example_names(_root(root), cfg.examples_path)


def _plan_examples(
    changed: list[str],
    crates: list[str],
    root: Path | None = None,
    *,
    within: list[str] | None = None,
    base: str | None = None,
    head: str | None = None,
    config: AffectedConfig | None = None,
) -> list[str]:
    cfg = _effective_config(config)
    if not cfg.examples_path:
        return []
    return example_plan.plan_examples(
        changed,
        crates,
        _root(root),
        examples_path=cfg.examples_path,
        within=within,
        base=base,
        head=head,
        fail_closed_files=cfg.examples_fail_closed_files,
    )


def _git_at(repo: str | Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout


def plan_waves(
    repo: str | Path,
    base: str,
    candidates: list[dict[str, str]],
    *,
    config: AffectedConfig | None = None,
) -> list[dict[str, object]]:
    """Group candidates into independent/train waves; global changes isolate alone.

    This is the generic planner landing_train uses; Phase B adapters can replace it
    with a repository-specific planner while keeping the same result shape.
    """
    cfg = _effective_config(config)
    ws_root = Path(repo).resolve()
    groups: list[tuple[list[str], set[str], set[str]]] = []
    isolated: list[dict[str, object]] = []
    for candidate in candidates:
        label = candidate["label"]
        sha = candidate["sha"]
        try:
            merge_base = _git_at(ws_root, "merge-base", base, sha).strip()
            if not merge_base:
                raise ValueError(f"{label}: no unique merge base")
            out = _git_at(
                ws_root,
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                f"{merge_base}...{sha}",
            )
            files = sorted(path for path in out.split("\0") if path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{label}: cannot read candidate diff: {exc}") from exc
        barriers = sorted(
            path
            for path in files
            if is_root_invalidator(path, cfg)
            or is_fail_closed(path, cfg)
            or path.endswith("Cargo.toml")
            or Path(path).name == "build.rs"
        )
        if barriers:
            isolated.append({"kind": "isolate", "branches": [label], "inputs": barriers})
            continue
        if not any(
            is_rust_path(path, cfg)
            or cfg.extra_owners_for(path) is not None
            or path.endswith(".lock")
            for path in files
        ):
            crates: set[str] = set()
        else:
            planned = plan(paths=files, pure_python=True, config=cfg, root=ws_root)
            if planned["scope"] == "all":
                isolated.append(
                    {"kind": "isolate", "branches": [label], "inputs": ["full Rust scope"]}
                )
                continue
            crates = set(planned["crates"]) if planned["scope"] == "some" else set()
        labels = [label]
        shared: set[str] = set()
        for group in groups.copy():
            names, closure, overlaps = group
            if crates & closure:
                groups.remove(group)
                labels.extend(names)
                shared.update(overlaps, crates & closure)
                crates.update(closure)
        groups.append((labels, crates, shared))
    order = {candidate["label"]: index for index, candidate in enumerate(candidates)}
    return [
        {
            "kind": "train" if shared else "independent",
            "branches": sorted(names, key=order.get),
            "overlap": sorted(shared),
        }
        for names, _, shared in groups
    ] + isolated


def _ci_plan(args) -> tuple[str, list[str], bool, list[str], bool]:
    cfg = _effective_config(config=None)
    changed: list[str] | None
    if args.all:
        scope, crates, touched, changed = "all", [], set(), None
    else:
        changed = _changed(args.base, args.head)
        if changed is None:
            scope, crates, touched = "all", [], set()
        else:
            result, touched = _plan(
                changed,
                args.base,
                args.head,
                getattr(args, "pure_python", False),
                config=cfg,
            )
            scope, crates = result["scope"], result["crates"]
    examples = False
    example_crates: list[str] = []
    if cfg.examples_path:
        if scope == "all" or changed is None:
            example_crates = example_plan.all_example_names_safe(_root(), cfg.examples_path)
            examples = True
        else:
            try:
                example_crates = _plan_examples(
                    changed,
                    sorted(touched),
                    base=args.base,
                    head=args.head,
                    config=cfg,
                )
                examples = bool(example_crates)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                print(f"Cannot resolve examples, running all example checks: {exc}", file=sys.stderr)
                example_crates = example_plan.all_example_names_safe(_root(), cfg.examples_path)
                examples = True
    test_tools = bool(cfg.test_tools) and (
        scope == "all" or not set(cfg.test_tools).isdisjoint(crates)
    )
    return scope, crates, examples, example_crates, test_tools


def _ci_outputs(args) -> None:
    try:
        scope, crates, examples, example_crates, test_tools = _ci_plan(args)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Cannot resolve affected crates, running the full workspace: {error}", file=sys.stderr)
        cfg = _effective_config(None)
        scope, crates, examples, example_crates, test_tools = (
            "all",
            [],
            bool(cfg.examples_path),
            example_plan.all_example_names_safe(_root(), cfg.examples_path),
            bool(cfg.test_tools),
        )
    print(f"scope={scope}")
    print(f"crates={json.dumps(crates)}")
    print(f"test_tools={json.dumps(test_tools)}")
    print(f"examples={json.dumps(examples)}")
    print(f"example_crates={json.dumps(example_crates, separators=(',', ':'))}")


def _expand_sparse_checkout() -> None:
    """Fetch the source tree only on a runner that opted in. Retry once, then fail."""
    for attempt in range(2):
        try:
            subprocess.run(
                ["git", "sparse-checkout", "disable"],
                cwd=_root(),
                check=True,
                timeout=30,
                stdout=sys.stderr,
            )
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt:
                raise
            print("::warning::Could not expand sparse checkout; retrying once", file=sys.stderr)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="The Rust crates a commit affects.")
    parser.add_argument("--all", action="store_true", help="every workspace member (a push to main)")
    parser.add_argument("--base", help="the commit a pull request's diff starts at")
    parser.add_argument("--head", default="HEAD", help="the commit the diff ends at (default HEAD)")
    parser.add_argument(
        "--diff-only",
        action="store_true",
        help=f"decide from the diff alone, with no cargo; scope {UNDECIDED} when cargo metadata must",
    )
    parser.add_argument(
        "--expand-sparse",
        action="store_true",
        help="allow --diff-only to disable sparse checkout before scanning Rust readers",
    )
    parser.add_argument(
        "--pure-python",
        "--no-cargo",
        dest="pure_python",
        action="store_true",
        help="resolve the workspace graph from Cargo.toml manifests without running cargo",
    )
    parser.add_argument("--ci", action="store_true", help="resolve the job's SCOPE and emit GitHub step outputs")
    parser.add_argument("--config", default="", help="path to affected.toml (default: <root>/affected.toml)")
    parser.add_argument("--root", default="", help="workspace root (default: current directory)")
    return parser


def _configure(args) -> None:
    global CONFIG, ROOT
    if args.root:
        ROOT = Path(args.root).expanduser().resolve()
    CONFIG = load_config((args.config or "").strip() or None, ROOT)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        _configure(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.ci:
        _ci_outputs(args)
        return 0
    if args.all:
        result = {"rust": True, "scope": "all", "crates": []}
    else:
        if not args.base:
            parser.error("--base is required unless --all is given")
        if args.diff_only:
            result = diff_plan(
                args.base,
                args.head,
                prepare_sources=_expand_sparse_checkout if args.expand_sparse else None,
            )
        else:
            result = plan(args.base, args.head, pure_python=args.pure_python)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
