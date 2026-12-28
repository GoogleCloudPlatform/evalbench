# Containerized Eval Cases

By default, agentic evaluations run every scenario as a subprocess inside the eval server pod. All scenarios share one filesystem, one Python environment, and one pod's CPU and memory.

**Containerized execution** runs each eval case as its own short-lived Kubernetes Job on dedicated, autoscaling GKE worker node pools. Enable it per run config with `containerization: true` (or `containerization: {enabled: true}`).

> [!NOTE]
> Containerized execution supports **Antigravity CLI** (`generator: agy_cli`), **Claude Code** (`generator: claude_code`), **Codex CLI** (`generator: codex_cli`), and **Gemini CLI** (`generator: gemini_cli`) on the batch `agent` and `geminicli` orchestrators. Other generators, custom `generator_class` overrides, other orchestrators, and streaming evaluations raise `ValueError`.

## How it works

1. `AgentOrchestrator` reads `containerization:` from the run config. When disabled or absent, it runs the normal in-process `AgentEvaluator`.
2. `ContainerAgentEvaluator` splits the evalset into one scenario (or one trial when `num_trials > 1`) per `EvalCaseSpec`. Each spec bundles only the execution fields of the scenario JSON (stripping answer keys such as `expected_trajectory`, `expected_skills`, `success_criteria`, `binary_rubric`, and single-turn `conversation_plan`), a trimmed run config, inlined model YAMLs, declared `env_files`, and small UTF-8 session files (up to 256 KiB each; 1 MiB ConfigMap limit).
3. `set_up_script` and `tear_down_script` run **once per run on the eval server** and are stripped from child specs so concurrent containers do not race on shared fixtures.
4. `WorkerPoolRouter` assigns cases round-robin across the pools configured in `EVALBENCH_WORKER_POOLS`, bounded by a process-wide per-pool concurrency cap (`EVALBENCH_MAX_CONCURRENT_PER_POOL`, default `8`) shared by every active session on the server.
5. `KubernetesJobBackend` mounts the spec as a ConfigMap, submits a one-shot Job (`backoffLimit: 0`) to the selected worker pool, polls cluster state via a shared snapshot (2 `LIST` calls per poll interval regardless of active cases), reads the line-anchored sentinel-delimited JSON result from `stdout` only when the Job succeeds and the container exits `0` (payloads from failed Jobs are rejected), and deletes succeeded or abandoned (cancelled / fail-fast) Jobs. Finished failed Jobs stay until `ttl_seconds_after_finished` when `keep_failed_jobs` is true.
6. The case container runs agent CLI turns, the simulated user, and only sandbox-filesystem scorers that read `fake_home` without scenario answer keys (`dataform_compile`, `dataform_run`, `dbt_compile`, `dbt_run`, and `skills_best_practices` without `skills_dir`). All other scorers (including `trajectory_matcher`, `skills_trajectory`, `goal_completion`, `behavioral_metrics`, `binary_rubric_scorer`, `parameter_analysis`, latency/token metrics, and `delegated` scorers) run on the eval server against the trusted, unstripped scenario after the pod finishes. When `reporting.gcs_artifacts` is enabled (non-empty `bucket`, `delegated` not true), the case pod zips and uploads its own sandbox home to `gs://<bucket>/<path_prefix>/<job_id>/<case_id>.zip` (default `path_prefix: results`), records `artifact_uri`, and clears pod-local `fake_home` to `None`. On the server, `ContainerAgentEvaluator` verifies that `artifact_uri` matches the case's exact expected URI and `GcsReporter` skips rows that already have `artifact_uri` or null `fake_home`.

## One-time cluster setup

Worker pools live in the existing GKE cluster and scale to zero when idle. Taints keep case pods off the default pool (where the eval server runs) and keep other workloads off worker pools.

### 1. Create worker pools, RBAC, and the case ServiceAccount

Ensure the target GKE cluster has Workload Identity Federation enabled (`--workload-pool=<gcp-project>.svc.id.goog`) because worker pools are created with `--workload-metadata=GKE_METADATA`. Point `kubectl` at the target cluster first (for example via `gcloud container clusters get-credentials <gke-cluster> --location <zone-or-region> --project <gcp-project>`) or pass `KUBE_CONTEXT=<context>`. `worker_pools.sh` does not modify kubeconfig; when `DRY_RUN=0` and `KUBE_CONTEXT` is unset, it aborts if the active `gke_*` context does not match `PROJECT`/`LOCATION`/`CLUSTER`. `LOCATION` accepts either a GKE zone (for example `us-central1-c`) or a region (for example `us-central1`); `ZONE` is also accepted as an alias.

