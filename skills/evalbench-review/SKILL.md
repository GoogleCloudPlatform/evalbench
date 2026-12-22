---
name: evalbench-review
description: >-
  Review a change in the EvalBench repo across four axes: (a) verification
  (tests, style, CI gates), (b) architecture & runtime contracts (base classes,
  registration, PYTHONPATH imports, security & sandbox isolation, multi-trial,
  concurrency, ALTS/gRPC transport, Google Managed MCP auth, local runs), (c)
  build & deployment (Docker/Podman image, GKE prod/test/worker pools, Cloud
  Run, Cloud Build, wheel/PyInstaller packaging), and (d) PR hygiene and code
  health. Use for reviewing a working diff, branch against main, or PR touching
  scorers, generators, eval_server/eval_client, evaluators, container runners,
  orchestrators, work items, datasets, configs, reporting, viewer, CI workflows,
  Dockerfile, Makefile, run scripts, or k8s manifests.
allowed-tools: Read, Grep, Glob, Bash(git diff *), Bash(git log *), Bash(git status *), Bash(git merge-base *), Bash(git stash list), Bash(python -m pytest *), Bash(python -m grpc_tools.protoc *), Bash(pycodestyle *), Bash(make proto), Bash(uv lock --check), Bash(docker build *), Bash(gh pr view *), Bash(gh pr diff *)
---

# EvalBench code review

Review a change on four axes, in this order. **Verification comes first** — an
architecturally beautiful change that doesn't run is still broken, and running
the code surfaces real defects that reading alone will not.

1. **Does it work?** Prove it by execution when running locally, or trace
   execution paths and judge test quality + CI coverage in static PR reviews.
2. **Does it follow EvalBench architecture?** Registration wiring, base-class
   contracts, import style, security & sandbox isolation, containerization and
   multi-trial invariants, concurrency, config-driven behavior, docs.
3. **Does it still ship?** The image builds, wheel/sdist packages cleanly, and
   GKE / Cloud Run / Cloud Build still work. A green local suite says nothing
   about any of these.
4. **Is it a good PR?** Reviewable size, single purpose, a description that
   answers what and why, and code that is clear, simple, concise, maintainable
   and idiomatic.

Do not skip phase 1 because a diff "looks obviously fine". Do not stop after
phase 1 because the tests pass — a change can pass every test and still be
wired into the wrong layer, break the container build, or be unreviewable.

## Phase 0 — Scope the diff

Establish exactly what changed before reading anything else.

```bash
BASE=$(git merge-base HEAD origin/main)
git diff --stat $BASE...HEAD
git diff -M $BASE...HEAD                 # -M so renames don't read as rewrites
git status --short                       # uncommitted work counts as part of the change
```

For a PR under review: `gh pr diff <n>` and `gh pr view <n>` (or the read-only
PR inspection tools provided by `.github/scripts/antigravity_pr_review.py` in
GitHub Actions).

### Size the change first — it sets how you review everything else

Defect detection degrades as diffs grow, so measure before you read:

```bash
git diff --shortstat $BASE...HEAD -- . \
  ':(exclude)uv.lock' ':(exclude)CHANGELOG.md' \
  ':(exclude)evalbench/evalproto/*_pb2*' ':(exclude)datasets/**/*.json'
```

Generated and vendored files are volume, not review surface — `uv.lock` alone
is 5,000+ lines. Judge against the hand-written count:

- **Under ~400 lines** — review normally.
- **Over ~400 lines** — report it as a `pr-hygiene` finding with a concrete
  split proposal, naming the seams.
- **Any size** — pace at no more than ~500 lines per hour. If the change is
  larger than you can review at that rate, say which parts you read carefully
  and which you skimmed. Never imply uniform depth you didn't apply.

Then check whether formatting is mixed in with behavior:

```bash
git diff -w --shortstat $BASE...HEAD     # whitespace-insensitive
```

A whitespace-insensitive diff much smaller than the raw one means the PR
carries reformatting. Recommend splitting: functional and non-functional
changes are each trivial to review alone and opaque together.

Then classify the change, because it determines what "working" means:

