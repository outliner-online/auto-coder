"""Offline CLI regressions: fake GitHub/process boundaries, real locks and receipts."""

import copy
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_coder import development_review_supervisor as module

HEAD = "a" * 40
OTHER = "b" * 40
NATIVE_CHILD = module.run_child
NATIVE_PREFLIGHT = module.preflight
PROCESS_INVENTORY = module.external_worker


def pr(number=1, head=HEAD, **values):
    value = {
        "number": number,
        "head": {"sha": head},
        "base": {"repo": {"full_name": module.REPO}, "ref": "main"},
        "html_url": f"https://github.com/{module.REPO}/pull/{number}",
        "state": "open",
        "draft": False,
        "merged": False,
    }
    value.update(values)
    return value


class FakeGitHub:
    def __init__(self):
        self.pulls = [pr(1), pr(2)]
        self.list_calls = 0
        self.reviews = set()
        self.green = True
        self.ci_status = "completed"
        self.ci_conclusion = "success"
        self.run_id = 10
        self.attempt = 1
        self.failure = False
        self.stale = False
        self.observations = []
        self.trusted_workflow = True

    def candidates(self, only):
        self.list_calls += 1
        if self.failure:
            raise PermissionError("credential-secret-must-not-be-logged")
        return self.pulls if only is None else [p for p in self.pulls if p["number"] == only]

    def current(self, number):
        self.observations.append(("head", number))
        value = copy.deepcopy(next(p for p in self.pulls if p["number"] == number))
        if self.stale:
            value["head"]["sha"] = OTHER
        return value

    def ci(self, head):
        self.observations.append(("ci", head))
        return module.PrimaryCI(self.run_id, self.attempt, head, self.ci_status, self.ci_conclusion, 7, ".github/workflows/ci.yml") if self.green else None

    def workflow_ci(self, head, number, workflow, path, failed_run=0, failed_attempt=0):
        associations = [pr["number"] for pr in self.pulls if pr["head"]["sha"] == head]
        return self.ci(head) if self.trusted_workflow and (not failed_run or associations == [number]) else None

    def failed_ci(self, head, number):
        return self.ci(head) if self.ci_status != "completed" or self.ci_conclusion != "success" else None

    def reviewed(self, number, head, *, published=False):
        return (number, head) in self.reviews


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(module, "external_worker", lambda: False)
    source, workspace, state = [tmp_path / name for name in ("source", "workspace", "state")]
    source.mkdir()
    workspace.mkdir()
    github = FakeGitHub()
    monkeypatch.setattr(module, "GitHub", lambda *args: github)
    monkeypatch.setattr(module, "preflight", lambda *args: {})
    calls = []

    def child(settings, number, attempt, env, descriptors, admitted_head=None):
        calls.append(number)
        assert len(descriptors) >= 1
        assert json.loads((attempt / "attempt.json").read_text())["state"] == "uncertain"
        # Child inherits the exact singleton descriptor, including across parent loss.
        with ExitStack() as stack, pytest.raises(BlockingIOError):
            module.lock(stack, Path.home() / ".auto-coder/outliner-development/supervisor.lock")
        github.reviews.add((number, HEAD))
        module.write_json(
            attempt / "result.json",
            {
                "schema_version": 1,
                "invocation_id": "native-invocation",
                "repository": module.REPO,
                "target_number": number,
                "target_type": "pr",
                "target_outcome": "deferred",
                "execution_origin": "ordinary-explicit-process-issues",
            },
        )
        return 0

    monkeypatch.setattr(module, "run_child", child)
    args = ["--source", str(source), "--python", sys.executable, "--workspace", str(workspace), "--state", str(state), "--revision", HEAD, "--fresh-start", "--once"]
    return SimpleNamespace(args=args, github=github, calls=calls, state=state, workspace=workspace, source=source, child=child)


def status(rig):
    return json.loads((rig.state / "status.json").read_text())["state"]


def test_callable_entry_preserves_callers_umask(rig):
    previous = os.umask(0o022)
    try:
        assert module.main(rig.args) == 0
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(previous)


