"""Fixtures for all tests in this directory."""

import pytest

from util import class_loader


@pytest.fixture(autouse=True)
def _restore_custom_class_limit():
    """Resets the custom class limit after each test.

    EvalServicer and the case runner turn the limit on for the process.
    """
    restricted = class_loader._restricted
    yield
    class_loader._restricted = restricted
