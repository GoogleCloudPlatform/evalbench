# Runtime environments and integrations

EvalBench runs across GKE (with ALTS/DirectPath), Google Managed MCP
endpoints, Cloud Run, Docker/Podman containers, local developer runs, and
external gRPC/CI consumers. A change that passes unit tests locally can still
break another target or a downstream client.

## Contents

- [1. ALTS, gRPC transport, and host binding](#1-alts-grpc-transport-and-host-binding)
- [2. Google Managed MCP endpoints](#2-google-managed-mcp-endpoints)
- [3. GKE production, test, and containerized worker pods](#3-gke-production-test-and-containerized-worker-pods)
- [4. Docker, Podman, and Cloud Build containers](#4-docker-podman-and-cloud-build-containers)
- [5. Local CLI, local gRPC server, and packaged runs](#5-local-cli-local-grpc-server-and-packaged-runs)
- [6. Downstream gRPC clients and multi-deployment consumers](#6-downstream-grpc-clients-and-multi-deployment-consumers)

---

## 1. ALTS, gRPC transport, and host binding

ALTS (Application Layer Transport Security) only works on GCP compute
environments such as GKE and GCE. It is unavailable on developer workstations,
local Docker/Podman containers, and standard Cloud Build containers.

### Server and client credential modes

| Component | Default mode | Insecure / non-ALTS override | Bind / dial behavior |
|---|---|---|---|
| `evalbench/eval_server.py` | ALTS (`grpc.alts_server_credentials()`) | `--localhost` flag | ALTS binds `[::]:$PORT`. `--localhost` binds `127.0.0.1:$PORT` (`util/bindhost.py`, #722). `EVALBENCH_HOST` overrides both. |
| `evalbench/client/eval_client.py` (`--endpoint=local`) | ALTS (`grpc.alts_channel_credentials()`) | `EVALBENCH_INSECURE=true` | Dials `$EVALBENCH_HOST:$PORT` (defaults `localhost:50051`). |
| `evalbench/client/eval_client.py` (`--endpoint=<host>`) | TLS + Google OIDC ID token | None | Dials `<host>:443` with `composite_channel_credentials` (SSL + `fetch_id_token`). |

### Recurring ALTS and gRPC failure modes to check

- **ALTS vs. insecure mismatch (#336, #629).** Starting `eval_server.py --localhost`
  while a client or wait script uses the default ALTS channel fails with
  `Alts handshake failed`. Starting `eval_server.py` without `--localhost`
  outside GCP fails the same way. `.ci/release/wait_for_grpc.py` aborts after
  five consecutive ALTS handshake errors. Check that server flags, client env
  vars (`EVALBENCH_INSECURE=true`), and `supervisord` commands agree.
- **`--localhost` inside a container publishing port 50051 (#336, #722).**
  Because `--localhost` disables ALTS authentication, `util/bindhost.py` binds
  `127.0.0.1` by default so other machines cannot connect. Any container that
  starts `eval_server.py --localhost` and exposes port `50051` across container
  boundaries must set `EVALBENCH_HOST=0.0.0.0` (which logs an explicit warning).
  Containerized CI environments also frequently fail to route IPv6 `[::]`, so
  never remove `EVALBENCH_HOST` or `PORT` overrides.
- **Kubelet and GCP health probes cannot speak ALTS (#673).** Port `50051`
  speaks ALTS gRPC, which kubelet gRPC probes and GCP gRPC health checks cannot
  complete. Keep HTTP `/healthz` and `/readyz` on port `8000` (`util/health.py`)
  for Kubernetes probes and TCP health checks on port `50051` for DirectPath.
  Flag any PR that replaces HTTP `:8000` probes with gRPC probes on `:50051`.
- **Caller allowlist, script allowlist, and session owner.** On the ALTS server,
  `SessionManagerInterceptor` checks the ALTS identity of the caller against
  `EVALBENCH_ALLOWED_CALLERS` (`util/callerauth.py`), and then checks the
  session owner. gRPC gives the identity only to the handler, so these checks
  run in `_guarded_handler`, before the RPC method and before
  `create_session()`. Flag any PR that creates a session or runs an RPC method
  before these interceptor checks, that logs a rejection at ERROR (the release
  gate fails on it), or that adds a streaming RPC method that is not an async
  generator. Inside `EvalConfig` and `Eval`, `EvalServicer` also checks
  `EVALBENCH_SCRIPT_ALLOWED_CALLERS` and confines
  `set_up_script`/`tear_down_script` inside `session_dir` (`safe_script_path`).
  Across `EvalConfig`, `Eval`, `Interact`, and `AgentInteract`, `EvalServicer`
  checks `EVALBENCH_ALLOWED_HOST_SCORERS` and
  `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS` for host-executed scorers
  (`dataform_compile`, `dataform_run`, `dbt_compile`, `dbt_run`, `python_scorer`,
  excluding `delegated: true` and pod-local `dataform_compile`/`dataform_run`/`dbt_compile`/`dbt_run`
  under active `containerization: true`).
  Flag any PR that writes resources or runs scripts/scorers before these
  `EvalServicer` checks. `--localhost` skips caller checks, while script path
  confinement still applies in all server modes.
- **Blocking the gRPC asyncio event loop (#682).** `eval_server.py` runs one
  asyncio loop that drives RPCs and the `/healthz` heartbeat. Long evaluations
  must run on dedicated pools in `util/eval_executor.py` (`get_eval_executor()`
  or `get_container_eval_executor()`), not directly on the event loop or on the
  default 32-thread executor (which caps concurrency and can deadlock `Interact`
  queue polling).
- **DirectPath session affinity and session isolation (#657, #736).**
  Production GKE serves over a dual-stack IPv6-first NEG (`service.yaml`:
  `RequireDualStack`, `IPv6` first) with `client-rpc-id` session pinning because
  sessions live on one pod's `/tmp_sessions`. `SessionManagerInterceptor` must
  validate `client-rpc-id` on every RPC (`#657`), and `GrpcProxyModel` must
  route strictly to its owning server-assigned session ID with no fallback to
  another active session (`#736`).

---

## 2. Google Managed MCP endpoints

Google Managed MCP servers (such as `https://<service>.googleapis.com/mcp`
or custom subpaths like `https://<host>/mcp/<service>`) have strict auth, URL,
and multi-project constraints across all four agent CLI harnesses.

### Auth and token refresh contracts

- **No OAuth Dynamic Client Registration (DCR).** Google Managed MCP endpoints
  leave `initialize` and `tools/list` unauthenticated and require a bearer token
  only on `tools/call`. They reject plain `gcloud auth print-access-token` user
  tokens and require an **ADC** token (`gcloud auth application-default
  print-access-token`). A rejected or expired token returns HTTP `401` with a
  `WWW-Authenticate` header, which causes Claude Code to attempt OAuth 2.0 DCR
  and fail with `"Incompatible auth server: does not support dynamic client
  registration"` (`docs/claude_code_agent_testing.md`).
- **Keep per-connection / per-turn token refresh intact (#485).** Baked Google
  access tokens expire after about one hour. Long eval suites break mid-run if
  refresh is dropped:
  - `claude_code.py`: keep `headersHelper` refreshing ADC tokens per connection,
    with the baked static header only as fallback.
  - `codex_cli.py`: keep `bearer_token_env_var` (`EVALBENCH_GCLOUD_MCP_TOKEN`)
    re-minted before each `codex exec` turn (`#485`). Keep `X-Goog-User-Project`
    as a static `http_headers` entry.
  - `gemini_cli.py` and `agy_cli.py`: preserve native
    `authProviderType: google_credentials` config fields.
- **Forward `oauth.scopes`, but strip the `oauth` block for 3P CLIs (#647).**
  Extract and validate scopes through `mcp_client.extract_mcp_oauth_scopes` and
  `validate_oauth_scopes`. Forward them via `--scopes=...` when minting ADC
  tokens. Remove the Gemini-style `oauth:` block before writing Claude Code or
  Codex MCP configs so those CLIs do not enter interactive OAuth flows. Locally,
  non-default scopes fail over to unscoped ADC (causing `403` on tool calls)
  unless the user ran `gcloud auth application-default login --scopes=...`.
- **Guard Google bearer tokens against untrusted hosts.** When
  `authProviderType: google_credentials` mints a live Google access token, check
  that changes do not send bearer tokens to arbitrary non-`googleapis.com` URLs
  or follow unvalidated redirects.

### URLs, headers, and multi-project deployments

- **Preserve configured MCP URLs verbatim (#583).** Never append `/mcp` or
  rewrite `httpUrl` / `url` in `mcp_client.py` or generators. Endpoints may use
  versioned or service-specific subpaths (for example `/mcp/<service>`) or
  non-production hostnames (staging/autopush).
- **Preserve `X-Goog-User-Project` and explicit ADC paths (#549, #630, #703, #724).**
  Google Managed MCP servers require `headers.X-Goog-User-Project` for billing
  and quota. On GKE, the legacy `/etc/evalbench-sa-key/key.json` key is retired
  in favor of Workload Identity / metadata server (`#703`). However,
  multi-project or cross-org GKE deployments (including Google Managed MCP
  deployments) may supply an explicit `GOOGLE_APPLICATION_CREDENTIALS` file
  (such as an external-account or impersonated ADC JSON) in the model config
  `env:`. Check that credential staging:
  1. Honors an explicit `GOOGLE_APPLICATION_CREDENTIALS` path without copying
     host ADC files onto the shared `/tmp_sessions` volume (`#724`).
  2. Falls back cleanly to the metadata server when no ADC file is set (`#630`,
     `#703`), and fails fast when `GOOGLE_APPLICATION_CREDENTIALS` names a
     missing file (`agy_cli` does not fall back in that case).
  3. Preserves `quota_project_id` / `GOOGLE_CLOUD_QUOTA_PROJECT` handling in
     `agy_cli.py` (`#549`, `#703`) and per-session `CLOUDSDK_CONFIG` isolation.
- **Avoid hardcoded team GCP project IDs in runtime configs.** Downstream
  deployments (such as separate Google Managed MCP GKE and Cloud Run instances)
  rely on `EVAL_GCP_PROJECT_ID` to choose their Vertex AI project. Because a
  non-empty `gcp_project_id` in YAML overrides `EVAL_GCP_PROJECT_ID` in
  `util/gcp.py` (as in `viewer/config/gemini_summarizer_model.yaml`), do not
  introduce new hardcoded project IDs in checked-in service or viewer configs.
- **Canonical tool naming and judge visibility.** All generators must normalize
  MCP tool names to `<server>__<tool>` via `generators/models/tool_naming.py`.
  Note that `goal_completion` needs `include_tool_calls: true` when scoring MCP
  tool arguments or raw tool outputs.

---

## 3. GKE production, test, and containerized worker pods

GKE runs the gRPC eval server in three distinct pod shapes: production
(`evalbench.yaml`), hardened test (`evalbench-test.yaml`), and per-case worker
Jobs (`evalbench/container/`).

- **Production vs. test securityContext disparity (#761).** `evalbench.yaml`
  runs as `runAsUser: 0` with `readOnlyRootFilesystem: false`, 30 CPU / 112Gi,
  a 200Gi generic ephemeral disk (`standard-rwo`) at `/tmp/uv-cache` (resets on
  Pod recreation, not in-place container restart; `entrypoint.sh` prunes
  unreachable cache entries on GKE startup),
  the 1000Gi RWO SSD PVC at `/tmp_sessions`, and GCS Fuse at `/tmp_session_files`
  (requiring `gke-gcsfuse/volumes: "true"`). `evalbench-test.yaml` runs as
  non-root `runAsUser: 65532` with `readOnlyRootFilesystem: true`,
  `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `emptyDir`
  mounts for `/tmp` and `/tmp_sessions`, and `EVALBENCH_SERVER_CONTAINER`.
  Check that new writes target `/tmp`, `/tmp_sessions`, or configured output
  paths rather than `/evalbench` or `/root`.
- **Singleton PVC and ephemeral-storage limits (#673).** `/tmp_sessions` uses a
  `ReadWriteOnce` PVC. Keep `replicas: 1`, `strategy: type: Recreate`, and HPA
  `minReplicas: 1, maxReplicas: 1`. Avoid writing unbounded caches or artifacts
  to node-local `/tmp` (`emptyDir`), which triggers kubelet ephemeral-storage
  evictions and kills in-flight DirectPath sessions.
- **Release rollout pod filtering (#629, #656).** `.ci/release.cloudbuild.yaml`
  must ignore `Terminating` and `Evicted` pods when checking serving digests or
  selecting a pod for the readiness check, and must stop startup log scanning
  at `"Server started"` so post-startup client errors do not trigger false
  rollbacks. The readiness check is `.ci/release/wait_for_ready.py`, which
  reads `/readyz` in the pod. Do not replace it with a gRPC `Ping` from the
  pod: a server that limits its callers rejects the identity of the pod.
- **Per-case containerized execution (#734, #752–#781, `docs/containerized_evals.md`).**
  - Remote run configs may set only `containerization: true|false` (or
    `{enabled: true|false}`). `reject_server_owned_settings()` in
    `container/config.py` blocks client overrides of pools, concurrency,
    `slot_wait_timeout`, resources, image, namespace, or service account
    (`#763`, `#781`). `ContainerAgentEvaluator` also rejects `generator_class`
    when `containerization: true` (`#734`).
  - Operator deployment env vars control the cluster: `EVALBENCH_WORKER_POOLS`,
    `EVALBENCH_MAX_CONCURRENT_PER_POOL`, `EVALBENCH_MAX_SLOT_WAIT_SECONDS`
    (admission pushback returning `RESOURCE_EXHAUSTED` on saturation without
    self-starving admitted runs; invalid values log startup `WARNING` and return
    `INTERNAL` before `set_up_script`, `#781`), `EVALBENCH_CUSTOM_CLASS_MODULES`
    (default `""`, forwarded to case pods via `DEFAULT_INHERITED_ENV`, `#734`),
    `EVALBENCH_SERVER_CONTAINER`, `EVALBENCH_CASE_IMAGE`,
    `EVALBENCH_CONTAINERIZATION_ENABLED` (disabling containerization switches
    to in-process execution rather than stopping evaluation, `#771`), and Downward
    API `POD_NAME` / `POD_UID` /
    `POD_NAMESPACE` for `ownerReferences`.
  - Case pods schedule only on labeled/tainted worker pools
    (`evalbench.io/worker-pool`, `evalbench.io/dedicated=eval-worker:NoSchedule`),
    run under `evalbench-case-ksa` (`automountServiceAccountToken: false`, zero
    K8s RBAC in `evalbench_service/k8s/worker_rbac.yaml`, `#761`), and inherit
    only `DEFAULT_INHERITED_ENV` (never plaintext secrets in Job `env:`).
  - Inside a case pod, `case_runner.py` calls `restrict_custom_classes()`
    (`#734`), honors `EvalCaseSpec.allow_yaml_env` by calling
    `disable_yaml_env_expansion()` when `False` (`#769`), writes its result
    payload to stdout between markers while all logs go to stderr (`#694`), and
    uploads its own GCS sandbox archive (skipping symlinks, hardlinks, and
    special files) before exiting (`#757`, `#764`).
- **Untrusted server inputs (#733, #734, #762, #769).** On the eval server,
  dataset `${VAR}` expansion is restricted to `EVALBENCH_DATASET_ENV_VARS`
  passed explicitly by `eval_service.py` (`#733`), YAML `!ENV` expansion is
  disabled (`disable_yaml_env_expansion()`, `EvalConfig` `yaml.safe_load`
  validation of new and already-uploaded YAML resources, and isolated
  `SafeLoader` subclass in `util/config.py`, `#769`), and dynamic custom classes
  are restricted to `EVALBENCH_CUSTOM_CLASS_MODULES` (`#734`, default empty,
  blocking re-exports). Do not rely solely on `sys.argv[0]` detection. Keep
  symlink and FIFO containment in `SkillsBestPractices` (`#762`),
  `util/sessionmgr.py` (`#657`), and `reporting/gcs_artifact.py` (`#764`).

---

## 4. Docker, Podman, and Cloud Build containers

One image (`evalbench_service/Dockerfile`) backs GKE, Cloud Run, Cloud Build CI,
and local `make container` runs.

- **Double `uv sync --frozen --all-packages` (#389).** The Dockerfile copies
  `pyproject.toml`, `uv.lock`, and `viewer/pyproject.toml` before `COPY . .`,
  and runs `uv sync --frozen --all-packages` before and after `COPY . .` so all
  workspace packages (including `viewer`) build during `docker build` with
  network access. Regenerate `uv.lock` on every `pyproject.toml` edit, and add
  an early `COPY` line for any new `[tool.uv.workspace]` member.
- **`entrypoint.sh` branches and the local container (#319).**
  `entrypoint.sh` selects `supervisord_evalbench.conf` (GKE),
  `supervisord_cloudrun.conf` (Cloud Run, no gRPC server), or
  `supervisord_combined.conf` (local container). `supervisord_combined.conf`
  starts `python evalbench/eval_server.py --localhost`, because ALTS works only
  on Google Cloud compute. The server has no authentication there, binds
  `127.0.0.1`, and local clients must set `EVALBENCH_INSECURE=true`.
  `-e OPTION=--localhost` has no effect. Never add `--localhost` to
  `supervisord_evalbench.conf`: GKE must keep ALTS.
- **Docker vs. Podman, host mounts, and `.dockerignore` (#449).** `Makefile`
  falls back to Podman when Docker is absent. Docker runs with `--net=host`, so
  the `--localhost` server binds `127.0.0.1` of the host. Podman passes
  `--sysctl net.ipv6.conf.all.disable_ipv6=1` and publishes the port, so
  `make container` sets `EVALBENCH_HOST=0.0.0.0` in the container and publishes
  `127.0.0.1:50051:50051` only. Both mount
  `~/.config/gcloud:/root/.config/gcloud` and
  `~/.gemini/antigravity-cli:/root/.gemini/antigravity-cli:ro`. Root containers
  writing into bind-mounted `~/.gemini` or `~/.config/gcloud` leave root-owned
  files that break later host runs, so prefer read-only mounts or rootless
  Podman when exposing host config directories. `.dockerignore` excludes `.git`,
  `.venv`, `results`, and `.jetskicli`, so runtime `GitPython` calls against
  the repo fail inside containers.
- **Image environment, system binaries, and `claudeuser`.** The image sets
  `WORKDIR /evalbench`, `PYTHONPATH=/evalbench/evalbench/evalproto:.`,
  `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python`, `HOME=/root`,
  `CLOUDSDK_CONFIG=/root/.config/gcloud`, and `AGY_CLI_DISABLE_AUTO_UPDATE=true`.
  Changing `cwd` breaks imports. Shelling out to any binary not installed in the
  Dockerfile exits `127`. `claudeuser` exists because Claude Code rejects
  `--dangerously-skip-permissions` as root. Any code dropping to `claudeuser`
  must not leave `CLOUDSDK_CONFIG` pointing at root-only `/root/.config/gcloud`
  or leave sandbox or work directories unwritable. `agy` is installed per
  session at runtime on purpose.
- **Cloud Build execution context.** Cloud Build steps using the EvalBench image
  must set `dir: '/evalbench'` (not `/workspace`) and invoke `uv run --no-sync`
  or the prebuilt venv python so steps do not fail on relative paths or trigger
  runtime syncs.

---

## 5. Local CLI, local gRPC server, and packaged runs

Local runs (`./evalbench/run.sh`, local `eval_server.py --localhost`,
`uvx google-evalbench`, and PyInstaller binaries) differ from GKE in sandbox
lifetime, credentials, config expansion, and transport.

- **Reused local sandboxes vs. fresh server sandboxes (#666, #709).** Local CLI
  runs reuse `.venv/fake_home` (`gemini_cli`), `.venv/fake_home_claude`
  (`claude_code`), `.venv/fake_home_codex` (`codex_cli`), and
  `.venv/fake_home_agy` (`agy_cli`), while `eval_server.py` creates per-session
  sandboxes under `/tmp_sessions/<session_id>/fake_home`. Check that:
  - MCP server, extension, and skill installs are idempotent on a reused
    `fake_home`.
  - `agy_cli` keeps `AGY_CLI_DISABLE_AUTO_UPDATE=true` and runs its locked
    one-time `agy update` before reading `--version` (`#666`). This stops local
    runs from reporting an old version while executing an auto-updated binary.
  - Multi-trial local runs (`num_trials > 1`) snapshot and restore `fake_home`
    and `work_dir` through `TrialSnapshot` (`#709`) without leaking new state or
    following symlinks.
- **Local vs. server credential and config behavior (#703, #724, #733, #769, #779).**
  Local runs copy host ADC into `fake_home`, allow `CLOUDSDK_CONFIG` to read
  host `~/.config/gcloud`, copy only `.credentials.json` from `~/.claude` via
  `write_owner_only_file` (never `settings.json` or `CLAUDE.md`), and keep full
  YAML `!ENV` and dataset `${VAR}` expansion (including local CLI containerized
  runs where `EvalCaseSpec.allow_yaml_env` stays `True`). In shared server mode,
  skip copying host ADC/`.credentials.json`, avoid baking static bearer tokens
  into `mcp_servers.json` on `/tmp_sessions`, and disable `!ENV` expansion.
  Hardening server mode must not break local paths or rely solely on
  `sys.argv[0]` when an explicit parameter or flag can separate server and local
  behavior (`#733`, `#769`).
- **Local gRPC server and K8s safety gates (#336, #722, #752).** Local machines
  lack ALTS: start `eval_server.py --localhost` (binds `127.0.0.1:50051`) and
  connect with `EVALBENCH_INSECURE=true`. Notice `run_service.sh` hardcodes
  `python3 ./eval_server.py` without forwarding CLI flags (so `--localhost`
  cannot be passed through it), and `run_client.sh` defaults to ALTS unless
  `EVALBENCH_INSECURE=true` is set in the environment. Local CLI runs also block
  submitting Kubernetes Jobs via local kubeconfig unless
  `EVALBENCH_ALLOW_LOCAL_KUBECONFIG=1` is set (`#752`), and must never sweep
  Jobs owned by other runs.
- **Local shell limits and standalone packaging (#589, #684).** `evalbench/run.sh`
  sets `ulimit -n 4096` (required for concurrent runners/subprocesses), exports
  `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python`, and runs `uv run --no-sync`.
  Installed wheels (`uvx google-evalbench`) rely on tracked `evalproto` stubs
  plus `evalproto/__init__.py` and lazy gRPC imports (`#589`). PyInstaller
  binaries (`release.yml`) require runtime data files and package metadata in
  `pyinstaller.spec` and must not enable `strip=True` on Windows (`#684`).

---

## 6. Downstream gRPC clients and multi-deployment consumers

External gRPC clients and self-hosted deployments consume EvalBench across
independent release cycles. Check these wire, protocol, and packaging contracts
whenever a PR edits `evalproto/`, `eval_server.py`, `eval_service.py`,
`util/config.py`, `util/sessionmgr.py`, or container startup.

### Wire and RPC contracts

- **Proto wire compatibility (`evalbench/evalproto/*.proto`).** Downstream
  clients maintain mirrored `.proto` definitions and deploy on separate
  schedules from the GKE server. Flag field renumbering, field type changes,
  RPC renames, and unused wire fields (`#575`).
- **Shared `EvalService` workloads (agentic and large NL2SQL).** `EvalService`
  serves both small agentic suites and large batch or streaming NL2SQL
  benchmarks (`ListEvalInputs`, `Eval`, `streaming_eval`, `Interact`). Do not
  return unbounded per-item payloads in `EvalResponse` or buffer full datasets
  unnecessarily in memory, because large NL2SQL runs hit gRPC message size caps
  and pod memory ceilings (`#621`, `#671`).
- **Exact session-recovery contract.** `Eval`, `Interact`, and `AgentInteract`
  in `eval_service.py` return `StatusCode.FAILED_PRECONDITION` with detail
  `"Session not configured"` when a pod restart clears in-memory session state.
  Preserve both the code and wording. Test clients that rotate `client-rpc-id`
  on `Eval` or `ListEvalInputs` recovery and clients that retry `Ping`,
  `Connect`, and `EvalConfig` with the original ID. Check that both can
  recover after a restart without weakening session ownership checks.
- **Terminal vs. retriable gRPC status codes.** Unhandled Python exceptions in
  `EvalServicer` surface as `StatusCode.UNKNOWN`. Downstream clients retry
  `UNKNOWN`, `UNAVAILABLE`, and `CANCELLED`, which re-runs full multi-turn
  evaluations. Return `INVALID_ARGUMENT` (including `!ENV` or YAML validation
  errors, `#769`), `PERMISSION_DENIED` (disallowed custom class, `#734`),
  `RESOURCE_EXHAUSTED` (worker-pool admission saturation, `#781`), or
  `FAILED_PRECONDITION` (as with `EmptyEvalResultError`) so clients handle them
  accurately.
- **HTTP/2 keepalive and message size limits.** `eval_server.py` uses gRPC
  C-core's default ping policy (`min_ping_interval_without_data_ms=300000`,
  `max_ping_strikes=2`). Downstream clients set 330s keepalive and 100 MiB max
  send/receive limits for long `Eval` streams (up to 2 hours) and idle gaps
  between `ListEvalInputs` and `Eval`. Changes to `grpc.aio.server()` options
  must preserve keepalive and message-size compatibility so clients do not hit
  `GOAWAY: ENHANCE_YOUR_CALM ("too_many_pings")`.
- **Startup readiness sentinel (`"Server started"`).** Both
  `.ci/release.cloudbuild.yaml` and local container launchers poll container
  logs for `"Server started"` (`eval_server.py`). Do not remove or reword it.

### Response schemas, streams, and resource uploads

- **`summary_in_response: true` JSON schema.** Downstream CI runners parse
  `EvalResponse.response` as:
  `{"job_id": "...", "summary": {"total": <int>, "scores": {"<metric>": <int|float>}, "generation_latency": {"p50": ..., "p90": ...}}}`
  and compute `scores[metric] / total`. Keep `total` an integer, keep score
  counts finite numbers, and preserve existing metric keys (such as
  `"executable"` for NL2SQL).
- **Bidirectional stream termination markers.** `Interact` closes cleanly when
  the server yields a final `EvalInputRequest` whose JSON `payload` contains
  both `"job_id"` and `"summary"`. `AgentInteract` closes cleanly on
  `AgentStreamMessage(correlation_id="final_summary", session_summary=...)`.
- **Client resource uploads and path rewriting.** Clients upload referenced
  files in `EvalConfigRequest.resources`, and `eval_service.py` rewrites
  `google3/` paths inside the run config and uploaded `.yaml` files via
  `update_google3_relative_paths()` (`util/config.py`). Check new file-path
  config fields (especially nested lists/dicts or non-`.yaml` config files) so
  they do not pass locally and fail on remote gRPC sessions.

### Multi-deployment GKE, Cloud Run, and Cloud Build consumers

- **Top-level ADC files under `/tmp_sessions`.** Cross-org GKE deployments may
  place an external-account or impersonated ADC JSON file at the top level of
  `/tmp_sessions/` and pass `GOOGLE_APPLICATION_CREDENTIALS` plus optional
  `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE` in model config `env:`.
  `SessionManager.load_sessions_from_disk()` must leave top-level regular
  non-directory files intact (while still unlinking unexpected symlinks), and
  generators must preserve `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE`.
- **Quota vs. resource GCP project precedence.** Vertex AI billing project
  resolution varies by generator: `GOOGLE_CLOUD_PROJECT` for Gemini CLI and
  AGY, `vertex_project_id` to `ANTHROPIC_VERTEX_PROJECT_ID` for Claude Code,
  and `gcp_project_id` to `EVAL_GCP_PROJECT_ID` for `gcp_vertex_gemini` judges
  and simulated users. Scenario `env` overrides do not change AGY's startup
  Vertex project or `gcp_vertex_gemini` judges.
- **Canonical `setup.mcp_servers` config shape.** Downstream config builders
  emit `setup.mcp_servers.<name>.httpUrl` and `oauth.scopes: [...]`. Keep
  backward compatibility when changing MCP server config keys.
- **Downstream Cloud Build invocation.** External CI pipelines run the
  published image with `entrypoint: bash`, `cd /evalbench`, and
  `python3 evalbench/evalbench.py --experiment_config=/workspace/...`. Preserve
  direct `python3 evalbench/evalbench.py` execution and absolute config paths.
