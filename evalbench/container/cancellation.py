"""Lets an aborted `Eval` RPC stop the case containers it started.

The evaluation runs on an executor thread, which Python cannot interrupt, so
when a caller gives up (deadline, Ctrl-C, a Guitar shard being torn down) the
thread keeps going and its case Jobs keep running -- spending agent and judge
tokens on results nobody will read.

The RPC handler creates a token with `new_rpc_token` and sets it when its
caller goes away. The evaluation the handler starts inherits the token through
its context, `ContainerAgentEvaluator` gets it from `cancellation_scope`, and
its wait loops check it. `cancel_session` cancels the evaluations of a session
from outside their RPC.

The token is not threaded through the run config: the config is deep-copied
and YAML-dumped into every case spec, and a `threading.Event` survives
neither.
"""

from contextlib import contextmanager
from typing import Iterator, Optional
import contextvars
import threading

_TOKENS: dict[str, set[threading.Event]] = {}
_LOCK = threading.Lock()

# The token of the RPC handled in the current context. See `new_rpc_token`.
_RPC_TOKEN: contextvars.ContextVar[Optional[threading.Event]] = (
    contextvars.ContextVar("evalbench_rpc_cancel_token", default=None))


def new_rpc_token() -> threading.Event:
    """Creates the cancel token of the RPC handled in the current context.

    Call it before the evaluation starts. An evaluation that runs in a copy
    of this context gets the same token from `cancellation_scope`, so a
    cancel that arrives before the evaluation reaches its scope is not lost.
    """
    token = threading.Event()
    _RPC_TOKEN.set(token)
    return token


@contextmanager
def cancellation_scope(session_id: Optional[str]) -> Iterator[threading.Event]:
    """Yields an Event that is set if the evaluation is cancelled meanwhile.

    It is the token of the current RPC if the handler created one, and a new
    token otherwise (a run from the command line).
    """
    token = _RPC_TOKEN.get()
    if token is None:
        token = threading.Event()
    key = session_id or ""
    with _LOCK:
        _TOKENS.setdefault(key, set()).add(token)
    try:
        yield token
    finally:
        with _LOCK:
            tokens = _TOKENS.get(key)
            if tokens is not None:
                tokens.discard(token)
                if not tokens:
                    del _TOKENS[key]


def cancel_session(session_id: Optional[str]) -> int:
    """Cancels every evaluation in flight for `session_id`.

    Returns how many were signalled; 0 when nothing containerized is running.
    """
    with _LOCK:
        tokens = list(_TOKENS.get(session_id or "", ()))
    for token in tokens:
        token.set()
    return len(tokens)
