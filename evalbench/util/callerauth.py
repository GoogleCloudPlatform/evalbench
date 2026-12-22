"""Decides which callers may use the eval server.

The eval server authenticates each caller with ALTS. This module reads the
identity that ALTS verified, and holds the list of identities that the
operator of the server permits.
"""

import dataclasses
import os
from typing import Iterable, Mapping, Optional

ALLOWED_CALLERS_SETTING = "EVALBENCH_ALLOWED_CALLERS"
SCRIPT_ALLOWED_CALLERS_SETTING = "EVALBENCH_SCRIPT_ALLOWED_CALLERS"
ALLOWED_HOST_SCORERS_SETTING = "EVALBENCH_ALLOWED_HOST_SCORERS"
HOST_SCORER_ALLOWED_CALLERS_SETTING = "EVALBENCH_HOST_SCORER_ALLOWED_CALLERS"
CALLER_CHECK_SETTING = "EVALBENCH_CALLER_CHECK"

# Built-in scorers that run local commands or uploaded Python scripts on the
# eval_server host when executed in-process.
HOST_EXECUTED_SCORERS = frozenset({
    "dataform_compile",
    "dataform_run",
    "dbt_compile",
    "dbt_run",
    "python_scorer",
})

# The server logs the callers that are not permitted, and rejects no caller.
LOG = "log"
# The server rejects the callers that are not permitted.
ENFORCE = "enforce"


def _parse_callers(raw: str) -> frozenset[str]:
    """Parses a comma-separated list of caller identities."""
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def _parse_host_scorers(raw: str) -> frozenset[str]:
    """Parses and validates a comma-separated list of host-executed scorers."""
    scorers = frozenset(
        name.strip() for name in raw.split(",") if name.strip()
    )
    unknown = sorted(scorers - HOST_EXECUTED_SCORERS)
    if unknown:
        raise ValueError(
            f"{ALLOWED_HOST_SCORERS_SETTING} contains unknown host scorer(s): "
            f"{', '.join(unknown)}. Valid values: "
            f"{', '.join(sorted(HOST_EXECUTED_SCORERS))}."
        )
    return scorers


def alts_identity(auth_context: Mapping[str, Iterable[bytes]]) -> Optional[str]:
    """Returns the service account that ALTS verified for the caller.

    Returns None if the connection does not use ALTS, or if it does not have
    one non-empty service account.
    """
    if list(auth_context.get("transport_security_type", ())) != [b"alts"]:
        return None
    accounts = list(auth_context.get("service_account", ()))
    if len(accounts) != 1:
        return None
    try:
        return accounts[0].decode("utf-8") or None
    except UnicodeDecodeError:
        return None


@dataclasses.dataclass(frozen=True)
class CallerPolicy:
    """The callers that the operator permits, and what happens to the others."""

    enforce: bool
    allowed_callers: frozenset[str]
    script_allowed_callers: frozenset[str] = frozenset()
    allowed_host_scorers: frozenset[str] = frozenset()
    host_scorer_allowed_callers: frozenset[str] = frozenset()

    @classmethod
    def from_env(
        cls, environ: Optional[Mapping[str, str]] = None
    ) -> "CallerPolicy":
        """Reads the policy from the settings of the server.

        Raises ValueError if the mode is not `log` or `enforce`, if the mode
        is `enforce` and no caller is permitted, or if
        `EVALBENCH_ALLOWED_HOST_SCORERS` lists an unknown scorer name. The
        server must not start with such settings: a misspelled mode does not
        become `log`, and `enforce` with an empty list rejects every caller.

        Empty `EVALBENCH_SCRIPT_ALLOWED_CALLERS`,
        `EVALBENCH_ALLOWED_HOST_SCORERS`, and
        `EVALBENCH_HOST_SCORER_ALLOWED_CALLERS` are valid in both modes: in
        `enforce` mode they reject scripts and host-executed scorers for every
        caller while still allowing other evaluations.
        """
        environ = os.environ if environ is None else environ
        mode = environ.get(CALLER_CHECK_SETTING, "").strip().lower() or LOG
        if mode not in (LOG, ENFORCE):
            raise ValueError(
                f"{CALLER_CHECK_SETTING} must be '{LOG}' or '{ENFORCE}', "
                f"got {environ.get(CALLER_CHECK_SETTING)!r}.")
        allowed_callers = _parse_callers(
            environ.get(ALLOWED_CALLERS_SETTING, "")
        )
        script_allowed_callers = _parse_callers(
            environ.get(SCRIPT_ALLOWED_CALLERS_SETTING, "")
        )
        allowed_host_scorers = _parse_host_scorers(
            environ.get(ALLOWED_HOST_SCORERS_SETTING, "")
        )
        host_scorer_allowed_callers = _parse_callers(
            environ.get(HOST_SCORER_ALLOWED_CALLERS_SETTING, "")
        )
        if mode == ENFORCE and not allowed_callers:
            raise ValueError(
                f"{CALLER_CHECK_SETTING}={ENFORCE} needs at least one caller "
                f"in {ALLOWED_CALLERS_SETTING}.")
        return cls(
            enforce=mode == ENFORCE,
            allowed_callers=allowed_callers,
            script_allowed_callers=script_allowed_callers,
            allowed_host_scorers=allowed_host_scorers,
            host_scorer_allowed_callers=host_scorer_allowed_callers,
        )

    def permits(self, caller: Optional[str]) -> bool:
        """Returns True if the caller is in the list of permitted callers."""
        return caller is not None and caller in self.allowed_callers

    def permits_scripts(self, caller: Optional[str]) -> bool:
        """Returns True if the caller is permitted to run setup/teardown scripts.

        The caller must be in both `allowed_callers` and
        `script_allowed_callers`.
        """
        return self.permits(caller) and caller in self.script_allowed_callers

    def permits_host_scorer(
        self, caller: Optional[str], scorer_type: str
    ) -> bool:
        """Returns True if `caller` may run `scorer_type` on the server host.

        The scorer must be in `allowed_host_scorers`, and the caller must be
        in both `allowed_callers` and `host_scorer_allowed_callers`.
        """
        return (
            scorer_type in self.allowed_host_scorers
            and self.permits(caller)
            and caller in self.host_scorer_allowed_callers
        )
