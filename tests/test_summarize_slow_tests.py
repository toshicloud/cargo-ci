"""End-to-end tests for slow JUnit test summarization."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci_kit import summarize_slow_tests  # noqa: E402

JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="suite">
  <testcase classname="suite::core" name="fast" time="0.25" />
  <testcase classname="suite::core" name="slow_one" time="42.5" />
  <testcase classname="suite::core" name="allowed_slow" time="31.0" />
  <testcase classname="suite::core" name="no_time" />
</testsuite>
"""


def test_summarize_parses_junit_warns_and_writes_step_summary(tmp_path: Path):
    junit = tmp_path / "junit.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    summary = tmp_path / "summary.md"
    top, warnings = summarize_slow_tests.summarize(
        junit, top_n=2, warn_seconds=20.0, summary_path=summary, allowlisted={"allowed_slow"}
    )
    assert [(name, sec) for sec, _suite, name in top] == [("slow_one", 42.5), ("allowed_slow", 31.0)]
    assert [name for _sec, _suite, name in warnings] == ["slow_one"]
    text = summary.read_text(encoding="utf-8")
    assert "### Nextest timing summary (3 tests, 73.8 CPU-s)" in text
    assert "| 42.50s | `suite::core` | `slow_one` |" in text
    assert "Slow test creep warnings (>20s, non-allowlisted):** 1" in text


def test_summarize_is_always_exit_zero_for_missing_or_corrupt_junit(tmp_path: Path):
    assert summarize_slow_tests.main(["--junit", str(tmp_path / "missing.xml")]) == 0
    bad = tmp_path / "bad.xml"
    bad.write_text("<testsuite>", encoding="utf-8")
    assert summarize_slow_tests.main(["--junit", str(bad)]) == 0


def test_cli_allowlist_file_and_repeatable_flags(tmp_path: Path, capsys):
    junit = tmp_path / "junit.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    allowlist = tmp_path / "allow.txt"
    allowlist.write_text("# known\nallowed_slow\n", encoding="utf-8")
    assert summarize_slow_tests.main(
        ["--junit", str(junit), "--allowlist", "other", "--allowlist-file", str(allowlist)]
    ) == 0
    out = capsys.readouterr().out
    assert "::warning::Slow test creep (42.5s > 20s): suite::core slow_one" in out
    assert "::warning::Slow test creep (31.0s" not in out
    assert out.count("::warning::Slow test creep") == 1
