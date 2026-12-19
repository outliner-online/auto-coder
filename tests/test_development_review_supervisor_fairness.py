"""Production CI selection and scan fairness with fixture-native REST results."""

import copy
import json

import pytest

from auto_coder import development_review_supervisor as module
from tests.test_development_review_supervisor import HEAD, OTHER, pr, rig  # noqa: F401

NATIVE_GITHUB = module.GitHub


class ScanNative:
    def __init__(self):
        self.api = object.__new__(NATIVE_GITHUB)
        self.api.get = self.get
        self.api.pages = self.pages
        self.api.reviewer_login = module.BOT
        self.api.account_id = 17
        self.pulls = [pr(1, HEAD), pr(2, OTHER)]
        self.runs = {}
        self.reads = []
        self.reviews = {1: [], 2: []}
        self.failure = None
        self.stale = False
        self.missing = False
        for number, head in ((1, HEAD), (2, OTHER)):
            for workflow, path in enumerate(module.WORKFLOWS, start=7):
                identifier = number * 100 + workflow
                self.runs[identifier] = {
                    "id": identifier,
                    "workflow_id": workflow,
                    "run_attempt": 1,
                    "path": path,
                    "name": module.WORKFLOWS[path],
                    "head_sha": head,
                    "event": "pull_request",
                    "status": "completed",
                    "conclusion": "success",
                    "repository": {"full_name": module.REPO},
                    "pull_requests": [{"number": number}],
                }

    def get(self, suffix, **query):
        self.reads.append((suffix, query))
        if suffix.startswith("pulls/"):
            return copy.deepcopy(self.pulls[int(suffix.split("/")[1]) - 1])
        if suffix.startswith("actions/workflows/"):
            if self.failure is not None:
                raise self.failure
            workflow = int(suffix.split("/")[-1])
            path = tuple(module.WORKFLOWS)[workflow - 7]
            return {"id": workflow, "path": path, "name": module.WORKFLOWS[path], "state": "active"}
        if suffix.startswith("actions/runs/"):
            identifier = int(suffix.split("/")[-1])
            run = copy.deepcopy(self.runs[identifier])
            if self.stale and identifier == 108:
                run["run_attempt"] = 2
            return run
        raise AssertionError(suffix)

    def pages(self, suffix, key=None, **query):
        self.reads.append((suffix, query))
        if suffix == "pulls":
            return copy.deepcopy(self.pulls)
        if suffix.startswith("pulls/"):
            return copy.deepcopy(self.reviews[int(suffix.split("/")[1])])
        if suffix == "actions/runs":
            return [copy.deepcopy(run) for run in self.runs.values() if run["head_sha"] == query["head_sha"]]
        if suffix.startswith("actions/workflows/"):
            workflow = int(suffix.split("/")[2])
            if self.missing and workflow == 8 and query["head_sha"] == HEAD:
                return []
            return [copy.deepcopy(run) for run in self.runs.values() if run["head_sha"] == query["head_sha"] and run["workflow_id"] == workflow]
        raise AssertionError(suffix)


@pytest.fixture
def native_scan(rig, monkeypatch):
    native = ScanNative()
    monkeypatch.setattr(module, "GitHub", lambda *args: native.api)

    def child(settings, number, attempt, env, descriptors):
        code = rig.child(settings, number, attempt, env, descriptors)
        native.reviews[number].append({"commit_id": native.pulls[number - 1]["head"]["sha"], "user": {"login": module.BOT, "id": 17}, "state": "COMMENTED", "submitted_at": "2026-12-12T00:00:00Z"})
        return code

    monkeypatch.setattr(module, "run_child", child)
    return native


def assert_second_pr_scheduled_once(rig):
    assert rig.calls == [2]
    assert not (rig.state / module.REPO / "1" / HEAD).exists()
    receipt = rig.state / module.REPO / "2" / OTHER
    assert json.loads((receipt / "attempt.json").read_text())["route"] == "native_review"
    assert json.loads((receipt / "outcome.json").read_text()) == {"exit": 0, "state": "native_review_observed"}


