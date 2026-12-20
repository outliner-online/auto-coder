"""Select provisioning for the exact tests on one immutable source shard."""

from collections.abc import Iterable


def required_profile(nodes: Iterable[str]) -> str:
    profile = "none"
    for node in nodes:
        if node.startswith(("tests/test_probe_process_owner.py::", "tests/test_probe_resource_limits.py::")):
            return "owned"
        if node.startswith("tests/test_probe_input_runtime.py::"):
            profile = "inputs"
    return profile
