"""Common real cgroup-v2 fixture. A missing positive profile is a failure."""

import os
from pathlib import Path

import pytest


@pytest.fixture
def delegation() -> Path:
    parent = os.environ.get("AUTO_CODER_TEST_PROBE_DELEGATION")
    assert parent, "Supply a delegated Linux subtree as documented in docs/client-features/probe-process-ownership.md"
    return Path(parent)
