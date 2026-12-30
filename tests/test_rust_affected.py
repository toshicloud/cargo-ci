"""End-to-end tests for generic affected-crate planning with neutral temp workspaces."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci import rust_affected  # noqa: E402
from cargo_ci.rust_affected import AffectedConfig, graph, load_config  # noqa: E402
from cargo_ci.rust_affected.inputs import config_from_mapping  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "crates").mkdir(parents=True)
    _write(
        ws / "Cargo.toml",
        '[workspace]\nmembers = ["crates/*"]\nresolver = "2"\n',
    )
    _write(ws / "rust-toolchain.toml", '[toolchain]\nchannel = "1.99.1"\n')
    _write(
        ws / "crates/lib/Cargo.toml",
        '[package]\nname = "crate-lib"\nversion = "0.1.0"\n',
    )
    _write(ws / "crates/lib/src/lib.rs", "pub fn lib() -> i32 { 1 }\n")
    _write(ws / "crates/lib/tests/integration.rs", "#[test] fn it_works() {}\n")
    _write(
        ws / "crates/app/Cargo.toml",
        '[package]\nname = "crate-app"\nversion = "0.1.0"\n'
        '[dependencies]\ncrate-lib = { path = "../lib" }\n',
    )
    _write(ws / "crates/app/src/main.rs", "fn main() { let _ = crate_lib::lib(); }\n")
    _write(
        ws / "crates/tool/Cargo.toml",
        '[package]\nname = "crate-tool"\nversion = "0.1.0"\n'
        '[dev-dependencies]\ncrate-lib = { path = "../lib" }\n',
    )
    _write(ws / "crates/tool/src/lib.rs", "pub fn tool() {}\n")
    _write(
        ws / "crates/other/Cargo.toml",
        '[package]\nname = "crate-other"\nversion = "0.1.0"\n',
    )
    _write(ws / "crates/other/src/lib.rs", "pub fn other() {}\n")
    return ws


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = _make_workspace(tmp_path)
    monkeypatch.setattr(rust_affected, "ROOT", ws)
    monkeypatch.setattr(rust_affected, "CONFIG", AffectedConfig())
    return ws


def test_source_change_reaches_normal_and_dev_dependents(workspace: Path):
    result = rust_affected.plan(["crates/lib/src/lib.rs"], pure_python=True)
    assert result == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-app", "crate-lib", "crate-tool"],
    }


def test_leaf_test_selects_member_and_its_dev_dependents_only(workspace: Path):
    assert rust_affected.diff_plan(["crates/lib/tests/integration.rs"]) == {
        "rust": True,
        "scope": "undecided",
        "crates": [],
    }
    result = rust_affected.plan(["crates/lib/tests/integration.rs"], pure_python=True)
    assert result == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-lib"],
    }
    # A crate with a build script can read any file, so its tests/ files propagate.
    _write(workspace / "crates/lib/build.rs", "fn main() {}\n")
    assert rust_affected.plan(["crates/lib/tests/integration.rs"], pure_python=True) == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-app", "crate-lib", "crate-tool"],
    }


def test_metadata_mode_uses_cargo_metadata_once(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    members, dependents = graph.workspace_graph(workspace)
    meta = {
        "workspace_members": list(members),
        "packages": [
            {
                "id": pid,
                "name": member["name"],
                "manifest_path": str(workspace / member["dir"] / "Cargo.toml"),
            }
            for pid, member in members.items()
        ],
        "resolve": {
            "nodes": [
                {
                    "id": pid,
                    "deps": [
                        {"pkg": dep, "dep_kinds": [{"kind": "dev" if pid == "crate-tool" else None}]}
                        for dep, revs in dependents.normal.items()
                        if pid in revs
                    ]
                    + [
                        {"pkg": dep, "dep_kinds": [{"kind": "dev"}]}
                        for dep, revs in dependents.dev.items()
                        if pid in revs
                    ],
                }
                for pid in members
            ]
        },
    }
    calls: list[tuple[list[str], object]] = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs.get("cwd")))
        return type("Done", (), {"returncode": 0, "stdout": json.dumps(meta), "stderr": ""})()

    monkeypatch.setattr(rust_affected.subprocess, "run", fake_run)
    result = rust_affected.plan(["crates/other/src/lib.rs"])
    assert result["scope"] == "some"
    assert "crate-other" in result["crates"]
    assert calls == [(["cargo", "metadata", "--format-version", "1"], workspace)]


def test_metadata_failure_reports_cargo_stderr(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        rust_affected.subprocess,
        "run",
        lambda *a, **k: type("Done", (), {"returncode": 101, "stdout": "", "stderr": " boom \n"})(),
    )
    with pytest.raises(SystemExit) as raised:
        rust_affected._metadata(Path("."))
    assert str(raised.value) == "rust-affected: cargo metadata failed: boom"


def test_non_rust_and_unowned_paths(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = AffectedConfig(
        non_rust_prefixes=("docs/",),
        non_rust_files=("README.md", "**/CHANGELOG.md"),
    )
    monkeypatch.setattr(rust_affected, "CONFIG", cfg)
    for path in ("README.md", "docs/guide.md", "crates/lib/CHANGELOG.md"):
        assert rust_affected.diff_plan([path]) == {"rust": False, "scope": "none", "crates": []}
        assert rust_affected.plan([path], pure_python=True) == {
            "rust": False,
            "scope": "none",
            "crates": [],
        }
    # Unowned Rust paths fail closed to every member.
    for path in ("crates/new/src/lib.rs", "crates/new/Cargo.toml"):
        assert rust_affected.diff_plan([path])["scope"] == "undecided"
        assert rust_affected.plan([path], pure_python=True) == {
            "rust": True,
            "scope": "all",
            "crates": [],
        }


def test_configured_root_invalidators_and_fail_closed_paths(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
):
    for path in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml"):
        assert rust_affected.diff_plan([path]) == {"rust": True, "scope": "all", "crates": []}
    cfg = AffectedConfig(
        root_invalidators=("Cargo.toml",),
        fail_closed_paths=("scripts/ci.sh",),
    )
    monkeypatch.setattr(rust_affected, "CONFIG", cfg)
    # rust-toolchain.toml is no longer configured as a root invalidator.
    assert rust_affected.plan(["rust-toolchain.toml"], pure_python=True) == {
        "rust": False,
        "scope": "none",
        "crates": [],
    }
    assert rust_affected.plan(["scripts/ci.sh"], pure_python=True) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }
    assert rust_affected.diff_plan(["scripts/ci.sh"]) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }


def test_extra_owners_and_include_str_readers(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        rust_affected,
        "CONFIG",
        AffectedConfig(extra_owners={"schemas/data.json": ("crate-lib",)}),
    )
    _write(
        workspace / "crates/tool/src/lib.rs",
        'pub const MANUAL: &str = include_str!("../../../docs/manual.md");\n',
    )
    data = workspace / "schemas/data.json"
    _write(data, "{}\n")
    assert rust_affected.diff_plan(["schemas/data.json"]) == {
        "rust": True,
        "scope": "undecided",
        "crates": [],
    }
    assert rust_affected.plan(["schemas/data.json"], pure_python=True) == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-app", "crate-lib", "crate-tool"],
    }
    _write(workspace / "docs/manual.md", "# manual\n")
    assert rust_affected.diff_plan(["docs/manual.md"]) == {
        "rust": True,
        "scope": "undecided",
        "crates": [],
    }
    assert rust_affected.plan(["docs/manual.md"], pure_python=True) == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-tool"],
    }
    _write(workspace / "docs/unused.md", "# unused\n")
    assert rust_affected.diff_plan(["docs/unused.md"]) == {
        "rust": False,
        "scope": "none",
        "crates": [],
    }
    assert rust_affected.plan(["docs/unused.md"], pure_python=True) == {
        "rust": False,
        "scope": "none",
        "crates": [],
    }


def test_workspace_graph_pure_python_handles_renames_and_fails_closed(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "crates/a/src").mkdir(parents=True)
    (ws / "crates/b/src").mkdir(parents=True)
    _write(
        ws / "Cargo.toml",
        '[workspace]\nmembers = ["crates/*"]\n'
        '[workspace.dependencies]\nrenamed-a = { package = "crate-a", path = "crates/a" }\n',
    )
    _write(ws / "crates/a/Cargo.toml", '[package]\nname = "crate-a"\nversion = "0.1.0"\n')
    _write(
        ws / "crates/b/Cargo.toml",
        '[package]\nname = "crate-b"\nversion = "0.1.0"\n'
        '[dev-dependencies]\nrenamed-a = { workspace = true }\n',
    )
    members, deps = graph.workspace_graph(ws)
    assert {m["name"] for m in members.values()} == {"crate-a", "crate-b"}
    normal = {pid: set() for pid in members}
    assert deps == (normal, {pid: (set() if pid != "crate-a" else {"crate-b"}) for pid in members})

    # Missing [workspace.dependencies] key must fail closed.
    _write(
        ws / "crates/b/Cargo.toml",
        '[package]\nname = "crate-b"\nversion = "0.1.0"\n'
        '[dependencies]\nmissing = { workspace = true }\n',
    )
    with pytest.raises(RuntimeError, match="workspace=true"):
        graph.workspace_graph(ws)

    # Implicit/unlisted in-workspace path dependency must fail closed.
    (ws / "shared").mkdir()
    _write(ws / "shared/Cargo.toml", '[package]\nname = "shared"\nversion = "0.1.0"\n')
    _write(
        ws / "crates/a/Cargo.toml",
        '[package]\nname = "crate-a"\nversion = "0.1.0"\n'
        '[dependencies]\nshared = { path = "../../shared" }\n',
    )
    _write(ws / "crates/b/Cargo.toml", '[package]\nname = "crate-b"\nversion = "0.1.0"\n')
    with pytest.raises(RuntimeError, match="not listed in \\[workspace\\]\\.members"):
        graph.workspace_graph(ws)

    # [patch] section must fail closed.
    _write(
        ws / "Cargo.toml",
        '[workspace]\nmembers = ["crates/a"]\n[patch.crates-io]\nfoo = { path = "crates/a" }\n',
    )
    with pytest.raises(RuntimeError, match=r"\[patch\]"):
        graph.workspace_graph(ws)


def test_affected_toml_loading_and_validation(tmp_path: Path):
    root = tmp_path / "repo"
    _write(
        root / "affected.toml",
        'root_invalidators = ["Cargo.toml"]\n'
        'non_rust_prefixes = ["docs/"]\n'
        'extra_owners = { "schemas/api.json" = ["crate-lib"] }\n'
        'examples_path = "examples"\n'
        'workflow_file = ".github/workflows/ci.yml"\n'
        'rust_jobs = ["rust", "rust-lint"]\n'
        'test_tools = ["crate-lib"]\n',
    )
    cfg = load_config(root=root)
    assert cfg.root_invalidators == ("Cargo.toml",)
    assert cfg.non_rust_prefixes == ("docs/",)
    assert cfg.extra_owners_for("schemas/api.json") == ("crate-lib",)
    assert cfg.examples_path == "examples/"
    assert cfg.workflow_file == ".github/workflows/ci.yml"
    assert cfg.rust_jobs == frozenset({"rust", "rust-lint"})
    assert cfg.test_tools == ("crate-lib",)

    _write(root / "bad.toml", 'unknown_key = ["x"]\n')
    with pytest.raises(ValueError, match="unknown key"):
        load_config(path=root / "bad.toml")
    with pytest.raises(ValueError, match="not found"):
        load_config(path=root / "missing.toml")


def test_workflow_job_scoping_is_end_to_end(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = AffectedConfig(
        workflow_file=".github/workflows/ci.yml",
        rust_jobs=frozenset({"rust"}),
    )
    monkeypatch.setattr(rust_affected, "CONFIG", cfg)
    workflow = workspace / ".github/workflows/ci.yml"
    _write(
        workflow,
        "name: CI\njobs:\n  docs:\n    runs-on: ubuntu-latest\n"
        "  rust:\n    runs-on: ubuntu-latest\n",
    )
    _init_repo(workspace)
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "base")
    base = _git(workspace, "rev-parse", "HEAD")

    # Editing only the docs job does not run Rust.
    _write(
        workflow,
        "name: CI\njobs:\n  docs:\n    runs-on: ubuntu-24.04\n"
        "  rust:\n    runs-on: ubuntu-latest\n",
    )
    _git(workspace, "commit", "-q", "-am", "docs job")
    docs_head = _git(workspace, "rev-parse", "HEAD")
    assert rust_affected.plan(paths=[".github/workflows/ci.yml"], base=base, head=docs_head, pure_python=True) == {
        "rust": False,
        "scope": "none",
        "crates": [],
    }
    assert rust_affected.diff_plan(
        paths=[".github/workflows/ci.yml"], base=base, head=docs_head
    ) == {"rust": False, "scope": "none", "crates": []}

    # Editing the rust job forces full scope.
    _write(
        workflow,
        "name: CI\njobs:\n  docs:\n    runs-on: ubuntu-24.04\n"
        "  rust:\n    runs-on: ubuntu-24.04\n",
    )
    _git(workspace, "commit", "-q", "-am", "rust job")
    rust_head = _git(workspace, "rev-parse", "HEAD")
    assert rust_affected.plan(paths=[".github/workflows/ci.yml"], base=base, head=rust_head, pure_python=True) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }
    assert rust_affected.plan(paths=[".github/workflows/ci.yml"], pure_python=True) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }


def test_examples_workspace_planning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ws = _make_workspace(tmp_path)
    _write(
        ws / "examples/Cargo.toml",
        '[workspace]\nmembers = ["demo"]\n'
        '[workspace.dependencies]\ncrate-lib = { path = "../crates/lib" }\n',
    )
    _write(
        ws / "examples/demo/Cargo.toml",
        '[package]\nname = "demo"\nversion = "0.1.0"\n'
        '[dependencies]\ncrate-lib = { workspace = true }\n',
    )
    _write(ws / "examples/demo/src/main.rs", "fn main() {}\n")
    _write(ws / "examples/Cargo.lock", "# lock\n")
    cfg = AffectedConfig(examples_path="examples/")
    monkeypatch.setattr(rust_affected, "ROOT", ws)
    monkeypatch.setattr(rust_affected, "CONFIG", cfg)
    assert rust_affected._example_inputs() == {"crate-lib"}
    assert rust_affected._plan_examples(["examples/demo/src/main.rs"], []) == ["demo"]
    assert rust_affected._plan_examples(["crates/lib/src/lib.rs"], ["crate-lib"]) == ["demo"]
    assert rust_affected._plan_examples(["crates/other/src/lib.rs"], ["crate-other"]) == []
    assert rust_affected._plan_examples(["examples/Cargo.toml"], []) == ["demo"]


def test_plan_waves_groups_overlaps_and_isolates_global_inputs(tmp_path: Path):
    ws = _make_workspace(tmp_path)
    _init_repo(ws)
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "base")
    base = _git(ws, "rev-parse", "HEAD")

    def branch(name: str, rel: str, content: str) -> dict[str, str]:
        _git(ws, "checkout", "-q", "-b", name, "main")
        _write(ws / rel, content)
        _git(ws, "add", "-A")
        _git(ws, "commit", "-q", "-m", name)
        sha = _git(ws, "rev-parse", "HEAD")
        _git(ws, "checkout", "-q", "main")
        return {"label": name, "ref": name, "sha": sha}

    candidates = [
        branch("a", "crates/lib/src/lib.rs", "pub fn lib() -> i32 { 2 }\n"),
        branch("b", "crates/lib/src/lib.rs", "pub fn lib() -> i32 { 3 }\n"),
        branch("c", "crates/other/src/lib.rs", "pub fn other() { }\n"),
        branch("global", "Cargo.lock", "# lock\n"),
        branch("docs", "notes.md", "notes\n"),
    ]
    waves = rust_affected.plan_waves(ws, base, candidates, config=AffectedConfig())
    assert waves == [
        {"kind": "train", "branches": ["a", "b"], "overlap": ["crate-app", "crate-lib", "crate-tool"]},
        {"kind": "independent", "branches": ["c"], "overlap": []},
        {"kind": "independent", "branches": ["docs"], "overlap": []},
        {"kind": "isolate", "branches": ["global"], "inputs": ["Cargo.lock"]},
    ]


def test_cli_flags_and_ci_outputs(workspace: Path, capsys):
    assert rust_affected.main(["--root", str(workspace), "--all"]) == 0
    assert json.loads(capsys.readouterr().out) == {"rust": True, "scope": "all", "crates": []}

    _init_repo(workspace)
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "base")
    base = _git(workspace, "rev-parse", "HEAD")
    _write(workspace / "crates/other/src/lib.rs", "pub fn other() {}\n// changed\n")
    _git(workspace, "commit", "-q", "-am", "change")
    head = _git(workspace, "rev-parse", "HEAD")

    assert rust_affected.main(
        ["--root", str(workspace), "--base", base, "--head", head, "--diff-only"]
    ) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "undecided"
    assert rust_affected.main(
        ["--root", str(workspace), "--base", base, "--head", head, "--no-cargo"]
    ) == 0
    assert json.loads(capsys.readouterr().out) == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-other"],
    }
    assert rust_affected.main(
        ["--root", str(workspace), "--base", base, "--head", head, "--pure-python", "--ci"]
    ) == 0
    out = capsys.readouterr().out
    assert "scope=some" in out
    assert 'crates=["crate-other"]' in out
    assert "examples=false" in out
    assert "test_tools=false" in out


def test_pure_python_never_invokes_cargo(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        rust_affected,
        "_metadata",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cargo metadata must not run")),
    )
    got = rust_affected.plan(["crates/lib/src/lib.rs"], pure_python=True)
    assert got["scope"] == "some"

def _add_examples_workspace(ws: Path) -> None:
    _write(
        ws / "examples/Cargo.toml",
        '[workspace]\nmembers = ["demo"]\n'
        '[workspace.dependencies]\ncrate-lib = { path = "../crates/lib" }\n',
    )
    _write(
        ws / "examples/demo/Cargo.toml",
        '[package]\nname = "demo"\nversion = "0.1.0"\n'
        '[dependencies]\ncrate-lib = { workspace = true }\n',
    )
    _write(ws / "examples/demo/src/main.rs", "fn main() {}\n")
    _write(ws / "examples/Cargo.lock", "# lock\n")


def test_ci_all_and_root_invalidator_include_configured_examples(
    workspace: Path, tmp_path: Path, capsys
):
    _add_examples_workspace(workspace)
    config = tmp_path / "affected.toml"
    _write(config, 'examples_path = "examples/"\n')

    assert rust_affected.main(
        ["--root", str(workspace), "--config", str(config), "--all", "--ci"]
    ) == 0
    fields = dict(line.split("=", 1) for line in capsys.readouterr().out.strip().splitlines())
    assert fields["scope"] == "all"
    assert fields["examples"] == "true"
    assert json.loads(fields["example_crates"]) == ["demo"]

    _init_repo(workspace)
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "base")
    base = _git(workspace, "rev-parse", "HEAD")
    _write(workspace / "Cargo.toml", '[workspace]\nmembers = ["crates/*"]\nresolver = "2"\n# changed\n')
    _git(workspace, "commit", "-q", "-am", "root invalidator")
    head = _git(workspace, "rev-parse", "HEAD")
    assert rust_affected.main(
        [
            "--root",
            str(workspace),
            "--config",
            str(config),
            "--base",
            base,
            "--head",
            head,
            "--pure-python",
            "--ci",
        ]
    ) == 0
    fields = dict(line.split("=", 1) for line in capsys.readouterr().out.strip().splitlines())
    assert fields["scope"] == "all"
    assert fields["examples"] == "true"
    assert json.loads(fields["example_crates"]) == ["demo"]


def test_fail_closed_paths_win_over_member_ownership(workspace: Path):
    cfg = AffectedConfig(fail_closed_paths=("crates/app/build.rs",))
    assert rust_affected.diff_plan(["crates/app/build.rs"], config=cfg) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }
    assert rust_affected.plan(["crates/app/build.rs"], pure_python=True, config=cfg) == {
        "rust": True,
        "scope": "all",
        "crates": [],
    }


def test_diff_plan_marks_member_owned_non_rust_build_inputs_undecided(workspace: Path):
    _write(workspace / "crates/app/schema.json", "{}\n")
    _write(workspace / "scripts/helper.txt", "helper\n")
    _write(workspace / "docs/notes.md", "notes\n")
    assert rust_affected.diff_plan(["crates/app/schema.json"]) == {
        "rust": True,
        "scope": "undecided",
        "crates": [],
    }
    assert rust_affected.plan(["crates/app/schema.json"], pure_python=True) == {
        "rust": True,
        "scope": "some",
        "crates": ["crate-app"],
    }
    for outside in ("scripts/helper.txt", "docs/notes.md"):
        assert rust_affected.diff_plan([outside]) == {
            "rust": False,
            "scope": "none",
            "crates": [],
        }


def test_readme_affected_toml_example_parses():
    readme = Path(__file__).resolve().parents[1] / "README.md"
    text = readme.read_text(encoding="utf-8")
    start = text.index("```toml\n") + len("```toml\n")
    end = text.index("\n```", start)
    table = tomllib.loads(text[start:end])
    cfg = config_from_mapping(table)
    assert cfg.root_invalidators == ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")
    assert cfg.examples_path == "examples/"
    assert cfg.extra_owners_for("schemas/api.json") == ("crate-api",)
    assert cfg.extra_owners_for("contracts/foo.proto") == ("crate-proto", "crate-client")


def test_cli_affected_config_controls_diff_plan(workspace: Path, tmp_path: Path, capsys):
    _init_repo(workspace)
    _write(workspace / "docs/guide.md", "guide\n")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "base")
    base = _git(workspace, "rev-parse", "HEAD")
    _write(workspace / "docs/guide.md", "updated\n")
    _git(workspace, "commit", "-q", "-am", "docs")
    head = _git(workspace, "rev-parse", "HEAD")
    config = tmp_path / "affected.toml"
    _write(config, 'non_rust_prefixes = ["docs/"]\n')
    assert rust_affected.main(
        [
            "--root",
            str(workspace),
            "--config",
            str(config),
            "--base",
            base,
            "--head",
            head,
            "--diff-only",
        ]
    ) == 0
    assert json.loads(capsys.readouterr().out) == {
        "rust": False,
        "scope": "none",
        "crates": [],
    }


def test_workspace_graph_keeps_explicit_member_under_excluded_dir(tmp_path: Path):
    ws = tmp_path / "ws"
    _write(
        ws / "Cargo.toml",
        '[workspace]\n'
        'members = ["crates/*", "extras/kept"]\n'
        'exclude = ["extras", "crates/ignored"]\n'
        'resolver = "2"\n',
    )
    _write(ws / "crates/lib/Cargo.toml", '[package]\nname = "crate-lib"\nversion = "0.1.0"\n')
    _write(ws / "crates/ignored/Cargo.toml", '[package]\nname = "crate-ignored"\nversion = "0.1.0"\n')
    _write(ws / "extras/kept/Cargo.toml", '[package]\nname = "crate-kept"\nversion = "0.1.0"\n')
    _write(ws / "extras/skipped/Cargo.toml", '[package]\nname = "crate-skipped"\nversion = "0.1.0"\n')

    members, _ = graph.workspace_graph(ws)
    names = {meta["name"] for meta in members.values()}
    assert names == {"crate-lib", "crate-kept"}

