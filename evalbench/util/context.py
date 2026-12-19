"""Context variables and process-wide runtime flags."""

import contextvars
from typing import Optional

rpc_id_var = contextvars.ContextVar("rpc_id", default="default")
confined_session_dir_var: contextvars.ContextVar[Optional[str]] = (
    contextvars.ContextVar("confined_session_dir", default=None)
)

# True after enable_server_session_confinement().
_server_session_confinement_enabled = False


def enable_server_session_confinement() -> None:
    """Enables strict session-directory confinement for this process.

    Called by the eval server at startup and when constructing EvalServicer so
    request-handling paths fail closed if no session directory is bound in
    context.
    """
    global _server_session_confinement_enabled
    _server_session_confinement_enabled = True


def is_server_session_confinement_enabled() -> bool:
    """Returns True once server session confinement has been enabled."""
    return _server_session_confinement_enabled


def _reset_server_session_confinement_for_tests() -> None:
    """Resets the process-wide confinement latch. For tests only."""
    global _server_session_confinement_enabled
    _server_session_confinement_enabled = False
