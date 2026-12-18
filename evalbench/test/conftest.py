"""Fixtures for all tests in this directory."""

import os
import sys

import pytest

from util import class_loader

_DEA_MODULE = "generators.models.gcp_data_engineering_agent"


@pytest.fixture(autouse=True)
def _restore_custom_class_limit():
    """Resets the custom class limit after each test.

    EvalServicer and the case runner turn the limit on for the process.
    """
    restricted = class_loader._restricted
    yield
    class_loader._restricted = restricted


@pytest.fixture(autouse=True)
def _restore_dea_local_env_restriction():
    """Resets the DEA local model_env server restriction after each test.

    EvalServicer and the container case runner restrict model_env='local' for
    the process; restoring prevents state from leaking across tests. Looking up
    the module lazily avoids eagerly importing A2A/GCP dependencies for
    unrelated tests.
    """
    mod = sys.modules.get(_DEA_MODULE)
    restricted = mod._local_env_restricted if mod is not None else False
    allowed_by_flag = (
        mod._local_env_allowed_by_flag if mod is not None else False
    )
    yield
    mod = sys.modules.get(_DEA_MODULE)
    if mod is not None:
        mod._local_env_restricted = restricted
        mod._local_env_allowed_by_flag = allowed_by_flag


@pytest.fixture(autouse=True)
def _default_non_root_euid(monkeypatch):
    """Simulates a non-root process by default in unit tests.

    Cloud Build's unit-tests step runs pytest inside a root python container
    without the ``claudeuser`` account. Tests that exercise root privilege
    dropping override ``os.geteuid`` explicitly.
    """
    if hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
