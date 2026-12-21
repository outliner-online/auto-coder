"""Regression guards for workflow supersession (Issues #2728 and #3406)."""

import ast
import re
import shlex
from pathlib import Path

import pytest
import yaml

from tests.support.ci_browser_install import assert_conditional_chromium_install

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {
    "Browser Tests": ROOT / ".github/workflows/browser-tests.yml",
    "OpenCode Live Tests": ROOT / ".github/workflows/opencode-live-tests.yml",
    "Muse Live Tests": ROOT / ".github/workflows/muse-live-tests.yml",
    "Supervisor Integration Tests": ROOT / ".github/workflows/supervisor-integration-tests.yml",
    "Test Source for Runtime": ROOT / ".github/workflows/test-source-for-runtime.yml",
}
GROUP_EXPRESSION = "${{ github.workflow }}-${{ github.event_name == 'pull_request' && format('pr-{0}', github.event.pull_request.number) || format('{0}-{1}', github.event_name, github.run_id) }}"
CANCEL_EXPRESSION = "${{ github.event_name == 'pull_request' }}"


def _load(name: str) -> dict:
    return yaml.safe_load(WORKFLOWS[name].read_text(encoding="utf-8"))


def _evaluate(expression: str, context: dict):
    """Interpret only the Actions operators used by the production concurrency rules."""
    tree = ast.parse(expression.strip().replace("&&", " and ").replace("||", " or "), mode="eval")

    def resolve(node):
        match node:
            case ast.Constant(value=str(value)):
                return value
            case ast.Attribute():
                return context[ast.unparse(node)]
            case ast.Compare(left=left, ops=[ast.Eq()], comparators=[right]):
                return resolve(left).casefold() == resolve(right).casefold()
            case ast.BoolOp(op=op, values=values):
                for operand in values:
                    result = resolve(operand)
                    if bool(result) == isinstance(op, ast.Or):
                        break
                return result
            case ast.Call(func=ast.Name(id="format"), args=[template, *args], keywords=[]):
                return resolve(template).format(*(resolve(arg) for arg in args))
            case _:
                raise AssertionError(ast.dump(node))

    return resolve(tree.body)


def test_production_workflow_concurrency_and_permissions() -> None:
    for expected_name in WORKFLOWS:
        workflow = _load(expected_name)
        assert workflow["name"] == expected_name
        if expected_name != "Test Source for Runtime":
            assert workflow["concurrency"] == {
                "group": GROUP_EXPRESSION,
                "cancel-in-progress": CANCEL_EXPRESSION,
            }
        expected_permissions = {"contents": "read", "actions": "read"} if expected_name in {"Test Source for Runtime", "Supervisor Integration Tests"} else {"contents": "read"}
        assert workflow["permissions"] == expected_permissions


@pytest.mark.parametrize(
    "event,ref,pr,run_id,suffix,cancel",
    [
        ("push", "refs/heads/main", None, 100, "push-main", True),
        ("push", "refs/heads/main", None, 101, "push-main", True),
        ("pull_request", "refs/pull/41/merge", 41, 102, "pr-41", True),
        ("pull_request", "refs/pull/41/merge", 41, 103, "pr-41", True),
        ("pull_request", "refs/pull/42/merge", 42, 104, "pr-42", True),
        ("push", "refs/heads/release/v1", None, 105, "push-105", False),
        ("push", "refs/heads/release/v1", None, 106, "push-106", False),
        ("workflow_dispatch", "refs/heads/main", None, 107, "workflow_dispatch-107", False),
        ("workflow_dispatch", "refs/heads/main", None, 108, "workflow_dispatch-108", False),
        ("schedule", "refs/heads/main", None, 109, "schedule-109", False),
        ("push", "refs/tags/main", None, 110, "push-110", False),
    ],
)
def test_source_concurrency(event, ref, pr, run_id, suffix, cancel):
    workflow = _load("Test Source for Runtime")
    policy = workflow["concurrency"]
    assert set(policy) == {"group", "cancel-in-progress"}
    context = {
        "github.workflow": workflow["name"],
        "github.event_name": event,
        "github.ref": ref,
        "github.event.pull_request.number": pr,
        "github.run_id": str(run_id),
    }
    pattern = r"\$\{\{(.*?)\}\}"
    group = re.sub(pattern, lambda match: _evaluate(match[1], context), policy["group"])
    assert group == f"Test Source for Runtime-{suffix}"
    condition = re.fullmatch(pattern, policy["cancel-in-progress"])
    assert condition and _evaluate(condition[1], context) is cancel


