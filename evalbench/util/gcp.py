import os
import re
from typing import Any

# Matches standard GCP project IDs ("my-project"), legacy digit-prefixed IDs
# ("38355-aipex"), domain-scoped legacy project IDs ("example.com:my-project",
# "google.com:1p-tank"), and positive numeric project numbers ("898603957982").
# Rejects path separators, traversal sequences (".."), query/fragment
# delimiters, percent-encoding, whitespace, leading-zero numbers, and multiple
# colons.
_MAX_GCP_PROJECT_ID_LEN = 100
_GCP_PROJECT_ID_RE = re.compile(
    r"^(?:[1-9][0-9]{0,19}|"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z][a-z0-9-]{0,61}[a-z0-9]:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?|"
    r"(?![0-9]+$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)$",
    re.ASCII,
)

# Matches GCP region and multi-region location IDs (e.g. "global", "us",
# "us-central1", "europe-west4").
_MAX_GCP_LOCATION_LEN = 63
_GCP_LOCATION_RE = re.compile(
    r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$",
    re.ASCII,
)


def validate_gcp_project_id(project_id: Any) -> str:
    """Validates a GCP project ID or project number, or raises ValueError."""
    if not isinstance(project_id, str):
        raise ValueError(
            f"Invalid project_id {project_id!r}: must be a string"
        )
    if (
        len(project_id) > _MAX_GCP_PROJECT_ID_LEN
        or not _GCP_PROJECT_ID_RE.fullmatch(project_id)
    ):
        raise ValueError(
            f"Invalid project_id {project_id!r}: must be a valid GCP project "
            "ID, domain-scoped project ID, or numeric project number"
        )
    return project_id


def validate_gcp_location(location: Any) -> str:
    """Validates a GCP location / region identifier, or raises ValueError."""
    if not isinstance(location, str):
        raise ValueError(
            f"Invalid location {location!r}: must be a string"
        )
    if (
        len(location) > _MAX_GCP_LOCATION_LEN
        or not _GCP_LOCATION_RE.fullmatch(location)
    ):
        raise ValueError(
            f"Invalid location {location!r}: must be a lowercase GCP location "
            "identifier (for example 'global' or 'us-central1')"
        )
    return location


def get_gcp_project(gcp_project_in_config_value: str | None):
    gcp_project_from_env = os.environ.get("EVAL_GCP_PROJECT_ID")
    if gcp_project_in_config_value is not None and gcp_project_in_config_value != "":
        return gcp_project_in_config_value
    elif gcp_project_from_env is not None:
        return gcp_project_from_env
    else:
        raise ValueError(
            "No GCP project_id found in config or environment variables.")


def get_gcp_region(gcp_region_in_config_value: str | None):
    gcp_region_from_env = os.environ.get("EVAL_GCP_PROJECT_REGION")

    if gcp_region_in_config_value is not None and gcp_region_in_config_value != "":
        return gcp_region_in_config_value
    elif gcp_region_from_env is not None:
        return gcp_region_from_env
    else:
        raise ValueError(
            "No GCP region found in config or environment variables.")