def test_standalone_entry_keeps_private_daemon_umask():
    probe = """
import os
import runpy
import sys

module = "auto_coder.development_review_supervisor"
os.umask(0o022)
sys.argv = [module, "--help"]
try:
    runpy.run_module(module, run_name="__main__", alter_sys=True)
except SystemExit as exc:
    assert exc.code == 0
    assert os.umask(0o022) == 0o077
else:
    raise AssertionError("CLI did not exit")
"""
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_entry_scans_all_one_child_per_cycle_and_no_replay(rig):
    assert module.main(rig.args) == 0
    assert rig.calls == [1]
    assert status(rig) == "native_review_observed"
    assert module.main(rig.args) == 0
    assert rig.calls == [1, 2]
    assert module.main(rig.args) == 0
    assert rig.calls == [1, 2]
    assert rig.github.list_calls == 3
    assert status(rig) == "idle"
    assert rig.github.observations.count(("ci", HEAD)) == 4
    snapshot = json.loads((rig.state / "status.json").read_text())
    assert snapshot["eligible"] == 2
    assert {item["number"] for item in snapshot["observed"]} == {1, 2}
    assert snapshot["checked_at"].endswith("+00:00")
    assert (rig.state / module.REPO / "1" / HEAD / "outcome.json").is_file()
    assert (rig.state / module.REPO / "2" / HEAD / "outcome.json").is_file()


@pytest.mark.parametrize("options", [[], ["--auto-merge"]])
@pytest.mark.parametrize("change", ["draft", "closed", "base", "repo", "url", "stale", "ci", "reviewed"])
def test_scope_and_fresh_authority(rig, change, options):
    rig.github.pulls = [pr()]
    value = rig.github.pulls[0]
    if change == "draft":
        value["draft"] = True
    elif change == "closed":
        value["state"] = "closed"
    elif change == "base":
        value["base"]["ref"] = "release"
    elif change == "repo":
        value["base"]["repo"]["full_name"] = "other/repo"
    elif change == "url":
        value["html_url"] += ";touch /tmp/unsafe"
    elif change == "stale":
        rig.github.stale = True
    elif change == "ci":
        rig.github.green = False
    else:
        rig.github.reviews.add((1, HEAD))
    assert module.main(rig.args + options) == 0
    assert rig.calls == []
    assert status(rig) == "idle"


@pytest.mark.parametrize("change", ["head", "ci", "review"])
def test_authority_changes_during_preflight(rig, monkeypatch, change):
    def preflight(*args):
        if change == "head":
            rig.github.stale = True
        elif change == "ci":
            rig.github.green = False
        else:
            rig.github.reviews.update({(1, HEAD), (2, HEAD)})
        return {}

    monkeypatch.setattr(module, "preflight", preflight)
    assert module.main(rig.args) == 0
    assert rig.calls == []


def test_pinned_pr(rig):
    assert module.main(rig.args + ["--only", "2"]) == 0
    assert rig.calls == [2]


@pytest.mark.parametrize("auto_merge", [False, True])
@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_pinned_terminal_failure_uses_native_route_despite_prior_review(rig, conclusion, auto_merge):
    rig.github.ci_conclusion = conclusion
    rig.github.reviews.add((1, HEAD))
    args = rig.args + ["--only", "1"] + (["--auto-merge"] if auto_merge else [])
    assert module.main(args) == 0
    assert rig.calls == [1]
    assert status(rig) == "native_repair_evaluated"
    receipt = rig.state / module.REPO / "1" / HEAD
    attempt = json.loads((receipt / "attempt.json").read_text())
    assert attempt == {"repository": module.REPO, "number": 1, "head": HEAD, "state": "uncertain", "route": "native_repair", "auto_merge": auto_merge, "ci_run_id": 10, "ci_attempt": 1, "failure_baseline": f"{HEAD}:7:10:1:.github/workflows/ci.yml"}
    assert module.main(args) == 0
    assert rig.calls == [1]
    assert not (rig.state / module.REPO / "2").exists()