def test_existing_trigger_checkout_and_check_identities_are_preserved() -> None:
    """REQ-003/REQ-004: retain event, revision, permission, and check boundaries."""
    for name in ("Browser Tests", "OpenCode Live Tests", "Muse Live Tests", "Supervisor Integration Tests"):
        assert set(_load(name)["on"]) == {"pull_request", "workflow_dispatch"}

    source = _load("Test Source for Runtime")
    assert source["on"] == {"push": {"branches": ["main", "release/*"]}, "pull_request": None, "workflow_dispatch": None}
    assert source["jobs"]["source-quality"]["name"] == "Source identity and quality"
    assert source["jobs"]["complete-source-tests"]["name"] == "Complete source tests with Chromium"
    for job in source["jobs"].values():
        checkouts = [step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        assert len(checkouts) == 1
        assert checkouts[0]["with"]["ref"] == "${{ github.sha }}"


def test_required_profiles_and_fail_closed_prerequisites_are_unchanged() -> None:
    """REQ-003/REQ-005/REQ-006: the scheduling policy cannot weaken test or cleanup gates."""
    browser_steps = {step.get("name", ""): step for step in _load("Browser Tests")["jobs"]["browser-tests"]["steps"]}
    assert_conditional_chromium_install(browser_steps["Install Playwright Chromium"])
    assert "scripts/browser_preflight.py" in browser_steps["Preflight - verify a real headless Chromium launches"]["run"]
    assert browser_steps["Run browser-marked tests"]["env"]["AUTO_CODER_REQUIRE_BROWSER"] == "1"
    assert "pytest -m browser" in browser_steps["Run browser-marked tests"]["run"]

    opencode_steps = {step.get("name", ""): step for step in _load("OpenCode Live Tests")["jobs"]["opencode-live-tests"]["steps"]}
    assert "opencode-ai@1.18.31" in opencode_steps["Install pinned OpenCode CLI"]["run"]
    assert "scripts/prepare_opencode_image.py" in opencode_steps["Prepare OpenCode runtime image"]["run"]
    opencode_test = opencode_steps["Run opencode_live-marked tests"]
    assert opencode_test["env"]["AUTO_CODER_REQUIRE_OPENCODE_LIVE"] == "1"
    command = shlex.split(opencode_test["run"], comments=True)
    assert command[:3] == ["bash", "scripts/test.sh", "--ci-tests-only"]
    assert command.count("-m") == 1
    assert command[command.index("-m") + 1] == "opencode_live"
    # The supported entry point must retain the complete live profile and its
    # native status rather than applying a second filter or swallowing failure.
    assert not {"-k", "--keyword", "--deselect", "--splits", "--group", "--lf", "--last-failed"}.intersection(arg.split("=", 1)[0] for arg in command)
    assert not {"||", "&&", ";", "|"}.intersection(command)

    muse_steps = {step.get("name", ""): step for step in _load("Muse Live Tests")["jobs"]["muse-live-tests"]["steps"]}
    assert "version=1.4.6-R6000.1" in muse_steps["Install pinned Muse Code host"]["run"]
    assert "sha256sum --check" in muse_steps["Install pinned Muse Code host"]["run"]
    assert muse_steps["Run real-host conformance"]["run"] == "uv run pytest -m muse_live -vv tests/test_muse_background_live.py"

    supervisor_workflow = _load("Supervisor Integration Tests")
    worker = supervisor_workflow["jobs"]["worker-bridge"]
    assert "test_forced_cancel_reaps_orphan_only_after_owned_thread_finishes" in next(step["run"] for step in worker["steps"] if step.get("name") == "Test real worker processes and management bridge")
    assert set(supervisor_workflow["jobs"]) == {"worker-bridge", "supervisor-integration"}

    source_job = _load("Test Source for Runtime")["jobs"]["complete-source-shard"]
    assert source_job["env"]["AUTO_CODER_REQUIRE_BROWSER"] == "1"
    source_steps = {step.get("name", ""): step for step in source_job["steps"]}
    assert "scripts/prepare_management_test_image.py" in source_steps["Prepare Python-only management test fixture"]["run"]
    assert_conditional_chromium_install(source_steps["Install Chromium"])
    assert source_steps["Verify real headless Chromium"] == {"name": "Verify real headless Chromium", "run": "uv run python scripts/browser_preflight.py"}
    assert "-m 'not opencode_live'" in source_steps["Run complete required source selection"]["run"]


@pytest.mark.parametrize("mutation", ["marker", "required-live", "narrow-selection", "masked-failure"])
def test_required_live_profile_guard_rejects_weakened_workflow(tmp_path, monkeypatch, mutation):
    workflow = _load("OpenCode Live Tests")
    step = next(step for step in workflow["jobs"]["opencode-live-tests"]["steps"] if step.get("name") == "Run opencode_live-marked tests")
    if mutation == "marker":
        step["run"] = step["run"].replace("-m opencode_live", "-m 'not opencode_live'")
    elif mutation == "required-live":
        step["env"]["AUTO_CODER_REQUIRE_OPENCODE_LIVE"] = "0"
    elif mutation == "narrow-selection":
        step["run"] = step["run"].rstrip() + " -k test_one\n"
    else:
        step["run"] = step["run"].rstrip() + " || true\n"
    mutated = tmp_path / "opencode-live-tests.yml"
    mutated.write_text(yaml.safe_dump(workflow), encoding="utf-8")
    monkeypatch.setitem(WORKFLOWS, "OpenCode Live Tests", mutated)

    with pytest.raises(AssertionError):
        test_required_profiles_and_fail_closed_prerequisites_are_unchanged()
