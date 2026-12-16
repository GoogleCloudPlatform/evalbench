# Eval server

`evalbench/eval_server.py` runs EvalBench as a gRPC service. A client sends a run config and its files, and the server runs the evaluation.

## Limit who can call the server

A run config can make the server run programs, for example `set_up_script`. Accept only the callers that you trust.

The server uses [ALTS](https://cloud.google.com/docs/security/encryption-in-transit/application-layer-transport-security), which is available on Google Cloud. ALTS gives the server the service account of each caller. Set these variables in the environment of the server:

| **Setting** | **Description** |
| ----------- | --------------- |
| `EVALBENCH_ALLOWED_CALLERS` | The service accounts that can call the server, separated by commas. |
| `EVALBENCH_CALLER_CHECK` | `log` (default): the server rejects no caller. It logs each caller, and a warning for a caller that is not in the list. <br> `enforce`: a caller that is not in the list gets `PERMISSION_DENIED`. |

Start with `log` to find the service accounts of your callers. Then add them to the list and set `enforce`. The server does not start if `EVALBENCH_CALLER_CHECK` has a different value.

With `enforce`:

- The server does not start if the list is empty.
- The check applies to every gRPC method, including `Ping`. For health checks without a caller identity, use `GET /readyz` on `EVALBENCH_HEALTH_PORT` (default `8000`).
- A session belongs to the caller that created it. A different caller gets `PERMISSION_DENIED` on that session.
- After a restart of the server, an RPC on an earlier session gets `FAILED_PRECONDITION` (`Session not configured`). The client must start a new session.

## Script environment variables

In server mode, `set_up_script` and `tear_down_script` do not inherit the full server environment. The server forwards only a base allowlist (`PATH`, `HOME`, `VIRTUAL_ENV`, `PYTHONPATH`, `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION`, `CLOUDSDK_CONFIG`, `GCLOUD_CONFIG`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `EVAL_GCP_PROJECT_ID`, `EVAL_GCP_PROJECT_REGION`, `UV_CACHE_DIR`, `TMPDIR`, `LANG`, `LC_ALL`, and standard HTTP proxy variables).

This allowlist helps stop accidental leaks, such as `env` or `set -x` output in logs. It does not isolate untrusted scripts. Scripts run under the same UID and PID namespace as the server, so a script can still read `/proc/$PPID/environ` or `/proc/1/environ`.

To forward extra server environment variables to scripts, set `EVALBENCH_SCRIPT_ENV_VARS` to a comma-separated list of variable names. Credential and script-specific variables stay opt-in. If your scripts rely on omitted variables such as `GOOGLE_APPLICATION_CREDENTIALS`, `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE`, or `EVAL_DATAFORM_SETUP_ENV_FILES_DIR`, add them to `EVALBENCH_SCRIPT_ENV_VARS`. Local CLI runs (`evalbench.py`) keep their full environment unchanged.

## Local server

A server that you start with `--localhost` does not use ALTS and checks no caller. By default, it accepts connections from the same machine only.
