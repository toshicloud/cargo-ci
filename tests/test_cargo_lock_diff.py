"""Tests for external-only Cargo.lock hashing/diffing and planner integration."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci_kit import cargo_lock_diff, rust_affected  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.check_output(["git", "-C", str(repo), *args], env=env, text=True).strip()


BASE_LOCK = """# Auto-generated
version = 4

[[package]]
name = "serde"
version = "1.0.229"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "aaaa"

[[package]]
name = "crate-a"
version = "0.1.0"
dependencies = [
 "serde",
]

[[package]]
name = "crate-b"
version = "0.1.0"
dependencies = [
 "serde",
]
"""

WORKSPACE_EDGE_LOCK = """# Auto-generated
version = 4

[[package]]
name = "serde"
version = "1.0.229"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "aaaa"

[[package]]
name = "crate-a"
version = "0.1.0"
dependencies = [
 "crate-b",
 "serde",
]

[[package]]
name = "crate-b"
version = "0.1.0"
dependencies = [
 "serde",
]
"""

EXTERNAL_BUMP_LOCK = BASE_LOCK.replace('version = "1.0.229"', 'version = "1.0.230"').replace(
    'checksum = "aaaa"', 'checksum = "bbbb"'
)

NEW_WS_MEMBER_LOCK = BASE_LOCK + """
[[package]]
name = "crate-c"
version = "0.1.0"
"""


def test_external_registry_key_ignores_workspace_edges_and_fails_closed_on_external_change(tmp_path: Path):
    (tmp_path / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.99.1"\n', encoding="utf-8")
    (tmp_path / "Cargo.lock").write_text(BASE_LOCK, encoding="utf-8")
    k_base = cargo_lock_diff.external_registry_key(tmp_path)
    assert k_base is not None and len(k_base) == 64

    # Adding an internal workspace dependency edge must keep the registry key identical.
    (tmp_path / "Cargo.lock").write_text(WORKSPACE_EDGE_LOCK, encoding="utf-8")
    assert cargo_lock_diff.external_registry_key(tmp_path) == k_base

    # Bumping an external crate version/checksum must change the registry key.
    (tmp_path / "Cargo.lock").write_text(EXTERNAL_BUMP_LOCK, encoding="utf-8")
    k_bump = cargo_lock_diff.external_registry_key(tmp_path)
    assert k_bump is not None and k_bump != k_base

    # Malformed Cargo.lock fails closed to None.
    (tmp_path / "Cargo.lock").write_text("# not valid toml = [\n", encoding="utf-8")
    assert cargo_lock_diff.external_registry_key(tmp_path) is None


def test_external_registry_key_includes_configured_extra_locks(tmp_path: Path):
    (tmp_path / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.99.1"\n', encoding="utf-8")
    (tmp_path / "Cargo.lock").write_text(BASE_LOCK, encoding="utf-8")
    base_key = cargo_lock_diff.external_registry_key(tmp_path)
    extra = tmp_path / "examples" / "Cargo.lock"
    extra.parent.mkdir()
    extra.write_text(BASE_LOCK, encoding="utf-8")
    with_extra = cargo_lock_diff.external_registry_key(tmp_path, extra_locks=("examples/Cargo.lock",))
    assert with_extra is not None and with_extra != base_key
    extra.write_text(EXTERNAL_BUMP_LOCK, encoding="utf-8")
    assert cargo_lock_diff.external_registry_key(tmp_path, extra_locks=("examples/Cargo.lock",)) != with_extra


def test_inspect_lock_diff_classifies_workspace_only_vs_external_and_member_changes(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "Cargo.lock").write_text(BASE_LOCK, encoding="utf-8")
    _git(repo, "add", "Cargo.lock")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    # 1. Workspace-internal edge change only -> non-global, reports exact touched workspace package.
    (repo / "Cargo.lock").write_text(WORKSPACE_EDGE_LOCK, encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "ws edge")
    ws_head = _git(repo, "rev-parse", "HEAD")
    is_global, touched = cargo_lock_diff.inspect_lock_diff(repo, "Cargo.lock", base, ws_head)
    assert is_global is False
    assert touched == {"crate-a"}

    # 2. External package bump -> fail-closed global.
    (repo / "Cargo.lock").write_text(EXTERNAL_BUMP_LOCK, encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "ext bump")
    ext_head = _git(repo, "rev-parse", "HEAD")
    assert cargo_lock_diff.inspect_lock_diff(repo, "Cargo.lock", base, ext_head) == (True, set())

    # 3. Added workspace member -> fail-closed global.
    (repo / "Cargo.lock").write_text(NEW_WS_MEMBER_LOCK, encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "new member")
    mem_head = _git(repo, "rev-parse", "HEAD")
    assert cargo_lock_diff.inspect_lock_diff(repo, "Cargo.lock", base, mem_head) == (True, set())

    # 4. Missing base ref -> fail-closed global.
    assert cargo_lock_diff.inspect_lock_diff(repo, "Cargo.lock", None, ws_head) == (True, set())


def test_rust_affected_scopes_workspace_only_cargo_lock_and_keeps_no_base_whole(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    for name in ("crate-a", "crate-b"):
        (ws / "crates" / name / "src").mkdir(parents=True)
        (ws / "crates" / name / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (ws / "crates" / name / "src" / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    (ws / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/*"]\n', encoding="utf-8"
    )
    (ws / "Cargo.lock").write_text(BASE_LOCK, encoding="utf-8")
    _git(ws, "init", "-q", "-b", "main")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "base")
    base = _git(ws, "rev-parse", "HEAD")

    monkeypatch.setattr(rust_affected, "ROOT", ws)
    monkeypatch.setattr(rust_affected, "CONFIG", rust_affected.AffectedConfig())
    assert rust_affected.plan(["Cargo.lock"], pure_python=True) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }

    (ws / "Cargo.lock").write_text(WORKSPACE_EDGE_LOCK, encoding="utf-8")
    _git(ws, "commit", "-q", "-am", "workspace edge")
    head = _git(ws, "rev-parse", "HEAD")
    assert rust_affected.plan(paths=["Cargo.lock"], base=base, head=head, pure_python=True) == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-a"],
    }

    (ws / "Cargo.lock").write_text(EXTERNAL_BUMP_LOCK, encoding="utf-8")
    _git(ws, "commit", "-q", "-am", "external bump")
    ext_head = _git(ws, "rev-parse", "HEAD")
    assert rust_affected.plan(paths=["Cargo.lock"], base=base, head=ext_head, pure_python=True) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }


def test_cli_key_and_inspect(tmp_path: Path, capsys):
    (tmp_path / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.99.1"\n', encoding="utf-8")
    (tmp_path / "Cargo.lock").write_text(BASE_LOCK, encoding="utf-8")
    assert cargo_lock_diff.main(["--root", str(tmp_path)]) == 0
    key = capsys.readouterr().out.strip()
    assert len(key) == 64

    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "Cargo.lock").write_text(WORKSPACE_EDGE_LOCK, encoding="utf-8")
    _git(tmp_path, "commit", "-q", "-am", "edge")
    assert cargo_lock_diff.main(["--root", str(tmp_path), "--base", base]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"global": False, "touched_workspace_packages": ["crate-a"]}
