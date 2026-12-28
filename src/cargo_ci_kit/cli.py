"""Unified command-line entry point for cargo-ci-kit."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence

from . import __version__

SUBCOMMANDS: dict[str, tuple[str, Callable[[list[str] | None], int]]] = {}


def _register() -> None:
    from . import (
        cache_prune,
        cargo_lock_diff,
        git_blob_mtime,
        landing_train,
        seed_refresh,
        summarize_slow_tests,
        worker_context,
    )
    from .rust_affected import cli as rust_affected_cli

    SUBCOMMANDS.update(
        {
            "blob-mtime": ("Stamp or apply deterministic git-blob mtimes for Cargo seeds", git_blob_mtime.main),
            "worker-context": ("Prepare an assigned worker checkout with a warm CoW target", worker_context.main),
            "seed-refresh": ("Atomically refresh a persistent CoW Cargo target seed", seed_refresh.main),
            "landing-train": ("Integrate candidate branches with gate bisection", landing_train.main),
            "cache-prune": ("Prune superseded GitHub Actions caches", cache_prune.main),
            "lock-diff": ("Hash and classify external Cargo.lock packages", cargo_lock_diff.main),
            "slow-tests": ("Summarize slowest JUnit tests and warn on creep", summarize_slow_tests.main),
            "rust-affected": ("Plan affected Rust workspace crates", rust_affected_cli.main),
        }
    )


def _usage(program: str) -> str:
    lines = [
        f"usage: {program} <command> [options]",
        "",
        "Commands:",
    ]
    width = max(len(name) for name in SUBCOMMANDS)
    for name, (help_text, _handler) in SUBCOMMANDS.items():
        lines.append(f"  {name.ljust(width)}  {help_text}")
    lines.extend(["", f"Run '{program} <command> --help' for command options."])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    _register()
    args = list(sys.argv[1:] if argv is None else argv)
    program = "cargo-ci-kit"
    if not args or args[0] in ("-h", "--help"):
        print(_usage(program))
        return 0
    if args[0] == "--version":
        print(__version__)
        return 0
    command, rest = args[0], args[1:]
    entry = SUBCOMMANDS.get(command)
    if entry is None:
        print(f"{program}: unknown command {command!r}", file=sys.stderr)
        print(_usage(program), file=sys.stderr)
        return 2
    return int(entry[1](rest))


if __name__ == "__main__":
    raise SystemExit(main())
