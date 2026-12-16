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

In Kubernetes (`evalbench_service/k8s/evalbench.yaml` and `evalbench_service/k8s/evalbench-test.yaml`), the server Deployment loads these variables from an optional Secret named `evalbench-caller-policy` (`envFrom.secretRef` with `optional: true`). Clusters without that Secret start in `log` mode.

When updating an existing cluster:

- `.ci/release.cloudbuild.yaml` deploys with `kubectl set image` and does not run `kubectl apply`. Attach `evalbench-caller-policy` to existing Deployments with a targeted `kubectl patch` on `envFrom` instead of `kubectl apply` (the manifests reference mutable tags such as `:latest`, so `kubectl apply` can overwrite the pinned image or out-of-band `env` entries).
- Explicit `env` entries override `envFrom`. Remove any `EVALBENCH_CALLER_CHECK` or `EVALBENCH_ALLOWED_CALLERS` entry from `env`.
- Kubernetes reads `envFrom` at container start, so restart the pod after creating or updating the Secret.
- Verify `Caller check: enforce` in the server startup logs after restart.

If the server fails startup repeatedly (`FATAL`), `supervisord` stops PID 1 with `SIGTERM` so Kubernetes restarts the pod and enters `CrashLoopBackOff`. Because `supervisord` exits cleanly on `SIGTERM`, Kubernetes reports `Reason: Completed` with exit code `0`. Alerts that check only non-zero exit codes will miss this restart.

With `enforce`:

- The server does not start if the list is empty.
- The check applies to every gRPC method, including `Ping`. For health checks without a caller identity, use `GET /readyz` on `EVALBENCH_HEALTH_PORT` (default `8000`).
- A session belongs to the caller that created it. A different caller gets `PERMISSION_DENIED` on that session.
- After a restart of the server, an RPC on an earlier session gets `FAILED_PRECONDITION` (`Session not configured`). The client must start a new session.

## Local server

A server that you start with `--localhost` does not use ALTS and checks no caller. By default, it accepts connections from the same machine only.
