"""The root workspace's members and who depends on them, from cargo metadata or from the manifests alone."""

from __future__ import annotations

import fnmatch
import posixpath
import tomllib
from pathlib import Path
from typing import NamedTuple


def metadata_members(meta: dict, root: Path) -> dict[str, dict]:
    """Every workspace member by package id: its package name and folder, relative to the repo root."""
    ids = set(meta["workspace_members"])
    root = root.resolve()
    return {p["id"]: {"name": p["name"], "dir": Path(p["manifest_path"]).parent.resolve().relative_to(root)}
            for p in meta["packages"] if p["id"] in ids}


class Dependents(NamedTuple):
    """Reverse workspace edges: a member -> the members that depend on it, apart by what a change does through each.

    `normal` holds the [dependencies] and [build-dependencies] edges: the dependent is rebuilt, and so are its own
    dependents. `dev` holds the members that name it in [dev-dependencies] alone: their tests are rebuilt, and nothing
    past them, since Cargo compiles a package's dev-dependencies only for that package's own tests."""
    normal: dict[str, set[str]]
    dev: dict[str, set[str]]


def _dependents(normal: dict[str, set[str]], dev: dict[str, set[str]]) -> Dependents:
    """An edge of both kinds is a normal one."""
    return Dependents(normal, {pid: dev[pid] - normal[pid] for pid in dev})


def reach(built, tested, dependents: Dependents) -> set[str]:
    """The members a change runs. `built` had a file change that their dependents compile, `tested` only their own
    tests: the members that build on `built`, plus one dev edge from any of those, plus `tested` themselves."""
    out = set(built)
    queue = list(out)
    while queue:
        for dependent in dependents.normal.get(queue.pop(), ()):
            if dependent not in out:
                out.add(dependent)
                queue.append(dependent)
    return out.union(tested, *(dependents.dev.get(pid, ()) for pid in out))


def is_reach_within(subset: set[str], universe: set[str], dependents: Dependents) -> bool:
    """Whether `subset` is what `reach` gives for some built members, cut to `universe`.

    A member of `subset` whose dependents in `universe` are missing from it can only be the end of a dev edge, so some
    built member of `subset` must have that edge. One that only its own `tests/` put there isn't told apart from a
    dropped dependent, and answers False."""
    built = set(subset)
    while dropped := {pid for pid in built
                      if not (dependents.normal.get(pid, set()) & universe <= built
                              and dependents.dev.get(pid, set()) & universe <= subset)}:
        built -= dropped
    return subset == reach(built, (), dependents) & universe