```bash
PROJECT=<gcp-project> \
CLUSTER=<gke-cluster> \
LOCATION=<zone-or-region> \
CASE_GSA=<case-gsa>@<gcp-project>.iam.gserviceaccount.com \
  ./evalbench_service/k8s/worker_pools.sh create
```

Regional clusters (`LOCATION=<region>`) and explicit multi-zone `NODE_LOCATIONS` automatically use pool-wide bounds (`--total-min-nodes` / `--total-max-nodes`, defaulting to `MIN_NODES`/`MAX_NODES` = `0`/`10`) and `--location-policy` (default `ANY`) so capacity does not multiply by zone count. Single-zone clusters use per-zone bounds (`--min-nodes` / `--max-nodes`) unless `TOTAL_MIN_NODES` or `TOTAL_MAX_NODES` is set. To pin a pool to specific zones and reduce single-zone stockouts, set `NODE_LOCATIONS`:

```bash
PROJECT=<gcp-project> \
CLUSTER=<gke-cluster> \
LOCATION=<zone-or-region> \
NODE_LOCATIONS=us-central1-a,us-central1-b,us-central1-f \
CASE_GSA=<case-gsa>@<gcp-project>.iam.gserviceaccount.com \
  ./evalbench_service/k8s/worker_pools.sh create
```

For a secondary namespace (such as `evalbench-test-namespace`), reuse the existing cluster-wide pools and apply only RBAC and the case ServiceAccount. If a namespace is deleted and recreated later, re-run `worker_pools.sh rbac` to restore its ServiceAccount, Role, and RoleBinding:

```bash
NAMESPACE=evalbench-test-namespace \
KSA=evalbench-test-ksa \
PROJECT=<gcp-project> \
CASE_GSA=<case-gsa>@<gcp-project>.iam.gserviceaccount.com \
  ./evalbench_service/k8s/worker_pools.sh rbac
```

> [!IMPORTANT]
> Keep `CASE_KSA` named `evalbench-case-ksa` in every namespace (including test namespaces). ServiceAccounts are namespace-scoped, and remote run configs cannot override `service_account` away from the default `evalbench-case-ksa`.

Set `DRY_RUN=1` on any subcommand (`create`, `rbac`, `delete`, `list`) to preview commands without calling `gcloud` or `kubectl`. Pass `NODE_SERVICE_ACCOUNT` separately if worker node VMs need a custom GCP service account, and `CASE_GSA_PROJECT` if `CASE_GSA` lives in a different GCP project than the cluster.

### 2. Minimal dispatcher RBAC

`evalbench_service/k8s/worker_rbac.yaml` creates `ServiceAccount/evalbench-case-ksa` (with `automountServiceAccountToken: false` and **no** RBAC bindings) and binds `Role/evalbench-case-dispatcher` only to the eval server's dispatcher KSA (`evalbench-ksa`):

| API group | Resource | Verbs | Used for |
|---|---|---|---|
| `batch` | `jobs` | `create`, `list`, `delete` | Submit cases, shared snapshot poll, orphan sweep, cleanup |
| `""` | `configmaps` | `create`, `list`, `patch`, `delete` | Mount case spec, attach Job ownerReference, ownerless sweep, cleanup |
| `""` | `pods` | `get`, `list` | Resolve server image digest, shared snapshot poll, log lookup |
| `""` | `pods/log` | `get` | Read sentinel-delimited case result |
| `""` | `serviceaccounts` | `get` | Preflight check that `evalbench-case-ksa` exists |

### 3. Eval server Deployment environment

