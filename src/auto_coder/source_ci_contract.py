"""Bind a source plan and an individual execution to measured, reproducible inputs."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from importlib import metadata
from pathlib import Path

from .ci_probe_profile import required_profile
from .ci_shard_plan import SOURCE_POLICY, VerifiedPlan, _canonical, _git, _object, _tracked_hash
from .source_ci_evidence import SOURCE_EVENTS, SOURCE_JOB, WORKFLOW_NAME, WORKFLOW_PATH, SourceEvidenceError

EXECUTION_SCHEMA = "source-ci-execution-v2"
NATIVE_RECEIPT = "source-ci-shard-receipt-v2"
SELECTORS = ("-m", "not opencode_live", "--cov=src/auto_coder", "--cov-report=")
HARNESS = (
    "tests/conftest.py",
    "tests/ci_timing_plugin.py",
    "tests/pytest_fault_diagnostics.py",
    "scripts/ci_shard_plugin.py",
    "scripts/source_ci_receipt_plugin.py",
    "src/auto_coder/ci_shard_plan.py",
    "src/auto_coder/source_ci_evidence.py",
)
SEMANTIC_ENV = ("AUTO_CODER_REQUIRE_BROWSER", "AUTO_CODER_IMMEDIATE_TEST_FAILURES")
CONTRACT_FILES = (
    WORKFLOW_PATH,
    "pyproject.toml",
    "uv.lock",
    "Dockerfile",
    "scripts/plan_ci_shards.py",
    "scripts/source_ci_runtime.py",
    "scripts/check_source_test_shards.py",
    "scripts/combine_source_coverage.py",
    "scripts/browser_preflight.py",
    "scripts/prepare_management_test_image.py",
    "scripts/run_probe_profile.sh",
    "src/auto_coder/ci_probe_profile.py",
    "src/auto_coder/source_ci_contract.py",
    "src/auto_coder/source_ci_history.py",
    "src/auto_coder/source_ci_qualification.py",
    *HARNESS,
)
HEX_DIGEST = re.compile(r"[a-f0-9]{64}")
PROBE_FLAG = "AUTO_CODER_CI_PROBE_OWNERSHIP"


def positive(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise SourceEvidenceError(f"Missing or invalid {label}")
    return value


def env_number(key: str) -> int:
    raw = os.environ.get(key, "")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", raw):
        raise SourceEvidenceError(f"Missing or invalid {key}")
    return int(raw)


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True)
class PlanSeal:
    """Uploader outputs retained by the planner, also checked against native job history."""

    attempt: int
    artifact_id: int
    sha256: str

    @classmethod
    def from_environment(cls) -> PlanSeal:
        sha = os.environ.get("SOURCE_PLAN_DIGEST", "").removeprefix("sha256:")
        if not HEX_DIGEST.fullmatch(sha):
            raise SourceEvidenceError("No immutable source plan digest")
        return cls(env_number("SOURCE_PLAN_ATTEMPT"), env_number("SOURCE_PLAN_ID"), sha)


def execution_contract(repository: str, checkout: str, run_id: int, event: str, planner_check_id: int) -> dict[str, object]:
    """Measure tracked inputs on the checkout. Runner-specific evidence belongs to each shard."""
    root = Path.cwd()
    expected = {
        "GITHUB_REPOSITORY": repository,
        "GITHUB_WORKFLOW": WORKFLOW_NAME,
        "GITHUB_RUN_ID": str(run_id),
        "GITHUB_SHA": checkout,
        "GITHUB_EVENT_NAME": event,
    }
    if event not in SOURCE_EVENTS or any(os.environ.get(key) != value for key, value in expected.items()):
        raise SourceEvidenceError("Actions run identity differs from the requested source")
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
    workflow_sha = os.environ.get("GITHUB_WORKFLOW_SHA", "")
    if not workflow_ref.startswith(f"{repository}/{WORKFLOW_PATH}@refs/") or not re.fullmatch("[0-9a-f]{40}", workflow_sha):
        raise SourceEvidenceError("Missing native source workflow identity")
    if _git(root, "rev-parse", "HEAD") != checkout or _git(root, "status", "--porcelain", "--untracked-files=no"):
        raise SourceEvidenceError("Actual clean Git checkout differs from the sealed event SHA")
    return {
        "schema": EXECUTION_SCHEMA,
        "repository_id": env_number("GITHUB_REPOSITORY_ID"),
        "workflow_ref": workflow_ref,
        "workflow_sha": workflow_sha,
        "planner_check_id": positive(planner_check_id, "planner check run ID"),
        "inputs": {name: _tracked_hash(root, name) for name in CONTRACT_FILES},
    }


def check_plan(plan: VerifiedPlan, seal: PlanSeal, repository: str, checkout: str, run_id: int, attempt: int) -> None:
    context = plan.context
    origin = context.origin
    expected = {
        "repository": repository,
        "workflow": WORKFLOW_NAME,
        "run_id": str(run_id),
        "run_attempt": str(seal.attempt),
        "planning_attempt": f"source-plan-{run_id}-{seal.attempt}",
        "event_sha": checkout,
    }
    if (
        seal.attempt > attempt
        or attempt != env_number("GITHUB_RUN_ATTEMPT")
        or context.repository != repository
        or context.checkout_sha != checkout
        or context.profile_id != SOURCE_POLICY
        or context.pytest_args != SELECTORS
        or context.harness_files != HARNESS
        or context.semantic_environment != SEMANTIC_ENV
        or any(origin.get(key) != value for key, value in expected.items())
    ):
        raise SourceEvidenceError("Sealed source plan, selector or planning identity differs")
    if origin.get("event_name") != "pull_request" and origin.get("run_head_sha") != checkout:
        raise SourceEvidenceError("Non-PR checkout differs from the native run head")
    recorded = _object(origin.get("execution_contract"), "source execution contract")
    check_id = positive(recorded.get("planner_check_id"), "planner check run ID")
    if execution_contract(repository, checkout, run_id, str(origin["event_name"]), check_id) != recorded:
        raise SourceEvidenceError("Source workflow, harness, lock or execution contract changed")


def _version(*command: str) -> str:
    return subprocess.check_output(command, text=True, timeout=30).splitlines()[0].strip()


def measure_runtime() -> dict[str, object]:
    """Observe actual installed tools, Chromium and the verified Python-only fixture."""
    from playwright.sync_api import sync_playwright

    fixture = os.environ["AUTOCODER_FRESH_TEST_BASE_IMAGE"]
    image_id = _version("docker", "image", "inspect", "--format", "{{.Id}}", fixture)
    # The native fixture gate verifies this image's embedded source and version.
    # Compare its installed environment, not the timestamps of fresh image builds.
    packages = _version(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--pull",
        "never",
        "--entrypoint",
        "python3",
        image_id,
        "-B",
        "-c",
        "import importlib.metadata as m, platform, sys; from auto_coder.build_provenance import observe_controller_artifact; "
        "(sys.prefix == '/opt/auto-coder/.venv' and observe_controller_artifact().source_revision.value == sys.argv[1]) or sys.exit('Incorrect management fixture'); "
        "print(platform.python_version(), sorted((d.name,d.version) for d in m.distributions()))",
        os.environ["GITHUB_SHA"],
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            browser.new_page().goto("about:blank")
            chromium = browser.version
        finally:
            browser.close()
    packages_host = sorted((dist.name, dist.version) for dist in metadata.distributions())
    operating_system = platform.freedesktop_os_release()
    comparison: dict[str, object] = {
        "runner_os": os.environ["RUNNER_OS"],
        "runner_arch": os.environ["RUNNER_ARCH"],
        "image": os.environ["ImageOS"],
        "image_version": os.environ["ImageVersion"],
        "os": operating_system["ID"],
        "os_version": operating_system["VERSION_ID"],
        "machine": platform.machine(),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "python_implementation": sys.implementation.name,
        "uv": _version("uv", "--version"),
        "packages_sha256": digest(_canonical(packages_host)),
        "chromium": chromium,
        "fixture": fixture,
        "fixture_packages_sha256": digest(packages.encode()),
        "probe_profile": os.environ["AUTO_CODER_CI_PROBE_PROFILE"],
        "probe_ownership": os.environ.get(PROBE_FLAG, "0"),
    }
    if comparison["probe_profile"] in {"owned", "inputs"}:
        comparison["bubblewrap"] = _version("/usr/bin/bwrap", "--version")
    if comparison["probe_profile"] == "owned":
        comparison["systemd"] = _version("systemd", "--version")
    return {"material": comparison, "image_id": image_id, "runner": os.environ["RUNNER_NAME"]}


def validate_runtime(observation: dict[str, object], checkout: str, nodes: Iterable[str]) -> dict[str, object]:
    """Only the measured per-shard fields are equality criteria across attempts."""
    material = _object(observation.get("material"), "runtime material")
    profile = required_profile(nodes)
    # Only the plain profile has neither fixture. The GITHUB_ENV values and
    # measurements must agree with the original assignment on every read.
    if material.get("probe_profile") != profile or material.get("probe_ownership") != ("1" if profile == "owned" else "0"):
        raise SourceEvidenceError("Probe provisioning differs from the source assignment")
    expected = {
        "runner_os": "Linux",
        "runner_arch": "X64",
        "image": "ubuntu24",
        "os": "ubuntu",
        "os_version": "24.04",
        "machine": "x86_64",
        "python_implementation": "cpython",
        "fixture": f"auto-coder:management-fixture-{checkout[:12]}",
    }
    if any(material.get(key) != value for key, value in expected.items()):
        raise SourceEvidenceError("Runner, architecture or Python-only fixture differs from the source profile")
    patterns = {
        "image_version": r"[0-9][0-9.]+",
        "kernel": r"[0-9][^\n]+",
        "python": r"3\.12\.[0-9]+",
        "uv": r"uv 0\.7\.22(?: .*)?",
        "packages_sha256": HEX_DIGEST.pattern,
        "chromium": r"[0-9]+(?:\.[0-9]+){3}",
        "fixture_packages_sha256": HEX_DIGEST.pattern,
    }
    if profile in {"owned", "inputs"}:
        patterns["bubblewrap"] = r"bubblewrap \S+"
    if profile == "owned":
        patterns["systemd"] = r"systemd .+"
    for key, pattern in patterns.items():
        value = material.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise SourceEvidenceError(f"Missing or unsupported runtime evidence for {key}")
    if not re.fullmatch("sha256:[a-f0-9]{64}", str(observation.get("image_id"))) or not observation.get("runner"):
        raise SourceEvidenceError("Missing immutable image or actual runner identity")
    return material


def observe_execution(plan: VerifiedPlan, shard: int, seal: PlanSeal) -> dict[str, object]:
    run_id = env_number("GITHUB_RUN_ID")
    attempt = env_number("GITHUB_RUN_ATTEMPT")
    check_plan(plan, seal, plan.context.repository, plan.context.checkout_sha, run_id, attempt)
    if os.environ.get("GITHUB_JOB") != SOURCE_JOB or not 1 <= shard <= len(plan.shards) or any(os.environ.get(name) != "1" for name in SEMANTIC_ENV):
        raise SourceEvidenceError("Required source fixture, shard or native job is missing")
    runtime = measure_runtime()
    validate_runtime(runtime, plan.context.checkout_sha, plan.shards[shard - 1])
    return {
        "schema": EXECUTION_SCHEMA,
        "seal": asdict(seal),
        "run_id": run_id,
        "run_attempt": attempt,
        "check_run_id": env_number("SOURCE_CHECK_RUN_ID"),
        "source_sha": plan.context.checkout_sha,
        "plan_digest": plan.digest,
        "profile": plan.profile,
        "shard": shard,
        "runtime": runtime,
    }
