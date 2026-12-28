# toshi-cargo-ci-kit

Zero-dependency Python 3.11+ toolkit for Cargo workspace CI:

- deterministic git-blob mtime stamping for immutable Copy-on-Write (CoW) Cargo seeds;
- worker checkout preparation with safe CoW target seeding and atomic seed refresh;
- affected-crate planning from a changed-path list, git diff, or CI merge queue;
- local integration landing trains with conflict filtering and O(log N) gate bisection;
- GitHub Actions cache pruning;
- external-package `Cargo.lock` hashing and diff classification;
- JUnit slow-test summaries.

The runtime package uses the Python standard library only (no third-party runtime dependencies).
`pytest` and `ruff` are optional development dependencies.

## Install

```bash
python3 -m pip install .
# development:
python3 -m pip install -e ".[dev]"
```

The project installs one umbrella CLI (`cargo-ci-kit`) plus one console script per tool:
`blob-mtime`, `worker-context`, `seed-refresh`, `landing-train`, `cache-prune`,
`lock-diff`, `slow-tests`, and `rust-affected`.

Module entry points also work without installation:

```bash
PYTHONPATH=src python3 -m cargo_ci_kit --help
PYTHONPATH=src python3 -m cargo_ci_kit rust-affected --help
```

## Subcommands

### `cargo-ci-kit blob-mtime` (module `cargo_ci_kit.git_blob_mtime`)

Deterministic git-blob mtime stamping for CoW Cargo target seeds. Uses exact Git blob SHA
equality so unchanged workspace crates stay `Fresh` while modified, added, or dirty files
get `mtime > built_at + 1`.

```bash
cargo-ci-kit blob-mtime --repo <repo> prepare-seed [--t-base EPOCH]
cargo-ci-kit blob-mtime --repo <repo> finalize-seed --manifest <seed-blobs.tsv> [--t-base EPOCH]
cargo-ci-kit blob-mtime --repo <repo> apply --manifest <seed-blobs.tsv> [--root-invalidator PATH ...]
```

- `prepare-seed`: refuses dirty trees; stamps every clean tracked regular file to `t_base`
  (default `1700000000`).
- `finalize-seed`: refuses dirty trees; records `t_base`, `built_at` (`now + 1`),
  SHA-256 of `rustc -vV`, `HEAD`, and every tracked `(blob_sha, path)` atomically.
- `apply`: fail-closed no-op on a missing/invalid manifest or `rustc -vV` mismatch. Matching
  clean blobs are stamped to `t_base`; changed files are made newer than `built_at`. A stale-seed
  warning is emitted on self-hosted runners when many files changed or a root invalidator changed.
  Root invalidator defaults are generic (`Cargo.lock`, `Cargo.toml`, `rust-toolchain.toml`);
  `--root-invalidator` adds extra files or directory prefixes (ending in `/`).

### `cargo-ci-kit worker-context` (module `cargo_ci_kit.worker_context`)

Prepares an already-landed worker checkout without destroying local work and prints a JSON
summary including the recommended bounded Cargo environment.

```bash
cargo-ci-kit worker-context [--branch NAME] [--base origin/main]
    [--seed-target DIR] [--seed-manifest FILE] [--seed-name NAME]
    [--allow-full-copy] [--no-seed]
```

- Without `--branch`, inspects and reports only. With `--branch`, refuses the main clone,
  non-linked worktrees, symlinked/non-directory `target/`, dirty worktrees, and unintegrated
  HEAD; then switches to a fresh branch at `--base`.
- CoW seed discovery precedence: `--seed-target` → `CARGO_SEED_TARGET_DIR` →
  `${XDG_CACHE_HOME:-~/.cache}/<seed-name>` (default seed name `cargo-ci-seed`, overridable
  by `--seed-name` or `CARGO_CI_SEED_NAME`). `--no-seed` disables default discovery.
- Seed copies go to a unique staging directory and are published only after `git_blob_mtime apply`
  succeeds. `target/` is never symlinked or shared. On macOS, `clonefile(2)` is used and
  failures fail closed unless `--allow-full-copy` is passed. On Linux, `cp -a --reflink=always`
  is tried; full copy is opt-in.
