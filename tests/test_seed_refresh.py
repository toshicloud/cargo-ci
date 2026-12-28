import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci_kit import seed_refresh, worker_context  # noqa: E402

TOOL = SRC / "cargo_ci_kit" / "seed_refresh.py"
WORKER_TOOL = SRC / "cargo_ci_kit" / "worker_context.py"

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


class SeedRefreshTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        run_git(self.repo, "init", "-b", "main")
        run_git(self.repo, "config", "user.name", "Seed Refresh Test")
        run_git(self.repo, "config", "user.email", "seed-refresh@example.invalid")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("target/\n", encoding="utf-8")
        run_git(self.repo, "add", "README.md", ".gitignore")
        run_git(self.repo, "commit", "-m", "initial")
        run_git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.base_sha = run_git(self.repo, "rev-parse", "main").stdout.strip()
        self.fake_bin = self.tmp / "fake-bin"
        self.fake_bin.mkdir()
        self.cargo_log = self.tmp / "cargo.log"
        self.cp_log = self.tmp / "cp.log"
        self.write_fake_rustc(ok=True)
        self.write_fake_cargo()
        self.write_fake_cp()

    def write_fake_rustc(self, ok=True):
        script = self.fake_bin / "rustc"
        if ok:
            body = f"#!{sys.executable}\nprint('rustc 1.99.1 (test)')\n"
        else:
            body = f"#!{sys.executable}\nimport sys\nsys.exit(1)\n"
        script.write_text(body, encoding="utf-8")
        script.chmod(0o755)

    def write_fake_cargo(self):
        script = self.fake_bin / "cargo"
        script.write_text(
            f"""#!{sys.executable}
import json, os, pathlib, sys
target = pathlib.Path(os.environ["CARGO_TARGET_DIR"])
record = {{
    "argv": sys.argv[1:],
    "target": str(target),
    "jobs": os.environ.get("CARGO_BUILD_JOBS"),
    "rustflags": os.environ.get("RUSTFLAGS"),
    "preexisting": (target / "debug" / "artifact.bin").exists(),
}}
with open({str(self.cargo_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")
if os.environ.get("FAKE_CARGO_FAIL") == "1":
    sys.exit(4)
(target / "debug").mkdir(parents=True, exist_ok=True)
(target / "debug" / "artifact.bin").write_text("built\\n", encoding="utf-8")
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def write_fake_cp(self):
        script = self.fake_bin / "cp"
        script.write_text(
            f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
with open({str(self.cp_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
real_args = [a for a in args if not a.startswith("--reflink")]
os.execv({REAL_CP!r}, ["cp", *real_args])
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def tool_env(self, env_extra=None, default_cache=None):
        env = os.environ.copy()
        for key in (
            "CARGO_SEED_TARGET_DIR",
            "CARGO_CI_BUILD_JOBS",
            "CARGO_BUILD_JOBS",
            "RUSTFLAGS",
            "XDG_CACHE_HOME",
            "FAKE_CARGO_FAIL",
        ):
            env.pop(key, None)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["PATH"] = f"{self.fake_bin}:{env.get('PATH', '')}"
        env["FAKE_CARGO_LOG"] = str(self.cargo_log)
        if default_cache is not None:
            env["XDG_CACHE_HOME"] = str(default_cache)
        if env_extra:
            for key, value in env_extra.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        return env

    def cargo_calls(self):
        if not self.cargo_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.cargo_log.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def cp_calls(self):
        if not self.cp_log.exists():
            return []
        return self.cp_log.read_text(encoding="utf-8").splitlines()

    def clear_logs(self):
        for path in (self.cargo_log, self.cp_log):
            if path.exists():
                path.unlink()

    def blob_calls(self, log):
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]

    def assert_worker_seeded(self, result, wt, content="seeded\n"):
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], True)
        self.assertEqual(data["seed_status"], "seeded")
        self.assertEqual(
            (wt / "target" / "debug" / "artifact.bin").read_text(encoding="utf-8"),
            content,
        )
        return data

    def run_tool(self, args, env_extra=None):
        return subprocess.run(
            [sys.executable, str(TOOL), *args],
            cwd=self.repo,
            env=self.tool_env(env_extra),
            text=True,
            capture_output=True,
        )

    def run_worker(self, worktree, *args, env_extra=None, tool=None):
        env = self.tool_env(env_extra, default_cache=self.tmp / "empty-cache")
        return subprocess.run(
            [sys.executable, str(tool or WORKER_TOOL), *args],
            cwd=worktree,
            env=env,
            text=True,
            capture_output=True,
        )

    def add_worktree(self, name):
        wt = self.tmp / name
        run_git(self.repo, "worktree", "add", "--detach", str(wt), "main")
        return wt

    def make_worker_tools(self, log):
        tools_dir = self.tmp / "worker-tools"
        tools_dir.mkdir(exist_ok=True)
        shutil.copy2(WORKER_TOOL, tools_dir / "worker_context.py")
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

    def make_legacy_seed(self, base, artifact="seeded\n"):
        seed = base / "target"
        (seed / "debug").mkdir(parents=True)
        (seed / "debug" / "artifact.bin").write_text(artifact, encoding="utf-8")
        (base / "seed-blobs.tsv").write_text("# v1\n", encoding="utf-8")
        return seed

    def make_generation_seed(self, base, artifact="default\n", gen_id="gen1"):
        gen = base / "generations" / gen_id
        (gen / "target" / "debug").mkdir(parents=True)
        (gen / "target" / "debug" / "artifact.bin").write_text(artifact)
        (gen / "seed-blobs.tsv").write_text("# v1\tdefault\n", encoding="utf-8")
        (gen / "metadata.json").write_text(json.dumps({"generation": gen_id}))
        (gen / ".reader.lock").write_text("", encoding="utf-8")
        current = base / "current"
        if current.exists() or current.is_symlink():
            current.unlink()
        current.symlink_to(Path("generations") / gen_id)
        return gen / "target"

    def make_existing_seed(self, seed_dir, gen_id="old-gen"):
        gen = seed_dir / "generations" / gen_id
        (gen / "target" / "debug").mkdir(parents=True)
        (gen / "target" / "debug" / "old.bin").write_text("old\n", encoding="utf-8")
        (gen / "seed-blobs.tsv").write_text("# v1 old\n", encoding="utf-8")
        (gen / "metadata.json").write_text(json.dumps({"generation": gen_id}))
        (gen / ".reader.lock").write_text("", encoding="utf-8")
        current = seed_dir / "current"
        if current.exists() or current.is_symlink():
            current.unlink()
        current.symlink_to(Path("generations") / gen_id)
        return gen

    def assert_repo_untouched(self):
        worktrees = run_git(self.repo, "worktree", "list", "--porcelain").stdout
        self.assertEqual(worktrees.count("worktree "), 1, worktrees)
        self.assertEqual(run_git(self.repo, "status", "--porcelain").stdout, "")

    def assert_no_leftovers(self, seed_dir):
        entries = sorted(p.name for p in seed_dir.iterdir())
        self.assertEqual(entries, [".refresh.lock", "current", "generations"])
        current = seed_dir / "current"
        self.assertTrue(current.is_symlink())
        self.assertEqual(current.resolve().parent, (seed_dir / "generations").resolve())
        self.assertEqual(
            sorted(p.name for p in current.resolve().iterdir()),
            [".reader.lock", "metadata.json", "seed-blobs.tsv", "target"],
        )
        self.assertEqual(len(list((seed_dir / "generations").iterdir())), 1)
        self.assert_repo_untouched()

    def assert_existing_generation_intact(
        self, seed_dir, gen_id="old-gen", with_refresh_lock=False
    ):
        gen = (seed_dir / "generations" / gen_id).resolve()
        current = seed_dir / "current"
        self.assertTrue(current.is_symlink())
        self.assertEqual(current.resolve(), gen)
        self.assertEqual(
            sorted(p.name for p in gen.iterdir()),
            [".reader.lock", "metadata.json", "seed-blobs.tsv", "target"],
        )
        self.assertEqual(
            sorted(p.name for p in (seed_dir / "generations").iterdir()), [gen_id]
        )
        expected = ["current", "generations"]
        if with_refresh_lock:
            expected.insert(0, ".refresh.lock")
        self.assertEqual(sorted(p.name for p in seed_dir.iterdir()), expected)
        self.assertEqual(
            (gen / "target" / "debug" / "old.bin").read_text(encoding="utf-8"),
            "old\n",
        )
        self.assertFalse((gen / "target" / "debug" / "artifact.bin").exists())
        self.assertEqual(
            (gen / "seed-blobs.tsv").read_text(encoding="utf-8"), "# v1 old\n"
        )
        self.assert_repo_untouched()

    def test_resolve_seed_paths_precedence(self):
        explicit = seed_refresh.resolve_seed_paths(
            "/x/seed",
            {"CARGO_SEED_TARGET_DIR": "/env/target", "XDG_CACHE_HOME": "/cache"},
        )
        base = Path("/x/seed").resolve()
        self.assertEqual(
            explicit, (base, base / "target", base / "seed-blobs.tsv")
        )
        env_target = Path("/env/custom").resolve()
        self.assertEqual(
            seed_refresh.resolve_seed_paths(
                "",
                {
                    "CARGO_SEED_TARGET_DIR": "/env/custom",
                    "XDG_CACHE_HOME": "/cache",
                },
            ),
            (env_target.parent, env_target, env_target.parent / "seed-blobs.tsv"),
        )
        xdg_base = Path("/cache/cargo-ci-seed").resolve()
        self.assertEqual(
            seed_refresh.resolve_seed_paths("", {"XDG_CACHE_HOME": "/cache"}),
            (xdg_base, xdg_base / "target", xdg_base / "seed-blobs.tsv"),
        )
        home = self.tmp / "home-u"
        home_base = (home / ".cache" / "cargo-ci-seed").resolve()
        self.assertEqual(
            seed_refresh.resolve_seed_paths("", {"HOME": str(home)}),
            (home_base, home_base / "target", home_base / "seed-blobs.tsv"),
        )

    def test_build_command_variants(self):
        self.assertEqual(
            seed_refresh.build_command(),
            ["cargo", "test", "--no-run", "--locked", "--workspace"],
        )
        self.assertEqual(
            seed_refresh.build_command(packages="a, b", profile="ci"),
            [
                "cargo",
                "test",
                "--no-run",
                "--locked",
                "-p",
                "a",
                "-p",
                "b",
                "--profile",
                "ci",
            ],
        )
        self.assertEqual(
            seed_refresh.build_command(cmd="cargo test -p x"),
            ["cargo", "test", "-p", "x"],
        )

    def test_dry_run_resolves_paths_and_base_without_creating(self):
        seed_dir = self.tmp / "dry-seed"
        result = self.run_tool(
            ["--dry-run", "--seed-dir", str(seed_dir), "--base", "main"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "dry_run")
        self.assertEqual(data["base_sha"], self.base_sha)
        self.assertEqual(data["seed_target"], str((seed_dir / "target").resolve()))
        self.assertEqual(
            data["seed_manifest"], str((seed_dir / "seed-blobs.tsv").resolve())
        )
        self.assertGreaterEqual(data["elapsed_s"], 0)
        self.assertFalse(seed_dir.exists())
        self.assertEqual(self.cargo_calls(), [])
        default_seed = self.tmp / "dry-default-base"
        default = self.run_tool(["--dry-run", "--seed-dir", str(default_seed)])
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertEqual(json.loads(default.stdout)["base_sha"], self.base_sha)
        self.assertFalse(default_seed.exists())

    def test_status_reports_missing_then_present_without_writing(self):
        seed_dir = self.tmp / "status-seed"
        missing = self.run_tool(["--status", "--seed-dir", str(seed_dir)])
        self.assertEqual(missing.returncode, 0, missing.stderr)
        data = json.loads(missing.stdout)
        self.assertEqual(data["status"], "missing")
        self.assertIs(data["exists"], False)
        self.assertIs(data["manifest_exists"], False)
        self.assertIsNone(data["manifest_mtime"])
        self.assertIsNone(data["manifest_base"])
        self.assertIsInstance(data["reflink_supported"], bool)
        self.assertFalse(seed_dir.exists())
        self.assertEqual(
            [p.name for p in self.tmp.iterdir() if p.name.startswith(".reflink")],
            [],
        )
        target = self.make_generation_seed(seed_dir, artifact="x\n", gen_id="gen1")
        gen = target.parent
        (gen / "seed-blobs.tsv").write_text(
            f"# v1\tt_base=1700000000\tbuilt_at=1700000001\trustc_vv=abc\thead={self.base_sha}\n",
            encoding="utf-8",
        )
        before = sorted(str(p.relative_to(seed_dir)) for p in seed_dir.rglob("*"))
        present = self.run_tool(["--status", "--seed-dir", str(seed_dir)])
        after = sorted(str(p.relative_to(seed_dir)) for p in seed_dir.rglob("*"))
        self.assertEqual(present.returncode, 0, present.stderr)
        data = json.loads(present.stdout)
        self.assertEqual(data["status"], "present")
        self.assertEqual(data["seed_target"], str(target.resolve()))
        self.assertEqual(data["seed_manifest"], str((gen / "seed-blobs.tsv").resolve()))
        self.assertEqual(data["manifest_base"], self.base_sha)
        self.assertIsNotNone(data["manifest_mtime"])
        self.assertIsInstance(data["reflink_supported"], bool)
        self.assertEqual(before, after)
        cache_home = self.tmp / "xdg-cache"
        xdg = self.run_tool(
            ["--status"], env_extra={"XDG_CACHE_HOME": str(cache_home)}
        )
        self.assertEqual(xdg.returncode, 0, xdg.stderr)
        data = json.loads(xdg.stdout)
        expected = cache_home.resolve() / "cargo-ci-seed"
        self.assertEqual(data["seed_dir"], str(expected))
        self.assertEqual(data["seed_target"], str(expected / "target"))
        self.assertEqual(data["seed_manifest"], str(expected / "seed-blobs.tsv"))

    def test_refresh_happy_path_and_incremental_staging(self):
        seed_dir = self.tmp / "ok-seed"
        result = self.run_tool(
            ["--seed-dir", str(seed_dir), "--base", "main"],
            env_extra={"RUSTFLAGS": "-C target-cpu=native"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["base_sha"], self.base_sha)
        gen_target = Path(data["seed_target"])
        gen = gen_target.parent
        self.assertEqual(gen.parent, (seed_dir / "generations").resolve())
        self.assertEqual(data["seed_manifest"], str(gen / "seed-blobs.tsv"))
        self.assertEqual(
            (seed_dir / "current").resolve(), gen, "current symlink not flipped"
        )
        metadata = json.loads((gen / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["base_sha"], self.base_sha)
        self.assertIs(metadata["full_workspace"], True)
        self.assertEqual(
            (gen_target / "debug" / "artifact.bin").read_text(encoding="utf-8"),
            "built\n",
        )
        manifest_text = (gen / "seed-blobs.tsv").read_text(encoding="utf-8")
        self.assertIn(f"head={self.base_sha}", manifest_text.splitlines()[0])
        self.assertIn("README.md", manifest_text)
        calls = self.cargo_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(
            calls[0]["argv"], ["test", "--no-run", "--locked", "--workspace"]
        )
        self.assertEqual(calls[0]["jobs"], "8")
        self.assertEqual(calls[0]["rustflags"], "-C target-cpu=native")
        staged = Path(calls[0]["target"])
        self.assertTrue(staged.parent.name.startswith(".staging-"))
        self.assertEqual(staged.parent.parent, seed_dir.resolve())
        self.assertIs(calls[0]["preexisting"], False)
        self.assert_no_leftovers(seed_dir)
        first_gen = gen.name
        self.clear_logs()
        second = self.run_tool(["--seed-dir", str(seed_dir), "--base", "main"])
        self.assertEqual(second.returncode, 0, second.stderr)
        calls = self.cargo_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertIs(calls[0]["preexisting"], True)
        second_gen = (seed_dir / "current").resolve().name
        self.assertNotEqual(first_gen, second_gen)
        self.assert_no_leftovers(seed_dir)

    def test_refresh_packages_and_custom_cmd_start_from_empty_staging(self):
        seed_dir = self.tmp / "pkg-seed"
        self.make_generation_seed(seed_dir, artifact="built\n", gen_id="prior-gen")
        result = self.run_tool(
            [
                "--seed-dir",
                str(seed_dir),
                "--base",
                "main",
                "--packages",
                "alpha,beta",
            ],
            env_extra={"CARGO_BUILD_JOBS": "3"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.cargo_calls()
        self.assertEqual(
            calls[0]["argv"],
            ["test", "--no-run", "--locked", "-p", "alpha", "-p", "beta"],
        )
        self.assertEqual(calls[0]["jobs"], "3")
        self.assertIs(calls[0]["preexisting"], False)
        metadata = json.loads(
            ((seed_dir / "current").resolve() / "metadata.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertIs(metadata["full_workspace"], False)
        self.clear_logs()
        cmd_result = self.run_tool(
            [
                "--seed-dir",
                str(seed_dir),
                "--base",
                "main",
                "--cmd",
                "cargo test --no-run --locked --workspace",
            ]
        )
        self.assertEqual(cmd_result.returncode, 0, cmd_result.stderr)
        calls = self.cargo_calls()
        self.assertEqual(
            calls[0]["argv"], ["test", "--no-run", "--locked", "--workspace"]
        )
        self.assertIs(calls[0]["preexisting"], False)
        self.assert_no_leftovers(seed_dir)

    def test_build_failure_preserves_existing_seed(self):
        seed_dir = self.tmp / "build-fail-seed"
        self.make_existing_seed(seed_dir)
        result = self.run_tool(
            ["--seed-dir", str(seed_dir), "--base", "main"],
            env_extra={"FAKE_CARGO_FAIL": "1"},
        )
        self.assertNotEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "failed")
        self.assertIn("build command failed", result.stderr)
        self.assert_existing_generation_intact(seed_dir)

    def test_finalize_failure_preserves_existing_seed_and_rolls_back(self):
        self.write_fake_rustc(ok=False)
        seed_dir = self.tmp / "finalize-fail-seed"
        self.make_existing_seed(seed_dir)
        result = self.run_tool(["--seed-dir", str(seed_dir), "--base", "main"])
        self.assertNotEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "failed")
        self.assertIn("finalize-seed failed", result.stderr)
        self.assert_existing_generation_intact(seed_dir)

    def test_crash_before_current_flip_preserves_previous_generation(self):
        seed_dir = self.tmp / "publish-fail-seed"
        self.make_existing_seed(seed_dir, "old-gen")
        resolved = seed_dir.resolve()
        staging = resolved / ".staging-test"
        staging_target = staging / "target"
        staging_target.mkdir(parents=True)
        (staging_target / "new.bin").write_text("new\n", encoding="utf-8")
        (staging / "seed-blobs.tsv").write_text("# v1 new\n", encoding="utf-8")
        (staging / "metadata.json").write_text("{}", encoding="utf-8")
        real_replace = os.replace

        def flaky_replace(src, dst):
            if Path(dst) == resolved / "current":
                raise OSError("simulated crash before flip")
            return real_replace(src, dst)

        with mock.patch.object(seed_refresh.os, "replace", side_effect=flaky_replace):
            with self.assertRaises(OSError):
                seed_refresh.publish_generation(resolved, staging, "new-gen")
        self.assert_existing_generation_intact(
            resolved, "old-gen", with_refresh_lock=True
        )
        self.assertFalse((resolved / "generations" / "new-gen").exists())
        self.assertEqual(
            [p.name for p in resolved.iterdir() if p.name.startswith(".current-")],
            [],
        )
        target, manifest = worker_context.seed_pair_in_dir(resolved)
        self.assertEqual(target, resolved / "generations" / "old-gen" / "target")
        self.assertEqual(
            manifest, resolved / "generations" / "old-gen" / "seed-blobs.tsv"
        )

    def test_prune_skips_generation_with_active_reader_lock(self):
        seed_dir = self.tmp / "reader-lock-seed"
        self.make_existing_seed(seed_dir, "old-gen")
        resolved = seed_dir.resolve()
        old_gen = resolved / "generations" / "old-gen"
        staging = resolved / ".staging-reader"
        (staging / "target").mkdir(parents=True)
        (staging / "target" / "new.bin").write_text("new\n", encoding="utf-8")
        (staging / "seed-blobs.tsv").write_text("# v1 new\n", encoding="utf-8")
        (staging / "metadata.json").write_text("{}", encoding="utf-8")
        with open(old_gen / ".reader.lock", "a+", encoding="utf-8") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_SH)
            seed_refresh.publish_generation(resolved, staging, "new-gen")
            self.assertTrue(old_gen.is_dir(), "busy generation was pruned")
            new_gen = resolved / "generations" / "new-gen"
            self.assertEqual((resolved / "current").resolve(), new_gen)
        seed_refresh._cleanup_generations(resolved, new_gen)
        self.assertFalse(old_gen.exists(), "released generation was not reclaimed")
        self.assertTrue(new_gen.is_dir())

    def test_seed_destination_overlapping_worktree_is_rejected(self):
        wt = self.add_worktree("active-wt")
        inside = wt / "target"
        inside.mkdir()
        keep = inside / "keep.txt"
        keep.write_text("keep\n", encoding="utf-8")
        for label, args, env_extra in (
            ("seed-dir", ["--seed-dir", str(inside)], None),
            ("env-target", [], {"CARGO_SEED_TARGET_DIR": str(inside)}),
            ("ancestor", ["--seed-dir", str(self.tmp)], None),
        ):
            with self.subTest(label):
                result = self.run_tool(
                    ["--base", "main", *args], env_extra=env_extra
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("overlaps", result.stderr)
                self.assertEqual(keep.read_text(encoding="utf-8"), "keep\n")
                self.assertEqual(
                    sorted(p.name for p in inside.iterdir()), ["keep.txt"]
                )
                self.assertFalse((inside / "generations").exists())
                self.assertFalse((inside / "current").exists())
        self.assertEqual(
            [p.name for p in self.tmp.iterdir() if p.name.startswith(".staging-")],
            [],
        )

    def test_default_seed_path_resolution_and_pinned_pair(self):
        no_current = self.tmp / "no-current"
        self.assertEqual(
            worker_context.default_seed_target({"XDG_CACHE_HOME": str(no_current)}),
            no_current / "cargo-ci-seed" / "target",
        )
        home = self.tmp / "home"
        self.assertEqual(
            worker_context.default_seed_target({"HOME": str(home)}),
            home / ".cache" / "cargo-ci-seed" / "target",
        )
        cache = self.tmp / "cache-pinned"
        base = cache / "cargo-ci-seed"
        self.make_generation_seed(base, artifact="pinned\n", gen_id="gen-a")
        env = {"XDG_CACHE_HOME": str(cache)}
        target, manifest = worker_context.default_seed_paths(env)
        gen_a = (base / "generations" / "gen-a").resolve()
        self.assertEqual(target, gen_a / "target")
        self.assertEqual(manifest, gen_a / "seed-blobs.tsv")
        self.assertEqual(worker_context.default_seed_target(env), target)
        self.make_generation_seed(base, artifact="newer\n", gen_id="gen-b")
        self.assertEqual(target, gen_a / "target")
        self.assertEqual(manifest, gen_a / "seed-blobs.tsv")
        new_target, new_manifest = worker_context.default_seed_paths(env)
        gen_b = (base / "generations" / "gen-b").resolve()
        self.assertEqual(new_target, gen_b / "target")
        self.assertEqual(new_manifest, gen_b / "seed-blobs.tsv")

    def test_default_cache_generation_seed_is_auto_discovered(self):
        wt = self.add_worktree("auto-seed")
        cache = self.tmp / "cache-auto"
        base = cache / "cargo-ci-seed"
        target = self.make_generation_seed(base, artifact="default\n", gen_id="gen1")
        log = self.tmp / "worker-blob.log"
        tool = self.make_worker_tools(log)
        result = self.run_worker(
            wt,
            "--branch",
            "feature/auto-seed",
            "--base",
            "main",
            env_extra={"XDG_CACHE_HOME": str(cache)},
            tool=tool,
        )
        self.assert_worker_seeded(result, wt, "default\n")
        calls = self.blob_calls(log)
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][-1], str((target.parent / "seed-blobs.tsv").resolve()))

    def test_missing_default_cache_seed_is_not_configured(self):
        wt = self.add_worktree("auto-missing")
        result = self.run_worker(
            wt, "--branch", "feature/auto-missing", "--base", "main"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "not_configured")
        self.assertFalse((wt / "target").exists())
        self.assertEqual(data["env"], {"CARGO_BUILD_JOBS": "8"})

    def test_no_seed_disables_default_cache_discovery(self):
        cache = self.tmp / "cache-no-seed"
        self.make_generation_seed(cache / "cargo-ci-seed", gen_id="gen1")
        log = self.tmp / "no-seed-blob.log"
        tool = self.make_worker_tools(log)
        wt = self.add_worktree("auto-no-seed")
        result = self.run_worker(
            wt, "--branch", "feature/auto-no-seed", "--base", "main", "--no-seed",
            env_extra={"XDG_CACHE_HOME": str(cache)}, tool=tool,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["seeded"], False)
        self.assertEqual(data["seed_status"], "not_configured")
        self.assertFalse((wt / "target").exists())
        self.assertFalse(log.exists())
        explicit_wt = self.add_worktree("auto-no-seed-explicit")
        explicit = self.make_legacy_seed(self.tmp / "explicit-no-seed")
        result = self.run_worker(
            explicit_wt, "--branch", "feature/auto-no-seed-explicit", "--base", "main",
            "--no-seed", "--seed-target", str(explicit),
            env_extra={"XDG_CACHE_HOME": str(cache)}, tool=tool,
        )
        self.assert_worker_seeded(result, explicit_wt)

    def test_explicit_and_env_seed_targets_override_default_cache(self):
        cache = self.tmp / "cache-override"
        self.make_generation_seed(cache / "cargo-ci-seed", gen_id="gen1")
        log = self.tmp / "override-blob.log"
        tool = self.make_worker_tools(log)
        for label, use_flag in (("explicit", True), ("env", False)):
            with self.subTest(label):
                wt = self.add_worktree(f"auto-{label}")
                seed = self.make_legacy_seed(self.tmp / f"seed-{label}")
                args = ["--branch", f"feature/auto-{label}", "--base", "main"]
                env_extra = {"XDG_CACHE_HOME": str(cache)}
                if use_flag:
                    args += ["--seed-target", str(seed)]
                else:
                    env_extra["CARGO_SEED_TARGET_DIR"] = str(seed)
                result = self.run_worker(wt, *args, env_extra=env_extra, tool=tool)
                self.assert_worker_seeded(result, wt)
                calls = self.blob_calls(log)
                self.assertEqual(
                    calls[-1][-1], str((seed.parent / "seed-blobs.tsv").resolve())
                )

    def test_explicit_seed_target_prefers_sibling_current_generation(self):
        wt = self.add_worktree("auto-current-pref")
        base = self.tmp / "both-seed"
        legacy = self.make_legacy_seed(base, artifact="legacy\n")
        target = self.make_generation_seed(base, artifact="current\n", gen_id="gen1")
        log = self.tmp / "current-pref-blob.log"
        tool = self.make_worker_tools(log)
        result = self.run_worker(
            wt,
            "--branch",
            "feature/auto-current-pref",
            "--base",
            "main",
            "--seed-target",
            str(legacy),
            tool=tool,
        )
        self.assert_worker_seeded(result, wt, "current\n")
        calls = self.blob_calls(log)
        self.assertEqual(calls[0][-1], str((target.parent / "seed-blobs.tsv").resolve()))

    def test_macos_clonefile_success_without_cp(self):
        src = self.tmp / "clone-src"
        (src / "debug").mkdir(parents=True)
        (src / "debug" / "a.bin").write_text("a\n", encoding="utf-8")
        dest = self.tmp / "clone-dest"
        libc = mock.MagicMock()
        libc.clonefile = mock.MagicMock(return_value=0)
        with mock.patch.object(
            worker_context.ctypes, "CDLL", return_value=libc
        ) as cdll, mock.patch.object(worker_context.subprocess, "run") as run_mock:
            ok = worker_context.copy_seed_tree(
                src, dest, allow_full_copy=False, platform_name="darwin"
            )
        self.assertIs(ok, True)
        cdll.assert_called_once_with(None, use_errno=True)
        libc.clonefile.assert_called_once_with(
            os.fsencode(str(src)), os.fsencode(str(dest)), 0
        )
        run_mock.assert_not_called()
        self.assertEqual(self.cp_calls(), [])

    def test_macos_clonefile_failure_fails_closed_unless_full_copy(self):
        seed = self.make_legacy_seed(self.tmp / "mac-seed")
        stub = self.tmp / "stub-git-blob-mtime.py"
        stub.write_text(
            f"#!{sys.executable}\nprint('git_blob_mtime: applied seed test')\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        libc = mock.MagicMock()
        libc.clonefile = mock.MagicMock(return_value=-1)
        fake_path = f"{self.fake_bin}:{os.environ.get('PATH', '')}"
        with mock.patch.dict(os.environ, {"PATH": fake_path}), mock.patch.object(
            worker_context.ctypes, "CDLL", return_value=libc
        ), mock.patch.object(worker_context, "GIT_BLOB_MTIME", stub):
            seeded, status = worker_context.seed_cargo_target(
                self.repo, self.repo / "target", str(seed),
                allow_full_copy=False, platform_name="darwin",
            )
            self.assertEqual((seeded, status), (False, "reflink_unsupported"))
            self.assertFalse((self.repo / "target").exists())
            seeded, status = worker_context.seed_cargo_target(
                self.repo, self.repo / "target", str(seed),
                allow_full_copy=True, platform_name="darwin",
            )
            self.assertEqual((seeded, status), (True, "seeded"))
        self.assertEqual(
            (self.repo / "target" / "debug" / "artifact.bin").read_text(
                encoding="utf-8"
            ),
            "seeded\n",
        )
        self.assertEqual(libc.clonefile.call_count, 2)
        cp_lines = self.cp_calls()
        self.assertEqual(len(cp_lines), 1, cp_lines)
        self.assertIn("-a", cp_lines[0])
        self.assertNotIn("--reflink", cp_lines[0])
        self.assertNotIn("-Rc", cp_lines[0])


    def test_seed_name_precedence_and_cli_status(self):
        cache = self.tmp / "named-cache"
        base = cache / "custom-seed"
        self.make_generation_seed(base, artifact="named\n", gen_id="gen1")
        self.assertEqual(
            worker_context.default_seed_target(
                {"XDG_CACHE_HOME": str(cache)}, "custom-seed"
            ),
            base.resolve() / "generations" / "gen1" / "target",
        )
        sd, target, manifest = seed_refresh.resolve_seed_paths(
            "", {"XDG_CACHE_HOME": str(cache)}, seed_name="custom-seed"
        )
        self.assertEqual(sd, base.resolve())
        self.assertEqual(target, base.resolve() / "generations" / "gen1" / "target")
        self.assertEqual(manifest, base.resolve() / "generations" / "gen1" / "seed-blobs.tsv")
        result = self.run_tool(
            ["--status", "--seed-name", "custom-seed"],
            env_extra={"XDG_CACHE_HOME": str(cache)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["seed_dir"], str(base.resolve()))
        self.assertTrue(data["exists"])

if __name__ == "__main__":
    unittest.main()
