#!/usr/bin/env python3
"""Integration tests for the landing_train module using real temp Git repos."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci_kit import landing_train, worker_context  # noqa: E402

TOOL = SRC / "cargo_ci_kit" / "landing_train.py"

REAL_CP = shutil.which("cp") or "/bin/cp"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _write(repo: Path, name: str, content: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _show(repo: Path, ref: str, name: str) -> str:
    return _git(repo, "show", f"{ref}:{name}").stdout


class LandingTrainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="landing-train-test-")
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "Landing Train Test")
        _git(self.repo, "config", "user.email", "landing-train-test@example.invalid")
        _write(self.repo, "base.txt", "base\n")
        _write(self.repo, "shared.txt", "base shared\n")
        _commit(self.repo, "base commit")

    def _branch_with_file(self, branch: str, name: str, content: str) -> None:
        _git(self.repo, "switch", "-c", branch, "main")
        _write(self.repo, name, content)
        _commit(self.repo, f"{branch} commit")
        _git(self.repo, "switch", "main")

    def _branch_editing_shared(self, branch: str, content: str) -> None:
        _git(self.repo, "switch", "-c", branch, "main")
        _write(self.repo, "shared.txt", content)
        _commit(self.repo, f"{branch} commit")
        _git(self.repo, "switch", "main")

    def _run_train(self, *extra: str) -> tuple[subprocess.CompletedProcess[str], dict]:
        cmd = [
            sys.executable,
            str(TOOL),
            "--repo",
            str(self.repo),
            "--base",
            "main",
            "--json",
            *extra,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        try:
            result = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail(f"stdout is not JSON (exit {proc.returncode}): {proc.stdout} {proc.stderr} ({exc})")
        return proc, result

    def _worktree_lines(self) -> list[str]:
        out = _git(self.repo, "worktree", "list", "--porcelain").stdout
        return [line for line in out.splitlines() if line.startswith("worktree ")]

    def _args(self, **overrides: object) -> argparse.Namespace:
        defaults: dict[str, object] = {
            "base": "main",
            "branches": [],
            "prs": [],
            "verify": False,
            "gate_cmd": [],
            "worktree_root": "",
            "train_branch": "",
            "repo": str(self.repo),
            "dry_run": False,
            "seed_target": "",
            "seed_manifest": "",
            "allow_full_copy": False,
            "verify_cmd": [],
            "affected_config": "",
        }
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def test_all_green_four_branch_batch_runs_gate_once(self) -> None:
        for index in range(1, 5):
            self._branch_with_file(f"b{index}", f"file{index}.txt", f"content {index}\n")
        proc, result = self._run_train(
            "--branches", "b1", "b2", "b3", "b4",
            "--gate-cmd", "test -f base.txt",
            "--train-branch", "train",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result["landed"], ["b1", "b2", "b3", "b4"])
        self.assertEqual(result["conflicted"], [])
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["gate_runs"], 1)
        for index in range(1, 5):
            self.assertEqual(_show(self.repo, "train", f"file{index}.txt"), f"content {index}\n")
        self.assertEqual(_git(self.repo, "rev-parse", "train").stdout.strip(), result["train_sha"])

    def test_textual_conflict_isolation(self) -> None:
        self._branch_editing_shared("b1", "branch one\n")
        self._branch_with_file("b2", "file2.txt", "two\n")
        self._branch_editing_shared("b3", "conflicting branch\n")
        self._branch_with_file("b4", "file4.txt", "four\n")
        proc, result = self._run_train(
            "--branches", "b1", "b2", "b3", "b4",
            "--gate-cmd", "test -f base.txt",
            "--train-branch", "train",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result["conflicted"], ["b3"])
        self.assertEqual(result["landed"], ["b1", "b2", "b4"])
        self.assertEqual(_show(self.repo, "train", "shared.txt"), "branch one\n")
        self.assertEqual(_show(self.repo, "train", "file2.txt"), "two\n")
        self.assertEqual(_show(self.repo, "train", "file4.txt"), "four\n")

    def test_global_input_isolated_before_any_gate(self) -> None:
        self._branch_with_file("global", "Cargo.lock", "# dependency update\n")
        self._branch_with_file("local", "notes.md", "notes\n")
        args = ["--branches", "global", "local", "--verify"]
        proc, plan = self._run_train(*args, "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(plan["waves"], [
            {"kind": "independent", "branches": ["local"], "overlap": []},
            {"kind": "isolate", "branches": ["global"], "inputs": ["Cargo.lock"]},
        ])
        proc, result = self._run_train(*args)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(result["gate_runs"], 0)
        self.assertEqual(result["train_sha"], "")

    def test_semantic_failure_bisection_isolates_bad_branch(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        self._branch_with_file("b2", "file2.txt", "two\n")
        self._branch_with_file("b3", "bad.txt", "BAD\n")
        self._branch_with_file("b4", "file4.txt", "four\n")
        gate = "if [ -f bad.txt ] && grep -q BAD bad.txt; then exit 1; fi"
        proc, result = self._run_train(
            "--branches", "b1", "b2", "b3", "b4",
            "--gate-cmd", gate,
            "--train-branch", "train",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result["failed"], ["b3"])
        self.assertEqual(sorted(result["landed"]), ["b1", "b2", "b4"])
        self.assertEqual(_show(self.repo, "train", "file1.txt"), "one\n")
        self.assertEqual(_show(self.repo, "train", "file4.txt"), "four\n")
        names = _git(self.repo, "ls-tree", "--name-only", "train").stdout.splitlines()
        self.assertNotIn("bad.txt", names)
        # The delivered train commit must itself pass the gate.
        train_wt = Path(self._tmp.name) / "verify-wt"
        try:
            _git(self.repo, "worktree", "add", "--detach", str(train_wt), "train")
            check = subprocess.run(gate, shell=True, cwd=str(train_wt), capture_output=True, text=True, check=False)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        finally:
            _git(self.repo, "worktree", "remove", "--force", str(train_wt))

    def test_cross_branch_interaction_is_not_landed(self) -> None:
        self._branch_with_file("b1", "a.txt", "A\n")
        self._branch_with_file("b2", "b.txt", "B\n")
        gate = "if [ -f a.txt ] && [ -f b.txt ]; then exit 1; fi"
        proc, result = self._run_train(
            "--branches", "b1", "b2",
            "--gate-cmd", gate,
            "--train-branch", "train",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        names = _git(self.repo, "ls-tree", "--name-only", "train").stdout.splitlines()
        self.assertFalse("a.txt" in names and "b.txt" in names, f"broken combined tree landed: {names}")
        self.assertEqual(len(result["landed"]), 1)
        self.assertEqual(len(result["failed"]), 1)

    def test_dry_run_and_cleanup_on_error(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        self._branch_with_file("b2", "bad.txt", "BAD\n")
        before = self._worktree_lines()
        proc, result = self._run_train(
            "--branches", "b1", "b2",
            "--gate-cmd", "test -f base.txt",
            "--train-branch", "train",
            "--dry-run",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["gate_runs"], 0)
        self.assertEqual(result["landed"], [])
        self.assertEqual(self._worktree_lines(), before)
        has_train = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "train"],
            cwd=str(self.repo), capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(has_train.returncode, 0)

        # A forced gate failure must still clean up the throwaway worktree.
        root = Path(self._tmp.name) / "wt-root"
        proc, result = self._run_train(
            "--branches", "b1", "b2",
            "--gate-cmd", "exit 3",
            "--train-branch", "train",
            "--worktree-root", str(root),
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(self._worktree_lines(), before)
        self.assertFalse((root / "worktree").exists())


    def test_worktree_root_sentinel_survives_and_owned_dir_cleaned(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        root = Path(self._tmp.name) / "wt-root"
        sentinel_dir = root / "worktree"
        sentinel_dir.mkdir(parents=True)
        sentinel = sentinel_dir / "sentinel.txt"
        sentinel.write_text("keep\n", encoding="utf-8")
        before = self._worktree_lines()
        proc, result = self._run_train(
            "--branches", "b1",
            "--gate-cmd", "test -f base.txt",
            "--train-branch", "train",
            "--worktree-root", str(root),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result["landed"], ["b1"])
        self.assertTrue(sentinel_dir.is_dir())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual([p.name for p in root.iterdir()], ["worktree"])
        self.assertEqual(self._worktree_lines(), before)

    def test_gate_modifying_tracked_file_fails(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        proc, result = self._run_train(
            "--branches", "b1",
            "--gate-cmd", "echo dirty >> base.txt",
            "--train-branch", "train",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result["landed"], [])
        self.assertIn("b1", result["failed"])
        self.assertTrue(
            any("gate modified tracked files" in d for d in result["details"]),
            str(result["details"]),
        )

    def test_pr_dry_run_nonmutating_and_fresh_fetch(self) -> None:
        self._branch_with_file("pr-a", "pr.txt", "A\n")
        self._branch_with_file("pr-b", "pr.txt", "B\n")
        sha_a = _git(self.repo, "rev-parse", "pr-a").stdout.strip()
        origin = Path(self._tmp.name) / "origin.git"
        init = subprocess.run(
            ["git", "init", "--bare", str(origin)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        _git(self.repo, "remote", "add", "origin", str(origin))
        _git(self.repo, "push", "origin", "main")
        _git(self.repo, "push", "origin", "pr-a:refs/pull/42/head")

        proc, result = self._run_train(
            "--prs", "42",
            "--gate-cmd", "true",
            "--dry-run",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(any(sha_a in d for d in result["details"]), str(result["details"]))
        has_ref = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "refs/remotes/origin/pr/42"],
            cwd=str(self.repo), capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(has_ref.returncode, 0)

        proc, result = self._run_train(
            "--prs", "42",
            "--gate-cmd", "test -f base.txt",
            "--train-branch", "train",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result["landed"], ["pr/42"])
        self.assertEqual(_show(self.repo, "train", "pr.txt"), "A\n")

        _git(self.repo, "push", "--force", "origin", "pr-b:refs/pull/42/head")
        proc, result = self._run_train(
            "--prs", "42",
            "--gate-cmd", "test -f base.txt",
            "--train-branch", "train",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result["landed"], ["pr/42"])
        self.assertEqual(_show(self.repo, "train", "pr.txt"), "B\n")


    def test_run_train_does_not_mutate_args_gate_cmd(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        root = Path(self._tmp.name) / "wt-root"
        args = self._args(
            branches=["b1"],
            verify=True,
            gate_cmd=["true"],
            worktree_root=str(root),
        )
        calls: list[list[str]] = []

        def fake_run_gates(
            wt: str, gate_cmds: list[str], env: dict[str, str], details: list[str]
        ) -> bool:
            calls.append(list(gate_cmds))
            return True

        with mock.patch.object(landing_train, "_run_gates", side_effect=fake_run_gates):
            result, code = landing_train.run_train(args)
        self.assertEqual(code, 0, result["details"])
        self.assertEqual(args.gate_cmd, ["true"])
        self.assertTrue(calls)
        self.assertEqual(calls[0], ["true", "cargo check --workspace"])

    def test_low_space_tmp_guard_refuses_cargo_or_mise(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        low_free = types.SimpleNamespace(free=1024**3)
        created: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def recording_mkdtemp(*args: object, **kwargs: object) -> str:
            path = real_mkdtemp(*args, **kwargs)
            created.append(Path(path))
            return path

        args = self._args(branches=["b1"], gate_cmd=["cargo check"])
        with (
            mock.patch.dict(os.environ, {"CARGO_CI_LANDING_ROOT": ""}),
            mock.patch.object(tempfile, "tempdir", "/tmp"),
            mock.patch.object(
                landing_train.shutil, "disk_usage", return_value=low_free
            ),
            mock.patch.object(
                landing_train.tempfile, "mkdtemp", side_effect=recording_mkdtemp
            ),
        ):
            result, code = landing_train.run_train(args)
        self.assertEqual(code, 1)
        self.assertEqual(result["gate_runs"], 0)
        self.assertEqual(result["landed"], [])
        self.assertTrue(
            any("--worktree-root" in d for d in result["details"]),
            str(result["details"]),
        )
        self.assertEqual(len(created), 1)
        self.assertTrue(landing_train._is_under_tmp(created[0]))
        self.assertFalse(created[0].exists())

    def test_low_space_tmp_allows_non_cargo_gate(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        low_free = types.SimpleNamespace(free=1024**3)
        created: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def recording_mkdtemp(*args: object, **kwargs: object) -> str:
            path = real_mkdtemp(*args, **kwargs)
            created.append(Path(path))
            return path

        args = self._args(branches=["b1"], gate_cmd=["true"])
        with (
            mock.patch.dict(os.environ, {"CARGO_CI_LANDING_ROOT": ""}),
            mock.patch.object(tempfile, "tempdir", "/tmp"),
            mock.patch.object(
                landing_train.shutil, "disk_usage", return_value=low_free
            ),
            mock.patch.object(
                landing_train.tempfile, "mkdtemp", side_effect=recording_mkdtemp
            ),
        ):
            result, code = landing_train.run_train(args)
        self.assertEqual(code, 0, result["details"])
        self.assertEqual(result["landed"], ["b1"])
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())

    def test_landing_root_env_bypasses_low_space_tmp_guard(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        root = Path(self._tmp.name) / "landing-root"
        low_free = types.SimpleNamespace(free=1024**3)
        created: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def recording_mkdtemp(*args: object, **kwargs: object) -> str:
            path = real_mkdtemp(*args, **kwargs)
            created.append(Path(path))
            return path

        calls: list[list[str]] = []

        def fake_run_gates(
            wt: str, gate_cmds: list[str], env: dict[str, str], details: list[str]
        ) -> bool:
            calls.append(list(gate_cmds))
            return True

        args = self._args(branches=["b1"], gate_cmd=["cargo check"])
        with (
            mock.patch.dict(os.environ, {"CARGO_CI_LANDING_ROOT": str(root)}),
            mock.patch.object(
                landing_train.shutil, "disk_usage", return_value=low_free
            ),
            mock.patch.object(
                landing_train.tempfile, "mkdtemp", side_effect=recording_mkdtemp
            ),
            mock.patch.object(landing_train, "_run_gates", side_effect=fake_run_gates),
        ):
            result, code = landing_train.run_train(args)
        self.assertEqual(code, 0, result["details"])
        self.assertEqual(result["landed"], ["b1"])
        self.assertEqual(calls[0], ["cargo check"])
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].resolve().parent, root.resolve())
        self.assertTrue(root.is_dir())
        self.assertEqual(list(root.iterdir()), [])

    def _write_fake_cp(self, bin_dir: Path, log: Path, mode: str) -> None:
        bin_dir.mkdir(parents=True, exist_ok=True)
        script = bin_dir / "cp"
        script.write_text(
            f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
with open({str(log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
mode = {mode!r}
reflink = any(a.startswith("--reflink") for a in args)
if mode == "fail" or (mode == "reflink-fail" and reflink):
    dest = args[-1]
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "partial.bin"), "w", encoding="utf-8") as fh:
        fh.write("partial\\n")
    sys.exit(2)
real_args = [a for a in args if not a.startswith("--reflink")]
os.execv({REAL_CP!r}, ["cp", *real_args])
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def _seed_fixtures(self, cp_mode: str = "translate", name: str = "seed"):
        seed = Path(self._tmp.name) / f"{name}-base" / "target"
        (seed / "debug").mkdir(parents=True, exist_ok=True)
        (seed / "debug" / "artifact.bin").write_text("seeded\n", encoding="utf-8")
        (seed.parent / "seed-blobs.tsv").write_text("# v1\n", encoding="utf-8")
        bin_dir = Path(self._tmp.name) / f"fake-bin-{name}"
        cp_log = Path(self._tmp.name) / f"cp-{name}.log"
        blob_log = Path(self._tmp.name) / f"blob-{name}.log"
        self._write_fake_cp(bin_dir, cp_log, cp_mode)
        stub = Path(self._tmp.name) / f"stub_git_blob_mtime_{name}.py"
        stub.write_text(
            f"""#!{sys.executable}
