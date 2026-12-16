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
CALLER_CHECK_SETTING = "EVALBENCH_CALLER_CHECK"

# The server logs the callers that are not permitted, and rejects no caller.
LOG = "log"
# The server rejects the callers that are not permitted.
ENFORCE = "enforce"


def _parse_callers(raw: str) -> frozenset[str]:
    """Parses a comma-separated list of caller identities."""
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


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

    @classmethod
    def from_env(
        cls, environ: Optional[Mapping[str, str]] = None
    ) -> "CallerPolicy":
        """Reads the policy from the settings of the server.

        Raises ValueError if the mode is not `log` or `enforce`, or if the
        mode is `enforce` and no caller is permitted. The server must not
        start with such settings: a misspelled mode does not become `log`,
        and `enforce` with an empty list rejects every caller.

        An empty `EVALBENCH_SCRIPT_ALLOWED_CALLERS` is valid in both modes:
        in `enforce` mode it rejects script execution for every caller while
        still allowing evaluations without scripts.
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
        if mode == ENFORCE and not allowed_callers:
            raise ValueError(
                f"{CALLER_CHECK_SETTING}={ENFORCE} needs at least one caller "
                f"in {ALLOWED_CALLERS_SETTING}.")
        return cls(
            enforce=mode == ENFORCE,
            allowed_callers=allowed_callers,
            script_allowed_callers=script_allowed_callers,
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
