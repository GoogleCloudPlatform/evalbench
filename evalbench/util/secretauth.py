"""Validates Secret Manager paths and enforces purpose-split allowlists.

Client-supplied database and model configs can name GCP Secret Manager paths.
This module parses Secret Manager resource names strictly and enforces separate
DB and model allowlists when restricted mode is enabled (for example on the
eval server and in case pods).
"""

import dataclasses
import logging
import os
import re
from typing import Any, Mapping, Optional

from util.gcp import validate_gcp_project_id

SECRET_CHECK_SETTING = "EVALBENCH_SECRET_CHECK"
ALLOWED_DB_SECRETS_SETTING = "EVALBENCH_ALLOWED_DB_SECRETS"
ALLOWED_MODEL_SECRETS_SETTING = "EVALBENCH_ALLOWED_MODEL_SECRETS"

# Log unlisted secret paths at WARNING without rejecting them.
LOG = "log"
# Reject secret paths missing from the allowlist for that purpose.
ENFORCE = "enforce"

PURPOSE_DB = "db"
PURPOSE_MODEL = "model"
_VALID_PURPOSES = frozenset({PURPOSE_DB, PURPOSE_MODEL})

# GCP Secret Manager secret IDs allow ASCII letters, digits, hyphens, and
# underscores (1 to 255 characters). Versions must be positive integers with no
# leading zeros. Use \A/\Z with fullmatch so trailing newlines never match.
_SECRET_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,255}\Z", re.ASCII)
_SECRET_VERSION_RE = re.compile(r"\A[1-9][0-9]*\Z", re.ASCII)

# True after restrict_secret_access().
_restricted = False


class SecretNotPermittedError(PermissionError):
    """Raised when a Secret Manager path or secret sink is not permitted."""


def restrict_secret_access() -> None:
    """Enables Secret Manager allowlist checks for this process.

    The eval server and case runner call this because their configs come from
    remote clients.
    """
    global _restricted
    _restricted = True


def is_secret_access_restricted() -> bool:
    """Returns True once restrict_secret_access() has been enabled."""
    return _restricted


def _reset_secret_access_restriction_for_tests() -> None:
    """Resets the process-wide secret restriction latch. For tests only."""
    global _restricted
    _restricted = False


def parse_secret_manager_path(secret: Any) -> tuple[str, str, str]:
    """Parses and validates a Secret Manager version resource name.

    Args:
        secret: Candidate resource path in the form
            `projects/<project>/secrets/<secret_id>/versions/<version>`.

    Returns:
        A `(project, secret_id, version)` tuple.

    Raises:
        ValueError: If `secret` is not a valid Secret Manager version path.
    """
    if not isinstance(secret, str):
        raise ValueError(
            f"Invalid Secret Manager path {secret!r}: must be a string."
        )
    parts = secret.split("/")
    if (
        len(parts) != 6
        or parts[0] != "projects"
        or parts[2] != "secrets"
        or parts[4] != "versions"
    ):
        raise ValueError(
            f"Invalid Secret Manager path {secret!r}: expected "
            "'projects/<project>/secrets/<secret>/versions/<version>'."
        )
    project, secret_id, version = parts[1], parts[3], parts[5]
    validate_gcp_project_id(project)
    if not _SECRET_ID_RE.fullmatch(secret_id):
        raise ValueError(
            f"Invalid Secret Manager secret ID {secret_id!r}: must match "
            "^[A-Za-z0-9_-]{1,255}$."
        )
    if not _SECRET_VERSION_RE.fullmatch(version):
        raise ValueError(
            f"Invalid Secret Manager version {version!r}: must be a positive "
            "integer without leading zeros."
        )
    return project, secret_id, version


def is_valid_secret_manager_path(secret: Any) -> bool:
    """Returns True if `secret` is a valid Secret Manager version path."""
    try:
        parse_secret_manager_path(secret)
        return True
    except ValueError:
        return False


def _parse_allowlist_entry(entry: str, setting_name: str) -> tuple[str, ...]:
    """Parses one Secret Manager allowlist entry on slash boundaries.

    Accepted formats:
      - `projects/<project>/` (any secret in that exact project literal)
      - `projects/<project>/secrets/<secret>` (any numeric version of it)
      - `projects/<project>/secrets/<secret>/versions/<version>` (exact version)
    """
    parts = entry.split("/")
    if len(parts) == 3 and parts[0] == "projects" and parts[2] == "":
        validate_gcp_project_id(parts[1])
        return ("project", parts[1])
    if len(parts) == 4 and parts[0] == "projects" and parts[2] == "secrets":
        validate_gcp_project_id(parts[1])
        if not _SECRET_ID_RE.fullmatch(parts[3]):
            raise ValueError(
                f"Invalid entry {entry!r} in {setting_name}: secret ID must "
                "match ^[A-Za-z0-9_-]{1,255}$."
            )
        return ("secret", parts[1], parts[3])
    if len(parts) == 6:
        try:
            project, secret_id, version = parse_secret_manager_path(entry)
        except ValueError as e:
            raise ValueError(
                f"Invalid entry {entry!r} in {setting_name}: {e}"
            ) from e
        return ("version", project, secret_id, version)
    raise ValueError(
        f"Invalid entry {entry!r} in {setting_name}: expected "
        "'projects/<project>/', 'projects/<project>/secrets/<secret>', or "
        "'projects/<project>/secrets/<secret>/versions/<version>'."
    )


def _parse_allowlist(
    raw: str, setting_name: str
) -> tuple[frozenset[str], frozenset[tuple[str, ...]]]:
    """Parses a comma-separated list of Secret Manager allowlist entries."""
    entries: set[str] = set()
    matchers: set[tuple[str, ...]] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        matchers.add(_parse_allowlist_entry(item, setting_name))
        entries.add(item)
    return frozenset(entries), frozenset(matchers)


