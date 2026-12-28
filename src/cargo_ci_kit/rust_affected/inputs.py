"""Configuration and path classification for affected-crate planning.

Configuration can be supplied inline through `AffectedConfig` or loaded from an
optional `affected.toml` (stdlib `tomllib`) at the repository root or via `--config`.
All keys are optional and default to generic Cargo workspace behaviour.
"""

from __future__ import annotations

import fnmatch
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_ROOT_INVALIDATORS = ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")


def _pattern_matches(path: str, pattern: str) -> bool:
    """Match exact path, directory prefix (ending in '/'), or shell glob."""
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(_pattern_matches(path, pattern) for pattern in patterns)


@dataclass(frozen=True)
class AffectedConfig:
    """Paths and small hooks that specialise affected-crate planning for a repository."""

    root_invalidators: tuple[str, ...] = DEFAULT_ROOT_INVALIDATORS
    rust_prefixes: tuple[str, ...] = ()
    non_rust_prefixes: tuple[str, ...] = ()
    non_rust_files: tuple[str, ...] = ()
    non_rust_schemas: tuple[str, ...] = ()
    fail_closed_paths: tuple[str, ...] = ()
    extra_owners: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    examples_path: str | None = None
    examples_fail_closed_files: tuple[str, ...] = ()
    workflow_file: str | None = None
    rust_jobs: frozenset[str] = frozenset()
    test_tools: tuple[str, ...] = ()
    lockfile: str = "Cargo.lock"

    def extra_owners_for(self, path: str) -> tuple[str, ...] | None:
        for key, crates in self.extra_owners.items():
            if _pattern_matches(path, key):
                return crates
        return None


def _string_tuple(table: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = table.get(key, ())
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"affected.toml: {key!r} must be a list of non-empty strings")
    return tuple(value)


def _normalise_examples(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or value.startswith("/") or ".." in value.split("/"):
        raise ValueError("affected.toml: 'examples_path' must be a relative directory path")
    path = value.strip()
    return path if path.endswith("/") else path + "/"


def _extra_owners(table: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    value = table.get("extra_owners", {})
    if not isinstance(value, dict):
        raise ValueError("affected.toml: 'extra_owners' must be a table of path -> crate list")
    owners: dict[str, tuple[str, ...]] = {}
    for key, crates in value.items():
        if not isinstance(key, str) or not key:
            raise ValueError("affected.toml: 'extra_owners' keys must be non-empty strings")
        if not isinstance(crates, list) or not crates or not all(isinstance(c, str) and c for c in crates):
            raise ValueError(f"affected.toml: extra_owners[{key!r}] must be a non-empty list of crate names")
        owners[key] = tuple(crates)
    return owners


def config_from_mapping(table: Mapping[str, Any]) -> AffectedConfig:
    """Validate an `affected.toml` mapping and build an `AffectedConfig`."""
    known = {
        "root_invalidators",
        "rust_prefixes",
        "non_rust_prefixes",
        "non_rust_files",
        "non_rust_schemas",
        "fail_closed_paths",
        "extra_owners",
        "examples_path",
        "examples_fail_closed_files",
        "workflow_file",
        "rust_jobs",
        "test_tools",
        "lockfile",
    }
    unknown = sorted(set(table) - known)
    if unknown:
        raise ValueError(f"affected.toml: unknown key(s): {', '.join(unknown)}")
    workflow_file = table.get("workflow_file")
    if workflow_file is not None and (not isinstance(workflow_file, str) or not workflow_file):
        raise ValueError("affected.toml: 'workflow_file' must be a non-empty string")
    lockfile = table.get("lockfile", "Cargo.lock")
    if not isinstance(lockfile, str) or not lockfile or lockfile.startswith("/"):
        raise ValueError("affected.toml: 'lockfile' must be a repo-relative path")
    rust_jobs = _string_tuple(table, "rust_jobs")
    return AffectedConfig(
        root_invalidators=_string_tuple(table, "root_invalidators")
        if "root_invalidators" in table
        else DEFAULT_ROOT_INVALIDATORS,
        rust_prefixes=_string_tuple(table, "rust_prefixes"),
        non_rust_prefixes=_string_tuple(table, "non_rust_prefixes"),
        non_rust_files=_string_tuple(table, "non_rust_files"),
        non_rust_schemas=_string_tuple(table, "non_rust_schemas"),
        fail_closed_paths=_string_tuple(table, "fail_closed_paths"),
        extra_owners=_extra_owners(table),
        examples_path=_normalise_examples(table.get("examples_path")),
        examples_fail_closed_files=_string_tuple(table, "examples_fail_closed_files"),
        workflow_file=workflow_file,
        rust_jobs=frozenset(rust_jobs),
        test_tools=_string_tuple(table, "test_tools"),
        lockfile=lockfile,
    )


def load_config(path: str | Path | None = None, root: str | Path | None = None) -> AffectedConfig:
    """Load an explicit config path, else `<root>/affected.toml` when present, else defaults."""
    if path is not None and str(path).strip():
        config_path = Path(str(path)).expanduser()
        if not config_path.is_file():
            raise ValueError(f"affected config not found: {config_path}")
    elif root is not None:
        candidate = Path(root) / "affected.toml"
        if not candidate.is_file():
            return AffectedConfig()
        config_path = candidate
    else:
        return AffectedConfig()
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read affected config {config_path}: {exc}") from exc
    try:
        table = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML in {config_path}: {exc}") from exc
    if not isinstance(table, dict):
        raise ValueError(f"invalid affected config {config_path}: root must be a table")
    return config_from_mapping(table)


def is_non_rust(path: str, config: AffectedConfig) -> bool:
    """Whether `path` is declared non-Rust and skipped before ownership checks."""
    return (
        matches_any(path, config.non_rust_prefixes)
        or matches_any(path, config.non_rust_files)
        or matches_any(path, config.non_rust_schemas)
    )


def is_root_invalidator(path: str, config: AffectedConfig) -> bool:
    return matches_any(path, config.root_invalidators)


def is_fail_closed(path: str, config: AffectedConfig) -> bool:
    return matches_any(path, config.fail_closed_paths)


def is_rust_path(path: str, config: AffectedConfig) -> bool:
    """Whether `path` is Rust-shaped even when no workspace member owns it."""
    return (
        path.endswith(".rs")
        or path.endswith("Cargo.toml")
        or matches_any(path, config.rust_prefixes)
    )


def job_by_line(text: str) -> list[str | None]:
    """The top-level `jobs:` key owning each line of a workflow file."""
    jobs: list[str | None] = []
    in_jobs = False
    job_indent: int | None = None
    current: str | None = None
    for line in text.splitlines():
        job: str | None = None
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                if re.match(r"^jobs\s*:(?:\s|$)", line):
                    in_jobs = True
                    job_indent = None
                    current = None
                else:
                    in_jobs = False
                    current = None
            elif in_jobs:
                if job_indent is None:
                    job_indent = indent
                match = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*:(?:\s|$)", line)
                if indent == job_indent and match:
                    current = match.group(1)
                elif indent == job_indent and ":" in stripped:
                    current = None
                job = current
        jobs.append(job)
    return jobs


def job_at(jobs: list[str | None], line_number: int) -> str | None:
    """The `jobs:` key owning a 1-based line number, or None outside `jobs:`."""
    if 1 <= line_number <= len(jobs):
        return jobs[line_number - 1]
    return None


# Backwards-friendly aliases used by the library internals.
_job_by_line = job_by_line
_job_at = job_at
_is_non_rust = is_non_rust