- `CARGO_BUILD_JOBS` wins over `CARGO_CI_BUILD_JOBS` (default `8`). Warm/seeded checkouts
  default `CARGO_INCREMENTAL=1` and `SCCACHE_DISABLE=1` without overriding explicit values.
- Generation targets under `generations/<id>/target` are protected by a shared `flock` reader
  lock (`.reader.lock`) so refresh cleanup never removes a generation in use.

### `cargo-ci-kit seed-refresh` (module `cargo_ci_kit.seed_refresh`)

Atomically refreshes a persistent CoW Cargo target seed from a trusted base ref.

```bash
cargo-ci-kit seed-refresh [--seed-dir DIR] [--seed-name NAME] [--base origin/main]
    [--packages a,b] [--profile NAME] [--cmd COMMAND] [--dry-run] [--status]
```

- `--status` reports seed presence, manifest metadata, base SHA, and reflink support without
  writing anything. `--dry-run` resolves the base SHA and validates destinations without
  creating a worktree.
- Refuses any seed destination overlapping a registered git worktree.
- Builds the base in a temporary detached worktree, stages into `<seed_dir>/.staging-*`, runs
  `git_blob_mtime finalize-seed`, and publishes `generations/<base12>-<token>` followed by an
  atomic `current` symlink flip under `.refresh.lock`. Failed builds leave the previous seed
  untouched. Old generations with an active reader lock are skipped, not deleted.
- `--cmd` overrides the build command; default is `cargo test --no-run --locked --workspace`
  (or `-p <package>` for each comma-separated `--packages` entry) with optional `--profile`.

### `cargo-ci-kit landing-train` (module `cargo_ci_kit.landing_train`)

Integrates candidate branches/PRs onto a base ref in a throwaway detached worktree, filters
textual conflicts, runs gates once on the combined tree, and bisects failures in O(log N).

```bash
cargo-ci-kit landing-train --base main --branches feat/a feat/b
    [--prs 12 34] [--verify] [--verify-cmd COMMAND ...]
    [--gate-cmd COMMAND ...] [--worktree-root DIR] [--affected-config affected.toml]
    [--seed-target DIR] [--seed-manifest FILE] [--allow-full-copy]
    [--train-branch NAME] [--repo PATH] [--dry-run] [--json]
```

- `--verify` runs `--verify-cmd` values when supplied, otherwise `cargo check --workspace`.
  `--gate-cmd` commands are appended and repeatable; `args.gate_cmd` is never mutated.
- `--dry-run` resolves refs, prints a wave plan, and creates no worktree or ref updates.
- Wave planning uses the generic affected-crate planner: candidates touching overlapping crates
  train together; changes to configured root invalidators / `Cargo.toml` / `build.rs` isolate
  alone; independent trees stay independent. Phase B adapters can supply a repository-specific
  planner returning the same wave shape.
- The main clone and existing worktrees are never modified; the throwaway worktree is always
  removed. A gate that dirties tracked files fails. Cargo/nextest/mold concurrency is bounded
  via `CARGO_BUILD_JOBS` without mutating `RUSTFLAGS`.
- When `CARGO_TARGET_DIR` would live under `/tmp` with less than 8 GiB free and a gate invokes
  cargo/mise, the train refuses unless `--worktree-root` or `CARGO_CI_LANDING_ROOT` points at a
  disk filesystem.

### `cargo-ci-kit cache-prune` (module `cargo_ci_kit.cache_prune`)

Prunes superseded GitHub Actions caches. Dry-run by default; only `--apply` deletes.

```bash
cargo-ci-kit cache-prune --repo OWNER/REPO --token TOKEN
    [--apply] [--json] [--target-prefix PREFIX ...] [--legacy-prefix PREFIX ...]
```

Rules:

1. Delete caches for `refs/pull/<n>/merge` when PR <n> is closed.
2. Delete caches for `gh-readonly-queue` refs that no longer exist.
3. On `refs/heads/main` only: for each configured `--target-prefix` and for
   `cargo-registry-<os>-<arch>-` buckets independently, keep the newest 2 by
   `(created_at, id)` plus entries accessed after the newest was created; delete the rest.
4. Delete any cache (any ref) whose key starts with a configured `--legacy-prefix`
   (defaults: `sccache/`, `cargo-target-`, `v0-rust-`).

`--target-prefix` defaults to empty, so target-cache retention is explicit per repository.
`--repo` / `--token` default to `GITHUB_REPOSITORY` / `GITHUB_TOKEN` and the token is never
printed. Deletes run concurrently with bounded retries; a 404 on delete is counted as already gone.

### `cargo-ci-kit lock-diff` (module `cargo_ci_kit.cargo_lock_diff`)

External-package `Cargo.lock` hashing and diff classification.

```bash
cargo-ci-kit lock-diff [--root PATH] [--extra-lock REL_PATH ...]
cargo-ci-kit lock-diff [--root PATH] [--lock REL_PATH] --base REF [--head REF]
```

- Without `--base`: prints a SHA-256 key over external packages in `Cargo.lock`, optional
  `--extra-lock` files, and `rust-toolchain.toml`. Workspace-internal dependency-edge changes
  do not change the key; external version/checksum changes do.
- With `--base`: prints JSON `{"global": bool, "touched_workspace_packages": [...]}`.
  Only workspace-internal dependency edges changed => `global=false` with the changed package
  names; external changes, member additions/removals/version bumps, unreadable refs, or
  malformed TOML fail closed to `global=true`.

### `cargo-ci-kit slow-tests` (module `cargo_ci_kit.summarize_slow_tests`)

Summarizes the slowest test cases from nextest's JUnit XML and warns on slow-test creep.

```bash
cargo-ci-kit slow-tests --junit path/to/junit.xml [--top N] [--warn-seconds SECONDS]
    [--allowlist TEST ...] [--allowlist-file FILE]
```

Writes a compact table plus total CPU-seconds to `GITHUB_STEP_SUMMARY` when set, and emits
`::warning::` for non-allowlisted tests exceeding `--warn-seconds` (default 20s). Always exits 0
for missing or corrupt JUnit files so it never masks real test failures. Allowlist defaults to
empty; `--allowlist-file` accepts one test name per line (`#` comments allowed).

### `cargo-ci-kit rust-affected` (module `cargo_ci_kit.rust_affected`)

Plans which Rust workspace crates a change affects.

```bash
cargo-ci-kit rust-affected --all
cargo-ci-kit rust-affected --base <sha> [--head <sha>] [--diff-only]
    [--pure-python|--no-cargo] [--ci] [--expand-sparse]
    [--root PATH] [--config affected.toml]
```

Prints `{"rust": bool, "scope": "all"|"some"|"none"|"undecided", "crates": [...]}`.

- A changed file runs its owning workspace member plus normal/build dependents and one dev-edge
  dependent set. A change under a member's `tests/` that no other target compiles runs that
  member alone (build scripts make it propagate).
- `include_str!` / `include_bytes!` / `path = "..."` literals make the including member a
  dependent of the included file even when Cargo has no dependency edge.
- Root invalidators run every crate. Unowned Rust paths (`.rs`, `Cargo.toml`, or configured
  `rust_prefixes`) and `fail_closed_paths` fail closed. Configured `non_rust_*` paths are
  ignored before ownership checks.
- `Cargo.lock` changes use external-package classification when a `--base` ref is available:
  workspace-only edge changes scope to the touched package, external changes scope `all`.
- Optional workflow-job scoping: if `workflow_file` and `rust_jobs` are configured, edits to
  that workflow file only force `all` when they touch a Rust job or top-level config; without a
  base ref the workflow file still fails closed to `all`.
- `--pure-python` / `--no-cargo` resolves the workspace graph directly from `Cargo.toml`
  manifests with `tomllib` (no `cargo metadata` or Rust toolchain needed) and fails closed on
  malformed manifests, missing members, missing workspace dependencies, unlisted in-workspace
  path dependencies, `[patch]` sections, or name mismatches.