import json, sys
with open({str(blob_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
print("git_blob_mtime: applied seed test")
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return seed, bin_dir, cp_log, blob_log, stub

    @staticmethod
    def _log_lines(log: Path) -> list[str]:
        if not log.exists():
            return []
        return [line for line in log.read_text(encoding="utf-8").splitlines() if line]

    def test_bounded_cargo_env_defaults_and_overrides(self) -> None:
        with_rustflags = landing_train._bounded_cargo_env(
            {"RUSTFLAGS": "-C target-cpu=native"}
        )
        self.assertEqual(with_rustflags["CARGO_BUILD_JOBS"], "8")
        self.assertEqual(with_rustflags["NEXTEST_TEST_THREADS"], "8")
        self.assertEqual(with_rustflags["MOLD_THREADS"], "8")
        self.assertEqual(with_rustflags["RUSTFLAGS"], "-C target-cpu=native")
        clean = landing_train._bounded_cargo_env({})
        self.assertNotIn("RUSTFLAGS", clean)
        bounded = landing_train._bounded_cargo_env({"CARGO_CI_BUILD_JOBS": "5"})
        self.assertEqual(bounded["CARGO_BUILD_JOBS"], "5")
        self.assertEqual(bounded["NEXTEST_TEST_THREADS"], "5")
        self.assertEqual(bounded["MOLD_THREADS"], "5")
        override = landing_train._bounded_cargo_env(
            {
                "CARGO_BUILD_JOBS": "3",
                "NEXTEST_TEST_THREADS": "num-cpus",
                "MOLD_THREADS": "2",
            }
        )
        self.assertEqual(override["CARGO_BUILD_JOBS"], "3")
        self.assertEqual(override["NEXTEST_TEST_THREADS"], "num-cpus")
        self.assertEqual(override["MOLD_THREADS"], "2")

    def test_run_train_bounds_cargo_env_without_rustflags(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        captured: list[dict[str, str]] = []

        def fake_run_gates(
            wt: str, gate_cmds: list[str], env: dict[str, str], details: list[str]
        ) -> bool:
            captured.append(dict(env))
            return True

        with (
            mock.patch.dict(
                os.environ,
                {"CARGO_BUILD_JOBS": "", "CARGO_CI_BUILD_JOBS": ""},
            ),
            mock.patch.object(landing_train, "_run_gates", side_effect=fake_run_gates),
        ):
            os.environ.pop("RUSTFLAGS", None)
            result, code = landing_train.run_train(
                self._args(branches=["b1"], gate_cmd=["true"])
            )
        self.assertEqual(code, 0, result["details"])
        env = captured[0]
        self.assertEqual(env["CARGO_BUILD_JOBS"], "8")
        self.assertEqual(env["NEXTEST_TEST_THREADS"], "8")
        self.assertEqual(env["MOLD_THREADS"], "8")
        self.assertNotIn("RUSTFLAGS", env)

        with (
            mock.patch.dict(os.environ, {"CARGO_BUILD_JOBS": "3"}),
            mock.patch.object(landing_train, "_run_gates", side_effect=fake_run_gates),
        ):
            result, code = landing_train.run_train(
                self._args(branches=["b1"], gate_cmd=["true"])
            )
        self.assertEqual(code, 0, result["details"])
        self.assertEqual(captured[1]["CARGO_BUILD_JOBS"], "3")

    def test_run_train_seed_target_reflink_and_blob_mtime_apply(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        seed, bin_dir, cp_log, blob_log, stub = self._seed_fixtures()
        root = Path(self._tmp.name) / "wt-root"
        args = self._args(
            branches=["b1"],
            gate_cmd=["test -f base.txt"],
            train_branch="train",
            worktree_root=str(root),
            seed_target=str(seed),
        )
        with (
            mock.patch.dict(
                os.environ,
                {"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            ),
            mock.patch.object(worker_context, "GIT_BLOB_MTIME", stub),
        ):
            result, code = landing_train.run_train(args)
        self.assertEqual(code, 0, result["details"])
        self.assertIs(result["seeded"], True)
        self.assertEqual(result["seed_status"], "seeded")
        self.assertEqual(result["landed"], ["b1"])
        self.assertIn("seed target: seeded", result["details"])
        cp_lines: list[str] = []
        if sys.platform != "darwin":
            cp_lines = self._log_lines(cp_log)
            self.assertEqual(len(cp_lines), 1, cp_lines)
            self.assertIn("--reflink=always", cp_lines[0])
        blob_calls = [json.loads(line) for line in self._log_lines(blob_log)]
        self.assertEqual(len(blob_calls), 1, blob_calls)
        self.assertEqual(
            blob_calls[0],
            [
                "--repo",
                blob_calls[0][1],
                "apply",
                "--manifest",
                str((seed.parent / "seed-blobs.tsv").resolve()),
            ],
        )
        wt_path = Path(blob_calls[0][1])
        self.assertEqual(wt_path.name, "wt")
        if sys.platform != "darwin":
            cp_args = cp_lines[0].split()
            self.assertEqual(cp_args[-2], str(seed.resolve()))
            staged = Path(cp_args[-1])
            self.assertEqual(staged.name, "target")
            self.assertTrue(staged.parent.name.startswith(".target-seed-"))
            self.assertEqual(staged.parent.parent, wt_path.parent)

    @unittest.skipIf(sys.platform == "darwin", "Linux cp --reflink=always subprocess harness; Darwin clonefile failure/fallback paths are unit-tested via mock")
    def test_run_train_seed_env_var_and_reflink_unsupported_fallback(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        seed, bin_dir, cp_log, blob_log, stub = self._seed_fixtures()
        root = Path(self._tmp.name) / "wt-root-env"
        args = self._args(
            branches=["b1"],
            gate_cmd=["test -f base.txt"],
            train_branch="train",
            worktree_root=str(root),
        )
        with (
            mock.patch.dict(
                os.environ,
                {
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "CARGO_SEED_TARGET_DIR": str(seed),
                },
            ),
            mock.patch.object(worker_context, "GIT_BLOB_MTIME", stub),
        ):
            result, code = landing_train.run_train(args)
        self.assertEqual(code, 0, result["details"])
        self.assertIs(result["seeded"], True)
        self.assertEqual(result["seed_status"], "seeded")

        # Reflink failure with partial destination falls back to an unseeded train.
        self._branch_with_file("b2", "file2.txt", "two\n")
        seed2, bin_dir2, cp_log2, blob_log2, stub2 = self._seed_fixtures(
            "fail", name="fail"
        )
        root2 = Path(self._tmp.name) / "wt-root-fail"
        args2 = self._args(
            branches=["b2"],
            gate_cmd=["test -f base.txt"],
            train_branch="train",
            worktree_root=str(root2),
            seed_target=str(seed2),
        )
        with (
            mock.patch.dict(
                os.environ,
                {"PATH": f"{bin_dir2}:{os.environ['PATH']}"},
            ),
            mock.patch.object(worker_context, "GIT_BLOB_MTIME", stub2),
        ):
            result2, code2 = landing_train.run_train(args2)
        self.assertEqual(code2, 0, result2["details"])
        self.assertIs(result2["seeded"], False)
        self.assertEqual(result2["seed_status"], "reflink_unsupported")
        self.assertEqual(result2["landed"], ["b2"])
        self.assertIn("seed target: reflink_unsupported", result2["details"])
        self.assertIn("--reflink=always", self._log_lines(cp_log2)[0])
        self.assertEqual(self._log_lines(blob_log2), [])
        self.assertEqual(list(root.iterdir()), [])
        self.assertEqual(list(root2.iterdir()), [])
        self.assertIn("--reflink=always", self._log_lines(cp_log)[0])


    def test_verify_cmd_flag_overrides_default_verification(self) -> None:
        self._branch_with_file("b1", "file1.txt", "one\n")
        root = Path(self._tmp.name) / "wt-root-verify"
        args = self._args(
            branches=["b1"],
            verify=True,
            verify_cmd=["custom-check --strict"],
            worktree_root=str(root),
        )
        calls: list[list[str]] = []

        def fake_run_gates(
            wt: str, gate_cmds: list[str], env: dict[str, str], details: list[str]
        ) -> bool:
            calls.append(list(gate_cmds))
            return True

        with mock.patch.object(landing_train, "_run_gates", side_effect=fake_run_gates):
            result, code = landing_train.run_train(args)
        self.assertEqual(code, 0, result["details"])
        self.assertTrue(calls)
        self.assertEqual(calls[0], ["custom-check --strict"])
        self.assertEqual(result["landed"], ["b1"])


if __name__ == "__main__":
    unittest.main()