The eval server Deployment needs the downward-API identity variables (so case Jobs carry an `ownerReference` to the server pod and resolve the server's own image digest), GCP project/region defaults, and the cluster worker-pool list:

- `POD_NAME`, `POD_UID`, `POD_NAMESPACE` (already set in `evalbench.yaml` and `evalbench-test.yaml`).
- `EVAL_GCP_PROJECT_ID` and `EVAL_GCP_PROJECT_REGION` (plus optional `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION`): inherited by case pods for Vertex AI simulated users and LLM scorers when model YAMLs omit `gcp_project_id` and `gcp_region` (already set in `evalbench.yaml` and `evalbench-test.yaml`).
- `EVALBENCH_WORKER_POOLS`: comma-separated list of dedicated worker pool names (already set to `evalbench-worker-pool-1,evalbench-worker-pool-2` in `evalbench.yaml` and `evalbench-test.yaml`).
- `EVALBENCH_CONTAINERIZATION_ENABLED`: optional server-side kill switch (default: allowed). Set to `false` (or `0`, `no`, `off`) to run all new containerized configs in-process without editing client run configs.
- `EVALBENCH_MAX_CONCURRENT_PER_POOL`: optional per-pool concurrency cap across all active runs (default `8`; set to `150` in `evalbench.yaml` for 300 concurrent cases across 2 pools). Size this to match each worker pool's node count and `MACHINE_TYPE` capacity (for example, `MACHINE_TYPE=n2-standard-16 MAX_NODES=12 DISK_SIZE=250` per pool holds ~13–14 case pods per node, or ~312–336 pods across 2 pools).
- `EVALBENCH_MAX_SLOT_WAIT_SECONDS`: optional admission cap (in seconds) on how long a containerized run waits for its first free worker-pool slot (unset waits indefinitely). When all pools remain full past the limit, the `Eval` RPC returns gRPC `RESOURCE_EXHAUSTED` so callers can back off and retry. Once a run acquires its first slot, remaining cases in that run wait for slots as earlier cases complete.
- `EVALBENCH_SERVER_CONTAINER`: required when the server container name is not `evalbench-eval` and sidecars may be present (set to `evalbench-test-eval` in `evalbench-test.yaml`).

## Security and isolation model

| Isolated per case | Shared across cases |
|---|---|
| Container filesystem (`fake_home`, `/tmp`, Python env) | Worker node Linux kernel |
| Process namespace (PID 1 SIGTERM handler exits immediately) | Run-level `set_up_script` / `tear_down_script` fixtures |
| CPU, memory, and ephemeral-storage requests/limits | Workload Identity GCP service account (`CASE_GSA`) |
| Pod IP and zero Kubernetes API access (`evalbench-case-ksa`, token unmounted) | |
| `seccompProfile: RuntimeDefault` | |

- **Least-privilege `CASE_GSA`:** Case pods authenticate to GCP via Workload Identity (no mounted SA key secret needed). Bind `evalbench-case-ksa` to a dedicated least-privilege GCP service account that has only the APIs and test fixtures evaluations need — **never** cluster-admin or `container.*` roles. When `reporting.gcs_artifacts` is enabled, grant create-only object writes (`storage.objects.create`) scoped to a dedicated sandbox bucket or non-`results/` prefix rather than broad access to server result storage.
- **Root inside the container and answer-key separation:** Case pods run as `uid=0` (same as the eval server). For Claude Code, EvalBench drops privileges to the non-root `claudeuser` account and gives it ownership of the re-rooted `/tmp/evalbench-work/<case>` directory. Answer-key fields (`expected_trajectory`, `expected_skills`, `success_criteria`, `binary_rubric`, custom golden fields, and `conversation_plan` for single-turn cases) and server-side scorer configs/rubrics are stripped from `/etc/evalbench-case` and kept on the eval server. Multi-turn scenarios (`max_turns > 1`) still mount `conversation_plan` for the in-pod simulated user.
- **Failed-job sentinel rejection:** `KubernetesJobBackend` rejects `RESULT_BEGIN` payloads whenever a Job fails or the case container exits non-zero, and `ContainerAgentEvaluator` drops unexpected pod `scoring_results` and overwrites row identity, metadata, and `scenario` fields from the server's trusted copy.

## Run config reference

Choose the [Antigravity CLI example](/datasets/agy-cli-tools/example_run_containerized_config.yaml), [Claude Code example](/datasets/claude-code-tools/example_run_containerized_config.yaml), [Codex CLI example](/datasets/codex-cli-tools/example_run_containerized_config.yaml), or [Gemini CLI example](/datasets/gemini-cli-tools/example_run_containerized_config.yaml). Each case starts with a fresh home directory. All turns in a case share that home and CLI session.

For remote gRPC runs, upload the dataset and both model YAMLs as `EvalConfig` session resources. The stock `evalbench/client/eval_client.py` uploads local datasets but not model YAMLs. For multi-turn scenarios, replace the no-op simulated user in the Antigravity, Codex, and Gemini examples with a user model.

The Antigravity example asks `agy` to run `echo evalbench-agy-ok` with `run_command`. It needs no MCP server. The trajectory score checks the tool name, not the command output or exit status.

Each Antigravity case downloads the latest `agy` release and probes the model before the first turn. Workers need network access to the [installer](https://antigravity.google/cli/install.sh) and its downloads. The [model config](/datasets/model_configs/agy_cli_sandbox_model.yaml) uses Workload Identity and the metadata project for quota. The case service account needs access to the selected model. To use another quota project, set `env.GOOGLE_CLOUD_QUOTA_PROJECT` in the uploaded model YAML.

The Codex CLI example calls a read-only `list_instances` tool on a fake Cloud SQL MCP server in the worker image. The Cloud SQL data is synthetic, but the model call still uses OpenAI. Before you run it, set `openai_api_key_secret` in the [Codex model config](/datasets/model_configs/codex_cli_sandbox_model.yaml) to a numeric Secret Manager version. See [Codex worker setup](/docs/codex_cli_agent_testing.md#containerized-cases-on-gke) for access requirements.

The Gemini CLI example asks the agent to create a greeting file in its sandbox. The server scores the `write_file` tool call, not the file contents.

The [Gemini CLI model config](/datasets/model_configs/gemini_cli_vertex_model.yaml) uses Vertex AI and the eval server's `GOOGLE_CLOUD_PROJECT`. Grant the case service account access to the model in that project. Workers need access to the npm registry for the configured `gemini_cli_version`.

### Remote run config setting

`eval_service.py` enforces `reject_server_owned_settings`: a run config sent over the `EvalConfig` RPC may only opt in or out:

```yaml
containerization: true   # or false; {enabled: true|false} is also accepted
```

All other containerization settings — including `worker_pools`, `max_concurrent_per_pool`, `slot_wait_timeout`, `resources`, `env`, `job_timeout`, `poll_interval_seconds`, `ttl_seconds_after_finished`, `keep_failed_jobs`, `image_pull_grace_seconds`, `unschedulable_grace_seconds`, `backend`, `image`, `namespace`, `service_account`, `secrets`, `inherit_env`, `command`, `image_pull_policy`, `taint_key`, `taint_value`, `pool_selector_label`, `automount_service_account_token`, and `bind_to_server_pod` — are owned by the eval server deployment and rejected in remote run configs. (Local CLI runs not sent through `EvalConfig` still accept explicit mapping overrides.)

### Server-managed defaults

| Setting | Default | Notes |
|---|---|---|
| Per-pool concurrency | `8` | Override via `EVALBENCH_MAX_CONCURRENT_PER_POOL` |
| Per-case CPU / memory / disk | `1`/`4` CPU, `4Gi`/`4Gi` memory, `8Gi`/`20Gi` ephemeral storage | Equal memory request and limit prevents OOM-killing neighbour pods |
| Job `activeDeadlineSeconds` | `eval_case_timeout + 10m` (fallback `60m + 10m`) | Extra 10 m covers image pull, startup, and artifact upload |
| Shared snapshot poll interval | `5s` (clamped `>= 1s`) | 2 `LIST` calls per interval regardless of active case count |
| Failed Job retention | Kept for `900s` (`ttl_seconds_after_finished`) | Successful Jobs are deleted immediately |
| Image-pull / unschedulable grace | `300s` / `600s` | Allows cold-start pulls and scale-from-zero node provisioning |

By default, case pods inherit `EVAL_GCP_PROJECT_ID`, `EVAL_GCP_PROJECT_REGION`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, and `EVALBENCH_CUSTOM_CLASS_MODULES` when the server sets them. They also inherit the [Secret Manager policy](eval_server.md#limit-secret-manager-access): `EVALBENCH_SECRET_CHECK`, `EVALBENCH_ALLOWED_DB_SECRETS`, and `EVALBENCH_ALLOWED_MODEL_SECRETS`.

### Server and local CLI environment variables

| Variable | Default | Purpose |
|---|---|---|
| `POD_NAME`, `POD_UID`, `POD_NAMESPACE` | downward API | OwnerReference binding and default Job namespace (`evalbench-namespace` fallback) |
| `EVALBENCH_WORKER_POOLS` | unset (required when enabled) | Comma-separated dedicated GKE worker pool names managed by the server |
| `EVALBENCH_CONTAINERIZATION_ENABLED` | unset (allowed) | Server-side kill switch: set to `false`, `0`, `no`, or `off` to force new runs in-process (invalid values fail containerized `Eval` RPCs with `INTERNAL`) |
| `EVALBENCH_MAX_CONCURRENT_PER_POOL` | `8` | Cluster-wide cap on active cases per pool |
| `EVALBENCH_MAX_SLOT_WAIT_SECONDS` | unset (wait indefinitely) | Optional admission cap (seconds) on waiting for a run's first worker-pool slot; returns gRPC `RESOURCE_EXHAUSTED` if all pools remain full |
| `EVALBENCH_SERVER_CONTAINER` | `evalbench-eval` | Container name used to resolve the server's immutable image digest |
| `EVALBENCH_CASE_IMAGE` | server digest (`self`) | Explicit case image override when not pinning to the server pod |
| `EVALBENCH_CONTAINER_EVAL_THREADS` | `512` | Max concurrent containerized `Eval` RPCs (separate from `EVALBENCH_EVAL_THREADS`) |
| `EVALBENCH_CONTAINER_DISPATCH_THREADS` | `512` | Shared thread pool for slot-holding cases |
| `EVALBENCH_ALLOW_LOCAL_KUBECONFIG` | unset | Set to `1` to allow submitting Jobs from outside a cluster via local kubeconfig |

## Reliability, multi-trial, and failure reporting

- **Self-image digest pinning:** Leaving `image` unset runs every case on the eval server pod's exact `@sha256:` digest (`imagePullPolicy: IfNotPresent`), preventing mid-run image drift.
- **RPC cancellation and cleanup:** Cancelling an `Eval` RPC cancels queued cases and deletes running Jobs. When the eval server pod is deleted or replaced, Kubernetes garbage collection deletes its case Jobs and ConfigMaps via `ownerReferences`. After an in-pod server process restart (where the pod and `ownerReferences` survive), `KubernetesJobBackend` runs an orphan sweep on the first subsequent containerized run to delete unfinished case Jobs and ownerless case ConfigMaps from the previous process.
- **Fail-fast diagnostics:** Permanent startup errors (`InvalidImageName`, `ErrImageNeverPull`, `CreateContainerConfigError`) fail immediately; missing `evalbench-case-ksa` or RBAC `LIST` 403s fail in `prepare()` before any Job is created.
- **Failure categories and incomplete runs:** Harness/cluster failures produce a failure row tagged with `failure_category` (`capacity`, `startup`, `timeout`, `cancelled`, or `infrastructure`) instead of silently dropping the scenario. When any case fails to produce a result, partial results are still reported and the run finishes with an error (`incomplete_reason`).
- **Queue wait pushback:** When `EVALBENCH_MAX_SLOT_WAIT_SECONDS` is set and all worker pools remain full past the limit, an `Eval` RPC that has not acquired its first slot fails with gRPC `RESOURCE_EXHAUSTED` and reports no rows so callers can back off and retry (if `set_up_script` ran, `tear_down_script` runs before returning). Once a run acquires its first slot, remaining cases in that multi-case or multi-trial run wait for slots as earlier cases finish (bounded by RPC cancellation and caller deadline) so runs larger than cluster capacity do not self-starve.
- **Multi-trial (`num_trials > 1`):** Each trial expands into its own case container (`<scenario_id>_trial_<k>`) running **in parallel**. Cloud resources are not reset between trials; set `num_trials: 1` on scenarios that mutate shared cloud state.
- **Sandbox artifact uploads:** When `reporting.gcs_artifacts` is configured (and `delegated` is not true), each case pod uploads its sandbox archive before exiting using a 60 s upload timeout and a 256 MiB uncompressed archive cap, skipping hidden files/directories, `.venv`, `__pycache__`, `node_modules`, `venv`, symlinks, hardlinks, and special files. Upload runs on scored cases, `eval_case_timeout` timeouts, zero-row failures, and uncaught evaluator exceptions, and logs the error without failing the case if GCS is unreachable; it does **not** run when a pod is hard-killed (`activeDeadlineSeconds`, RPC cancel `SIGTERM`, or `OOMKilled`).
- **Emergency kill switch (`EVALBENCH_CONTAINERIZATION_ENABLED`):** Set `EVALBENCH_CONTAINERIZATION_ENABLED=false` (or `0`, `no`, `off`) on the eval server Deployment to run new containerized configs in-process without changing client run configs:
  ```bash
  kubectl -n <namespace> set env deployment/<eval-server-deployment> \
    EVALBENCH_CONTAINERIZATION_ENABLED=false
  ```
  To re-enable containerization, remove the variable with `EVALBENCH_CONTAINERIZATION_ENABLED-`. Leave this variable out of the Deployment manifest so future deploys do not overwrite an active rollback. Updating an environment variable restarts the singleton eval server pod (`replicas: 1`, `strategy: Recreate`) and terminates in-flight runs and case Jobs. Fallback runs record `containerization: false` and `containerization_disabled_by_env: true` in reported configs. On an `EVALBENCH_CALLER_CHECK=enforce` cluster, disabling `EVALBENCH_CONTAINERIZATION_ENABLED` blocks `dataform_compile`, `dataform_run`, `dbt_compile`, and `dbt_run` unless they are opted in via `EVALBENCH_ALLOWED_HOST_SCORERS` and `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS`. `EvalConfig` and orchestrator validation still reject unsupported configs. Unrecognized values log an `ERROR` at server startup and fail containerized `Eval` RPCs with gRPC `INTERNAL` before `set_up_script` runs, while in-process RPCs continue to work.
- **Unshippable local inputs:** Uploaded session directories, binary files, and files over 256 KiB fail up front with an error. In server mode, out-of-session paths, symlinks, hard links, and non-regular files (such as FIFOs) are also rejected. `resolved_work_dir` is re-rooted to `/tmp/evalbench-work/<case_id>` without copying host files (a non-empty work dir logs a warning).

## Troubleshooting

- **`containerization is enabled but worker_pools is empty`:** Set `EVALBENCH_WORKER_POOLS` (comma-separated pool names) on the eval server Deployment.
- **Jobs stuck `Pending` / `failure_category=capacity`:** Verify node pools carry label `evalbench.io/worker-pool=<pool>` and taint `evalbench.io/dedicated=eval-worker:NoSchedule`, and that per-case resource requests fit `MACHINE_TYPE`.
  ```bash
  kubectl get nodes -L evalbench.io/worker-pool
  kubectl -n <namespace> get jobs -l app=evalbench-eval-case
  kubectl -n <namespace> describe job <job-name>
  ```
- **`Case service account ... does not exist` or RBAC 403:** Run `./evalbench_service/k8s/worker_pools.sh rbac` in the server's namespace.
- **`Case container produced no result payload`:** Finished failed Jobs are retained for 900 s by default (`keep_failed_jobs: true`), while abandoned Jobs (cancelled RPCs, wait timeouts, or fail-fast startup/capacity errors) are deleted immediately; inspect `kubectl -n <namespace> logs job/<job-name>` on retained Jobs before TTL cleanup.
- **`EVALBENCH_CONTAINERIZATION_ENABLED must be a boolean`:** Fix the invalid value in the Deployment environment variable (`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`) or remove the variable.
- **Local CLI refuses kubeconfig:** Set `EVALBENCH_ALLOW_LOCAL_KUBECONFIG=1`, `EVALBENCH_CASE_IMAGE=<image>`, and `EVALBENCH_WORKER_POOLS=<pools>` intentionally before running against a cluster from a workstation.

## Related

- [Agentic evaluations](/docs/agentic-evals.md)
- [Antigravity CLI agent testing](/docs/agy_cli_agent_testing.md)
- [Claude Code agent testing](/docs/claude_code_agent_testing.md)
- [Codex CLI agent testing](/docs/codex_cli_agent_testing.md)
- [Gemini CLI agent testing](/docs/gemini_cli_agent_testing.md)
- [Run config reference](/docs/configs/run-config.md)