@pytest.mark.parametrize("options", [[], ["--auto-merge"]])
@pytest.mark.parametrize("execution,conclusion", [("queued", None), ("in_progress", "failure"), ("waiting", None), ("unknown", "failure"), ("completed", None), ("completed", "cancelled"), ("completed", "neutral"), ("completed", "action_required"), ("completed", "unknown")])
def test_non_actionable_ci_never_launches_even_pinned(rig, execution, conclusion, options):
    rig.github.ci_status, rig.github.ci_conclusion = execution, conclusion
    assert module.main(rig.args + ["--only", "1"] + options) == 0
    assert rig.calls == []
    assert not (rig.state / module.REPO / "1" / HEAD).exists()


def test_terminal_failure_requires_explicit_target(rig):
    rig.github.ci_conclusion = "failure"
    assert module.main(rig.args) == 0
    assert rig.calls == []


def test_expected_head_fences_initial_discovery(rig):
    rig.github.ci_conclusion = "failure"
    assert module.main(rig.args + ["--only", "1", "--expected-head", OTHER]) == 0
    assert rig.calls == []
    assert rig.github.observations == []
    assert module.main(rig.args + ["--only", "1", "--expected-head", HEAD]) == 0
    assert rig.calls == [1]


@pytest.mark.parametrize("options", [["--expected-head", HEAD], ["--only", "1", "--expected-head", "bad"]])
def test_invalid_expected_head_rejected_before_transport(rig, options):
    with pytest.raises(SystemExit) as error:
        module.main(rig.args + options)
    assert error.value.code == 2
    assert rig.github.list_calls == 0


@pytest.mark.parametrize("change", ["head", "run", "attempt", "pending", "healed"])
def test_failed_ci_identity_change_during_preflight_fails_closed(rig, monkeypatch, change):
    rig.github.ci_conclusion = "failure"

    def preflight(*args):
        if change == "head":
            rig.github.stale = True
        elif change == "run":
            rig.github.run_id += 1
        elif change == "attempt":
            rig.github.attempt += 1
        elif change == "pending":
            rig.github.ci_status = "queued"
        else:
            rig.github.ci_conclusion = "success"
        return {}

    monkeypatch.setattr(module, "preflight", preflight)
    assert module.main(rig.args + ["--only", "1"]) == 0
    assert rig.calls == []
    assert not (rig.state / module.REPO / "1" / HEAD).exists()


@pytest.mark.parametrize("options", [[], ["--auto-merge"]])
@pytest.mark.parametrize("filename", ["attempt.json", "outcome.json", None])
def test_failed_ci_preserves_all_prior_receipt_fences(rig, filename, options):
    receipt = rig.state / module.REPO / "1" / HEAD
    receipt.mkdir(parents=True)
    if filename:
        (receipt / filename).write_text('{"state":"uncertain"}')
    before = {p.name: p.read_bytes() for p in receipt.iterdir()}
    rig.github.ci_conclusion = "failure"
    assert module.main(rig.args + ["--only", "1"] + options) == 0
    assert rig.calls == []
    assert {p.name: p.read_bytes() for p in receipt.iterdir()} == before


@pytest.mark.parametrize("kind", ["worker", "native_lock", "singleton"])
def test_busy_fences_before_transport(rig, monkeypatch, kind, _use_real_commands):
    with ExitStack() as stack:
        if kind == "worker":
            monkeypatch.setattr(module, "external_worker", lambda: True)
        elif kind == "native_lock":
            subprocess.run(["git", "init", "-q", str(rig.workspace)], check=True)
            (rig.workspace / ".git/auto-coder.lock").touch()
        else:
            root = Path.home() / ".auto-coder/outliner-development"
            root.mkdir(parents=True)
            module.lock(stack, root / "supervisor.lock")
        assert module.main(rig.args) == (2 if kind == "singleton" else 0)
        assert rig.github.list_calls == 0
        assert rig.calls == []


