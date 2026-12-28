"""Optional separate examples workspace planning.

Some repositories keep standalone example crates in their own Cargo workspace
(for example `examples/Cargo.toml`). They are not members of the root
workspace, so the root dependency graph cannot name them. Configure
`examples_path` in `affected.toml` and this module maps each example to the
root workspace crates its dependency graph actually compiles.
"""

from __future__ import annotations

import posixpath
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

from .graph import iter_dep_tables

DEFAULT_EXAMPLES_PATH: str | None = None


def _prefix(examples_path: str | None) -> str:
    value = DEFAULT_EXAMPLES_PATH if examples_path is None else examples_path
    if not value:
        raise ValueError("examples_path is not configured")
    value = str(value).strip()
    if value.startswith("/") or ".." in value.split("/"):
        raise ValueError(f"invalid examples_path: {value!r}")
    return value if value.endswith("/") else value + "/"


def example_inputs(root: Path, examples_path: str | None = None) -> set[str]:
    """Local packages the standalone examples workspace imports, dev dependencies included."""
    prefix = _prefix(examples_path)
    manifest = tomllib.loads((root / prefix / "Cargo.toml").read_text(encoding="utf-8"))
    names = {
        dep.get("package", name)
        for name, dep in manifest["workspace"]["dependencies"].items()
        if isinstance(dep, dict) and "path" in dep
    }
    if not names:
        raise ValueError("the examples workspace has no local dependencies")
    return names