@dataclasses.dataclass(frozen=True)
class SecretPolicy:
    """Purpose-split Secret Manager allowlists and enforcement mode.

    Entries match literal project strings: a project ID and a project number
    for the same GCP project are distinct strings and must be listed as used.
    Empty lists are valid in enforce mode and deny all secrets for that
    purpose.
    """

    enforce: bool
    allowed_db_secrets: frozenset[str] = frozenset()
    allowed_model_secrets: frozenset[str] = frozenset()
    _db_matchers: frozenset[tuple[str, ...]] = dataclasses.field(
        default=frozenset(), repr=False, compare=False
    )
    _model_matchers: frozenset[tuple[str, ...]] = dataclasses.field(
        default=frozenset(), repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if self.allowed_db_secrets and not self._db_matchers:
            db_matchers = frozenset(
                _parse_allowlist_entry(entry, ALLOWED_DB_SECRETS_SETTING)
                for entry in self.allowed_db_secrets
            )
            object.__setattr__(self, "_db_matchers", db_matchers)
        if self.allowed_model_secrets and not self._model_matchers:
            model_matchers = frozenset(
                _parse_allowlist_entry(entry, ALLOWED_MODEL_SECRETS_SETTING)
                for entry in self.allowed_model_secrets
            )
            object.__setattr__(self, "_model_matchers", model_matchers)

    @classmethod
    def from_env(
        cls, environ: Optional[Mapping[str, str]] = None
    ) -> "SecretPolicy":
        """Reads the secret allowlist policy from environment variables.

        Raises:
            ValueError: If `EVALBENCH_SECRET_CHECK` is neither `log` nor
                `enforce`, or if an allowlist entry has an invalid shape.
        """
        environ = os.environ if environ is None else environ
        raw_mode = environ.get(SECRET_CHECK_SETTING, "")
        mode = raw_mode.strip().lower() or LOG
        if mode not in (LOG, ENFORCE):
            raise ValueError(
                f"{SECRET_CHECK_SETTING} must be '{LOG}' or '{ENFORCE}', "
                f"got {raw_mode!r}."
            )
        allowed_db, db_matchers = _parse_allowlist(
            environ.get(ALLOWED_DB_SECRETS_SETTING, ""),
            ALLOWED_DB_SECRETS_SETTING,
        )
        allowed_model, model_matchers = _parse_allowlist(
            environ.get(ALLOWED_MODEL_SECRETS_SETTING, ""),
            ALLOWED_MODEL_SECRETS_SETTING,
        )
        return cls(
            enforce=mode == ENFORCE,
            allowed_db_secrets=allowed_db,
            allowed_model_secrets=allowed_model,
            _db_matchers=db_matchers,
            _model_matchers=model_matchers,
        )

    def permits(self, secret_path: str, *, purpose: str) -> bool:
        """Returns True if `secret_path` is permitted for `purpose`."""
        if purpose not in _VALID_PURPOSES:
            raise ValueError(
                f"Invalid secret purpose {purpose!r}: expected one of "
                f"{sorted(_VALID_PURPOSES)}."
            )
        project, secret_id, version = parse_secret_manager_path(secret_path)
        matchers = (
            self._db_matchers if purpose == PURPOSE_DB else self._model_matchers
        )
        return (
            ("project", project) in matchers
            or ("secret", project, secret_id) in matchers
            or ("version", project, secret_id, version) in matchers
        )

    def check(self, secret_path: str, *, purpose: str) -> None:
        """Logs or rejects `secret_path` when it is not permitted.

        Raises:
            ValueError: If `secret_path` or `purpose` is invalid.
            SecretNotPermittedError: If `enforce` is True and `secret_path` is
                not permitted for `purpose`.
        """
        if self.permits(secret_path, purpose=purpose):
            return
        setting = (
            ALLOWED_DB_SECRETS_SETTING
            if purpose == PURPOSE_DB
            else ALLOWED_MODEL_SECRETS_SETTING
        )
        if self.enforce:
            logging.warning(
                "Rejecting %s Secret Manager access for '%s': not in %s.",
                purpose,
                secret_path,
                setting,
            )
            raise SecretNotPermittedError(
                f"Secret Manager path '{secret_path}' is not permitted for "
                f"{purpose} access. Add it to {setting}."
            )
        logging.warning(
            "%s Secret Manager access for '%s' is not in %s. %s=%s rejects "
            "this access.",
            purpose,
            secret_path,
            setting,
            SECRET_CHECK_SETTING,
            ENFORCE,
        )


def check_secret_access(
    secret_path: Any,
    *,
    purpose: str = PURPOSE_DB,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Validates `secret_path` and checks the secret policy when restricted.

    Args:
        secret_path: Secret Manager version resource name.
        purpose: Either `PURPOSE_DB` or `PURPOSE_MODEL`.
        environ: Optional environment mapping for policy lookup.

    Returns:
        The validated `secret_path` string.

    Raises:
        ValueError: If `secret_path`, `purpose`, or policy env vars are invalid.
        SecretNotPermittedError: If restricted mode is active in `enforce` mode
            and `secret_path` is not allowlisted for `purpose`.
    """
    if purpose not in _VALID_PURPOSES:
        raise ValueError(
            f"Invalid secret purpose {purpose!r}: expected one of "
            f"{sorted(_VALID_PURPOSES)}."
        )
    parse_secret_manager_path(secret_path)
    if _restricted:
        policy = SecretPolicy.from_env(environ)
        policy.check(secret_path, purpose=purpose)
    return secret_path
