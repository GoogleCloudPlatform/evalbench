# Verification playbook

How to actually run EvalBench's checks, and what a healthy result looks like.

## Contents

- [Environment prerequisites](#environment-prerequisites)
- [The checks](#the-checks)
- [Verifying things pytest cannot see](#verifying-things-pytest-cannot-see)
- [Judging test quality, not just test presence](#judging-test-quality-not-just-test-presence)

## Environment prerequisites

Three things bite before any test runs.

### 1. Protobuf stubs must stay in sync with `.proto` files

Generated stubs under `evalbench/evalproto/` are tracked in git for wheel
packaging (#589), while `.github/workflows/pytest.yml` and the Dockerfile run
`make proto` on every run. Because `verify-package.yml` builds wheels directly
from git without running `protoc`, PRs that edit `evalbench/evalproto/*.proto`
must also commit regenerated `*_pb2*.py`/`*.pyi` stubs. Run `make proto`
locally whenever `.proto` files change or committed stubs drift from them:

```bash
make proto
```

Equivalent to what CI runs (`.github/workflows/pytest.yml`):

```bash
python -m grpc_tools.protoc \
  --proto_path=evalbench/evalproto \
  --python_out=evalbench/evalproto \
  --pyi_out=evalbench/evalproto \
  --grpc_python_out=evalbench/evalproto \
  --experimental_editions evalbench/evalproto/*.proto
```

### 2. PYTHONPATH must include `evalbench/`

Imports across the codebase are relative to the `evalbench/` package directory
(`from scorers import ...`, not `from evalbench.scorers import ...`). CI sets:

```
PYTHONPATH: $GITHUB_WORKSPACE/evalbench:$GITHUB_WORKSPACE
```

Locally, running pytest from inside `evalbench/` achieves the same thing.

### 3. Eager imports mean one missing dep fails the whole collection

`generators/models/__init__.py` imports every generator at module load, so a
single missing dependency breaks collection for unrelated tests — and it
surfaces one package at a time.

The supported path is `uv` (requires Python `>=3.11`; `dev` dependency group
includes `pycodestyle` and `pytest`):

```bash
uv venv && source .venv/bin/activate && uv sync --all-packages
```

On a machine behind a corporate pip proxy:

```bash
python -m pip install <pkg> --index-url https://pypi.org/simple
```

## The checks

### Unit tests (`.github/workflows/pytest.yml`)

```bash
cd evalbench && SKIP_CLOUD_TESTS=true python -m pytest test -q
```

Target `test` explicitly (matching CI's `pytest evalbench/test`). Running
`pytest` at `evalbench/` root also collects `util/test_setup_databases.py`,
which imports `evalbench.util.flags` alongside `util.flags` and triggers
`absl.flags.DuplicateFlagError`.

Targeted, while iterating:

```bash
cd evalbench && python -m pytest test/trajectory_matcher_test.py -vv
```

CI equivalent (runs on GitHub-hosted `ubuntu-latest` with Python 3.11 and
`SKIP_CLOUD_TESTS=true`, since GitHub runners have no GCP credentials):

```bash
PYTHONPATH="$PWD/evalbench:$PWD" SKIP_CLOUD_TESTS=true uv run --with pytest pytest evalbench/test -vv
```

`make test` runs the same suite through `nox`.

### Style — a required CI check (`.github/workflows/main.yml`)

```bash
pycodestyle . --config=.pycodestyle
```

`.github/workflows/main.yml` runs this on Python `3.11` (matching
`pyproject.toml`'s `requires-python = ">=3.11"`). `.pycodestyle` ignores
`E402, E501, W503, W504`, caps lines at 160, and excludes `evalbench/evalproto`.
`make style` additionally excludes `evalbench/lib*`.

### Packaging & wheel verification (`.github/workflows/verify-package.yml`)

Runs on every PR to `main`: builds wheel + sdist (`uv build`), checks PyPI
metadata (`uvx twine check --strict dist/*`), installs both into clean `/tmp`
venvs outside the source tree, runs `.ci/verify_package.py` to import every
module, and smoke-tests `uvx --from dist/*.whl google-evalbench --help`.

When a PR adds new modules, data files, or edits `pyproject.toml`, verify this
path — an import that works from the repo root can fail from an installed wheel.

### Viewer verification (`.github/workflows/viewer.yml`)

Triggers on PRs touching `viewer/**`, `uv.lock`, `.ci/verify_viewer.py`, or
`.ci/fixtures/viewer_results/**`. Runs:

```bash
uv run --all-packages python .ci/verify_viewer.py
```

and boots `viewer/run_frontend.sh` with gunicorn to verify the server answers on
port `3000`. Note `--all-packages` is required because `viewer` is a `uv`
workspace member, not a root dependency.

### Cross-platform binary build (`.github/workflows/release.yml`)

Triggers on PRs touching `uv.lock`, `pyproject.toml`, `pyinstaller.spec`, or
`.github/workflows/release.yml`. Builds and smoke-tests (`--help`) PyInstaller
binaries on `ubuntu-latest`, `macos-latest`, and `windows-latest` using pinned
PyInstaller versions on Python `3.12`.

### Baseline & cloud-backed tests

Do not assume a hardcoded test count — derive the baseline on `main` when
comparing local runs and report deltas, not raw red/green.

Two modes exist:

- **Offline / GitHub Actions mode (`SKIP_CLOUD_TESTS=true`)**: skips cloud-only
  tests (`spanner_test.py`, `bigtable_test.py`, etc.). The entire offline suite
  must pass with zero failures.
- **Full-credentials mode (Cloud Build `.ci/build.cloudbuild.yaml` or local ADC)**:
  `alloydb_test.py`, `spanner_test.py`, `bigtable_test.py`, `mongodb_test.py`,
  and GCP-backed scorer tests require `gcloud auth application-default login`
  and:

  ```bash
  export EVAL_GCP_PROJECT_ID=your_project_id
  export EVAL_GCP_PROJECT_REGION=us-central1
  ```

  Cloud Build `.ci/build.cloudbuild.yaml` is the only CI job that runs
  `bigtable_test.py` and `spanner_test.py`. Locally, `bigtable_test.py` may fail
  with `PermissionDenied` if the Bigtable Admin API is not enabled on the active
  project.

A skip is not a pass. If a change touches a dialect or cloud service whose tests
skipped, say so and mark it unverified.

## Verifying things pytest cannot see

### Run-config / model-config / dataset changes

No Python test loads these. Validate manually:

```bash
python -c "from pyaml_env import parse_config; import json; \
  print(json.dumps(parse_config('datasets/bat/example_run_config.yaml'), indent=2))"
```

Then check required keys against the docs:

- `docs/configs/run-config.md` — orchestrator, scorers, runners, reporting
- `docs/configs/model-config.md` — generator, env, setup (mcp_servers, extensions, skills)
- `docs/configs/dataset-config.md` and `docs/configs/agentic-dataset-config.md`
- `docs/scorers.md` — every scorer's config options

A scorer key that isn't registered in `DEFAULT_SCORERS` (in `scorers/score.py`)
or marked `delegated: true` is silently ignored at runtime — no error, just a
missing metric. Check `scorers/score.py` to confirm it lands.

### Local gRPC server/client smoke check (without ALTS)

When a change touches `eval_server.py`, `eval_service.py`, `eval_client.py`,
`util/bindhost.py`, or `util/health.py`, remember that ALTS is unavailable
outside GCP (#336, #722). Start the server with `--localhost` (binds
`127.0.0.1:50051`) and connect with `EVALBENCH_INSECURE=true`:

```bash
PYTHONPATH="$PWD/evalbench:$PWD/evalbench/evalproto" \
  python evalbench/eval_server.py --localhost &
EVALBENCH_INSECURE=true python .ci/release/wait_for_grpc.py --timeout 30 --insecure
curl -sf http://127.0.0.1:8000/readyz
```

If starting the server with `--localhost` inside a container that publishes port
`50051`, also set `EVALBENCH_HOST=0.0.0.0`. For local containerized K8s runs,
EvalBench refuses local kubeconfig unless `EVALBENCH_ALLOW_LOCAL_KUBECONFIG=1`
is set (#752).

### A real single-scenario run

Only when tests genuinely can't cover the path, and only after asking the user
(runs cost money and can take a long time):

```bash
export EVAL_CONFIG=datasets/<your>/run_config.yaml
./evalbench/run.sh
```

Force sequential execution first so failures are legible:

```yaml
runners:
  agent_runners: 1
```

If a previous run's sandbox state is suspect:

```bash
rm -rf .venv/fake_home .venv/fake_home_claude .venv/fake_home_agy
```

### Benign noise

`unknown format "google-duration" ignored` in stdout is a harmless JSON-schema
draft warning. Don't report it as a finding.

## Judging test quality, not just test presence

A green suite proves less than it looks. For each new or modified test, check:

- **Mutation check — it would fail without the fix (#568, #633, #766).** Trace
  reverting the key guard (for example replacing `setdefault` with plain
  assignment, dropping a lock, or removing a validation branch) and confirm the
  test fails. Pin the real regression symptom (such as an HTTP `401` rejection)
  and cover failure paths of mocked helpers (such as a failing `git clone`).
- **It asserts on values, not just absence of exceptions.** `self.assertEqual(score, 100.0)`
  beats "it ran".
- **Deterministic concurrency and end-to-end contract tests (#766).** Test
  thread races with `threading.Barrier` rather than `time.sleep`, and test
  evaluator-to-scorer handoffs end-to-end instead of hand-crafted dicts alone.
- **No production guards added solely for test shortcuts (#707).** Reject
  `hasattr` checks added to production code only to accommodate `object.__new__`
  test shortcuts. Fix the test fixture instead.
- **It stubs the model, CLI or database.** A test that reaches a live Vertex
  endpoint is non-deterministic, slow, and will fail in CI. Existing patterns:
  `util/fake_mcp_server.py`, and the autouse stubs opted out of by the
  `real_agy_install` and `real_agy_probe` markers in `pyproject.toml`.
- **It covers the failure path.** Scorers get malformed input in production —
  empty trajectories, `None` results, errors from the generated query.
- **It matches house style.** Tests are `unittest.TestCase` classes in
  `evalbench/test/<subject>_test.py`, with the `sys.path.append` preamble that
  makes the package importable when run directly.

### Empirical evidence for CI-blind paths

GitHub Actions runs offline (`SKIP_CLOUD_TESTS=true`) and does not trigger Cloud
Build pipelines. Ask for real-run evidence from the **current** revision when a
PR changes:

- **BigQuery schemas or multi-trial reporting** — live write verification with
  `num_trials > 1` (`#716`, `#729`).
- **Cloud Build configs (`.ci/*.cloudbuild.yaml`)** — manual trigger or dry-run
  verification because PR checks do not run them (`#643`).
- **LLM judge prompts** — multi-run stability comparison showing score variance
  before and after the prompt change (`#685`).
- **GKE, harness credential, or containerization flows** — verified output from
  the affected runtime (GKE and/or local, `#617`, `#703`, `#709`, `#715`).