def _discover_examples(
    root: Path, examples_path: str | None = None
) -> tuple[Path, Path, dict, dict[str, str], dict[str, tuple[str, dict]]]:
    """Read the examples workspace manifest and each member manifest; fail closed on bad structure."""
    prefix = _prefix(examples_path)
    ws_root = root.resolve()
    examples_dir = (ws_root / prefix).resolve()
    try:
        ws_doc = tomllib.loads((examples_dir / "Cargo.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"cannot read {prefix}Cargo.toml: {exc}") from exc
    ws = ws_doc.get("workspace")
    if not isinstance(ws, dict):
        raise RuntimeError(f"{prefix}Cargo.toml missing [workspace]")
    raw_members = ws.get("members")
    if not isinstance(raw_members, list) or not raw_members or not all(isinstance(m, str) and m for m in raw_members):
        raise RuntimeError(f"{prefix}Cargo.toml has empty or invalid [workspace].members")
    ws_deps = ws.get("dependencies", {})
    if not isinstance(ws_deps, dict):
        raise RuntimeError(f"{prefix}Cargo.toml has invalid [workspace.dependencies]")
    by_dir: dict[str, str] = {}
    by_pkg: dict[str, tuple[str, dict]] = {}
    for entry in raw_members:
        norm = posixpath.normpath(entry)
        if not norm or norm == "." or norm.startswith(("/", "../")) or any(ch in entry for ch in "*?["):
            raise RuntimeError(f"{prefix}Cargo.toml has unsupported member entry {entry!r}")
        manifest = examples_dir / norm / "Cargo.toml"
        try:
            doc = tomllib.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(f"cannot read example manifest {prefix}{norm}/Cargo.toml: {exc}") from exc
        pkg = doc.get("package")
        name = pkg.get("name") if isinstance(pkg, dict) else None
        if not isinstance(name, str) or not name:
            raise RuntimeError(f"{prefix}{norm}/Cargo.toml missing valid [package].name")
        if name in by_pkg or norm in by_dir:
            raise RuntimeError(f"duplicate example member {name!r} ({norm!r})")
        by_dir[norm] = name
        by_pkg[name] = (norm, doc)
    return ws_root, examples_dir, ws_deps, by_dir, by_pkg


class _Edge(NamedTuple):
    """One dependency of a package. `target` is its folder, None when outside this repository."""

    key: str
    dev: bool
    optional: bool
    default: bool
    features: tuple[str, ...]
    target: Path | None


def _typed(value, kind, context: str):
    if not isinstance(value, kind):
        raise RuntimeError(f"{context}: expected {kind.__name__}, found {value!r}")
    return value


def _names(value, context: str) -> tuple[str, ...]:
    return tuple(_typed(name, str, context) for name in _typed(value, list, context))


class _Packages:
    """The packages an example can link, by folder: each one's manifest and its edges, read once."""

    def __init__(self, ws_root: Path, examples_dir: Path, ws_deps: dict, example_dirs: dict[str, str]):
        self.ws_root, self.examples_dir, self.example_ws_deps = ws_root, examples_dir, ws_deps
        self.example_dirs = {examples_dir / rel for rel in example_dirs}
        self.root_ws_deps: dict | None = None
        self.manifests: dict[Path, tuple[str, dict]] = {}
        self.edges_by_dir: dict[Path, list[_Edge]] = {}

    def manifest(self, folder: Path) -> tuple[str, dict]:
        if folder not in self.manifests:
            try:
                doc = tomllib.loads((folder / "Cargo.toml").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"cannot read dependency manifest at {folder}: {exc}") from exc
            package = _typed(doc.get("package"), dict, f"{folder}: [package]")
            self.manifests[folder] = _typed(package.get("name"), str, f"{folder}: [package].name"), doc
        return self.manifests[folder]

    def _inherited(self, folder: Path) -> tuple[Path, dict]:
        """The workspace `folder` belongs to: its root and its [workspace.dependencies]."""
        if folder in self.example_dirs:
            return self.examples_dir, self.example_ws_deps
        if self.root_ws_deps is None:
            try:
                doc = tomllib.loads((self.ws_root / "Cargo.toml").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"cannot read root Cargo.toml: {exc}") from exc
            workspace = _typed(doc.get("workspace"), dict, "root Cargo.toml: [workspace]")
            self.root_ws_deps = _typed(workspace.get("dependencies", {}), dict, "root [workspace.dependencies]")
        return self.ws_root, self.root_ws_deps

    def edges(self, folder: Path) -> list[_Edge]:
        if folder not in self.edges_by_dir:
            name, doc = self.manifest(folder)
            self.edges_by_dir[folder] = [
                self._edge(folder, name, dev, key, spec)
                for dev, table in iter_dep_tables(doc)
                for key, spec in table.items()
            ]
        return self.edges_by_dir[folder]

    def _edge(self, folder: Path, name: str, dev: bool, key: str, spec) -> _Edge:
        context = f"{name}: dependency {key!r}"
        spec = {"version": spec} if isinstance(spec, str) else _typed(spec, dict, context)
        source, base = spec, folder
        features = _names(spec.get("features", []), context)
        default = spec.get("default-features")
        if spec.get("workspace") is True:
            base, ws_deps = self._inherited(folder)
            if key not in ws_deps:
                raise RuntimeError(f"{context} is not in its workspace's [workspace.dependencies]")
            source = ws_deps[key]
            source = {"version": source} if isinstance(source, str) else _typed(source, dict, context)
            features += _names(source.get("features", []), context)
            default = source.get("default-features") if default is None else default
        default = _typed(True if default is None else default, bool, context)
        optional = _typed(spec.get("optional", False), bool, context)
        target = None
        if "path" in source:
            target = (base / _typed(source["path"], str, context)).resolve()
            expected, actual = source.get("package", key), self.manifest(target)[0]
            if actual != expected:
                raise RuntimeError(f"{context}: expected package {expected!r}, found {actual!r}")
            if target.is_relative_to(self.examples_dir) and target not in self.example_dirs:
                raise RuntimeError(f"{context}: {target} is not an example member")
            if not target.is_relative_to(self.ws_root):
                target = None
        return _Edge(key, dev, optional, default, features, target)

    def _activated(self, folder: Path, wanted: set[str]) -> tuple[set[str], dict[str, set[str]]]:
        """The optional dependencies the features `wanted` turn on, and features asked of each dependency."""
        name, doc = self.manifest(folder)
        table = _typed(doc.get("features", {}), dict, f"{name}: [features]")
        keys = {edge.key for edge in self.edges(folder)}
        optional = {edge.key for edge in self.edges(folder) if edge.optional}
        on: set[str] = set()
        asked: dict[str, set[str]] = {}
        seen: set[str] = set()
        queue = list(wanted)
        while queue:
            feature = queue.pop()
            if feature in seen:
                continue
            seen.add(feature)
            if feature not in table:
                if feature in optional:  # an optional dependency is a feature of its own name
                    on.add(feature)
                elif feature != "default":
                    raise RuntimeError(f"{name}: unknown feature {feature!r}")
                continue
            for entry in _names(table[feature], f"{name}: feature {feature!r}"):
                dep, slash, forwarded = entry.partition("/")
                if entry.startswith("dep:"):
                    if entry[4:] not in optional:
                        raise RuntimeError(f"{name}: feature {feature!r} names no optional dependency: {entry!r}")
                    on.add(entry[4:])
                elif not slash:
                    queue.append(entry)
                elif dep.removesuffix("?") not in keys or not forwarded:
                    raise RuntimeError(f"{name}: feature {feature!r} names no dependency: {entry!r}")
                else:
                    asked.setdefault(dep.removesuffix("?"), set()).add(forwarded)
                    if not dep.endswith("?"):
                        on.add(dep)
                        if dep in table:
                            queue.append(dep)
        return on, asked

    def linked(self, example: Path) -> set[str]:
        """The root workspace packages a check of `example` compiles under the features it turns on."""
        wanted: dict[Path, set[str]] = {example: {"default"}}
        queue = [example]
        while queue:
            folder = queue.pop()
            on, asked = self._activated(folder, wanted[folder])
            for edge in self.edges(folder):
                if edge.target is None or (edge.dev and folder != example) or (edge.optional and edge.key not in on):
                    continue
                want = {*edge.features, *asked.get(edge.key, ()), *(["default"] if edge.default else [])}
                have = wanted.get(edge.target)
                if have is None or not want <= have:
                    wanted[edge.target] = want | (have or set())
                    queue.append(edge.target)
        return {self.manifest(folder)[0] for folder in wanted if folder not in self.example_dirs}


def _linked(
    discovered: tuple[Path, Path, dict, dict[str, str], dict[str, tuple[str, dict]]]
) -> dict[str, set[str]]:
    """Each example package -> the root workspace packages it compiles."""
    ws_root, examples_dir, ws_deps, by_dir, _ = discovered
    packages = _Packages(ws_root, examples_dir, ws_deps, by_dir)
    return {name: packages.linked(examples_dir / rel) for rel, name in by_dir.items()}


def example_links(root: Path, examples_path: str | None = None) -> dict[str, set[str]]:
    """Each example package -> the root workspace packages it compiles."""
    return _linked(_discover_examples(root, examples_path))


def crates_to_rerun(
    links: dict[str, set[str]], sides: list[tuple[set[str], set[str]]], rerun: set[str]
) -> dict[str, set[str]]:
    """The examples a merge group has to run again beyond those `rerun` already brings."""
    found: dict[str, set[str]] = {}
    for name, linked in links.items():
        if not linked.isdisjoint(rerun):
            continue
        for mine, others in sides:
            if not linked.isdisjoint(others) and (shared := linked & mine):
                found.setdefault(name, set()).update(shared)
    return found


def all_example_names(root: Path, examples_path: str | None = None) -> list[str]:
    return sorted(_discover_examples(root, examples_path)[4])


def all_example_names_safe(root: Path, examples_path: str | None = None) -> list[str]:
    try:
        return all_example_names(root, examples_path)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"Cannot enumerate example packages: {exc}", file=sys.stderr)
        return []


def _inspect_examples_lock(
    root: Path, base: str | None, head: str | None, examples_path: str | None
) -> tuple[bool, set[str]]:
    from ..cargo_lock_diff import inspect_lock_diff

    prefix = _prefix(examples_path)
    return inspect_lock_diff(root, prefix + "Cargo.lock", base, head)


def plan_examples(
    changed: list[str],
    crates: list[str],
    root: Path,
    *,
    examples_path: str | None = None,
    within: list[str] | None = None,
    base: str | None = None,
    head: str | None = None,
    fail_closed_files: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """Sorted example package names affected by changed paths or changed workspace crates.

    `crates` are the packages the change itself touches, not all reached packages: an
    example links a reached package only under the features it turns on.
    """
    prefix = _prefix(examples_path)
    discovered = _discover_examples(root, examples_path)
    _, _, _, by_dir, by_pkg = discovered
    all_names = sorted(by_pkg)
    fail_closed = {prefix + "Cargo.toml", prefix + "Cargo.lock", *fail_closed_files}
    selected: set[str] = set()
    extra_crates: set[str] = set()
    for path in changed:
        if path in fail_closed:
            return all_names
        if path == prefix + "Cargo.lock":
            is_global, touched_ws = _inspect_examples_lock(root, base, head, examples_path)
            if is_global:
                return all_names
            for pkg in touched_ws:
                if pkg in by_pkg:
                    selected.add(pkg)
                else:
                    extra_crates.add(pkg)
            continue
        if path.startswith(prefix):
            matched = [pkg for mdir, pkg in by_dir.items() if path.startswith(f"{prefix}{mdir}/")]
            if not matched:
                return all_names
            selected.update(matched)
    try:
        linked = _linked(discovered)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"Cannot resolve example dependencies, running all examples: {exc}", file=sys.stderr)
        return all_names
    touched = extra_crates.union(crates)
    for name, links in linked.items():
        if not links.isdisjoint(touched) and (within is None or not links.isdisjoint(within)):
            selected.add(name)
    return sorted(selected)