@pytest.mark.parametrize("status,conclusion", [("in_progress", None), ("queued", None), ("completed", None), ("completed", "unknown")])
def test_unsettled_sibling_holds_only_its_pr_and_continues_scan(rig, native_scan, status, conclusion):
    native_scan.runs[108].update(status=status, conclusion=conclusion)
    assert module.main(rig.args) == 0
    assert_second_pr_scheduled_once(rig)
    state = json.loads((rig.state / "status.json").read_text())
    assert state["observed"] == [{"number": 1, "head": HEAD, "state": "required_ci"}, {"number": 2, "head": OTHER, "state": "native_review_observed"}]
    assert module.main(rig.args) == 0
    assert rig.calls == [2]


@pytest.mark.parametrize("status,conclusion", [("in_progress", None), ("completed", None), ("completed", "failure")])
def test_sibling_change_during_preflight_withholds_claim_and_continues_scan(rig, native_scan, monkeypatch, status, conclusion):
    preflights = []

    def preflight(settings, evidence):
        preflights.append(evidence.parent.name)
        if evidence.parent.name == "1":
            native_scan.runs[108].update(status=status, conclusion=conclusion)
        return {}

    monkeypatch.setattr(module, "preflight", preflight)
    assert module.main(rig.args) == 0
    assert_second_pr_scheduled_once(rig)
    assert preflights == ["1", "2"]


@pytest.mark.parametrize("evidence", ["stale", "missing"])
@pytest.mark.parametrize("phase", ["initial", "preflight"])
def test_unavailable_sibling_read_withholds_target_and_continues_scan(rig, native_scan, monkeypatch, evidence, phase):
    if phase == "initial":
        setattr(native_scan, evidence, True)
    else:

        def preflight(settings, evidence_path):
            if evidence_path.parent.name == "1":
                setattr(native_scan, evidence, True)
            return {}

        monkeypatch.setattr(module, "preflight", preflight)
    assert module.main(rig.args) == 0
    assert_second_pr_scheduled_once(rig)


@pytest.mark.parametrize("failure", [PermissionError("authentication unavailable"), TimeoutError("transport unavailable"), RuntimeError("circuit breaker open")])
@pytest.mark.parametrize("phase", ["initial", "preflight"])
def test_repository_failure_still_holds_whole_scan(rig, native_scan, monkeypatch, failure, phase):
    if phase == "initial":
        native_scan.failure = failure
    else:

        def preflight(*args):
            native_scan.failure = failure
            return {}

        monkeypatch.setattr(module, "preflight", preflight)
    assert module.main(rig.args) == 1
    assert rig.calls == []
    assert json.loads((rig.state / "status.json").read_text())["state"] == "held"
    assert not (rig.state / module.REPO / "2" / OTHER).exists()
    assert not any(query.get("head_sha") == OTHER for _, query in native_scan.reads)


@pytest.mark.parametrize("blocked", ["primary_pending", "primary_missing", "reviewed", "receipt"])
def test_already_blocked_paths_do_not_query_configured_workflows(rig, native_scan, blocked):
    if blocked == "primary_pending":
        native_scan.runs[107].update(status="queued", conclusion=None)
    elif blocked == "primary_missing":
        del native_scan.runs[107]
    elif blocked == "reviewed":
        native_scan.reviews[1].append({"commit_id": HEAD, "user": {"login": module.BOT, "id": 17}})
    else:
        (rig.state / module.REPO / "1" / HEAD).mkdir(parents=True)
    assert module.main(rig.args) == 0
    assert rig.calls == [2]
    assert not any(suffix.startswith("actions/workflows/") and query.get("head_sha") == HEAD for suffix, query in native_scan.reads)


@pytest.mark.parametrize("primary_present", [True, False])
def test_failure_is_broad_hold_but_explicit_repair_is_admitted_only_once(rig, native_scan, primary_present):
    if not primary_present:
        del native_scan.runs[107]
    native_scan.runs[108]["conclusion"] = "failure"
    assert module.main(rig.args) == 0
    assert_second_pr_scheduled_once(rig)
    assert module.main(rig.args + ["--only", "1"]) == 0
    assert rig.calls == [2, 1]
    receipt = rig.state / module.REPO / "1" / HEAD
    attempt = json.loads((receipt / "attempt.json").read_text())
    assert attempt["route"] == "native_repair"
    assert attempt["failure_baseline"] == f"{HEAD}:8:108:1:.github/workflows/ci-onprem.yml"
    assert module.main(rig.args + ["--only", "1"]) == 0
    assert rig.calls == [2, 1]
