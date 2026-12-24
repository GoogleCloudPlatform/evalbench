# Container & cluster checklist

EvalBench ships as one image (`evalbench_service/Dockerfile`) that runs in three
different shapes. A change that works from a local checkout can still break the
build, the GKE deployment, or the Cloud Run services — and none of the unit
tests will tell you.

## Contents

- [The three runtime modes](#the-three-runtime-modes)
- [Does the image still build?](#does-the-image-still-build)
- [Paths that exist only in a container](#paths-that-exist-only-in-a-container)
- [GKE manifests](#gke-manifests)
- [Cloud Run](#cloud-run)
- [Cloud Build pipelines](#cloud-build-pipelines-cicloudbuildyaml)
- [What to run during a review](#what-to-run-during-a-review)

## The three runtime modes

`evalbench_service/entrypoint.sh` branches on environment:

| Mode | Detected by | supervisord conf | Processes started |
|---|---|---|---|
| GKE | `KUBERNETES_SERVICE_HOST` is set | `supervisord_evalbench.conf` | `evalbench/eval_server.py` + `exit_on_fatal` eventlistener (stops PID 1 on `PROCESS_STATE_FATAL`) |
| Cloud Run | `CLOUD_RUN == "True"` | `supervisord_cloudrun.conf` | viewer frontend + `viewer/run_precompute.py` — **no gRPC eval server** |
| Local / container | neither | `supervisord_combined.conf` | frontend + eval server + precompute, `PRECOMPUTE_INTERVAL=30` |

Consequences to check:

- A change to startup, ports, or process lifecycle must be traced through **all
  three** branches. Working under `make container` (combined mode) proves
  nothing about GKE.
- A new long-running process needs a `[program:]` block in each conf where it
  belongs — adding it only to `supervisord_combined.conf` means it never runs
  in production.
- Code reachable only from the frontend still runs on GKE if it's imported at
  module load. Cloud Run has no eval server, so eval-server-only work silently
  never happens there.
- `eval_server.py` serves with ALTS on `[::]` by default (GKE only) and binds
  `127.0.0.1` without ALTS with `--localhost`, unless `EVALBENCH_HOST` is set
  (`util/bindhost.py`, #722). `CLOUD_RUN` does not affect `eval_server.py`.
  A container that publishes port `50051` and starts the server with
  `--localhost` must set `EVALBENCH_HOST=0.0.0.0`, and matching local/CI
  clients must set `EVALBENCH_INSECURE=true` (`#336`, `#629`).
  `supervisord_combined.conf` starts `eval_server.py --localhost`, so the local
  container serves gRPC without ALTS on `127.0.0.1`. `-e OPTION=--localhost`
  has no effect.

## Does the image still build?

The single most common deployment breakage in this repo:

> `evalbench_service/Dockerfile` runs `uv sync --frozen --all-packages` (both
> before and after `COPY . .`). **`--frozen` fails the build if `uv.lock`
> doesn't match `pyproject.toml`.** Every dependency edit must come with a
> regenerated lockfile.

Cheapest check, no cluster needed:

```bash
uv lock --check                                       # lockfile is in sync
docker build -f evalbench_service/Dockerfile -t evalbench-review .
```

`make build` does the same plus stamps `viewer/version.txt` from git. The
Makefile falls back to Podman when Docker is absent (`CONTAINER_ENGINE`),
passing `--net=host` for Docker and `--sysctl net.ipv6.conf.all.disable_ipv6=1`
for Podman.

Things that break the build or the image, in rough order of frequency:

- **Lockfile drift** — as above.
- **New workspace member.** The Dockerfile copies `pyproject.toml`, `uv.lock`,
  and `viewer/pyproject.toml` *before* `COPY . .`, so a new member under
  `[tool.uv.workspace]` needs its own `COPY` line in that early layer or the
  first `uv sync` fails.
- **A new external binary.** The image installs a fixed set:
  `unzip git wget ca-certificates gnupg curl vim jq supervisor make python3
  python3-pip sudo`, Node 20 with a global `@dataform/cli`, and
  `google-cloud-cli`. A scorer or generator that shells out to anything else
  works locally and exits 127 in the container. Add it to the apt/npm line.
- **Proto changes.** The Dockerfile runs `uv run make proto -f ./Makefile`;
  a `.proto` that only compiles with a locally-installed plugin breaks here.
- **Anything reading `.git` at runtime.** `.dockerignore` excludes `.git`,
  `.venv`, `results`, `__pycache__`, `.pytest_cache`. `GitPython` is a declared
  dependency — code using it against the repo works locally and raises
  `InvalidGitRepositoryError` in the image.
- **Image-level env assumptions.** The Dockerfile sets
  `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python`,
  `PYTHONPATH=/evalbench/evalbench/evalproto:.`, `HOME=/root`,
  `VIRTUAL_ENV=/evalbench/.venv`, `PATH`, `CLOUDSDK_CONFIG`, and
  `AGY_CLI_DISABLE_AUTO_UPDATE=true`. Note the image `PYTHONPATH` differs from
  CI's `evalbench:.` and depends on the working directory being `/evalbench` —
  code that changes cwd breaks imports.
- **Root vs `claudeuser` and host-mount ownership.** The image creates a
  non-root `claudeuser` because Claude Code refuses
  `--dangerously-skip-permissions` as root, while prod GKE runs the pod as
  `runAsUser: 0`. `ClaudeCodeGenerator.__init__`
  (`generators/models/claude_code.py`, `_chown_for_claudeuser`) keys off
  `os.getuid() == 0` to chown the sandbox. A change to sandbox paths or
  permissions must keep that chown correct or Claude Code runs fail only in the
  container. On local Docker or Podman runs, root containers writing into
  bind-mounted `~/.gemini` or `~/.config/gcloud` leave root-owned files that
  break later host runs, so prefer read-only mounts or rootless Podman for host
  credential directories.
- **`agy` is installed per session at runtime**, not at build time — deliberate,
  see the Dockerfile comment. Don't "fix" it by baking in a version.

## Paths that exist only in a container

Two absolute paths are hardcoded in application code and satisfied entirely by
mounts:

| Path | Defined at | GKE | Cloud Run | Local |
|---|---|---|---|---|
| `/tmp_sessions/` | `util/sessionmgr.py` (`SESSION_RESOURCES_PATH`) | PVC `evalbench-ssd-pvc`, `premium-rwo` SSD, 1000Gi | **not mounted** | created by Dockerfile |
| `/tmp_session_files` | `reporting/csv.py` (`CsvReporter.__init__`), `viewer/*` readers | GCS Fuse CSI, bucket `evalbench-sessions-cloud-db-nl2sql` | Cloud Storage volume, same bucket | created by Dockerfile |

Agent sandboxes move with the runtime: `AgentCliGenerator._is_shared_sandbox()`
checks `os.path.basename(sys.argv[0]) == "eval_server.py"` (`#779`, with
`gemini_cli.py` and `agy_cli.py` still checking `sys.argv[0]` for path
selection) to pick `/tmp_sessions/<session_id>/fake_home` on the eval server and
`.venv/fake_home*` for local CLI runs. Review sandbox changes against both, and
do not add new security gates that rely on `sys.argv[0]` alone (see
`references/architecture-checklist.md`).

Rules:

- A new hardcoded absolute path must be created in the Dockerfile **and**
  mounted in `evalbench_service/k8s/evalbench.yaml` **and** added to the Cloud
  Run `--add-volume-mount` flags — or it silently lands on ephemeral container
  disk in one of the three modes.
- **Preserve top-level regular files under `/tmp_sessions/`.** Cross-org GKE
  deployments may place external-account ADC files directly under
  `/tmp_sessions/` (for example `/tmp_sessions/impersonated_adc.json`).
  `SessionManager.load_sessions_from_disk()` and `reap_expired()` must operate
  only on valid session directories and leave top-level regular files intact
  (while still unlinking unexpected symlinks). Keep caches outside `/tmp_sessions/`.
  After a restart, `SessionManager` treats directories with valid session names
  as sessions and can delete them when they expire.
- The prod root filesystem is writable (`readOnlyRootFilesystem: false`) but
  ephemeral and shared with the node, while `evalbench-test.yaml` enforces
  `readOnlyRootFilesystem: true` + non-root `runAsUser: 65532`. Large artifacts
  belong on the PVC or GCS, not `/evalbench/results`, and code must not assume
  unmounted paths are writable in test pods.
- The gcsfuse mount requires the pod annotation `gke-gcsfuse/volumes: "true"`;
  dropping it makes the pod fail to start.
- Anything relying on `SESSION_RESOURCES_PATH` does not persist on Cloud Run.

## GKE manifests

Under `evalbench_service/k8s/`: `namespace.yaml`, `pvc.yaml`, `ksa.yaml`,
`service.yaml`, `evalbench.yaml`, `hpa.yaml`, `vertical-autoscale.yaml`,
`worker_rbac.yaml`, `worker_pools.sh`, `mesh.yaml`, `grpc_route.yaml`,
`deploy.sh`, `clean-up.sh`, and a parallel `*-test.yaml` set.

- **Prod and test manifests must move together.** `make deploy-test` applies
  `namespace-test`, `ksa-test`, `service-test`, `evalbench-test`,
  `vertical-autoscale-test` — no HPA, no PVC. `evalbench-test.yaml` runs
  hardened non-root (`runAsUser: 65532`, `readOnlyRootFilesystem: true`,
  `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`) and sets
  `EVALBENCH_SERVER_CONTAINER: evalbench-test-eval` (#761). A change to
  `evalbench.yaml` that skips `evalbench-test.yaml` leaves the test environment
  diverged.
- **Capacity.** Prod requests equal limits at **30 CPU / 112Gi**. Raising default
  `runners:` concurrency, per-scenario memory, or adding an in-memory cache is a
  capacity change against that ceiling — flag it explicitly.
- **Singleton Deployment & HPA/PVC invariant.** `pvc.yaml` is `ReadWriteOnce`,
  so `evalbench.yaml` sets `replicas: 1` and `strategy: type: Recreate`, and
  `hpa.yaml` pins `minReplicas: 1, maxReplicas: 1` (#673). Guard against
  regressions: raising `replicas`/`maxReplicas > 1`, switching back to
  `RollingUpdate`, or assuming state in `/tmp_sessions` is shared across
  replicas will strand pods waiting on the RWO volume.
- **Downward API, worker pools & per-case Jobs (#734, #761, #763, #771, #781).**
  Both `evalbench.yaml` and `evalbench-test.yaml` inject `POD_NAME`, `POD_UID`,
  and `POD_NAMESPACE` via the Downward API so `container/k8s_backend.py` can set
  `ownerReferences` on case Jobs/ConfigMaps for garbage collection, set
  `EVALBENCH_CUSTOM_CLASS_MODULES: ""` (default closed, also inherited into case
  pods via `DEFAULT_INHERITED_ENV`, `#734`), and configure
  `EVALBENCH_WORKER_POOLS` (plus optional `EVALBENCH_MAX_CONCURRENT_PER_POOL`,
  `EVALBENCH_MAX_SLOT_WAIT_SECONDS`, `EVALBENCH_SERVER_CONTAINER`,
  `EVALBENCH_CASE_IMAGE`, and `EVALBENCH_CONTAINERIZATION_ENABLED` kill switch).
  `worker_rbac.yaml` defines the RBAC-free `evalbench-case-ksa`
  (`automountServiceAccountToken: false`) and minimal namespace-scoped
  `Role/evalbench-case-dispatcher` for `evalbench-ksa`. Do not remove the
  Downward API env vars, widen RBAC beyond `k8s_backend.py`, or grant K8s RBAC
  to `evalbench-case-ksa`. For network policy changes, check which pod labels
  each selector matches. A policy for case pods need not cover the server.
- **Health probes & ports.** The container declares 50051 (`grpc`), 8000
  (`health` — `/healthz` for startup/liveness and `/readyz` for readiness via
  `util/health.py`, since kubelet cannot probe ALTS gRPC), and 3000 (`ui`).
  `service.yaml` exposes 50051 and 3000 with a NEG annotation for DirectPath
  and `RequireDualStack` IPv6-first. Changing health endpoints, startup timing,
  or ports affects rollout readiness and restarts.
- **Identity.** Workload Identity via the `ksa.yaml` annotation
  (`evalbench@cloud-db-nl2sql.iam.gserviceaccount.com`). A new GCP API call
  needs an IAM role grant on that service account — call it out, since it
  can't be inferred from the diff. Adding new credentials to env, into the
  image, or as a key mount is a finding; `EVAL_DB_PASSWORD` is a legacy
  manifest value and must not be a precedent.
- **New required env vars** must be added to `evalbench.yaml`, its `-test`
  twin, and the Cloud Run `--set-env-vars` in the Makefile, then documented.
  Code reading a new var without a default breaks the pod at startup.
- **VPA.** `vertical-autoscale.yaml` runs alongside explicit requests/limits —
  check for conflict when changing resources.

## Cloud Run

`make deploy-corprun`, `create-precompute-job`, `create-recompute-job` — image
`us-central1-docker.pkg.dev/evalbench-dev/cr-images/eval_server:latest` (also
updated by `.ci/release.cloudbuild.yaml`).

- **4 CPU / 8Gi**, versus GKE's 30/112Gi. Work sized for the cluster OOMs here.
- `--port=3000`, `CLOUD_RUN=True`, `min-instances=1`, `--no-cpu-throttling`,
  internal ingress on `cr-infra-vpc-network`.
- GCS volume at `/tmp_session_files`; no PVC. The Cloud Run service account
  needs **read-write** GCS object access (`roles/storage.objectUser`, not
  `roles/storage.objectViewer`) because `viewer/run_precompute.py`,
  `precompute-job`, and `recompute-job` write lease and cache files under
  `/tmp_session_files/results`.
- **Cloud Run multi-project viewer configs.** Do not hardcode a team GCP
  project in `viewer/config/*.yaml` where a non-empty `gcp_project_id` overrides
  `EVAL_GCP_PROJECT_ID` in `util/gcp.py` for downstream deployments.
- The jobs run `python3 viewer/precompute_trends.py` (and `--clean` for
  recompute). Changing that script's CLI surface or entry point requires
  recreating the jobs — `gcloud run jobs create` is not idempotent and will
  fail against an existing job.

## Cloud Build pipelines (`.ci/*.cloudbuild.yaml`)

Six Cloud Build triggers (plus `.ci/smoke_gate.cloudbuild.yaml`, submitted as a child build by the release pipeline) gate and ship EvalBench:

| Pipeline | Role | What breaks it |
|---|---|---|
| `.ci/build.cloudbuild.yaml` | Main build & integration gate (push to `main`): `uv sync` + proto + full `pytest evalbench/test` (only CI job running `bigtable_test.py` and `spanner_test.py`), builds `:COMMIT_SHA` with `:build-cache`, runs a real eval with `datasets/bat/example_run_config.yaml`, verifies via `.ci/verify_build.py`. | Breaking `datasets/bat/example_run_config.yaml`, renaming/removing scorer keys it uses, or breaking `.ci/verify_build.py`. |
| `.ci/harness.cloudbuild.yaml` | Agent harness smoke tests (`agy_cli`, `claude_code`, etc.) against `.ci/run_config.yaml` / `.ci/skills_run_config.yaml`, graded by `.ci/verify_harness.py`. | Breaking CLI invocation, skill install, or trajectory/output format expected by `.ci/verify_harness.py`. |
| `.ci/harness-cache.cloudbuild.yaml` | Post-merge harness cache builder (push to `main`): builds `evalbench_service/Dockerfile` with `--cache-from` and pushes `evalbench-harness-ci:cache`. | Breaking `evalbench_service/Dockerfile` or changing the `:cache` tag path pulled by `.ci/harness.cloudbuild.yaml` and `.ci/nl2sql.cloudbuild.yaml`. |
| `.ci/nl2sql.cloudbuild.yaml` | NL2SQL presubmit smoke eval (`QueryData` against `.ci/nl2sql_run_config.yaml`), graded by `.ci/verify_nl2sql.py`. | Breaking QueryData or NL2SQL orchestrator/scorer output format. |
| `.ci/release.cloudbuild.yaml` | Automated weekly release pipeline (#629, #656): resolves `:COMMIT_SHA` built by the Build trigger, smoke-tests over gRPC with `--localhost` + `EVALBENCH_INSECURE=true`, tags `vYYYY.MM.DD.<sha>`, deploys to GKE with automatic rollback (ignoring `Terminating`/`Evicted` pods and scanning startup logs up to `"Server started"`), moves `:latest`, and deploys to Cloud Run. (Manual `make build && make push && make redeploy` still exists for ad-hoc pushes.) | Breaking ALTS vs. `--localhost` smoke tests, health probes (`/healthz`, `/readyz`), rollout readiness, or Cloud Run boot. |
| `.ci/pypi.cloudbuild.yaml` | Triggered on `vX.Y.Z` tags from `release-please`: verifies tag matches `pyproject.toml` version, stages wheel/sdist to OSS Exit Gate Artifact Registry for PyPI publishing. | Version/tag mismatch, broken wheel/sdist metadata, or unpinned build tooling. |

### Cloud Build and CI operational invariants

- **Step timeout budget and alert status codes (#610, #643).** Keep top-level
  `timeout` greater than the sum of sequential step timeouts. A Cloud Build step
  timeout reports `FAILURE` (`status.code=9`), not `TIMEOUT` (`status.code=4`),
  so alert policies filtering only on `TIMEOUT` miss timed-out steps.
- **Two-PR migration for trigger config paths (#629).** Never rename or move a
  `.ci/*.cloudbuild.yaml` trigger target in one PR. Add the new file first,
  repoint the Cloud Build trigger, and delete the old file in a follow-up PR.
- **Isolate the smoke gate and release state (`.ci/release.cloudbuild.yaml`, #737, #827).**
  The parent `smoke-gate` step runs `cloud-sdk` and submits the pinned candidate
  digest to `.ci/smoke_gate.cloudbuild.yaml` in a separate Cloud Build under
  `evalbench-smoke` with `--no-source`, so the candidate image cannot access
  release credentials or the parent `/workspace` and `/release` volumes. Parent
  steps (including `smoke-gate`) mount the `release-state` volume at `/release`,
  copy `.ci/release` and `.ci/smoke_gate.cloudbuild.yaml` there during
  `resolve-release`, load `lib.sh` from `/release/ci` (which sets `HOME` inside
  `/release`), store `image_repo.txt` / `image_digest.txt` / `release_tag.txt`
  in `/release`, and never read `/workspace` again after `resolve-release`.
- **Check how manifest changes reach GKE.** The weekly release uses
  `kubectl set image`, not `kubectl apply`. If a PR changes the Deployment
  manifest, ask how the team will roll out those changes separately.
- **Isolate cache pushes and bound verification scripts (#634, #643, #806).**
  Push `evalbench-harness-ci:cache` only from post-merge `main` builds
  (`.ci/harness-cache.cloudbuild.yaml`) under a dedicated writer identity, keep
  PR presubmits read-only on Artifact Registry, and add explicit timeouts to
  verification scripts so hung checks fail cleanly.
- **Downstream Cloud Build entrypoint contract.** External CI pipelines invoke
  the published image with `entrypoint: bash`, `cd /evalbench`, and
  `python3 evalbench/evalbench.py --experiment_config=/workspace/...`. Preserve
  direct `evalbench/evalbench.py` execution and absolute config paths.
- **Viewer CI process cleanup and render coverage (`.github/workflows/viewer.yml`, #643, #770).**
  Stop the actual `gunicorn` process (not just its `uv` wrapper), and exercise
  Mesop `on_load` followed by `render` against populated fixture data in
  `.ci/fixtures/viewer_results/`.

## What to run during a review

Safe and worth doing (when executing locally with Docker/kubectl available):

```bash
uv lock --check
docker build -f evalbench_service/Dockerfile -t evalbench-review .
kubectl apply --dry-run=client -f evalbench_service/k8s/<changed>.yaml   # client-side only
```

Optional smoke test of the built image: `make container` (serves the UI on
`3000` and gRPC without ALTS on `127.0.0.1:50051`, and mounts
`~/.config/gcloud`), or `make shell` for an interactive poke.

**Never run during a review:** `make deploy`, `deploy-test`, `deploy-corprun`,
`push`, `push-test`, `push-corprun`, `undeploy*`, `redeploy*`, `run-*-job`, or
any server-side `kubectl`. They mutate the shared cluster and the shared
registry. Describe what would need to run and let the user decide.

If Docker/Podman isn't available on the machine (e.g., in a static PR review),
say the build was not verified rather than assuming it passes — lockfile drift
is invisible any other way.
