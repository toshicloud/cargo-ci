"""End-to-end tests for deterministic git-blob mtime stamping."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci_kit import git_blob_mtime  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _write(root / "Cargo.toml", '[workspace]\nmembers = []\n')
    _write(root / "Cargo.lock", 'version = 4\n')
    _write(root / "rust-toolchain.toml", '[toolchain]\nchannel = "1.99.1"\n')
    _write(root / "src/lib.rs", "pub fn f() {}\n")
    _write(root / "extra/config.toml", "enabled = true\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    rustc = bin_dir / "rustc"
    rustc.write_text(f"#!{sys.executable}\nprint('rustc 1.99.1 (test)')\n", encoding="utf-8")
    rustc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return root


def test_prepare_finalize_apply_roundtrip(repo: Path, tmp_path: Path):
    manifest = tmp_path / "seed-blobs.tsv"
    assert git_blob_mtime.prepare_seed(repo, t_base=1_700_000_000) == 0
    for rel in ("Cargo.toml", "src/lib.rs"):
        assert int((repo / rel).stat().st_mtime) == 1_700_000_000
    assert git_blob_mtime.finalize_seed(repo, manifest=manifest, t_base=1_700_000_000) == 0
    header, blobs = git_blob_mtime._parse_manifest(manifest)
    assert header["t_base"] == "1700000000"
    assert "src/lib.rs" in blobs and len(blobs["src/lib.rs"]) == 40

    # Fresh checkout gives all files mtime=now; apply must reset unchanged blobs to T_BASE.
    for rel in ("Cargo.toml", "src/lib.rs"):
        os.utime(repo / rel, None)
    assert git_blob_mtime.apply_seed(repo, manifest) == 0
    for rel in ("Cargo.toml", "src/lib.rs"):
        assert int((repo / rel).stat().st_mtime) == 1_700_000_000

    # A changed file keeps mtime > built_at and triggers a stale-seed warning on a root invalidator.
    _write(repo / "Cargo.toml", '[workspace]\nmembers = []\n# changed\n')
    summary = tmp_path / "summary.md"
    os.environ["RUNNER_ENVIRONMENT"] = "self-hosted"
    os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
    try:
        assert git_blob_mtime.apply_seed(repo, manifest) == 0
    finally:
        os.environ.pop("RUNNER_ENVIRONMENT", None)
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
    assert (repo / "Cargo.toml").stat().st_mtime > int(header["built_at"])
    assert (repo / "src/lib.rs").stat().st_mtime < int(header["built_at"])
    text = summary.read_text(encoding="utf-8")
    assert "roots=Cargo.toml" in text


def test_apply_fails_closed_on_missing_invalid_and_rustc_mismatch(repo: Path, tmp_path: Path, capsys):
    manifest = tmp_path / "seed-blobs.tsv"
    assert git_blob_mtime.finalize_seed(repo, manifest=manifest, t_base=1_700_000_000) == 0
    before = {rel: (repo / rel).stat().st_mtime_ns for rel in ("Cargo.toml", "src/lib.rs")}

    assert git_blob_mtime.apply_seed(repo, tmp_path / "missing.tsv") == 0
    capsys.readouterr()
    for rel, mtime in before.items():
        assert (repo / rel).stat().st_mtime_ns == mtime

    bad = tmp_path / "bad.tsv"
    bad.write_text("not a manifest\n", encoding="utf-8")
    assert git_blob_mtime.apply_seed(repo, bad) == 0
    capsys.readouterr()
    for rel, mtime in before.items():
        assert (repo / rel).stat().st_mtime_ns == mtime

    # Different rustc output changes the rustc_vv hash, so apply is a fail-closed no-op.
    rustc = next(Path(p) for p in os.environ["PATH"].split(os.pathsep) if (Path(p) / "rustc").is_file()) / "rustc"
    rustc.write_text(f"#!{sys.executable}\nprint('rustc 1.99.2 (other)')\n", encoding="utf-8")
    rustc.chmod(0o755)
    assert git_blob_mtime.apply_seed(repo, manifest) == 0
    capsys.readouterr()
    for rel, mtime in before.items():
        assert (repo / rel).stat().st_mtime_ns == mtime


def test_prepare_and_finalize_refuse_dirty_tree(repo: Path, tmp_path: Path):
    _write(repo / "src/lib.rs", "changed\n")
    manifest = tmp_path / "seed-blobs.tsv"
    assert git_blob_mtime.prepare_seed(repo) == 1
    assert git_blob_mtime.finalize_seed(repo, manifest=manifest) == 1
    assert not manifest.exists()


def test_custom_root_invalidator_cli_flag(repo: Path, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch):
    manifest = tmp_path / "seed-blobs.tsv"
    assert git_blob_mtime.finalize_seed(repo, manifest=manifest, t_base=1_700_000_000) == 0
    _write(repo / "extra/config.toml", "enabled = false\n")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert git_blob_mtime.main(
        ["--repo", str(repo), "apply", "--manifest", str(manifest), "--root-invalidator", "extra/"]
    ) == 0
    capsys.readouterr()
    assert "roots=extra/" in summary.read_text(encoding="utf-8")


def test_root_invalidator_defaults_are_generic():
    assert git_blob_mtime.ROOT_INVALIDATORS == ("Cargo.lock", "Cargo.toml", "rust-toolchain.toml")
    assert git_blob_mtime._root_invalidator_for("Cargo.toml") == "Cargo.toml"
    assert git_blob_mtime._root_invalidator_for("crates/a/Cargo.toml") is None
