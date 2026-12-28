import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci_kit import worker_context  # noqa: E402

TOOL = SRC / "cargo_ci_kit" / "worker_context.py"
BLOB_TOOL = SRC / "cargo_ci_kit" / "git_blob_mtime.py"

REAL_CP = shutil.which("cp") or "/bin/cp"


def run_git(cwd, *args):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )


class WorkerContextTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.main = Path(self._tmp.name) / "main"
        self.main.mkdir()
        self.cache_home = Path(self._tmp.name) / "cache"
        run_git(self.main, "init", "-b", "main")
        run_git(self.main, "config", "user.name", "Worker Context Test")
        run_git(self.main, "config", "user.email", "worker-context@example.invalid")
        (self.main / "README.md").write_text("hello\n", encoding="utf-8")
        (self.main / ".gitignore").write_text("target/\n", encoding="utf-8")
        run_git(self.main, "add", "README.md", ".gitignore")
        run_git(self.main, "commit", "-m", "initial")

    def add_worktree(self, name):
        wt = Path(self._tmp.name) / name
        run_git(self.main, "worktree", "add", "--detach", str(wt), "main")
        return wt

    def make_seed(self, name="seed", with_manifest=True):
        seed = Path(self._tmp.name) / name / "target"
        (seed / "debug").mkdir(parents=True)
        (seed / "debug" / "artifact.bin").write_text("seeded\n", encoding="utf-8")
        if with_manifest:
            (seed.parent / "seed-blobs.tsv").write_text("# v1\n", encoding="utf-8")
        return seed

    def make_fake_rustc(self, bin_dir):
        bin_dir.mkdir(parents=True, exist_ok=True)
        rustc = bin_dir / "rustc"
        rustc.write_text(
            "#!/usr/bin/env bash\necho 'rustc 1.99.1 (test)'\n", encoding="utf-8"
        )
        rustc.chmod(0o755)
        return rustc

    def make_fake_cp(self, bin_dir, log, mode="translate"):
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
        return bin_dir

    def make_fake_tools(self, log):
        tools_dir = Path(self._tmp.name) / "fake-tools"
        tools_dir.mkdir(exist_ok=True)
        shutil.copy2(TOOL, tools_dir / "worker_context.py")
        stub = tools_dir / "git_blob_mtime.py"
        stub.write_text(
            f"""#!{sys.executable}
import json, sys
with open({str(log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
print("git_blob_mtime: applied seed test")
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return tools_dir / "worker_context.py"

    def read_log(self, log):
        if not log.exists():
            return []
        return [line for line in log.read_text(encoding="utf-8").splitlines() if line]

    def staging_leftovers(self, wt):
        return [p.name for p in wt.iterdir() if p.name.startswith(".target-seed-")]

    def run_tool(self, worktree, *args, env_extra=None, tool=None):
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        for key in (
            "CARGO_SEED_TARGET_DIR",
            "CARGO_CI_BUILD_JOBS",
            "CARGO_CI_SEED_NAME",
            "CARGO_BUILD_JOBS",
            "CARGO_INCREMENTAL",
            "SCCACHE_DISABLE",
            "XDG_CACHE_HOME",
        ):
            env.pop(key, None)
        env["XDG_CACHE_HOME"] = str(self.cache_home)
        if env_extra:
            for key, value in env_extra.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        return subprocess.run(
            [sys.executable, str(tool or TOOL), *args],
            cwd=worktree,
            env=env,
            text=True,
            capture_output=True,
        )

    def test_clean_worktree_without_target_is_cold_and_switches(self):
        wt = self.add_worktree("cold")
        result = self.run_tool(wt, "--branch", "feature/cold", "--base", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["warm"], False)
        self.assertEqual(data["worktree"], str(wt.resolve()))
        self.assertEqual(data["CARGO_TARGET_DIR"], str((wt / "target").resolve()))
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "not_configured")
        self.assertEqual(data["env"], {"CARGO_BUILD_JOBS": "8"})
        self.assertEqual(
            run_git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/cold",
        )

    def test_clean_worktree_with_real_target_is_warm(self):
        wt = self.add_worktree("warm")
        (wt / "target").mkdir()
        result = self.run_tool(wt, "--branch", "feature/warm", "--base", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["warm"], True)
        self.assertEqual(
            run_git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "feature/warm",
        )
        self.assertEqual(
            data["env"],
            {"CARGO_BUILD_JOBS": "8", "CARGO_INCREMENTAL": "1", "SCCACHE_DISABLE": "1"},
        )

    def test_inspect_preserves_legacy_keys_and_bounds_cargo_jobs(self):
        wt = self.add_worktree("inspect")
        result = self.run_tool(wt, "--base", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        for key in (
            "worktree",
            "CARGO_TARGET_DIR",
            "warm",
            "index_repo",
            "baseline_repo",
            "base",
            "head",
        ):
            self.assertIn(key, data)
        self.assertIs(data["warm"], False)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "not_configured")
        self.assertEqual(data["env"], {"CARGO_BUILD_JOBS": "8"})

        via_jobs = json.loads(
            self.run_tool(
                wt, "--base", "main", env_extra={"CARGO_BUILD_JOBS": "3"}
            ).stdout
        )
        self.assertEqual(via_jobs["env"], {"CARGO_BUILD_JOBS": "3"})
        via_env = json.loads(
            self.run_tool(
                wt, "--base", "main", env_extra={"CARGO_CI_BUILD_JOBS": "5"}
            ).stdout
        )
        self.assertEqual(via_env["env"], {"CARGO_BUILD_JOBS": "5"})

    def test_worker_env_preserves_overrides(self):
        self.assertEqual(worker_context.cargo_build_jobs({}), "8")
        self.assertEqual(
            worker_context.cargo_build_jobs({"CARGO_CI_BUILD_JOBS": "5"}), "5"
        )
        self.assertEqual(
            worker_context.cargo_build_jobs(
                {"CARGO_CI_BUILD_JOBS": "5", "CARGO_BUILD_JOBS": "3"}
            ),
            "3",
        )
        self.assertEqual(
            worker_context.worker_env(False, False, {}),
            {"CARGO_BUILD_JOBS": "8"},
        )
        self.assertEqual(
            worker_context.worker_env(True, False, {}),
            {"CARGO_BUILD_JOBS": "8", "CARGO_INCREMENTAL": "1", "SCCACHE_DISABLE": "1"},
        )
        self.assertEqual(
            worker_context.worker_env(
                True,
                True,
                {
                    "CARGO_INCREMENTAL": "0",
                    "SCCACHE_DISABLE": "0",
                    "CARGO_BUILD_JOBS": "2",
                },
            ),
            {"CARGO_BUILD_JOBS": "2", "CARGO_INCREMENTAL": "0", "SCCACHE_DISABLE": "0"},
        )

    def test_seed_happy_path_reflink_and_blob_mtime_apply(self):
        wt = self.add_worktree("seed-happy")
        seed = self.make_seed()
        manifest = seed.parent / "seed-blobs.tsv"
        manifest.write_text("# v1\tseed\n", encoding="utf-8")
        bin_dir = Path(self._tmp.name) / "bin"
        cp_log = Path(self._tmp.name) / "cp.log"
        blob_log = Path(self._tmp.name) / "blob.log"
        self.make_fake_cp(bin_dir, cp_log)
        fake_tool = self.make_fake_tools(blob_log)
        result = self.run_tool(
            wt,
            "--branch",
            "feature/seeded",
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            tool=fake_tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], True)
        self.assertEqual(data["seed_status"], "seeded")
        self.assertIs(data["warm"], True)
        self.assertEqual(
            data["env"],
            {"CARGO_BUILD_JOBS": "8", "CARGO_INCREMENTAL": "1", "SCCACHE_DISABLE": "1"},
        )
        target = wt / "target"
        self.assertTrue(target.is_dir())
        self.assertFalse(target.is_symlink())
        self.assertEqual(
            (target / "debug" / "artifact.bin").read_text(encoding="utf-8"),
            "seeded\n",
        )
        if sys.platform != "darwin":
            cp_lines = self.read_log(cp_log)
            self.assertEqual(len(cp_lines), 1, cp_lines)
            self.assertIn("--reflink=always", cp_lines[0])
            cp_args = cp_lines[0].split()
            self.assertEqual(cp_args[-2], str(seed.resolve()))
            staged = Path(cp_args[-1])
            self.assertEqual(staged.name, "target")
            self.assertTrue(staged.parent.name.startswith(".target-seed-"))
            self.assertEqual(staged.parent.parent, wt.resolve())
        self.assertEqual(self.staging_leftovers(wt), [])
        blob_calls = [json.loads(line) for line in self.read_log(blob_log)]
        self.assertEqual(len(blob_calls), 1, blob_calls)
        self.assertEqual(
            blob_calls[0],
            [
                "--repo",
                str(wt.resolve()),
                "apply",
                "--manifest",
                str(manifest.resolve()),
            ],
        )

    def test_seed_env_var_and_empty_target_dir(self):
        wt = self.add_worktree("seed-env")
        (wt / "target").mkdir()
        seed = self.make_seed("env-seed")
        bin_dir = Path(self._tmp.name) / "bin"
        cp_log = Path(self._tmp.name) / "cp.log"
        blob_log = Path(self._tmp.name) / "blob.log"
        self.make_fake_cp(bin_dir, cp_log)
        fake_tool = self.make_fake_tools(blob_log)
        result = self.run_tool(
            wt,
            "--branch",
            "feature/env-seed",
            "--base",
            "main",
            env_extra={
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "CARGO_SEED_TARGET_DIR": str(seed),
            },
            tool=fake_tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], True)
        self.assertEqual(data["seed_status"], "seeded")
        self.assertEqual(
            (wt / "target" / "debug" / "artifact.bin").read_text(encoding="utf-8"),
            "seeded\n",
        )
        self.assertFalse((wt / "target" / "target").exists())
        self.assertEqual(self.staging_leftovers(wt), [])
        if sys.platform != "darwin":
            self.assertIn("--reflink=always", self.read_log(cp_log)[0])

    @unittest.skipIf(sys.platform == "darwin", "Linux cp --reflink=always subprocess harness; Darwin clonefile failure/fallback paths are unit-tested via mock")
    def test_reflink_unsupported_cleans_partial_target(self):
        wt = self.add_worktree("seed-fail")
        seed = self.make_seed("fail-seed")
        bin_dir = Path(self._tmp.name) / "bin"
        cp_log = Path(self._tmp.name) / "cp.log"
        blob_log = Path(self._tmp.name) / "blob.log"
        self.make_fake_cp(bin_dir, cp_log, mode="fail")
        fake_tool = self.make_fake_tools(blob_log)
        result = self.run_tool(
            wt,
            "--branch",
            "feature/noreflink",
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            tool=fake_tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "reflink_unsupported")
        self.assertIs(data["warm"], False)
        self.assertFalse((wt / "target").exists())
        self.assertEqual(data["env"], {"CARGO_BUILD_JOBS": "8"})
        self.assertEqual(self.read_log(blob_log), [])
        self.assertIn("--reflink=always", self.read_log(cp_log)[0])
        self.assertEqual(self.staging_leftovers(wt), [])

    @unittest.skipIf(sys.platform == "darwin", "Linux cp --reflink=always subprocess harness; Darwin clonefile failure/fallback paths are unit-tested via mock")
    def test_reflink_failure_preserves_existing_empty_target(self):
        wt = self.add_worktree("seed-preserve")
        (wt / "target").mkdir()
        seed = self.make_seed("preserve-seed")
        bin_dir = Path(self._tmp.name) / "bin"
        cp_log = Path(self._tmp.name) / "cp.log"
        blob_log = Path(self._tmp.name) / "blob.log"
        self.make_fake_cp(bin_dir, cp_log, mode="fail")
        fake_tool = self.make_fake_tools(blob_log)
        result = self.run_tool(
            wt,
            "--branch",
            "feature/preserve",
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            tool=fake_tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "reflink_unsupported")
        self.assertTrue((wt / "target").is_dir())
        self.assertEqual(list((wt / "target").iterdir()), [])
        self.assertEqual(self.staging_leftovers(wt), [])
        self.assertEqual(self.read_log(blob_log), [])

    @unittest.skipIf(sys.platform == "darwin", "Linux cp --reflink=always subprocess harness; Darwin clonefile failure/fallback paths are unit-tested via mock")
    def test_allow_full_copy_falls_back_after_reflink_failure(self):
        wt = self.add_worktree("seed-full")
        seed = self.make_seed("full-seed")
        bin_dir = Path(self._tmp.name) / "bin"
        cp_log = Path(self._tmp.name) / "cp.log"
        blob_log = Path(self._tmp.name) / "blob.log"
        self.make_fake_cp(bin_dir, cp_log, mode="reflink-fail")
        fake_tool = self.make_fake_tools(blob_log)
        result = self.run_tool(
            wt,
            "--branch",
            "feature/fullcopy",
            "--base",
            "main",
            "--seed-target",
            str(seed),
            "--allow-full-copy",
            env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            tool=fake_tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], True)
        self.assertEqual(data["seed_status"], "seeded")
        self.assertEqual(
            (wt / "target" / "debug" / "artifact.bin").read_text(encoding="utf-8"),
            "seeded\n",
        )
        cp_lines = self.read_log(cp_log)
        self.assertEqual(len(cp_lines), 2, cp_lines)
        self.assertIn("--reflink=always", cp_lines[0])
        self.assertNotIn("--reflink", cp_lines[1])
        self.assertEqual(len(self.read_log(blob_log)), 1)
        self.assertEqual(self.staging_leftovers(wt), [])

    def test_already_warm_nonempty_target_skips_seed(self):
        wt = self.add_worktree("seed-warm")
        (wt / "target").mkdir()
        (wt / "target" / "existing.bin").write_text("warm\n", encoding="utf-8")
        seed = self.make_seed("warm-seed")
        bin_dir = Path(self._tmp.name) / "bin"
        cp_log = Path(self._tmp.name) / "cp.log"
        blob_log = Path(self._tmp.name) / "blob.log"
        self.make_fake_cp(bin_dir, cp_log)
        fake_tool = self.make_fake_tools(blob_log)
        result = self.run_tool(
            wt,
            "--branch",
            "feature/already-warm",
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            tool=fake_tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "already_warm")
        self.assertIs(data["warm"], True)
        self.assertEqual(
            data["env"],
            {"CARGO_BUILD_JOBS": "8", "CARGO_INCREMENTAL": "1", "SCCACHE_DISABLE": "1"},
        )
        self.assertEqual(self.read_log(cp_log), [])
        self.assertEqual(self.read_log(blob_log), [])
        self.assertEqual(
            (wt / "target" / "existing.bin").read_text(encoding="utf-8"), "warm\n"
        )
        self.assertFalse((wt / "target" / "debug").exists())

    def test_seed_missing_reports_status(self):
        wt = self.add_worktree("seed-missing")
        missing = Path(self._tmp.name) / "absent" / "target"
        result = self.run_tool(
            wt, "--branch", "feature/missing", "--base", "main", "--seed-target", str(missing)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "seed_missing")
        self.assertIs(data["warm"], False)
        self.assertEqual(data["env"], {"CARGO_BUILD_JOBS": "8"})

    def test_seed_manifest_missing_skips_copy(self):
        wt = self.add_worktree("manifest-missing")
        seed = self.make_seed("missing-manifest-seed", with_manifest=False)
        bin_dir = Path(self._tmp.name) / "bin"
        cp_log = Path(self._tmp.name) / "cp.log"
        blob_log = Path(self._tmp.name) / "blob.log"
        self.make_fake_cp(bin_dir, cp_log)
        fake_tool = self.make_fake_tools(blob_log)
        result = self.run_tool(
            wt,
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            tool=fake_tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "seed_manifest_missing")
        self.assertFalse((wt / "target").exists())
        self.assertEqual(self.read_log(cp_log), [])
        self.assertEqual(self.staging_leftovers(wt), [])

    def test_real_git_blob_mtime_seed_happy_path_applies_mtimes(self):
        wt = self.add_worktree("real-seed")
        seed = self.make_seed("real-seed-src", with_manifest=False)
        manifest = seed.parent / "seed-blobs.tsv"
        bin_dir = Path(self._tmp.name) / "real-bin"
        cp_log = Path(self._tmp.name) / "real-cp.log"
        self.make_fake_cp(bin_dir, cp_log)
        self.make_fake_rustc(bin_dir)
        env_path = f"{bin_dir}:{os.environ['PATH']}"
        subprocess.run(
            [
                sys.executable,
                str(BLOB_TOOL),
                "--repo",
                str(self.main),
                "finalize-seed",
                "--manifest",
                str(manifest),
            ],
            env={**os.environ, "PATH": env_path},
            check=True,
            capture_output=True,
            text=True,
        )
        result = self.run_tool(
            wt,
            "--branch",
            "feature/real-seed",
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": env_path},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], True)
        self.assertEqual(data["seed_status"], "seeded")
        self.assertTrue((wt / "target").is_dir())
        self.assertEqual(
            (wt / "target" / "debug" / "artifact.bin").read_text(encoding="utf-8"),
            "seeded\n",
        )
        self.assertEqual(int((wt / "README.md").stat().st_mtime), 1_700_000_000)
        self.assertEqual(int((wt / ".gitignore").stat().st_mtime), 1_700_000_000)
        self.assertEqual(self.staging_leftovers(wt), [])

    def test_real_git_blob_mtime_invalid_manifest_rejects_seed(self):
        wt = self.add_worktree("real-invalid")
        (wt / "target").mkdir()
        seed = self.make_seed("real-invalid-seed", with_manifest=False)
        (seed.parent / "seed-blobs.tsv").write_text(
            "not a valid manifest\n", encoding="utf-8"
        )
        bin_dir = Path(self._tmp.name) / "invalid-bin"
        cp_log = Path(self._tmp.name) / "invalid-cp.log"
        self.make_fake_cp(bin_dir, cp_log)
        self.make_fake_rustc(bin_dir)
        result = self.run_tool(
            wt,
            "--branch",
            "feature/real-invalid",
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "mtime_apply_failed")
        self.assertTrue((wt / "target").is_dir())
        self.assertEqual(list((wt / "target").iterdir()), [])
        self.assertEqual(self.staging_leftovers(wt), [])
        if sys.platform != "darwin":
            self.assertEqual(len(self.read_log(cp_log)), 1)

    def test_real_git_blob_mtime_rustc_mismatch_rejects_seed(self):
        wt = self.add_worktree("real-mismatch")
        seed = self.make_seed("real-mismatch-seed", with_manifest=False)
        manifest = seed.parent / "seed-blobs.tsv"
        seed_bin = Path(self._tmp.name) / "seed-bin"
        cp_log = Path(self._tmp.name) / "mismatch-cp.log"
        self.make_fake_cp(seed_bin, cp_log)
        self.make_fake_rustc(seed_bin)
        subprocess.run(
            [
                sys.executable,
                str(BLOB_TOOL),
                "--repo",
                str(self.main),
                "finalize-seed",
                "--manifest",
                str(manifest),
            ],
            env={**os.environ, "PATH": f"{seed_bin}:{os.environ['PATH']}"},
            check=True,
            capture_output=True,
            text=True,
        )
        apply_bin = Path(self._tmp.name) / "apply-bin"
        self.make_fake_cp(apply_bin, cp_log)
        other_rustc = self.make_fake_rustc(apply_bin)
        other_rustc.write_text(
            "#!/usr/bin/env bash\necho 'rustc 1.99.2 (other)'\n", encoding="utf-8"
        )
        result = self.run_tool(
            wt,
            "--base",
            "main",
            "--seed-target",
            str(seed),
            env_extra={"PATH": f"{apply_bin}:{os.environ['PATH']}"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "mtime_apply_failed")
        self.assertFalse((wt / "target").exists())
        self.assertEqual(self.staging_leftovers(wt), [])

    def test_symlinked_target_is_rejected(self):
        wt = self.add_worktree("symlink")
        real = Path(self._tmp.name) / "real-target"
        real.mkdir()
        (wt / "target").symlink_to(real, target_is_directory=True)
        result = self.run_tool(wt, "--branch", "feature/symlink", "--base", "main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("target", result.stderr)

    def test_symlinked_target_is_rejected_when_seeding_inspect(self):
        wt = self.add_worktree("symlink-seed")
        real = Path(self._tmp.name) / "real-target"
        real.mkdir()
        (real / "keep.txt").write_text("keep\n", encoding="utf-8")
        (wt / "target").symlink_to(real, target_is_directory=True)
        seed = self.make_seed("symlink-seed-src")
        result = self.run_tool(wt, "--base", "main", "--seed-target", str(seed))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("target", result.stderr)
        self.assertTrue((wt / "target").is_symlink())
        self.assertEqual((real / "keep.txt").read_text(encoding="utf-8"), "keep\n")
        self.assertFalse((real / "debug").exists())

    def test_seed_target_equal_to_worktree_target_is_rejected(self):
        wt = self.add_worktree("seed-self")
        (wt / "target").mkdir()
        result = self.run_tool(
            wt, "--base", "main", "--seed-target", str(wt / "target")
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("differ", result.stderr)
        self.assertTrue((wt / "target").is_dir())

    def test_inspect_only_keeps_legacy_behavior_for_symlink_target(self):
        wt = self.add_worktree("inspect-symlink")
        real = Path(self._tmp.name) / "real-target"
        real.mkdir()
        (wt / "target").symlink_to(real, target_is_directory=True)
        result = self.run_tool(wt, "--base", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["warm"], False)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "not_configured")
        self.assertEqual(data["env"], {"CARGO_BUILD_JOBS": "8"})
        self.assertTrue((wt / "target").is_symlink())

    def test_file_target_is_rejected(self):
        wt = self.add_worktree("file-target")
        (wt / "target").write_text("not a directory\n", encoding="utf-8")
        result = self.run_tool(wt, "--branch", "feature/file", "--base", "main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("target", result.stderr)

    def test_dirty_worktree_is_rejected(self):
        wt = self.add_worktree("dirty")
        (wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        result = self.run_tool(wt, "--branch", "feature/dirty", "--base", "main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changes", result.stderr)

    def test_unintegrated_head_is_rejected(self):
        wt = self.add_worktree("unintegrated")
        run_git(wt, "commit", "--allow-empty", "-m", "unintegrated")
        result = self.run_tool(wt, "--branch", "feature/unintegrated", "--base", "main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("integrated", result.stderr)


if __name__ == "__main__":
    unittest.main()

def test_seed_name_defaults_and_environment_override(tmp_path):
    cache = tmp_path / "cache"
    assert worker_context.default_seed_target(
        {"XDG_CACHE_HOME": str(cache)}, "custom-seed"
    ) == cache / "custom-seed" / "target"
    assert worker_context.default_seed_target(
        {"XDG_CACHE_HOME": str(cache), "CARGO_CI_SEED_NAME": "env-seed"}
    ) == cache / "env-seed" / "target"
    assert worker_context.default_seed_target({"XDG_CACHE_HOME": str(cache)}) == (
        cache / worker_context.SEED_DIR_NAME / "target"
    )

