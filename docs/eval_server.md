# Eval server

`evalbench/eval_server.py` runs EvalBench as a gRPC service. A client sends a run config and its files, and the server runs the evaluation.

## Caller allowlist

A run config can make the server run programs, for example `set_up_script`. Thus the server must accept only the callers that its operator trusts.

By default, the server authenticates each caller with [ALTS](https://cloud.google.com/docs/security/encryption-in-transit/application-layer-transport-security). The identity of a caller is its service account. Two settings in the environment of the server decide which identities can call it:

| **Setting** | **Description** |
| ----------- | --------------- |
| `EVALBENCH_ALLOWED_CALLERS` | The service accounts that can call the server, separated by commas. The default is empty. |
| `EVALBENCH_CALLER_CHECK` | `log` (default) or `enforce`. |

- With `log`, the server rejects no caller. It logs the identity of each caller, and a warning for each caller that is not in the list. Use `log` to find the identities of your callers before you enforce the list.
- With `enforce`, a caller that is not in the list gets `PERMISSION_DENIED`.

The server does not start if `EVALBENCH_CALLER_CHECK` has a different value, or if it is `enforce` and the list is empty.

### Session owner

The caller that sends the first RPC with a session ID (`client-rpc-id`) owns that session. With `enforce`:

- A different caller gets `PERMISSION_DENIED` on that session.
- After a restart, the server does not know the owner of an earlier session. Each RPC on that session gets `FAILED_PRECONDITION` (`Session not configured`). The client must start a new session.

With `log`, the server logs a warning in these cases and rejects nothing.

### Local server

With `--localhost`, the server does not use ALTS, so a caller has no identity. The server ignores the two settings and checks no caller. It accepts connections from the same machine only, unless `EVALBENCH_HOST` is set.