def is_leaf_test(path: str, member: dict, root: Path) -> bool:
    """Whether `path` is under the member's `tests/`, where no target its dependents compile lives.

    False, so the change propagates, when the manifest can't be read, when it puts the library or a binary under
    `tests/`, and when the package has a build script, which can read any file."""
    folder = member["dir"].as_posix()
    tests = f"{folder}/tests/"
    if not path.startswith(tests):
        return False
    try:
        doc = tomllib.loads((root / folder / "Cargo.toml").read_text(encoding="utf-8"))
        targets = [doc["package"], doc.get("lib", {}), *doc.get("bin", [])]
        if targets[0].get("build", False) is not False or (root / folder / "build.rs").exists():
            return False
        paths = [posixpath.normpath(posixpath.join(folder, target.get("path", "src"))) for target in targets[1:]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    return not any(target.startswith((tests, "/")) for target in paths)


def metadata_dependents(meta: dict, members: dict[str, dict], root: Path) -> Dependents:
    """Reverse workspace edges by package id. An edge whose kind cargo doesn't say is a normal one."""
    normal: dict[str, set[str]] = {pid: set() for pid in members}
    dev: dict[str, set[str]] = {pid: set() for pid in members}
    for node in meta["resolve"]["nodes"]:
        if node["id"] not in members:
            continue
        for dep in node["deps"]:
            if dep["pkg"] in members:
                kinds = dep.get("dep_kinds")
                only_dev = bool(kinds) and all(kind.get("kind") == "dev" for kind in kinds)
                (dev if only_dev else normal)[dep["pkg"]].add(node["id"])
    root = root.resolve()
    by_dir = {m["dir"]: pid for pid, m in members.items()}
    for pkg in meta.get("packages", ()):
        src = pkg.get("id")
        if src not in members:
            continue
        for dep in pkg.get("dependencies", ()):
            raw_path = dep.get("path")
            if not raw_path:
                continue
            try:
                rel = Path(raw_path).resolve().relative_to(root)
            except ValueError:
                continue
            dst = by_dir.get(rel)
            if dst and dst != src:
                (dev if dep.get("kind") == "dev" else normal)[dst].add(src)
    return _dependents(normal, dev)


def iter_dep_tables(doc: dict):
    """Yield (whether it is a dev table, the table) for every dependency table of a manifest, target ones included."""
    targets = doc.get("target")
    scopes = [doc, *(targets.values() if isinstance(targets, dict) else ())]
    for scope in scopes:
        if isinstance(scope, dict):
            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                tbl = scope.get(section)
                if isinstance(tbl, dict):
                    yield section == "dev-dependencies", tbl


def _is_excluded(rel: str, excludes: list[str]) -> bool:
    return any(
        rel == ex or rel.startswith(ex + "/") or fnmatch.fnmatchcase(rel, ex)
        for ex in excludes
    )


def workspace_graph(root: Path) -> tuple[dict[str, dict], Dependents]:
    """Pure-Python equivalent of `metadata_members` and `metadata_dependents` via `tomllib`.

    Reads only root and member `Cargo.toml` manifests (never invokes `cargo metadata` or `rustup`)
    so planning can resolve the workspace graph on plain runners without a Rust toolchain.
    Fails closed (raises `RuntimeError`) on any malformed manifest, missing member, missing
    workspace dependency, `[patch]` override, or mismatched package name.
    """
    ws_root = root.resolve()
    root_manifest = ws_root / "Cargo.toml"
    try:
        ws_doc = tomllib.loads(root_manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"cannot read root Cargo.toml: {exc}") from exc
    if "patch" in ws_doc:
        raise RuntimeError("root Cargo.toml defines [patch]; cargo metadata required")
    ws = ws_doc.get("workspace")
    if not isinstance(ws, dict):
        raise RuntimeError("root Cargo.toml missing [workspace]")
    raw_members = ws.get("members")
    if not isinstance(raw_members, list) or not raw_members or not all(isinstance(m, str) for m in raw_members):
        raise RuntimeError("root Cargo.toml has empty or invalid [workspace].members")
    raw_excludes = ws.get("exclude", [])
    if not isinstance(raw_excludes, list) or not all(isinstance(e, str) for e in raw_excludes):
        raise RuntimeError("root Cargo.toml has invalid [workspace].exclude")
    excludes = [e.rstrip("/") for e in raw_excludes]
    ws_deps = ws.get("dependencies", {})
    if not isinstance(ws_deps, dict):
        raise RuntimeError("root Cargo.toml has invalid [workspace.dependencies]")

    member_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for entry in raw_members:
        if any(ch in entry for ch in "*?["):
            matched = 0
            for candidate in sorted(ws_root.glob(entry)):
                if not candidate.is_dir() or not (candidate / "Cargo.toml").is_file():
                    continue
                resolved = candidate.resolve()
                try:
                    rel = resolved.relative_to(ws_root).as_posix()
                except ValueError as exc:
                    raise RuntimeError(f"workspace member {candidate} escapes root") from exc
                if _is_excluded(rel, excludes):
                    continue
                matched += 1
                if resolved not in seen_dirs:
                    seen_dirs.add(resolved)
                    member_dirs.append(resolved)
            if matched == 0:
                raise RuntimeError(f"workspace member glob {entry!r} matched no members")
        else:
            candidate = (ws_root / entry).resolve()
            try:
                candidate.relative_to(ws_root)
            except ValueError as exc:
                raise RuntimeError(f"workspace member {entry!r} escapes root") from exc
            # Cargo applies exclude to glob matches, not explicitly listed members under an excluded folder.
            if not (candidate / "Cargo.toml").is_file():
                raise RuntimeError(f"workspace member {entry!r} missing Cargo.toml")
            if candidate not in seen_dirs:
                seen_dirs.add(candidate)
                member_dirs.append(candidate)

    members: dict[str, dict] = {}
    by_dir: dict[Path, str] = {}
    manifests: list[tuple[str, Path, dict]] = []
    for mdir in member_dirs:
        mpath = mdir / "Cargo.toml"
        try:
            doc = tomllib.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(f"cannot read member manifest {mpath}: {exc}") from exc
        pkg = doc.get("package")
        name = pkg.get("name") if isinstance(pkg, dict) else None
        if not isinstance(name, str) or not name:
            raise RuntimeError(f"member manifest {mpath} missing [package].name")
        if name in members:
            raise RuntimeError(f"duplicate workspace package name {name!r}")
        rel_dir = mdir.relative_to(ws_root)
        members[name] = {"name": name, "dir": rel_dir}
        by_dir[rel_dir] = name
        manifests.append((name, mdir, doc))

    normal: dict[str, set[str]] = {name: set() for name in members}
    dev: dict[str, set[str]] = {name: set() for name in members}
    for src_name, mdir, doc in manifests:
        for is_dev, tbl in iter_dep_tables(doc):
            for dep_key, spec in tbl.items():
                if not isinstance(spec, dict):
                    continue
                target_dir: Path | None = None
                expected_name: str = dep_key
                if spec.get("workspace") is True:
                    if dep_key not in ws_deps:
                        raise RuntimeError(f"{src_name}: dependency {dep_key!r} uses workspace=true but is absent from [workspace.dependencies]")
                    ws_spec = ws_deps[dep_key]
                    if isinstance(ws_spec, dict) and "path" in ws_spec:
                        raw_path = ws_spec["path"]
                        if not isinstance(raw_path, str):
                            raise RuntimeError(f"[workspace.dependencies].{dep_key}.path is not a string")
                        target_dir = (ws_root / raw_path).resolve()
                        pkg_alias = ws_spec.get("package", dep_key)
                        if not isinstance(pkg_alias, str) or not pkg_alias:
                            raise RuntimeError(f"[workspace.dependencies].{dep_key}.package is invalid")
                        expected_name = pkg_alias
                elif "path" in spec:
                    raw_path = spec["path"]
                    if not isinstance(raw_path, str):
                        raise RuntimeError(f"{src_name}: dependency {dep_key}.path is not a string")
                    target_dir = (mdir / raw_path).resolve()
                    pkg_alias = spec.get("package", dep_key)
                    if not isinstance(pkg_alias, str) or not pkg_alias:
                        raise RuntimeError(f"{src_name}: dependency {dep_key}.package is invalid")
                    expected_name = pkg_alias
                if target_dir is None:
                    continue
                try:
                    rel_target = target_dir.relative_to(ws_root)
                except ValueError:
                    continue
                if rel_target not in by_dir:
                    raise RuntimeError(
                        f"{src_name}: in-workspace path dependency {dep_key!r} at {rel_target.as_posix()!r} is not listed in [workspace].members"
                    )
                dst_name = by_dir[rel_target]
                if dst_name != expected_name:
                    raise RuntimeError(
                        f"{src_name}: path dependency {dep_key!r} expects package {expected_name!r}, found {dst_name!r}"
                    )
                if dst_name != src_name:
                    (dev if is_dev else normal)[dst_name].add(src_name)
    return members, _dependents(normal, dev)


def owner(path: str, members: dict[str, dict]) -> str | None:
    """The innermost member whose folder contains the path."""
    best = None
    for pid, member in members.items():
        folder = str(member["dir"])
        if (path == folder or path.startswith(folder + "/")) and (
                best is None or len(folder) > len(str(members[best]["dir"]))):
            best = pid
    return best