@pytest.mark.parametrize("options", [[], ["--auto-merge"]])
@pytest.mark.parametrize("failure", ["missing_result", "wrong_repo", "nonzero", "no_review", "exception"])
def test_uncertain_attempt_never_replays(rig, monkeypatch, failure, options):
    rig.github.pulls = [pr()]

    def child(settings, number, attempt, env, descriptors, admitted_head=None):
        rig.calls.append(number)
        if failure == "exception":
            raise OSError("lost child observation")
        if failure == "missing_result":
            return 0
        rig.calls.pop()
        rig.child(settings, number, attempt, env, descriptors)
        if failure == "wrong_repo":
            result = json.loads((attempt / "result.json").read_text())
            result["repository"] = "other/repo"
            module.write_json(attempt / "result.json", result)
        if failure == "no_review":
            rig.github.reviews.clear()
        return 1 if failure == "nonzero" else 0

    monkeypatch.setattr(module, "run_child", child)
    assert module.main(rig.args + options) == (1 if failure == "exception" else 0)
    assert status(rig) == ("held" if failure == "exception" else "uncertain")
    assert module.main(rig.args + options) == 0
    assert rig.calls == [1]
    assert status(rig) == "idle"


def test_authorization_failure_is_held_and_sanitized(rig):
    rig.github.failure = True
    assert module.main(rig.args) == 1
    assert rig.calls == []
    assert status(rig) == "held"
    assert "credential-secret" not in (rig.state / "supervisor.log").read_text()


