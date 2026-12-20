"""Select provisioning for the exact tests on one immutable source shard."""

from collections.abc import Iterable


def required_profile(nodes: Iterable[str]) -> str:
    profile = "none"
    for node in nodes:
        if node.startswith(("tests/test_probe_process_owner.py::", "tests/test_probe_resource_limits.py::", "tests/test_probe_admission_integration.py::", "tests/test_probe_recovery_integration.py::", "tests/test_verification_probes.py::")):
            return "owned"
        if node.startswith("tests/test_pr_adversarial_validation_evidence.py::") and node.endswith(("[probe]", "-probe]")):
            return "owned"
        if node.startswith("tests/test_probe_input_runtime.py::"):
            profile = "inputs"
    return profile