- `--diff-only` answers from the diff without a Rust toolchain, returning scope `undecided`
  when only metadata can decide ownership. `--ci` emits GitHub step outputs:
  `scope=`, `crates=`, `test_tools=`, `examples=`, `example_crates=`.
- Optional separate examples workspace (`examples_path`): example crates are linked to the root
  workspace crates their resolved feature/dependency graph actually compiles; changes to the
  examples manifest/lockfile fail closed to all examples; configured
  `examples_fail_closed_files` do the same.

## `affected.toml` configuration format

The planner looks for `<repo>/affected.toml` automatically or accepts `--config PATH`.
All keys are optional; unknown keys are rejected. Every path is repo-relative POSIX. Entries
ending in `/` are directory prefixes, entries containing `*?[` are shell globs, and other
entries match exactly.

```toml
# Files or directory prefixes that invalidate every workspace crate.
# Generic Cargo defaults shown; replace/extend for your repository.
root_invalidators = ["Cargo.toml", "Cargo.lock", "rust-toolchain.toml"]

# Directories that are always Rust-shaped even when no member owns the path.
rust_prefixes = ["tools/xtask/"]

# Paths that are not Rust and are skipped before ownership checks.
non_rust_prefixes = ["docs/", "web/"]
non_rust_files = ["README.md", "**/AGENTS.md"]
non_rust_schemas = ["schemas/known-non-rust.schema.json"]

# Any matching path fails closed to scope "all" (e.g. CI helper scripts).
fail_closed_paths = ["scripts/ci.sh"]

# Optional standalone examples workspace (directory relative to repo root).
examples_path = "examples/"
examples_fail_closed_files = ["scripts/check-examples.sh"]

# Optional workflow-job scoping for one workflow file.
workflow_file = ".github/workflows/ci.yml"
rust_jobs = ["rust", "rust-lint"]

# Crates whose presence enables a test-tools CI output flag.
test_tools = ["crate-cli"]
# Main lockfile path (default "Cargo.lock").
lockfile = "Cargo.lock"

# External inputs and the workspace crates that read them.
# Keep tables after all top-level keys.
[extra_owners]
"schemas/api.json" = ["crate-api"]
"contracts/" = ["crate-proto", "crate-client"]
```

Library use example:

```python
from pathlib import Path
from cargo_ci_kit.rust_affected import AffectedConfig, load_config, plan

config = load_config(root=Path("."))
result = plan(["crates/core/src/lib.rs"], pure_python=True, config=config)
print(result)  # {"rust": True, "scope": "some", "crates": [...]}
```

## Phase B adapter notes

- `rust_affected.plan/diff_plan/plan_waves` accept an explicit `AffectedConfig` (or load
  `affected.toml`), so a repository-specific adapter only needs to supply config plus optional
  extra source-reader hooks.
- `landing_train.run_train` delegates wave planning to `rust_affected.plan_waves(repo, base,
  candidates, config=...)`; replace that call or monkeypatch the function to plug in a custom
  planner with the same `{"kind", "branches", "overlap"|"inputs"}` shape.
- `worker_context` and `seed_refresh` expose seed directory/name resolution helpers
  (`default_seed_dir`, `default_seed_paths`, `resolve_seed_paths`) for hosts that pin a
  custom cache root or `CARGO_SEED_TARGET_DIR`.
- `cargo_lock_diff.external_registry_key(root, extra_locks=...)` accepts additional lockfiles
  without hardcoded repository paths.

## Development

```bash
python3 -m pip install -e ".[dev]"
ruff check src tests
pytest -q
PYTHONPATH=src python3 -m cargo_ci_kit --help
```

Tests use real temporary git repositories, real `flock`/symlink/mtime/diff/graph assertions,
and neutral fixtures only.

## License

Apache-2.0 OR MIT. See `LICENSE-APACHE` and `LICENSE-MIT`.