| Change touches | Verify by |
|---|---|
| `evalbench/evalproto/*.proto` | Regenerate and commit `*_pb2*.py`/`*.pyi` stubs via `make proto` (`verify-package.yml` builds wheels without running `protoc`), preserve wire compatibility with mirrored downstream clients (no field renumbering, type changes, or unused fields), and keep `EvalService`, `summary_in_response`, and stream-termination contracts intact |
| `evalbench/eval_server.py`, `evalbench/eval_service.py`, `evalbench/client/`, `evalbench/util/bindhost.py`, `evalbench/util/health.py` | ALTS vs. `--localhost`/`EVALBENCH_INSECURE=true` parity, loopback (`127.0.0.1`) vs. `EVALBENCH_HOST=0.0.0.0`/`[::]` binding, `/healthz` & `/readyz` event-loop heartbeat, `client-rpc-id` validation, session isolation, `"Session not configured"` recovery, `summary_in_response` schema, keepalive & `"Server started"` |
| `evalbench/scorers/` | Unit test for the scorer + registration in `DEFAULT_SCORERS` (or `multi_trial_score.py`) reachable from a run config + `generate_json` / non-zero-coerced judge errors + multi-trial/cache parity + symlink/FIFO safety when reading sandbox files |
| `evalbench/generators/models/` | Unit test with the CLI/SDK stubbed; `AgentCliGenerator` contract; Google Managed MCP ADC-only auth (no OAuth DCR), token refresh, `oauth.scopes`, Workload Identity + explicit ADC, reused local `fake_home*` vs. server `/tmp_sessions`; validate `project_id`/`location` (`util/gcp.py`) and disable redirects (`allow_redirects=False`) on authenticated REST calls (#772); never hit a live model in a test |
| `evalbench/evaluator/`, `evalbench/work/`, `evalbench/mp/` | Evaluator/orchestrator tests + concurrency (`util/eval_executor.py`, `mprunner.py`) and multi-trial reset (`trialsnapshot.py`) invariants |
| `evalbench/container/` | K8s Job backend unit tests + lazy `kubernetes` import, server-owned pool/slot-wait config (`EVALBENCH_WORKER_POOLS`, `EVALBENCH_CONTAINERIZATION_ENABLED` kill switch, `EVALBENCH_MAX_SLOT_WAIT_SECONDS` pushback), `generator_class` rejection & `allow_yaml_env` propagation, RBAC-free `evalbench-case-ksa`, no plaintext secrets, `ownerReferences`, bounded polling, `EVALBENCH_ALLOW_LOCAL_KUBECONFIG` guard |
| `evalbench/databases/` | The dialect's test (may be skipped under `SKIP_CLOUD_TESTS=true` or without creds — say so explicitly), least-privilege DQL/DML grants (no system schema grants such as `mysql.*`, #774), `DB` cleanup/path containment (`#732`), and DB identity in Redis cache keys |
| `evalbench/reporting/` | Round-trip a score through CSV / `run_stats.csv`, check BigQuery streaming schema, column sanitization, and wire caps, surface reporting errors (never silently return `OK`), and verify symlink/hardlink-safe GCS upload |
| `viewer/` | `.github/workflows/viewer.yml` (`verify_viewer.py` + gunicorn boot), pandas `dtype=str` IDs, GCS FUSE I/O bounds, `NaN`-safe metric parity, Mesop debug off in prod, escaped chart data, trusted paths, no hardcoded team `gcp_project_id` overriding `EVAL_GCP_PROJECT_ID` |
| `datasets/`, `docs/configs/`, `*.yaml` | Load the config and validate the schema; check server `!ENV` rejection (#769) and `EVALBENCH_DATASET_ENV_VARS` allowlist (#733) vs. local `!ENV`/`${VAR}` behavior; no Python tests will catch config drift |
| `pyproject.toml`, `pyinstaller.spec` | Pin has a comment explaining *why*; `uv.lock` regenerated; `verify-package.yml` / `release.yml` and `docs/architecture.md` checked |
| `evalbench_service/`, `Makefile`, `evalbench/run.sh`, `run_*.sh`, `.ci/*.cloudbuild.yaml`, `.dockerignore` | Phase 3 — build the image, dry-run the manifests, check all 3 `entrypoint.sh` modes, Docker vs. Podman networking, GKE prod/test parity, and local runs |
| `.github/workflows/`, `.ci/` | Action SHA pinning, least-privilege `permissions:`, fork/`pull_request_target` safety, no script injection |
| `docs/` only | Cross-check every claim against the code it documents |

State the classification in your report. If the diff spans several rows, all of
them apply.

## Phase 1 — Prove it works

Full commands, environment quirks, and CI workflow coverage are in
[references/verification.md](references/verification.md). Read it before
running anything — this repo needs generated protos and a `PYTHONPATH` that CI
sets but a bare shell does not.

The short version (for local execution):

```bash
make proto                                    # required if .proto changed or committed stubs drifted
cd evalbench && SKIP_CLOUD_TESTS=true python -m pytest test -q
pycodestyle . --config=.pycodestyle           # from repo root (Python 3.11 in CI)
```

Then work through, in order:

1. **Run the tests that cover the change specifically.** Name them in the
   report. If `git diff` touched `scorers/trajectorymatcher.py`, then
   `test/trajectory_matcher_test.py` must have run and passed.
2. **Run the full suite** and compare against `main`. A *new* failure is a
   blocking finding. A pre-existing failure is not the author's problem — say
   which is which rather than reporting a red suite.
3. **Check the change is actually covered.** New behavior with no new or
   modified test is a finding, even when the suite is green. Confirm coverage
   by making the test fail: revert the source change (or mentally trace the
   assertion) and check the test would catch the regression. A test that passes
   both with and without the change tests nothing.
4. **Exercise the real path when tests can't.** Config, dataset and prompt
   changes are invisible to pytest. Load the YAML/JSON, validate required keys
   against `docs/configs/`, and for an agent change consider a one-scenario run
   with `runners: {agent_runners: 1}`. Never launch a long or paid eval run
   without asking the user first.
5. **CI gates.** PRs are gated by `.github/workflows/main.yml` (`pycodestyle`
   on Python 3.11), `pytest.yml` (`SKIP_CLOUD_TESTS=true`),
   `verify-package.yml` (wheel + sdist install & import from `/tmp` + `uvx` CLI
   smoke test), `viewer.yml` (on viewer/`uv.lock` changes), and `release.yml`
   (cross-platform PyInstaller binaries on packaging changes). Report style or
   packaging violations as blocking.

If you could not run something (no shell access in GitHub Actions, missing GCP
creds, no network, a paid API), say so explicitly and mark that area unverified.
Never imply you ran a check you skipped.

## Phase 2 — Architecture conformance

Work through [references/architecture-checklist.md](references/architecture-checklist.md).
It has the specific contracts: the `Comparator.compare` positional signature,
`DEFAULT_SCORERS` / `RemoteScorerProxy` registration in `scorers/score.py`,
`QueryGenerator.generate_internal` and `AgentCliGenerator` contracts, the
`from scorers import ...` import rule, `evalbench/container/` K8s Job safety,
multi-trial isolation (`trialsnapshot.py`, `runstats.py`), security & sandbox
isolation, and `mp/mprunner.py` / `util/eval_executor.py` concurrency invariants.

If the diff touches gRPC/ALTS (`evalproto/*.proto`, `eval_server.py`,
`eval_service.py`, `eval_client.py`, `bindhost.py`, `health.py`),
`summary_in_response` or resource path rewriting, Google Managed MCP auth,
agent sandboxes or credentials, GKE/containerization, Docker/Podman, or local
run scripts, also read
[references/runtime-environments.md](references/runtime-environments.md).

The failures that recur most in this repo, checked first:

- **Registered but not documented, or documented but not registered.** A new
  scorer needs both an entry in `DEFAULT_SCORERS` in `scorers/score.py` *and* a
  row in `docs/scorers.md`. A generator needs an entry in the `generators` dict
  in `generators/models/__init__.py` (and CLI harnesses must subclass
  `AgentCliGenerator`).
- **Wrong base-class hook.** Overriding `QueryGenerator.generate` instead of
  `generate_internal` silently bypasses rate limiting and retry.
- **Absolute imports.** `from evalbench.scorers import x` breaks under the
  `PYTHONPATH=$WORKSPACE/evalbench` layout CI uses. It must be
  `from scorers import x`.
- **Hardcoded projects, model IDs, regions or paths.** Everything
  environment-specific comes from the run config, model config, env vars
  (`EVAL_GCP_PROJECT_ID`), or the scenario's `env` block. A hardcoded
  `gcp_project_id` in runtime YAML overrides `EVAL_GCP_PROJECT_ID` for
  downstream deployments (such as Google Managed MCP deployments).
- **ALTS vs. local/Docker mismatch.** ALTS works only on GCP (GKE/GCE).
  `eval_server.py --localhost` binds `127.0.0.1` without ALTS (#722), so
  containers publishing port `50051` with `--localhost` must set
  `EVALBENCH_HOST=0.0.0.0`, clients need `EVALBENCH_INSECURE=true`, and kubelet
  probes must stay on HTTP `:8000` (`/healthz`, `/readyz`), never ALTS `:50051`
  (#673).
- **Google Managed MCP auth breakage.** Google Managed MCP endpoints do not
  support OAuth dynamic client registration and reject plain gcloud user
  tokens. Keep ADC tokens, per-connection/per-turn refresh (`headersHelper` /
  `EVALBENCH_GCLOUD_MCP_TOKEN`), `X-Goog-User-Project`, `oauth.scopes`
  forwarding (#647), verbatim URLs (#583), and compatibility with both Workload
  Identity and explicit `GOOGLE_APPLICATION_CREDENTIALS`.
- **Escaping the sandbox, leaking credentials, or breaking local runs.** Agent
  generators must stay inside the fake home (`.venv/fake_home*` reused across
  local runs, `/tmp_sessions/<session_id>/fake_home` per session on
  `eval_server.py`), write credential/config files via `write_owner_only_file`
  (`0o600`, no symlinks/hardlinks, #779), never copy host ADC or Claude
  credentials or bake static bearer tokens onto shared `/tmp_sessions` (#724,
  #779), validate paths/session IDs via `util/sessionmgr.py`, keep local `!ENV`
  / `${VAR}` and ADC flows working while enforcing server `!ENV` rejection
  (#769), `EVALBENCH_DATASET_ENV_VARS` (#733), and `EVALBENCH_CUSTOM_CLASS_MODULES`
  (#734), and never put secrets into plaintext K8s Job `env:`.
- **Downstream gRPC, proto, and `summary_in_response` breakage.** External
  clients mirror `evalproto/*.proto`, match `FAILED_PRECONDITION` plus
  `"Session not configured"` for pod-restart recovery, retry unhandled
  `UNKNOWN` errors, rely on 330s keepalive, 100 MiB message limits, and
  `"Server started"`, and parse `summary_in_response` JSON (`job_id`,
  `summary.total`, `summary.scores`). Large NL2SQL workloads share
  `EvalService`.
- **Silent failures and cross-mode parity bugs.** Never coerce LLM judge,
  infrastructure, or trial-reset failures into `0` or `PASS`, never swallow
  reporting errors silently for `summary_in_response` callers (#729, #753), and
  never gate security checks on `sys.argv[0].endswith("eval_server.py")` alone
  (enforce explicitly in both `eval_server.py` and `container/case_runner.py`,
  #733, #734, #769).
- **Public open-source leaks.** Flag internal GCP project names, internal URLs,
  or internal operational details in public code, CI configs, docs, or PR
  descriptions (#541, #549, #657, #658).

## Phase 3 — Container and cluster impact

The image is one artifact deployed three ways: GKE (gRPC eval server), Cloud
Run (viewer frontend + precompute jobs), and locally via `make container`. Unit
tests cover none of that. Work through
[references/deployment-checklist.md](references/deployment-checklist.md).

When shell and Docker are available, always run these two — they are cheap,
need no cluster, and catch the most common breakage:

```bash
uv lock --check                                        # lockfile matches pyproject
docker build -f evalbench_service/Dockerfile -t evalbench-review .
```

`evalbench_service/Dockerfile` runs `uv sync --frozen --all-packages`, so **a
`pyproject.toml` edit without a regenerated `uv.lock` fails the image build**
while every test still passes.

Then, if the diff touches anything in the table below:

| Diff touches | Ask |
|---|---|
| A new shelled-out binary | Is it in the Dockerfile's apt/npm install? Otherwise it exits 127 in the container. |
| A new absolute path | Created in the Dockerfile, mounted in `k8s/evalbench.yaml`, *and* in the Cloud Run `--add-volume-mount` flags? |
| A new env var | Added to `k8s/evalbench.yaml`, its `-test` twin, and the Cloud Run `--set-env-vars`? Does it have a safe default? |
| Startup, ports, processes, health probes | Traced through all three `entrypoint.sh` branches, the matching `supervisord_*.conf`, and `/healthz` / `/readyz`? |
| Concurrency, memory, caching | Fits 30 CPU / 112Gi on GKE *and* 4 CPU / 8Gi on Cloud Run? |
| `k8s/*.yaml` | Was the parallel `*-test.yaml` updated too (preserving non-root + `readOnlyRootFilesystem: true` + `EVALBENCH_SERVER_CONTAINER`)? Does `worker_rbac.yaml` keep `evalbench-case-ksa` RBAC-free? `kubectl apply --dry-run=client` clean? |
| `eval_server.py` / `eval_client.py` / `supervisord_*.conf` | Checked ALTS vs. `--localhost` (`127.0.0.1` vs. `EVALBENCH_HOST=0.0.0.0`) + `EVALBENCH_INSECURE=true`, and HTTP `:8000` health probes? |
| A new GCP API call | Needs an IAM grant on `evalbench@cloud-db-nl2sql.iam.gserviceaccount.com` — not inferable from the diff, so say it. |
| A scorer key or dataset used by `datasets/bat/example_run_config.yaml` | `.ci/build.cloudbuild.yaml` runs a real eval with that config and gates on `.ci/verify_build.py`. |
| `.git` access at runtime | `.dockerignore` excludes `.git`; `GitPython` code works locally and raises in the image. |

Standing invariants to guard against regression: `pvc.yaml` is `ReadWriteOnce`,
so `evalbench.yaml` must keep `replicas: 1` + `strategy: type: Recreate` and
`hpa.yaml` must stay pinned at `minReplicas: 1, maxReplicas: 1`; keep Downward
API `POD_NAME`/`POD_UID`/`POD_NAMESPACE`, `EVALBENCH_WORKER_POOLS`,
`EVALBENCH_CUSTOM_CLASS_MODULES`, `EVALBENCH_MAX_SLOT_WAIT_SECONDS`, and the
`EVALBENCH_CONTAINERIZATION_ENABLED` kill switch contract for per-case Jobs;
keep the candidate smoke gate in its own child build
(`.ci/smoke_gate.cloudbuild.yaml` under `evalbench-smoke`, #827) and keep
`.ci/release.cloudbuild.yaml` helpers, state, and `HOME` in `/release` (#737); keep Docker (`--net=host`)
vs. Podman (IPv6 disabled) differences in mind; and remember `/tmp_sessions`
does not exist on Cloud Run (while `/tmp_session_files` needs read-write GCS
access for precompute). For full ALTS, Google Managed MCP, GKE, Docker, and
local-run failure modes, see
[references/runtime-environments.md](references/runtime-environments.md).

**Never run** `make deploy*`, `push*`, `undeploy*`, `redeploy*`, `run-*-job`, or
server-side `kubectl` during a review — they mutate the shared cluster and
registry. Name what would need to run and leave it to the user. If Docker isn't
available, report the build as unverified rather than assuming it passes.

## Phase 4 — PR hygiene and code health

Details and the measuring commands are in
[references/pr-quality.md](references/pr-quality.md). Two parts.

**Is the PR reviewable?** Size is already measured in Phase 0. Beyond that:

- **One change at a time.** A new scorer *and* a Dockerfile fix *and* a docs
  reorganization are three PRs. Name the seams if they're bundled.
- **The description answers what and why.** What issue does this fix, what
  related issues or PRs exist, why does it matter, and why this approach over
  the alternatives. This repo has no PR template, so nothing enforces it. The
  description is a historical record — someone running `git blame` in two years
  has no access to the ticket or the chat thread. `6a81e49` (#508) is the
  in-repo exemplar.
- **The title prefix drives the release.** `release-please-config.json` maps
  `feat:` → Features + minor bump, `fix:` → Bug Fixes + patch bump, and hides
  `chore:` / `docs:` from the changelog entirely (and `.ci/pypi.cloudbuild.yaml`
  publishes release tags to PyPI). A behavior change titled `chore:` vanishes
  from the changelog permanently.

**Is the code healthy?** Five properties, each a question to ask of the diff:

| Property | Ask | Typical finding here |
|---|---|---|
| Clarity | Is the purpose and the *rationale* obvious to a reader who wasn't there? | A non-obvious constraint with no comment saying why. The `mcp>=1.8,<2` and `kubernetes>=36.0.3,<37` pin comments in `pyproject.toml` are the house standard. |
| Simplicity | Is this the simplest thing that works? | A config knob with one caller and no requester; a hand-rolled version of something already in `util/`. |
| Concision | High signal-to-noise? | Commented-out code, dead branches, `print()` instead of `logging`, comments restating the line below. |
| Maintainability | Can the next person change this safely? | `except Exception: pass` in a scorer — turns a bug into a silently wrong number. Hardcoded values that belong in config. |
| Consistency | Does it match the neighbours and Python idiom? | Missing Google-style `Args:`/`Returns:` docstrings or type hints where the module already uses them. |

Match the file you're editing first, the repo second, the
[Google style guide](https://google.github.io/styleguide/pyguide.html) third.

**Do not report line length.** `.pycodestyle` sets `max-line-length = 160` and
ignores `E402, E501, W503, W504`, deliberately overriding pyguide's 80. If
`pycodestyle` passes, formatting is not a finding.

## Phase 5 — Report

Rank findings by severity, most severe first. Each finding needs a concrete
failure scenario — specific inputs or state leading to a specific wrong outcome
— not a description of the smell.

Use these categories:

- `broken` — verified failure: a test fails, style gate fails, or the code
  raises on a path you traced.
- `unverified` — the change works only under conditions you could not check;
  state what you couldn't run.
- `architecture` — violates a contract in the checklist. Cite the file and
  symbol/line of the contract, not just the offending line.
- `security` — violates a security or isolation contract (path/symlink escape,
  credential exposure, command/flag injection, SSRF, workflow injection).
- `deployment` — breaks the image build, wheel packaging, or GKE / Cloud Run /
  Cloud Build. Name which target and what fails there.
- `coverage` — behavior with no test that would catch its regression.
- `docs` — `docs/` or `AGENTS.md` now contradicts the code.
- `pr-hygiene` — oversized, multi-purpose, formatting mixed with behavior, a
  description that doesn't answer what and why, or a title prefix that
  mislabels the release.
- `readability` — clarity, simplicity, concision, maintainability or
  consistency. Non-blocking unless it obscures correctness; prefix the summary
  with "Nit:" when it's a suggestion rather than a gate.

Output mechanism depends on the review environment:

- **GitHub Actions PR review (`.github/scripts/antigravity_pr_review.py`):**
  Return structured `ReviewOutput` (inline diff comments + summary fields) via
  the Antigravity `finish` tool; the script validates diff lines and submits a
  single atomic GitHub REST review (`event: "COMMENT"` only).
- **Claude Code / tool-enabled local agents:** Use `ReportFindings` if
  available; otherwise emit a structured Markdown report grouped by severity.

Before reporting, verify each finding against the actual code. Drop anything
you cannot substantiate — a plausible-sounding false positive costs the author
more time than a missed nit. If nothing survives verification, report no
findings and say plainly what you checked and what passed.

Start with a concise summary of what you verified, then group findings into
**Blocking**, **Should fix**, and **Follow-ups (non-blocking) / Nits** (with a
concrete split proposal if oversized). Cite a principle or an in-repo precedent
rather than preference — "this duplicates `util/rate_limit.py`" is actionable,
"I'd have done this differently" is not. Approve/recommend merge for a change
that improves the codebase and has no blocking defects; don't hold it for style.

Close with a short verdict: what you executed or inspected, pass/fail deltas
against baseline (or CI checks relied upon), whether the image built, the
reviewable size of the diff, what you could not verify, and whether the change
is ready to merge.

### Do not flag (known false positives)

- Line lengths up to 160 chars or `E402, E501, W503, W504` when `pycodestyle`
  passes (`.pycodestyle` overrides pyguide's 80-char limit).
- `unknown format "google-duration" ignored` in stdout (harmless JSON-schema
  draft warning).
- Runtime per-session `agy` installation instead of baking `agy` into
  `evalbench_service/Dockerfile` (deliberate).
- Untouched legacy `EVAL_DB_PASSWORD` in existing GKE manifests (flag new
  plaintext credentials, not unrelated legacy lines).
- License headers, inaccessible internal `b/...` references in existing
  comments, or untouched legacy module naming conventions.
- Stubbing cloud SDKs or CLIs with mocks in offline unit tests
  (`SKIP_CLOUD_TESTS=true`), as long as the test asserts concrete return values
  and covers failure paths.

## Boundaries

- This is a review skill. Do not fix what you find unless the user asks; a
  review that rewrites the code destroys the author's ability to judge it.
- Judge the change the author made, not the change you would have made.
  Alternative designs belong in the verdict as a sentence, not as findings.
- Comment on the code, not the author: "this function does X", not "you did X".
- Security-sensitive diffs (credential handling, `util/auth.py`, `util/gcp.py`,
  `evalbench/container/`, anything shelling out with user-controlled input, or
  `.github/workflows/`) warrant extra scrutiny and a follow-up security review
  when high-risk.
