# Eval server

`evalbench/eval_server.py` runs EvalBench as a gRPC service. A client sends a run config and its files, and the server runs the evaluation.

## Limit who can call the server

A run config can make the server run programs, for example `set_up_script`. Accept only the callers that you trust.

The server uses [ALTS](https://cloud.google.com/docs/security/encryption-in-transit/application-layer-transport-security), which is available on Google Cloud. ALTS gives the server the service account of each caller. Set these variables in the environment of the server:

| **Setting** | **Description** |
| ----------- | --------------- |
| `EVALBENCH_ALLOWED_CALLERS` | The service accounts that can call the server, separated by commas. |
| `EVALBENCH_SCRIPT_ALLOWED_CALLERS` | The service accounts that can run `set_up_script` and `tear_down_script`, separated by commas. Empty by default. An empty list denies scripts only when `EVALBENCH_CALLER_CHECK=enforce`. Callers must also be in `EVALBENCH_ALLOWED_CALLERS`. |
| `EVALBENCH_CALLER_CHECK` | `log` (default): the server rejects no caller. It logs each caller and warns when a caller is not in the required allowlist. <br> `enforce`: callers missing from the required allowlist get `PERMISSION_DENIED`. |

Start with `log` to find the service accounts of your callers. Add them to `EVALBENCH_ALLOWED_CALLERS`, add script callers to `EVALBENCH_SCRIPT_ALLOWED_CALLERS`, and set `enforce`. The server does not start if `EVALBENCH_CALLER_CHECK` has a different value.

In Kubernetes (`evalbench_service/k8s/evalbench.yaml` and `evalbench_service/k8s/evalbench-test.yaml`), the server Deployment loads these variables from an optional Secret named `evalbench-caller-policy` (`envFrom.secretRef` with `optional: true`). Clusters without that Secret start in `log` mode.

When updating an existing cluster:

- `.ci/release.cloudbuild.yaml` deploys with `kubectl set image` and does not run `kubectl apply`. Attach `evalbench-caller-policy` to existing Deployments with a targeted `kubectl patch` on `envFrom` instead of `kubectl apply` (the manifests reference mutable tags such as `:latest`, so `kubectl apply` can overwrite the pinned image or out-of-band `env` entries).
- Explicit `env` entries override `envFrom`. Remove any `EVALBENCH_CALLER_CHECK` or `EVALBENCH_ALLOWED_CALLERS` entry from `env`.
- Kubernetes reads `envFrom` at container start, so restart the pod after creating or updating the Secret.
- Verify `Caller check: enforce` in the server startup logs after restart.

If the server fails startup repeatedly (`FATAL`), `supervisord` stops PID 1 with `SIGTERM` so Kubernetes restarts the pod and enters `CrashLoopBackOff`. Because `supervisord` exits cleanly on `SIGTERM`, Kubernetes reports `Reason: Completed` with exit code `0`. Alerts that check only non-zero exit codes will miss this restart.

With `enforce`:

- The server does not start if `EVALBENCH_ALLOWED_CALLERS` is empty. An empty `EVALBENCH_SCRIPT_ALLOWED_CALLERS` is valid and denies `set_up_script` and `tear_down_script` for all callers.
- The caller check applies to every gRPC method, including `Ping`. For health checks without a caller identity, use `GET /readyz` on `EVALBENCH_HEALTH_PORT` (default `8000`).
- `EVALBENCH_SCRIPT_ALLOWED_CALLERS` is checked on both `EvalConfig` and `Eval`. Callers not on that list receive `PERMISSION_DENIED` when a run config sets `set_up_script` or `tear_down_script`.

In all ALTS modes (`log` and `enforce`):

- Connections without a verified ALTS identity fail (`UNAUTHENTICATED` in `log` mode, `PERMISSION_DENIED` in `enforce` mode).
- A session belongs to the caller that created it. A different caller gets `PERMISSION_DENIED` on that session.

In all server modes (ALTS and `--localhost`):

- `client-rpc-id` must match `[A-Za-z0-9_.-]{16,128}` and cannot be `"default"`.
- Only `Ping`, `Connect`, and `EvalConfig` create sessions. `ListEvalInputs`, `Eval`, `Interact`, and `AgentInteract` return `FAILED_PRECONDITION` (`Session not configured`) for absent or unconfigured sessions.
- After a restart of the server, directories loaded from disk stay reaper-only tombstones. Any RPC on an earlier session gets `FAILED_PRECONDITION` (`Session not configured`), and the client must start a new session.
- A session is locked while `Eval`, `Interact`, or `AgentInteract` runs. Concurrent streams and `EvalConfig`/`Connect` overwrites on that ID return `FAILED_PRECONDITION`. Pre-execution same-owner `EvalConfig` retries remain valid.

## Script path rules

In server mode (both ALTS and `--localhost`), upload setup and teardown scripts as `EvalConfig` resources. Server-local relative script paths no longer work in server mode. The server checks `set_up_script` and `tear_down_script` paths on both `EvalConfig` and `Eval`. Each path must resolve inside the session directory with no symlinks or `..` traversal, or the RPC fails with `INVALID_ARGUMENT`.

`evalbench/client/eval_client.py` does not upload `EvalConfig` resources yet. Configs that set `set_up_script` or `tear_down_script` fail with `INVALID_ARGUMENT` when sent with `eval_client.py`.

## Script environment variables

In server mode, `set_up_script` and `tear_down_script` do not inherit the full server environment. The server forwards only a base allowlist (`PATH`, `HOME`, `VIRTUAL_ENV`, `PYTHONPATH`, `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION`, `CLOUDSDK_CONFIG`, `GCLOUD_CONFIG`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `EVAL_GCP_PROJECT_ID`, `EVAL_GCP_PROJECT_REGION`, `UV_CACHE_DIR`, `TMPDIR`, `LANG`, `LC_ALL`, and standard HTTP proxy variables).

This allowlist helps stop accidental leaks, such as `env` or `set -x` output in logs. It does not isolate untrusted scripts. Scripts run under the same UID and PID namespace as the server, so a script can still read `/proc/$PPID/environ` or `/proc/1/environ`.

To forward extra server environment variables to scripts, set `EVALBENCH_SCRIPT_ENV_VARS` to a comma-separated list of variable names. Credential and script-specific variables stay opt-in. If your scripts rely on omitted variables such as `GOOGLE_APPLICATION_CREDENTIALS`, `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE`, or `EVAL_DATAFORM_SETUP_ENV_FILES_DIR`, add them to `EVALBENCH_SCRIPT_ENV_VARS`. Local CLI runs (`evalbench.py`) keep their full environment unchanged.

## Limit Secret Manager access

Database configs (`secret_manager_path`) and Codex CLI model configs (`openai_api_key_secret` or `env.OPENAI_API_KEY`) can read secrets from Google Cloud Secret Manager using the server's GCP identity. Restrict which Secret Manager resources the server can read with these environment variables:

| **Setting** | **Description** |
| ----------- | --------------- |
| `EVALBENCH_ALLOWED_DB_SECRETS` | Comma-separated Secret Manager entries permitted for database connectors. Each entry must be `projects/<project>/`, `projects/<project>/secrets/<secret>`, or `projects/<project>/secrets/<secret>/versions/<version>`. Empty by default. |
| `EVALBENCH_ALLOWED_MODEL_SECRETS` | Comma-separated Secret Manager entries permitted for model generators, using the same entry formats as `EVALBENCH_ALLOWED_DB_SECRETS`. Empty by default. |
| `EVALBENCH_SECRET_CHECK` | `log` (default): logs a `WARNING` for unlisted paths and does not reject them. <br> `enforce`: rejects unlisted paths with `PERMISSION_DENIED`. |

Key rules:

- Entries match on slash boundaries and compare literal project strings. A GCP project ID and project number for the same project are distinct strings, so list the exact form that configs use.
- Empty allowlists are valid in `enforce` mode and deny all Secret Manager lookups for that purpose.
- Keeping DB and model allowlists separate prevents model generators from reading database credentials.
- The server validates `EVALBENCH_SECRET_CHECK` and both allowlists at startup before importing `eval_service`. Invalid values stop startup so `supervisord` enters `FATAL`.
- Allowlist checks activate on ALTS servers, on `--localhost` servers bound to a non-loopback `EVALBENCH_HOST`, on any server with `EVALBENCH_SECRET_CHECK` set, and in per-case container pods. `DEFAULT_INHERITED_ENV` forwards all three variables to case pods unless a custom `inherit_env` overrides the default.
- In Kubernetes, store these variables in the existing `evalbench-caller-policy` Secret (not a ConfigMap) and apply deployment updates with `kubectl patch` and a pod restart.

Additional sink guards apply in all modes:

- `secret_manager_path` is permitted only for `postgres` and `mysql` with the Cloud SQL connector (`use_cloud_sql: true` or a valid `project:region:instance` `database_path`), `alloydb`, and `sqlserver`. Connectors that do not send `self.password` over the wire (`sqlite`, `bigquery`, `bigtable`, `spanner`, and `mongodb`) skip fetching `secret_manager_path`. `alloydb_omni` and other database types fail with `PERMISSION_DENIED`.
- AlloyDB `api_endpoint` accepts only bare hostnames or `https://` URLs matching `*.alloydb.googleapis.com` or `*.alloydb.sandbox.googleapis.com`.
- Codex CLI blocks client `OPENAI_BASE_URL`, `OPENAI_API_BASE`, `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` environment overrides when a Secret Manager path supplies `OPENAI_API_KEY`. It also blocks `model_providers`, `model_provider`, `base_url`, `chatgpt_base_url`, `profiles`, and non-bare keys in `setup.config`. In server and container modes, Codex CLI does not fall back to the host process's `OPENAI_API_KEY`.

## Local server

A server started with `--localhost` does not use ALTS and checks no caller. Setup and teardown scripts stay enabled only when the client uploads them as `EvalConfig` resources. Server-local relative script paths fail with `INVALID_ARGUMENT`, and `evalbench/client/eval_client.py` cannot upload scripts yet. By default, it accepts connections from the same machine only.
