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

With `enforce`:

- The server does not start if `EVALBENCH_ALLOWED_CALLERS` is empty. An empty `EVALBENCH_SCRIPT_ALLOWED_CALLERS` is valid and denies `set_up_script` and `tear_down_script` for all callers.
- The caller check applies to every gRPC method, including `Ping`. For health checks without a caller identity, use `GET /readyz` on `EVALBENCH_HEALTH_PORT` (default `8000`).
- `EVALBENCH_SCRIPT_ALLOWED_CALLERS` is checked on both `EvalConfig` and `Eval`. Callers not on that list receive `PERMISSION_DENIED` when a run config sets `set_up_script` or `tear_down_script`.
- A session belongs to the caller that created it. A different caller gets `PERMISSION_DENIED` on that session.
- After a restart of the server, an RPC on an earlier session gets `FAILED_PRECONDITION` (`Session not configured`). The client must start a new session.

## Script path rules

In server mode (both ALTS and `--localhost`), upload setup and teardown scripts as `EvalConfig` resources. Server-local relative script paths no longer work in server mode. The server checks `set_up_script` and `tear_down_script` paths on both `EvalConfig` and `Eval`. Each path must resolve inside the session directory with no symlinks or `..` traversal, or the RPC fails with `INVALID_ARGUMENT`.

`evalbench/client/eval_client.py` does not upload `EvalConfig` resources yet. Configs that set `set_up_script` or `tear_down_script` fail with `INVALID_ARGUMENT` when sent with `eval_client.py`.

## Local server

A server started with `--localhost` does not use ALTS and checks no caller. Setup and teardown scripts stay enabled only when the client uploads them as `EvalConfig` resources. Server-local relative script paths fail with `INVALID_ARGUMENT`, and `evalbench/client/eval_client.py` cannot upload scripts yet. By default, it accepts connections from the same machine only.
