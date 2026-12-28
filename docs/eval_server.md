# Eval server

`evalbench/eval_server.py` runs EvalBench as a gRPC service. A client sends a run config and its files, and the server runs the evaluation.

## Limit who can call the server

A run config can make the server run programs, for example `set_up_script`. Accept only the callers that you trust.

The server uses [ALTS](https://cloud.google.com/docs/security/encryption-in-transit/application-layer-transport-security), which is available on Google Cloud. ALTS gives the server the service account of each caller. Set these variables in the environment of the server:

| **Setting** | **Description** |
| ----------- | --------------- |
| `EVALBENCH_ALLOWED_CALLERS` | The service accounts that can call the server, separated by commas. |
| `EVALBENCH_SCRIPT_ALLOWED_CALLERS` | The service accounts that can run `set_up_script` and `tear_down_script`, separated by commas. Empty by default. An empty list denies scripts only when `EVALBENCH_CALLER_CHECK=enforce`. Callers must also be in `EVALBENCH_ALLOWED_CALLERS`. |
| `EVALBENCH_ALLOWED_HOST_SCORERS` | Host-executed scorers allowed on the server (`dataform_compile`, `dataform_run`, `dbt_compile`, `dbt_run`, `python_scorer`), separated by commas. Empty by default. Unknown names stop startup. |
| `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS` | Service accounts allowed to use those host scorers, separated by commas. Empty by default. Callers must also be in `EVALBENCH_ALLOWED_CALLERS`. |
| `EVALBENCH_CALLER_CHECK` | `log` (default): the server rejects no caller. It logs each caller and warns when a caller is not in the required allowlist. <br> `enforce`: callers missing from the required allowlist get `PERMISSION_DENIED`. |

Start with `log` to find the service accounts of your callers. Add them to `EVALBENCH_ALLOWED_CALLERS`, add script callers to `EVALBENCH_SCRIPT_ALLOWED_CALLERS`, add host-executed scorers and callers to `EVALBENCH_ALLOWED_HOST_SCORERS` and `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS` if needed, and set `enforce`. The server does not start if `EVALBENCH_CALLER_CHECK` has a different value.

In Kubernetes (`evalbench_service/k8s/evalbench.yaml` and `evalbench_service/k8s/evalbench-test.yaml`), the server Deployment loads these variables from an optional Secret named `evalbench-caller-policy` (`envFrom.secretRef` with `optional: true`). Clusters without that Secret start in `log` mode.

When updating an existing cluster:

- `.ci/release.cloudbuild.yaml` deploys with `kubectl set image` and does not run `kubectl apply`. Attach `evalbench-caller-policy` to existing Deployments with a targeted `kubectl patch` on `envFrom` instead of `kubectl apply` (the manifests reference mutable tags such as `:latest`, so `kubectl apply` can overwrite the pinned image or out-of-band `env` entries).
- Explicit `env` entries override `envFrom`. Remove any `EVALBENCH_CALLER_CHECK`, `EVALBENCH_ALLOWED_CALLERS`, `EVALBENCH_SCRIPT_ALLOWED_CALLERS`, `EVALBENCH_ALLOWED_HOST_SCORERS`, or `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS` entry from `env`.
- Kubernetes reads `envFrom` at container start, so restart the pod after creating or updating the Secret.
- Verify `Caller check: enforce` in the server startup logs after restart.

If the server fails startup repeatedly (`FATAL`), `supervisord` stops PID 1 with `SIGTERM` so Kubernetes restarts the pod and enters `CrashLoopBackOff`. Because `supervisord` exits cleanly on `SIGTERM`, Kubernetes reports `Reason: Completed` with exit code `0`. Alerts that check only non-zero exit codes will miss this restart.

With `enforce`:

- The server does not start if `EVALBENCH_ALLOWED_CALLERS` is empty. Empty `EVALBENCH_SCRIPT_ALLOWED_CALLERS`, `EVALBENCH_ALLOWED_HOST_SCORERS`, and `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS` are valid and deny setup/teardown scripts and host-executed scorers for all callers.
- The caller check applies to every gRPC method, including `Ping`. For health checks without a caller identity, use `GET /readyz` on `EVALBENCH_HEALTH_PORT` (default `8000`).
- `EVALBENCH_SCRIPT_ALLOWED_CALLERS` is checked on both `EvalConfig` and `Eval`. Callers not on that list receive `PERMISSION_DENIED` when a run config sets `set_up_script` or `tear_down_script`.
- Host-executed scorers (`dataform_compile`, `dataform_run`, `dbt_compile`, `dbt_run`, `python_scorer`) are checked on `EvalConfig`, `Eval`, `Interact`, and `AgentInteract` and need both the scorer in `EVALBENCH_ALLOWED_HOST_SCORERS` and the caller in `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS`. Otherwise, the server returns `PERMISSION_DENIED`. Delegated scorers (`delegated: true`), local CLI runs (`evalbench.py`), and `dataform_compile`, `dataform_run`, `dbt_compile`, and `dbt_run` inside case containers (`containerization: true`) are not gated on the host.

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

`evalbench/client/eval_client.py` uploads local datasets, YAML config files, and database setup files. It does not upload scripts referenced by `set_up_script` or `tear_down_script`.

## Dataset path rules

In server mode (both ALTS and `--localhost`), upload dataset files as `EvalConfig` resources. Dataset paths (`dataset_config`, `dataset_config.prompts_file`, and `bird-interact-format` `dataset_directory`) must stay inside the session directory with no symlinks or `..` traversal. Dataset files must be regular files up to 32 MiB with no hard links. Server-local or invalid paths fail with `INVALID_ARGUMENT`.

`evalbench/client/eval_client.py` uploads local dataset files from the run config automatically. Local CLI runs (`evalbench.py`) stay unchanged.

### Database setup directory

If the run config sets `setup_directory`, upload its SQL, JSON, and CSV files as `EvalConfig` resources. Preserve their database and dialect subdirectories. Use a `google3/` prefix for the resource addresses and for the directory path in the run config. `eval_client.py` uploads these files automatically. Local CLI runs stay unchanged.

### YAML config files

Upload YAML files referenced by the run config, such as `model_config` and `database_configs`, as `EvalConfig` resources. This rule also applies to nested config fields, such as a scorer's `model_config`. Server-local paths fail with `INVALID_ARGUMENT`. The `eval_client.py` client uploads these files automatically. Local CLI runs stay unchanged.

## Script environment variables

In server mode, `set_up_script` and `tear_down_script` do not inherit the full server environment. The server forwards only a base allowlist (`PATH`, `HOME`, `VIRTUAL_ENV`, `PYTHONPATH`, `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION`, `CLOUDSDK_CONFIG`, `GCLOUD_CONFIG`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `EVAL_GCP_PROJECT_ID`, `EVAL_GCP_PROJECT_REGION`, `UV_CACHE_DIR`, `TMPDIR`, `LANG`, `LC_ALL`, and standard HTTP proxy variables).

This allowlist helps stop accidental leaks, such as `env` or `set -x` output in logs. It does not isolate untrusted scripts. Scripts run under the same UID and PID namespace as the server, so a script can still read `/proc/$PPID/environ` or `/proc/1/environ`.

To forward extra server environment variables to scripts, set `EVALBENCH_SCRIPT_ENV_VARS` to a comma-separated list of variable names. Credential and script-specific variables stay opt-in. If your scripts rely on omitted variables such as `GOOGLE_APPLICATION_CREDENTIALS`, `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE`, or `EVAL_DATAFORM_SETUP_ENV_FILES_DIR`, add them to `EVALBENCH_SCRIPT_ENV_VARS`. Local CLI runs (`evalbench.py`) keep their full environment unchanged.

## Limit Secret Manager access

Database configs (`secret_manager_path`) and Codex CLI configs (`openai_api_key_secret` or `env.OPENAI_API_KEY`) can read secrets from Google Cloud Secret Manager using the server's credentials. Limit which secrets the server can read with these environment variables:

| **Setting** | **Description** |
| ----------- | --------------- |
| `EVALBENCH_ALLOWED_DB_SECRETS` | Comma-separated Secret Manager entries allowed for database configs. Empty by default. |
| `EVALBENCH_ALLOWED_MODEL_SECRETS` | Comma-separated Secret Manager entries allowed for model configs. Empty by default. |
| `EVALBENCH_SECRET_CHECK` | `log` (default): logs a warning for unlisted paths and allows them. <br> `enforce`: rejects unlisted paths with `PERMISSION_DENIED`. |

Each allowlist entry must use one of these formats:

- `projects/<project>/` (any secret in that project)
- `projects/<project>/secrets/<secret>` (any numeric version of that secret)
- `projects/<project>/secrets/<secret>/versions/<version>` (one specific version)

Start with `log` to identify unlisted paths. Add each required path to the appropriate allowlist. Then switch to `enforce`.

The mode controls only how EvalBench handles unlisted paths. Both modes validate Secret Manager paths, database connectors, and Codex settings. When secret checks apply, an invalid mode or allowlist entry prevents server startup.

Notes:

- Project IDs and project numbers match as literal strings. List the exact form that your configs use.
- In `enforce` mode, an empty allowlist is valid and blocks all Secret Manager reads for that type.
- Allowlist checks apply to ALTS servers, `--localhost` servers with a non-loopback `EVALBENCH_HOST`, and case pods. A loopback `--localhost` server checks allowlists only if `EVALBENCH_SECRET_CHECK` has a nonblank value.
- If you customize `containerization.inherit_env`, include all three policy variables. A custom list replaces `DEFAULT_INHERITED_ENV`.
- In Kubernetes, add these variables to the `evalbench-caller-policy` Secret alongside the caller settings.
- `secret_manager_path` works only with managed Google Cloud connectors (`postgres` and `mysql` via Cloud SQL, `alloydb`, and `sqlserver`); this managed-connector guard also applies on local CLI runs. Direct-host configs fail with `PERMISSION_DENIED`, and connectors that do not use passwords ignore `secret_manager_path`.

## Local server

A server started with `--localhost` does not use ALTS and skips caller and host-scorer validation. Upload setup and teardown scripts, datasets, YAML config files, and database setup files as `EvalConfig` resources. If a configured path is outside the session directory, the RPC fails with `INVALID_ARGUMENT`. `evalbench/client/eval_client.py` uploads datasets, YAML config files, and database setup files, but not scripts. By default, the server accepts connections only from the same machine.