def test_legacy_migration_wait_and_all_existing_head_fences(rig, tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    exit_file = tmp_path / "manual-exit"
    args = rig.args.copy()
    args.remove("--fresh-start")
    args += ["--legacy-root", str(legacy), "--legacy-exit", str(exit_file), "--legacy-pr", "6127", "--legacy-head", OTHER]
    assert module.main(args) == 0
    assert status(rig) == "legacy_in_flight"
    assert rig.github.list_calls == 0
    exit_file.write_text("1\n")  # Completion is a wait fence, never proof of success.
    rig.github.pulls = [pr(6127, OTHER)]
    assert module.main(args) == 0
    assert rig.calls == []
    rig.github.pulls = [pr(6127)]
    (legacy / HEAD / "review").mkdir(parents=True)
    assert module.main(args) == 0
    assert rig.calls == []
    rig.github.pulls = [pr(6127, "c" * 40), pr(2)]
    with ExitStack() as stack:
        module.lock(stack, legacy / "supervisor.lock")
        assert module.main(args) == 2
    assert module.main(args) == 0
    assert rig.calls == [6127]


@pytest.mark.parametrize("auto_merge,recovery", [(False, False), (True, False), (False, True), (True, True)])
def test_command_is_exact_native_pr_only(rig, monkeypatch, auto_merge, recovery):
    captured = []

    def run(command, **kwargs):
        captured.append((command, kwargs))
        return SimpleNamespace(returncode=17)

    monkeypatch.setattr(module.subprocess, "run", run)
    rig.state.mkdir()
    module.write_json(rig.state / "attempt.json", {"state": "uncertain", **({"recovery_baseline": f"{HEAD}:7:10:1:.github/workflows/ci.yml"} if recovery else {})})
    settings = module.Settings(rig.source, HEAD, Path(sys.executable), rig.workspace, rig.state, auto_merge=auto_merge)
    if auto_merge and recovery:
        with pytest.raises(ValueError, match="recovery_requires_review_only"):
            NATIVE_CHILD(settings, 23, rig.state, {"SAFE": "value"}, (5,), admitted_head=HEAD)
        assert not captured
        return
    result = NATIVE_CHILD(settings, 23, rig.state, {"SAFE": "value"}, (5,), admitted_head=HEAD)
    assert result == 17
    command, kwargs = captured[0]
    assert command == [
        sys.executable,
        "-B",
        "-m",
        "auto_coder.cli",
        "process-issues",
        "--repo",
        module.REPO,
        "--only",
        f"https://github.com/{module.REPO}/pull/23",
        *(["--auto-merge", "--ignore-dependabot-prs", "--outliner-admitted-head", HEAD] if auto_merge else ["--review-without-merge", "--no-auto-merge"]),
        "--no-auto-merge-dependabot-prs",
        "--skip-main-update",
        "--no-force-clean-before-checkout",
        "--disable-webhook",
        "--log-level",
        "INFO",
        "--result-file",
        str(rig.state / "result.json"),
        "--log-file",
        str(rig.state / "operator.log"),
    ] + (["--review-after-ci-recovery", f"{HEAD}:7:10:1:.github/workflows/ci.yml", "--review-recovery-receipt", str(rig.state / "attempt.json")] if recovery else [])
    assert kwargs["cwd"] == rig.workspace
    assert kwargs["pass_fds"] == (5,)
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert "shell" not in kwargs


def test_auto_merge_startup_is_only_permission_not_completion(rig, monkeypatch):
    def child(settings, *args, **kwargs):
        assert settings.auto_merge is True
        return rig.child(settings, *args, **kwargs)

    monkeypatch.setattr(module, "run_child", child)
    assert module.main(rig.args + ["--auto-merge"]) == 0
    assert status(rig) == "native_review_observed"
    receipt = rig.state / module.REPO / "1" / HEAD
    assert json.loads((receipt / "attempt.json").read_text())["auto_merge"] is True
    before = {p.name: p.read_bytes() for p in receipt.iterdir()}
    rig.github.pulls = [pr()]
    assert module.main(rig.args + ["--auto-merge"]) == 0
    assert rig.calls == [1]
    assert {p.name: p.read_bytes() for p in receipt.iterdir()} == before


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize("readback", ["merged", "open", "closed", "head", "repo", "base", "number", "sha", "unknown"])
def test_merge_accounting_requires_exact_authoritative_readback(rig, monkeypatch, code, readback):
    rig.github.pulls = [pr()]

    def child(settings, number, attempt, env, descriptors, admitted_head=None):
        rig.calls.append(number)
        current = pr(state="closed", merged=True, merge_commit_sha="c" * 40)
        if readback == "open":
            current.update(state="open", merged=False)
        elif readback == "closed":
            current["merged"] = False
        elif readback == "head":
            current["head"]["sha"] = OTHER
        elif readback == "repo":
            current["base"]["repo"]["full_name"] = "other/repo"
        elif readback == "base":
            current["base"]["ref"] = "release"
        elif readback == "number":
            current["number"] = 2
        elif readback == "sha":
            current["merge_commit_sha"] = None
        elif readback == "unknown":
            current["merged"] = None
        monkeypatch.setattr(rig.github, "current", lambda _: current)
        # Neither an exit code nor native success prose supplies merge evidence.
        module.write_json(attempt / "result.json", {"target_outcome": "success", "message": "merged"})
        return code

    monkeypatch.setattr(module, "run_child", child)
    assert module.main(rig.args + ["--auto-merge"]) == 0
    assert status(rig) == ("merge_observed" if readback == "merged" else "uncertain")
    outcome = json.loads((rig.state / module.REPO / "1" / HEAD / "outcome.json").read_text())
    expected = {"exit": code, "state": "merge_observed", "merge_commit_sha": "c" * 40} if readback == "merged" else {"exit": code, "state": "uncertain"}
    assert outcome == expected
    assert module.main(rig.args + ["--auto-merge"]) == 0
    assert rig.calls == [1]


@pytest.mark.parametrize("options", [["--repo", "other/repo"], ["--backend", "unknown"], ["--enable-webhook"], ["--force"], ["--retry"], ["--resume"]])
def test_opt_in_does_not_expand_operator_scope(rig, options):
    with pytest.raises(SystemExit) as error:
        module.main(rig.args + ["--auto-merge"] + options)
    assert error.value.code == 2
    assert rig.github.list_calls == 0
    assert rig.calls == []


@pytest.mark.parametrize("field", ["base", "head", "html_url", "draft"])
def test_opt_in_unknown_scope_is_held_before_effect(rig, field):
    rig.github.pulls = [pr()]
    del rig.github.pulls[0][field]
    assert module.main(rig.args + ["--auto-merge"]) == 1
    assert status(rig) == "held"
    assert rig.calls == []
    assert not (rig.state / module.REPO).exists()


def test_native_pagination_and_latest_ci():
    api = object.__new__(module.GitHub)
    calls = []

    def get(suffix, **query):
        calls.append((suffix, query))
        return [pr(i + 1) for i in range(100)] if query["page"] == 1 else [pr(101)]

    api.get = get
    assert len(api.candidates(None)) == 101
    assert [query["page"] for _, query in calls] == [1, 2]
    assert all(query["base"] == "main" and query["state"] == "open" for _, query in calls)
    api.pages = lambda *a, **kw: [
        {"id": 1, "run_attempt": 1, "head_sha": HEAD, "name": "CI", "event": "pull_request", "status": "completed", "conclusion": "success"},
        {"id": 2, "run_attempt": 1, "head_sha": HEAD, "name": "CI", "event": "pull_request", "status": "queued", "conclusion": None},
    ]
    api.get = lambda *a, **kw: api.pages()[1]
    assert api.ci(HEAD) == module.PrimaryCI(2, 1, HEAD, "queued", None)


@pytest.mark.parametrize("change", ["head", "attempt", "run", "pending", "event", "workflow"])
def test_primary_ci_exact_run_reread_and_newest_selection(change):
    api = object.__new__(module.GitHub)
    failed = {"id": 10, "run_attempt": 1, "head_sha": HEAD, "name": "CI", "event": "pull_request", "status": "completed", "conclusion": "failure"}
    replacement = dict(failed)
    if change == "head":
        replacement["head_sha"] = OTHER
    elif change == "attempt":
        replacement["run_attempt"] = 2
    elif change == "run":
        replacement["id"] = 11
    elif change == "pending":
        replacement.update(status="in_progress", conclusion=None)
    elif change == "event":
        replacement["event"] = "push"
    else:
        replacement["name"] = "Other CI"
    reads = []

    def pages(suffix, key, **query):
        assert (suffix, key, query) == ("actions/runs", "workflow_runs", {"head_sha": HEAD, "event": "pull_request"})
        reads.append("list")
        return [failed]

    def get(suffix):
        assert suffix == "actions/runs/10"
        reads.append("exact")
        return replacement

    api.pages, api.get = pages, get
    if change in {"head", "event", "workflow"}:
        with pytest.raises(ValueError, match="invalid_primary_ci_identity"):
            api.ci(HEAD)
    else:
        assert api.ci(HEAD) is None
    assert reads[:2] == ["list", "exact"]


@pytest.mark.parametrize("rerun", [False, True])
def test_new_pending_run_or_attempt_shadows_terminal_failure(rerun):
    api = object.__new__(module.GitHub)
    failed = {"id": 10, "run_attempt": 1, "head_sha": HEAD, "name": "CI", "event": "pull_request", "status": "completed", "conclusion": "failure"}
    pending = {**failed, "id": 10 if rerun else 11, "run_attempt": 2 if rerun else 1, "status": "queued", "conclusion": None}
    api.pages = lambda *a, **kw: [pending, failed]
    api.get = lambda *a, **kw: pending
    observed = api.ci(HEAD)
    assert observed == module.PrimaryCI(pending["id"], pending["run_attempt"], HEAD, "queued", None)
    assert not observed.actionable
    # A new pending run discovered after the exact read also fences admission.
    pages = iter([[failed], [failed, pending]])
    api.pages = lambda *a, **kw: next(pages)
    api.get = lambda *a, **kw: failed
    assert api.ci(HEAD) is None


def test_primary_ci_excludes_wrong_head_event_and_other_workflow():
    api = object.__new__(module.GitHub)
    failed = {"id": 10, "run_attempt": 1, "head_sha": HEAD, "name": "CI", "event": "pull_request", "status": "completed", "conclusion": "failure"}
    api.pages = lambda *a, **kw: [{**failed, "head_sha": OTHER}, {**failed, "event": "push"}, {**failed, "name": "Release"}]
    api.get = lambda *a, **kw: pytest.fail("must not read unrelated run")
    assert api.ci(HEAD) is None


@pytest.mark.parametrize("value", ["0", "-1", "1;echo unsafe"])
def test_invalid_pin_rejected_before_transport(rig, value):
    with pytest.raises(SystemExit) as error:
        module.main(rig.args + ["--only", value])
    assert error.value.code == 2
    assert rig.github.list_calls == 0


def test_real_module_help_entry_is_offline(tmp_path):
    result = subprocess.run([sys.executable, "-m", "auto_coder.development_review_supervisor", "--help"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert "--legacy-root" in result.stdout
    assert "--fresh-start" in result.stdout


@pytest.mark.parametrize("mode", ["disabled", "enabled", "invalid", "wrong_lock"])
def test_preflight_uses_existing_config_and_native_lock(rig, monkeypatch, mode):
    from auto_coder import automation_config, llm_backend_config, lock_manager
    from auto_coder.verification_probes import VerificationProbeConfiguration

    source = Path(module.__file__).resolve().parents[2]
    settings = module.Settings(source, HEAD, Path(sys.executable), rig.workspace, rig.state)
    (rig.workspace / ".git").mkdir()
    monkeypatch.setattr(module.os, "getuid", lambda: 1000)

    def git(command, **kwargs):
        if command[-2:] == ["rev-parse", "HEAD"]:
            return HEAD + "\n"
        if command[-1] == "remote.origin.url":
            return f"https://github.com/{module.REPO}.git\n"
        return ""

    monkeypatch.setattr(module.subprocess, "check_output", git)

    def config(**kwargs):
        if mode == "invalid":
            raise ValueError("invalid selected probe configuration")
        return VerificationProbeConfiguration(enabled=mode == "enabled")

    monkeypatch.setattr(llm_backend_config, "get_verification_probe_configuration_from_config", config)
    monkeypatch.setattr(lock_manager, "LockManager", lambda: SimpleNamespace(lock_file_path=rig.workspace / ("wrong" if mode == "wrong_lock" else ".git/auto-coder.lock")))
    captured = []

    def smoke(command, **kwargs):
        captured.append(command)
        monkeypatch.chdir(kwargs["cwd"])
        exec(compile(command[-1], "native-preflight", "exec", optimize=2), {})
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.subprocess, "run", smoke)
    if mode == "disabled":
        env = NATIVE_PREFLIGHT(settings, rig.state)
        assert env["PYTHONPATH"] == str(source / "src")
        assert env["AUTO_CODER_WORKSPACE_ROOT"] == str(rig.workspace)
    else:
        with pytest.raises(RuntimeError):
            NATIVE_PREFLIGHT(settings, rig.state)
    assert captured[0][:3] == [sys.executable, "-B", "-c"]


def test_preflight_failure_creates_no_attempt(rig, monkeypatch):
    def fail(*args):
        raise ValueError("unsafe selected configuration")

    monkeypatch.setattr(module, "preflight", fail)
    assert module.main(rig.args) == 1
    assert rig.calls == []
    assert not (rig.state / module.REPO / "1" / HEAD).exists()


def test_continuous_entry_cycles(rig, monkeypatch):
    calls = []

    def sleep(delay):
        calls.append(delay)
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(module.time, "sleep", sleep)
    args = [arg for arg in rig.args if arg != "--once"]
    with pytest.raises(KeyboardInterrupt):
        module.main(args)
    assert rig.calls == [1, 2]
    assert calls == [150, 150]


def test_auth_identity_and_cache_adapter(monkeypatch):
    from auto_coder.util import gh_cache

    captures = []
    controller = SimpleNamespace(login="controller[bot]", account_id=23)
    reviewer = SimpleNamespace(login=module.BOT, app_id=99)
    account = {"login": module.BOT, "id": 17}

    class Client:
        def get_authenticated_controller_identity(self, repo):
            assert repo == module.REPO
            return controller

        def reviewer_app_identity(self, repo):
            assert repo == module.REPO
            return reviewer

        def api_for(self, repo, **kwargs):
            captures.append((repo, kwargs))

            def get(path, **kwargs):
                assert path == "/users/outliner-online-reviewer%5Bbot%5D"
                assert kwargs == {"verb": "GET", "timeout": 25}
                return account

            return get

    monkeypatch.setattr(gh_cache, "create_controller_client", lambda repo: Client())
    github = module.GitHub()
    assert github.account_id == 17
    assert captures == [(module.REPO, {"extra_headers": {"Cache-Control": "no-cache, no-store"}})]
    github.pages = lambda *args, **kwargs: [
        {"commit_id": HEAD, "user": {"login": module.BOT, "id": 23}},
        {"commit_id": OTHER, "user": {"login": module.BOT, "id": 17}},
        {"commit_id": HEAD, "user": None},
    ]
    assert not github.reviewed(1, HEAD)
    assert github.reviewed(1, OTHER)
    account["id"] = 23
    with pytest.raises(ValueError, match="unexpected_reviewer_account"):
        module.GitHub()
    reviewer.login = "unrelated-bot[bot]"
    with pytest.raises(ValueError, match="unexpected_reviewer_app"):
        module.GitHub()


def test_cli_preserves_virtualenv_interpreter_path(rig, monkeypatch, tmp_path):
    interpreter = tmp_path / "venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    monkeypatch.setattr(module, "preflight", lambda settings, evidence: {})
    native = rig.child

    def child(settings, *args, **kwargs):
        assert settings.python == interpreter
        assert settings.python.is_symlink()
        return native(settings, *args, **kwargs)

    monkeypatch.setattr(module, "run_child", child)
    rig.args[rig.args.index("--python") + 1] = str(interpreter)
    assert module.main(rig.args) == 0
    assert rig.calls == [1]


def test_real_child_retains_singleton_after_parent_release(tmp_path):
    path = tmp_path / "supervisor.lock"
    with ExitStack() as parent:
        descriptor = module.lock(parent, path)
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.readline()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            pass_fds=(descriptor,),
            text=True,
        )
        assert child.stdout.readline() == "ready\n"
    try:
        with ExitStack() as other, pytest.raises(BlockingIOError):
            module.lock(other, path)
    finally:
        child.communicate("done\n", timeout=10)
    assert child.returncode == 0
    with ExitStack() as replacement:
        assert module.lock(replacement, path) >= 0


@pytest.mark.parametrize("auto_merge", [False, True])
def test_real_native_cli_accepts_scheduler_flags_offline(tmp_path, auto_merge):
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "auto_coder.cli",
            "process-issues",
            "--repo",
            module.REPO,
            "--only",
            f"https://github.com/{module.REPO}/pull/6127",
            *(["--auto-merge", "--ignore-dependabot-prs", "--outliner-admitted-head", HEAD] if auto_merge else ["--review-without-merge", "--no-auto-merge"]),
            "--no-auto-merge-dependabot-prs",
            "--skip-main-update",
            "--no-force-clean-before-checkout",
            "--disable-webhook",
            "--help",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0
    assert "--review-without-merge" in result.stdout


@pytest.mark.parametrize("argv", [b"python\0-m\0auto_coder.cli\0process-issues\0", b"/venv/bin/auto-coder\0process-issues\0", b"python\0unrelated.py\0"])
def test_native_process_inventory(tmp_path, argv):
    (tmp_path / "self").mkdir()
    (tmp_path / "self/cmdline").write_bytes(b"supervisor")
    (tmp_path / "123").mkdir()
    (tmp_path / "123/cmdline").write_bytes(argv)
    assert PROCESS_INVENTORY(tmp_path) is (b"process-issues" in argv)


def test_missing_process_inventory_refuses(tmp_path):
    with pytest.raises(RuntimeError, match="process_inventory_unavailable"):
        PROCESS_INVENTORY(tmp_path)


@pytest.mark.parametrize("options", [[], ["--auto-merge"]])
def test_malformed_head_never_reaches_child(rig, options):
    rig.github.pulls = [pr(head="../../unsafe")]
    assert module.main(rig.args + options) == 1
    assert rig.calls == []
    assert status(rig) == "held"
