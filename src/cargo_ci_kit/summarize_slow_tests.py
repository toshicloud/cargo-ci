#!/usr/bin/env python3
"""Summarize slowest nextest cases from JUnit XML and warn on slow-test creep.

Reads nextest's JUnit XML report, writes a compact Top-N table + total CPU-seconds to
$GITHUB_STEP_SUMMARY (when set), and emits a GitHub Actions `::warning::` for any
non-allowlisted test exceeding `--warn-seconds` (default 20s). Always exits 0 so
missing JUnit never masks actual test failures.
"""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Default empty; supply project-specific heavy tests with --allowlist or --allowlist-file.
ALLOWLISTED_SLOW_TESTS: frozenset[str] = frozenset()


def parse_junit(path: Path) -> list[tuple[float, str, str]]:
    tree = ET.parse(path)
    root = tree.getroot()
    cases: list[tuple[float, str, str]] = []
    for tc in root.iter("testcase"):
        raw_time = tc.attrib.get("time")
        if raw_time is None:
            continue
        try:
            sec = float(raw_time)
        except ValueError:
            continue
        suite = tc.attrib.get("classname", "")
        name = tc.attrib.get("name", "")
        cases.append((sec, suite, name))
    cases.sort(key=lambda item: item[0], reverse=True)
    return cases


def summarize(
    junit_path: Path,
    *,
    top_n: int = 5,
    warn_seconds: float = 20.0,
    summary_path: Path | None = None,
    allowlisted: frozenset[str] | set[str] | None = None,
) -> tuple[list[tuple[float, str, str]], list[tuple[float, str, str]]]:
    skipped = ALLOWLISTED_SLOW_TESTS if allowlisted is None else allowlisted
    if not junit_path.is_file():
        print(f"summarize_slow_tests: no JUnit file at {junit_path}; skipping")
        return [], []
    try:
        cases = parse_junit(junit_path)
    except (OSError, ET.ParseError) as exc:
        print(f"summarize_slow_tests: failed to parse {junit_path}: {exc}", file=sys.stderr)
        return [], []

    total_cpu = sum(c[0] for c in cases)
    top = cases[:top_n]
    warnings = [c for c in cases if c[0] > warn_seconds and c[2] not in skipped]

    top_desc = ", ".join(f"{name}={sec:.1f}s" for sec, _suite, name in top)
    print(f"summarize_slow_tests: {len(cases)} tests, {total_cpu:.1f} CPU-s; top {len(top)}: {top_desc}")
    for sec, suite, name in warnings[:10]:
        print(
            f"::warning::Slow test creep ({sec:.1f}s > {warn_seconds:.0f}s): {suite} {name} "
            "(consider splitting or prioritizing in .config/nextest.toml)"
        )

    if summary_path is not None:
        lines = [
            f"### Nextest timing summary ({len(cases)} tests, {total_cpu:.1f} CPU-s)",
            "",
            "| Duration | Suite | Test |",
            "|---:|---|---|",
        ]
        for sec, suite, name in top:
            lines.append(f"| {sec:.2f}s | `{suite}` | `{name}` |")
        if warnings:
            lines.append("")
            lines.append(
                f"- **Slow test creep warnings (>{warn_seconds:.0f}s, non-allowlisted):** {len(warnings)}"
            )
        lines.append("")
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError:
            pass

    return top, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize slowest nextest tests from JUnit XML")
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--top", type=int, default=5)
    parser.add_argument("--warn-seconds", type=float, default=20.0)
    parser.add_argument("--allowlist", action="append", default=[], help="test name exempt from slow-test warnings, repeatable")
    parser.add_argument(
        "--allowlist-file",
        type=Path,
        default=None,
        help="file with one allowlisted test name per line",
    )
    args = parser.parse_args(argv)

    allowlisted = set(args.allowlist)
    if args.allowlist_file is not None:
        try:
            allowlisted.update(
                line.strip()
                for line in args.allowlist_file.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            )
        except OSError as exc:
            print(f"summarize_slow_tests: failed to read allowlist: {exc}", file=sys.stderr)
    raw_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    summary_path = Path(raw_summary) if raw_summary else None
    summarize(
        args.junit,
        top_n=args.top,
        warn_seconds=args.warn_seconds,
        summary_path=summary_path,
        allowlisted=allowlisted,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())