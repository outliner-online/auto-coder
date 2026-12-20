"""Production cloud dispatch and recovery with isolated CLI, HTTP and GitHub observations."""

import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from auto_coder import issue_processor
from auto_coder.automation_config import AutomationConfig, ExplicitTargetOutcome
from auto_coder.cloud_issue_destination import CloudDestinationConflict
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.cloud_run import CloudRunRepository
from auto_coder.codex_observation import CodexObservationService, PullRequestPresence
from auto_coder.codex_pr_recovery import CodexPRRecoveryMonitor, CodexPRRecoveryStore, RecoveryOutcome
from auto_coder.codex_retry_reconciliation import CodexRetryReconciler
from auto_coder.codex_wham_client import WhamTask, WhamTurn
from auto_coder.codex_work_reconstruction import production_codex_reconstructor
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import DispatchOutcome, IssueDispatchGuard
from auto_coder.issue_stage_routing import IssueStageRoutingStore
from auto_coder.llm_backend_config import BackendConfig, LLMBackendConfiguration
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.retry_dispatch import RetryDispatchRepository
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.issue_execution_support import adopt_issue
from tests.test_codex_pr_recovery import Wham
from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail
from tests.test_issue_destination import Branches

pytestmark = pytest.mark.usefixtures("admitted_specification_repository_pair")
REPO = "owner/repo"
TARGET = "release/R"
FIELD = f"Target-Branch: {TARGET}"
CLOUD = "cloud-alias"
ROUTINE = "routine-alias"


class Dispatch:
    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        self.config = AutomationConfig()
        self.branches = Branches()
        self.argv, self.posts, self.github, self.comments, self.bodies = [], [], {}, [], {}
        self.settings = LLMBackendConfiguration()
        self.settings.backends[CLOUD] = BackendConfig(name=CLOUD, backend_type="codex-cloud", environment_id="repo-environment")
        self.settings.backends[ROUTINE] = BackendConfig(name=ROUTINE, backend_type="claude-routine", url="https://example.invalid/routine", claude_code_routine_token="fixture")
        self.on_send = None
        self.uncertain = False

        def config(repo_name):
            assert repo_name == REPO
            return self.settings

        def run(argv, **kwargs):
            assert argv[:3] == ["codex", "cloud", "exec"]
            self.argv.append(argv)
            task = f"task_e_{len(self.argv):032x}"
            if self.on_send:
                callback, self.on_send = self.on_send, None
                callback()
            if self.uncertain:
                raise TimeoutError("lost submission response")
            return SimpleNamespace(returncode=0, stdout=f"https://chatgpt.com/codex/tasks/{task}", stderr="")

        def post(session, url, *, json, timeout):
            self.posts.append((url, json))
            return SimpleNamespace(status_code=202, json=lambda: {"session_id": "session_test"})

        for module in ("llm_backend_config", "codex_cloud_client", "claude_routine_client"):
            monkeypatch.setattr(f"auto_coder.{module}.get_llm_config", config)
        monkeypatch.setattr("auto_coder.codex_cloud_client.codex_cloud_quota_allows_task", lambda **_: True)
        monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_weekly_usage", lambda **_: None)
        monkeypatch.setattr("auto_coder.codex_cloud_client.CommandExecutor.run_command", staticmethod(run))
        monkeypatch.setattr("auto_coder.claude_routine_client.STATE_FILE", str(tmp_path / "routine.json"))
        monkeypatch.setattr("auto_coder.claude_routine_client.check_claude_usage_or_raise", lambda **_: None)
        monkeypatch.setattr("auto_coder.claude_routine_client.requests.Session.post", post)
        monkeypatch.setattr(issue_processor, "get_current_attempt", lambda *_: 0)
        monkeypatch.setattr(issue_processor, "increment_attempt", lambda *_, attempt_number: attempt_number)

    def native(self, issue):
        if issue not in self.github:
            native = adopt_issue(REPO, issue).github
            native.get_repository_branch = self.branches.get_repository_branch
            native.add_comment_to_issue = lambda *args: self.comments.append(args)
            self.bodies[issue] = native.issues[issue]["body"]
            self.github[issue] = native
        return self.github[issue]

    def dispatch(self, number=17, field=FIELD, routes=(CLOUD,), retry=None, high_score=False):
        native = self.native(number)
        native.issues[number]["body"] = field + "\n" + self.bodies[number]
        issue = native.get_issue_dispatch_snapshot_strict(REPO, number)
        slots = ImplementationSlotRepository(REPO, 8)
        with get_trace_collector().start_execution(REPO, "issue", number, origin="worker") as execution:
            self.execution_id = execution.scope.execution_id
            args = (REPO, issue, self.config, native)
            if high_score:
                self.settings.backend_with_high_score_cloud_order = list(routes)
                seen = []
                issue_processor._process_issue_high_score_cloud(*args, implementation_slots=slots, retry_authority=retry, dispatch_observer=seen.append)
                return seen[0].result
            return issue_processor._dispatch_issue_candidates(*args, list(routes), implementation_slots=slots, retry_authority=retry).result

    def authorize(self, request="retry-first"):
        gate = managed_family_gate(self.native(17), REPO, 17)
        assert gate.eligible
        store = IssueStageRoutingStore(Path.home() / ".auto-coder" / "issue-stage-routing.sqlite3")
        store.accept_retry_request(request, REPO, 17, gate.generation)
        prior = CloudManager(REPO).get_binding(17)
        store.capture_retry_predecessor(request, prior.provider if prior else None, prior.task_id if prior else None, prior.backend_name if prior else None)
        return store.mark_retry_owned(request, f"execution-{request}")

    def events(self, number):
        return [e for e in get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=number).events if e.execution_id == self.execution_id]


def assert_request(argv, issue, base, attempt=0):
    assert argv[:-1] == ["codex", "cloud", "exec", "--env", "repo-environment", "--branch", base]
    assert f"Implement the adopted change for {REPO} Issue #{issue} against the product target branch {base}." in argv[-1]
    assert f"Use issue-{issue}-attempt-{attempt}-codex-cloud for the authorized product pull request targeting {base}." in argv[-1]
    assert f"changes/{issue}.md" in argv[-1]


@pytest.mark.parametrize("high_score", [False, True])
def test_interleaved_tasks_keep_their_repository_environment_base_and_work_head(tmp_path, monkeypatch, high_score):
    s = Dispatch(tmp_path, monkeypatch)
    inner = []
    s.on_send = lambda: inner.append(s.dispatch(18, field=""))
    outer = s.dispatch(high_score=high_score)
    assert outer.outcome is DispatchOutcome.REMOTE_ACCEPTED, outer
    assert inner[0].outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert outer.provider_reference != inner[0].provider_reference
    assert len(s.argv) == 2
    assert_request(s.argv[0], 17, TARGET)
    assert_request(s.argv[1], 18, "main")
    assert s.config.MAIN_BRANCH == "main"
    runs = CloudRunRepository(REPO)
    assert (runs.get(17, 0).base_branch, runs.get(18, 0).base_branch) == (TARGET, "main")
    assert runs.get(17, 0).explicit_destination and not runs.get(18, 0).explicit_destination
    assert not s.posts


def test_text_only_claude_defers_before_post_without_disturbing_ordinary_claude(tmp_path, monkeypatch):
    s = Dispatch(tmp_path, monkeypatch)
    refused = s.dispatch(routes=(ROUTINE, CLOUD))
    assert refused.outcome is DispatchOutcome.DEFERRED
    assert "text-only" in refused.diagnostic and TARGET in refused.diagnostic
    assert not s.argv and not s.posts and not s.comments
    assert CloudManager(REPO).get_binding(17) is None
    selection, refusal = [e for e in s.events(17) if e.stage_id.startswith("issue.dispatch.")]
    assert selection.facts["implementation_branch"] == TARGET
    assert refusal.stage_id == "issue.dispatch.claude-routine" and refusal.outcome == Outcome.DEFERRED.value
    assert "text-only" in refusal.facts["reason"]
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 17)
        _assert_required_stage_visible(diagram, "Claude Routine dispatch")
        assert "deferred" in diagram.lower()
    ordinary = s.dispatch(number=18, field="", routes=(ROUTINE,))
    assert ordinary.outcome is DispatchOutcome.REMOTE_ACCEPTED, ordinary
    assert ordinary.provider_reference == "session_test"
    ((url, payload),) = s.posts
    assert url == "https://example.invalid/routine" and set(payload) == {"text"}
    assert "product target branch main." in payload["text"] and "pull request targeting main." in payload["text"]
    assert TARGET not in payload["text"]


def test_target_disappearing_inside_send_fence_blocks_all_providers(tmp_path, monkeypatch):
    s = Dispatch(tmp_path, monkeypatch)
    native = s.native(17)

    def branch(repository, name):
        if s.branches.calls:
            s.branches.heads.clear()
        return s.branches.get_repository_branch(repository, name)

    native.get_repository_branch = branch
    result = s.dispatch(routes=(CLOUD, ROUTINE))
    assert result.outcome is DispatchOutcome.DEFERRED and "Missing remote refs/heads/release/R" in result.diagnostic, result
    assert not s.argv and not s.posts
    assert not CloudRunRepository(REPO).list_for_issue(17)
    assert WorkflowPrBindingRepository(REPO).get_active(17, WorkflowPrPurpose.IMPLEMENTATION).disposition is WorkflowBindingDisposition.NOT_FOUND
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 17)
        _assert_required_stage_visible(diagram, "Codex Cloud dispatch")
        assert "deferred" in diagram.lower()


def test_quota_rejected_candidate_passes_the_same_target_to_its_ranked_fallback(tmp_path, monkeypatch):
    s = Dispatch(tmp_path, monkeypatch)
    s.settings.backends["limited"] = BackendConfig(name="limited", backend_type="codex-cloud", environment_id="other-environment")
    quota = iter([False, True])
    monkeypatch.setattr("auto_coder.codex_cloud_client.codex_cloud_quota_allows_task", lambda **_: next(quota))
    result = s.dispatch(routes=("limited", CLOUD))
    assert result.outcome is DispatchOutcome.REMOTE_ACCEPTED and result.backend_name == CLOUD, result
    assert len(s.argv) == 1
    assert_request(s.argv[0], 17, TARGET)
    assert [e.facts["implementation_branch"] for e in s.events(17) if e.stage_id == "issue.dispatch.selection"] == [TARGET, TARGET]


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("fault", ["missing", "contradiction", "matching"])
def test_unconfigured_high_score_route_rechecks_retained_cloud_dispatch(tmp_path, monkeypatch, retry, fault):
    s = Dispatch(tmp_path, monkeypatch)
    authority = s.authorize() if retry else None
    accepted = s.dispatch(high_score=True, retry=authority)
    assert accepted.outcome is DispatchOutcome.REMOTE_ACCEPTED
    runs = CloudRunRepository(REPO)
    if fault == "missing":
        with sqlite3.connect(IssueDispatchGuard().database_path) as db:
            db.execute("DELETE FROM issue_destinations WHERE issue_number=17")
        if retry:
            # The independent retry receipt alone still proves an explicit target.
            runs.storage_path.write_text("{}")
    elif fault == "contradiction":
        (run,) = runs.list_for_issue(17)
        runs.save(replace(run, base_branch="main"))
    s.branches.heads.clear()
    s.branches.calls.clear()
    replay = s.dispatch(field="", routes=(), high_score=True, retry=authority)
    if fault == "matching":
        assert replay.outcome is DispatchOutcome.REMOTE_ACCEPTED, replay
        assert (replay.provider_reference, replay.claim_incarnation) == (accepted.provider_reference, accepted.claim_incarnation)
    else:
        assert replay.outcome is DispatchOutcome.DEFERRED and "destination" in replay.diagnostic, replay
    assert not s.branches.calls and len(s.argv) == 1 and not s.posts


@pytest.mark.parametrize("route", ["high-score", "stale-replacement"])
def test_lost_cloud_target_cannot_start_synchronous_replacement_on_main(tmp_path, monkeypatch, route):
    from auto_coder.automation_engine import AutomationEngine

    s = Dispatch(tmp_path, monkeypatch)
    accepted = s.dispatch(high_score=True)
    assert accepted.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert_request(s.argv[0], 17, TARGET)
    roles = WorkflowPrBindingRepository(REPO)
    previous = roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).binding
    assert roles.retire(previous.binding_id, prepared_binding=previous, require_unpublished=True).disposition is WorkflowBindingDisposition.CONFIRMED
    with sqlite3.connect(IssueDispatchGuard().database_path) as db:
        db.execute("DELETE FROM issue_destinations WHERE issue_number=17")
    github = s.native(17)
    github.issues[17]["body"] = s.bodies[17]
    snapshot = github.get_issue_dispatch_snapshot_strict(REPO, 17)
    slots = ImplementationSlotRepository(REPO, 8)
    monkeypatch.setattr(issue_processor, "_take_issue_actions", lambda *args, **kwargs: pytest.fail("Entered synchronous implementation"))
    if route == "high-score":
        monkeypatch.setattr(issue_processor, "get_current_attempt", lambda *_: 1)
        s.settings.backend_with_high_score_cloud_order = []
        gate = managed_family_gate(github, REPO, 17)
        assert gate.eligible and slots.start_execution(ImplementationOwner("issue", 17), generation=gate.generation)
        captured = []
        issue_processor._process_issue_high_score_cloud(REPO, snapshot, s.config, github, implementation_slots=slots, dispatch_observer=captured.append)
        (dispatch,) = captured
        result = dispatch.result
        assert result.outcome is DispatchOutcome.DEFERRED and "destination" in result.diagnostic, result
    else:
        monkeypatch.setattr(issue_processor, "increment_attempt", lambda *_: pytest.fail("Attempt incremented"))
        engine = AutomationEngine(github, s.config)
        engine.implementation_slots = slots
        monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda *_: True)
        replacement = engine._dispatch_stale_jules_replacement(REPO, 17, dict(snapshot), snapshot, None)
        assert replacement.target_outcome is ExplicitTargetOutcome.DEFERRED and "destination" in replacement.actions[0], replacement
    assert len(s.argv) == 1 and not s.posts


@pytest.mark.parametrize("conflict", ["base", "missing-base", "repository", "route", "lost-binding", "indeterminate-base", "other-attempt", "duplicate-delivery", "matching"])
def test_reopened_dispatch_and_actual_reconciler_join_independent_delivery_evidence_before_any_repair(tmp_path, monkeypatch, conflict):
    s = Dispatch(tmp_path, monkeypatch)
    authority = s.authorize()

    def lose_pointer(*args):
        raise OSError("projection unavailable")

    with monkeypatch.context() as first:
        first.setattr(CloudManager, "promote_retry_binding", lose_pointer)
        original = s.dispatch(retry=authority)
    assert original.outcome is DispatchOutcome.REMOTE_ACCEPTED and not original.tracking_complete, original
    assert len(s.argv) == 1
    assert_request(s.argv[0], 17, TARGET, 1)
    request = authority.request_id
    receipt = RetryDispatchRepository(REPO).get(request)
    assert receipt.outcome == "accepted" and json.loads(receipt.route_config)["base_branch"] == TARGET
    journal = CloudRunRepository(REPO)
    retained = journal.get(17, 1)
    assert (retained.launch_identity, retained.task_id, retained.base_branch) == (request, original.provider_reference, TARGET)
    assert CloudManager(REPO).get_binding(17) is None

    if conflict in {"base", "missing-base", "repository"}:
        altered = {"base": {"base_branch": "main"}, "missing-base": {"base_branch": ""}, "repository": {"repo_name": "elsewhere/repo"}}[conflict]
        journal.save(replace(retained, **altered))
    if conflict == "indeterminate-base":
        journal.save(replace(retained, base_branch="main", task_id="", submission_outcome="indeterminate"))
    if conflict in {"other-attempt", "duplicate-delivery"}:
        # The retained provider identity is independent of the numeric lookup.
        journal.save(replace(retained, attempt=2, base_branch="main"))
        if conflict == "other-attempt":
            data = json.loads(journal.storage_path.read_text())
            del data["17:1"]
            journal.storage_path.write_text(json.dumps(data))
    if conflict == "route":
        changed = {**json.loads(receipt.route_config), "base_branch": "main"}
        with sqlite3.connect(RetryDispatchRepository(REPO).path) as db:
            db.execute("UPDATE retry_handoffs SET route_config=? WHERE request_id=?", (json.dumps(changed), request))
    if conflict == "lost-binding":
        with sqlite3.connect(IssueDispatchGuard().database_path) as db:
            db.execute("DELETE FROM issue_destinations WHERE issue_number=17")
    before = journal.storage_path.read_bytes()
    s.branches.calls.clear()
    s.branches.heads.clear()
    replay = s.dispatch(field="Target-Branch: main", routes=(ROUTINE,), retry=authority)
    slots = ImplementationSlotRepository(REPO, 2, storage_path=tmp_path / "reconstructed-slots.json")
    retries = []
    reconciler = CodexRetryReconciler(REPO, slots, lambda *args: retries.append(args), github=s.native(17))
    outcome, diagnosis = reconciler.reconcile(request)
    joined = RetryDispatchRepository(REPO).get(request)
    assert len(s.argv) == 1 and not s.posts
    assert not s.branches.calls, "A retained receipt must be recoverable without a new target-ref read"
    assert journal.storage_path.read_bytes() == before
    assert (joined.external_id, joined.attempt_id, joined.creation_id) == (receipt.external_id, authority.attempt_id, receipt.creation_id)
    if conflict != "matching":
        assert replay.outcome is DispatchOutcome.DEFERRED and "destination" in replay.diagnostic, replay
        assert outcome is ExplicitTargetOutcome.DEFERRED and "destination" in diagnosis, diagnosis
        assert not slots.snapshot().owners and not joined.handoff_complete
        assert CloudManager(REPO).get_binding(17) is None
        assert retries == [(request, 17)]
        with pytest.raises(CloudDestinationConflict, match="destination"):
            production_codex_reconstructor(REPO, 17).reconstruct()
    else:
        assert replay.outcome is DispatchOutcome.REMOTE_ACCEPTED and replay.provider_reference == retained.task_id, replay
        assert outcome is ExplicitTargetOutcome.SUCCESS and "accepted-current" in diagnosis, diagnosis
        (owner,) = slots.snapshot().owners
        assert owner.owner == ImplementationOwner("issue", 17) and owner.provider_sessions == (retained.task_id,)
        assert not owner.executions and joined.handoff_complete and not retries
        assert CloudManager(REPO).get_binding(17) == CloudTaskBinding("codex-cloud", retained.task_id, CLOUD)
        assert any(op.kind == "retry" and op.task_id == retained.task_id for op in production_codex_reconstructor(REPO, 17).reconstruct().operations)


@pytest.mark.parametrize("legacy_route", ["", "{}", "null"])
def test_pre_upgrade_default_task_survives_empty_retry_config_and_new_body(tmp_path, monkeypatch, legacy_route):
    s = Dispatch(tmp_path, monkeypatch)
    authority = s.authorize()
    original = s.dispatch(field="", retry=authority)
    assert original.outcome is DispatchOutcome.REMOTE_ACCEPTED
    with sqlite3.connect(RetryDispatchRepository(REPO).path) as db:
        db.execute("UPDATE retry_handoffs SET route_config=? WHERE request_id=?", (legacy_route, authority.request_id))
    with sqlite3.connect(IssueDispatchGuard().database_path) as db:
        db.execute("DELETE FROM issue_destinations WHERE issue_number=17")
    path = CloudRunRepository(REPO).storage_path
    data = json.loads(path.read_text())
    data["17:1"].pop("explicit_destination")
    path.write_text(json.dumps(data))

    replay = s.dispatch(field=FIELD, routes=(ROUTINE,), retry=authority)
    assert replay.outcome is DispatchOutcome.REMOTE_ACCEPTED and replay.provider_reference == original.provider_reference
    slots = ImplementationSlotRepository(REPO, 2, storage_path=tmp_path / "legacy-slots.json")
    service = CodexRetryReconciler(REPO, slots, lambda *_: pytest.fail("legacy replay unexpectedly deferred"), github=s.native(17))
    outcome, diagnosis = service.reconcile(authority.request_id)
    assert outcome is ExplicitTargetOutcome.SUCCESS, diagnosis
    assert CloudRunRepository(REPO).get(17, 1).base_branch == "main"
    assert len(s.argv) == 1 and not s.posts and not s.branches.calls
    assert_request(s.argv[0], 17, "main", 1)


def test_uncertain_cloud_delivery_suppresses_changed_backend_and_changed_issue_after_restart(tmp_path, monkeypatch):
    s = Dispatch(tmp_path, monkeypatch)
    s.uncertain = True
    original = s.dispatch()
    assert original.outcome is DispatchOutcome.INDETERMINATE
    run = CloudRunRepository(REPO).get(17, 0)
    assert run.submission_outcome == "indeterminate" and run.base_branch == TARGET
    replay = s.dispatch(field="Target-Branch: main", routes=(ROUTINE, CLOUD))
    assert replay.outcome is DispatchOutcome.INDETERMINATE and replay.claim_incarnation == original.claim_incarnation
    assert len(s.argv) == 1 and not s.posts
    assert_request(s.argv[0], 17, TARGET)


@pytest.mark.parametrize("fault", ["missing", "unavailable", "different-branch", "advanced-tip"])
def test_separately_authorized_retry_uses_the_retained_target_or_waits(tmp_path, monkeypatch, fault):
    s = Dispatch(tmp_path, monkeypatch)
    assert s.dispatch().outcome is DispatchOutcome.REMOTE_ACCEPTED
    roles = WorkflowPrBindingRepository(REPO)
    previous = roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).binding
    assert roles.retire(previous.binding_id, prepared_binding=previous, require_unpublished=True).disposition is WorkflowBindingDisposition.CONFIRMED
    authority = s.authorize("independent-retry")
    if fault == "missing":
        del s.branches.heads[TARGET]
    elif fault == "unavailable":

        def down(*_):
            raise TimeoutError("target branch unavailable")

        s.native(17).get_repository_branch = down
    elif fault == "different-branch":
        journal = CloudRunRepository(REPO)
        journal.save(replace(journal.get(17, 0), base_branch="main"))
    else:
        s.branches.heads[TARGET] = "c" * 40
    result = s.dispatch(field="Target-Branch: main", retry=authority)
    receipt = RetryDispatchRepository(REPO).get(authority.request_id)
    assert not s.posts
    if fault == "advanced-tip":
        assert result.outcome is DispatchOutcome.REMOTE_ACCEPTED, result
        assert len(s.argv) == 2 and receipt.numeric_attempt == 1
        assert_request(s.argv[1], 17, TARGET, 1)
        assert json.loads(receipt.route_config)["base_branch"] == TARGET
    else:
        assert result.outcome is DispatchOutcome.DEFERRED and TARGET in result.diagnostic, result
        assert len(s.argv) == 1 and receipt is None


@pytest.mark.asyncio
async def test_real_pr_observer_and_monitor_require_matching_native_repository_and_base(tmp_path, monkeypatch):
    s = Dispatch(tmp_path, monkeypatch)
    first = s.dispatch()
    task = first.provider_reference
    runs = CloudRunRepository(REPO)
    run = runs.get(17, 0)
    native = s.native(17)
    pr = {
        "number": 45,
        "state": "open",
        "merged": False,
        "html_url": f"https://github.com/{REPO}/pull/45",
        "body": f"Closes #17\nhttps://chatgpt.com/codex/tasks/{task}",
        "head": {"ref": run.publication_head_ref, "repo": {"full_name": REPO}, "sha": "d" * 40},
        "base": {"ref": "main", "repo": {"full_name": REPO}, "sha": "a" * 40},
    }
    native.get_issue_timeline_strict = lambda *_: []
    native.get_open_pull_requests_strict = lambda *_: [pr]
    native.get_pull_requests_for_head_strict = lambda *_: [pr]
    native.get_pull_request_metadata_strict = lambda *_: pr
    provider = SimpleNamespace(get_task=lambda _: WhamTask(id=task, environment_id="repo-environment", current_assistant_turn=WhamTurn(id=f"{task}~asst_1", status="completed"), latest_turn_status="completed"))
    store = CodexPRRecoveryStore(tmp_path / "recovery.sqlite3")
    queue = []

    async def enqueue(number):
        queue.append(number)
        return True

    for repository, branch in ((REPO, "main"), ("other/repo", TARGET), (REPO, TARGET)):
        pr["base"].update(ref=branch, repo={"full_name": repository})
        service = CodexObservationService(native, runs, provider)
        observation = service.observe(run)
        monitor = CodexPRRecoveryMonitor(runs, service, provider, store, enqueue)
        await monitor.tick(asyncio.Event())
        if (repository, branch) != (REPO, TARGET):
            assert observation.pull_request.presence is PullRequestPresence.AMBIGUOUS, observation
            assert store.get(REPO, task) is None and not queue
            assert WorkflowPrBindingRepository(REPO).get_by_pr(45).disposition is WorkflowBindingDisposition.NOT_FOUND
        else:
            assert observation.pull_request.presence is PullRequestPresence.PR_PRESENT, observation
            assert queue == [45] and store.get(REPO, task).handoff_complete
            assert WorkflowPrBindingRepository(REPO).get_by_pr(45).binding.target_branch == TARGET
    assert len(s.argv) == 1


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.real_specification_repository_admission
@pytest.mark.parametrize("explicit", [False, True])
def test_engine_body_selection_crosses_real_admission_and_reaches_codex_cli(tmp_path, monkeypatch, explicit):
    from auto_coder.automation_config import Candidate
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.codex_cloud_client import CodexCloudClient
    from tests.test_ordinary_cloud_read_deferral import PRODUCT, DispatchScenario

    s = DispatchScenario(tmp_path, monkeypatch)
    source = s.env.github.family.issues[17]
    source["body"] = FIELD + "\n" + source["body"]
    s.env.github.get_repository_branch = Branches().get_repository_branch
    s.configuration.backends["codex-cloud"].environment_id = "repo-environment"
    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient", CodexCloudClient)
    monkeypatch.setattr("auto_coder.codex_cloud_client.get_llm_config", lambda **_: s.configuration)
    monkeypatch.setattr("auto_coder.codex_cloud_client.codex_cloud_quota_allows_task", lambda **_: True)
    with patch("auto_coder.codex_cloud_client.CommandExecutor.run_command", return_value=SimpleNamespace(returncode=0, stdout="https://chatgpt.com/codex/tasks/task_e_feff0000000000000000000000000000", stderr="")) as cli:
        if explicit:
            s.checks = 0
            s.phase = "ordinary-admission"
            engine = AutomationEngine(s.env.github, s.config)
            engine.implementation_slots = s.slots
            result = engine._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(source), 0), s.config, explicit_only=True, origin="explicit-single-target")
        else:
            result = s.engine_dispatch()
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.REMOTE_ACCEPTED, result
    cli.assert_called_once()
    argv = cli.call_args.args[0]
    assert argv[:-1] == ["codex", "cloud", "exec", "--env", "repo-environment", "--branch", TARGET]
    assert f"for {PRODUCT} Issue #17 against the product target branch {TARGET}." in argv[-1]
    assert f"issue-17-attempt-0-codex-cloud for the authorized product pull request targeting {TARGET}." in argv[-1]
    assert CloudRunRepository(PRODUCT).get(17, 0).base_branch == TARGET


@pytest.mark.parametrize("selector", ["--branch=main", "--env=another-environment"])
def test_conflicting_provider_options_cannot_override_a_bound_destination(tmp_path, monkeypatch, selector):
    s = Dispatch(tmp_path, monkeypatch)
    s.settings.backends[CLOUD].options = [selector]
    result = s.dispatch()
    assert result.outcome is DispatchOutcome.DEFERRED
    assert not s.argv and not s.posts and not s.comments
    assert not CloudRunRepository(REPO).list_for_issue(17)


def test_destination_cannot_be_the_providers_own_work_branch(tmp_path, monkeypatch):
    s = Dispatch(tmp_path, monkeypatch)
    work_branch = "issue-17-attempt-0-codex-cloud"
    s.branches.heads[work_branch] = "c" * 40
    result = s.dispatch(field=f"Target-Branch: {work_branch}")
    assert result.outcome is DispatchOutcome.DEFERRED and "must differ" in result.diagnostic
    assert not s.argv and not s.posts and not s.comments


@pytest.mark.asyncio
async def test_recovery_waits_for_the_bound_head_before_spending_the_reminder(tmp_path, monkeypatch):
    s = Dispatch(tmp_path, monkeypatch)
    task = s.dispatch().provider_reference
    runs = CloudRunRepository(REPO)
    native = s.native(17)
    native.get_issue_timeline_strict = lambda *_: []
    native.get_open_pull_requests_strict = lambda *_: []
    native.get_pull_requests_for_head_strict = lambda *_: []
    provider = Wham()
    provider.get_task = lambda _: WhamTask(id=task, environment_id="repo-environment", current_assistant_turn=WhamTurn(id=f"{task}~asst_1", status="completed"), latest_turn_status="completed")
    store = CodexPRRecoveryStore(tmp_path / "recovery.sqlite3")
    assert ImplementationSlotRepository(REPO, 8).record_provider_session(ImplementationOwner("issue", 17), task)
    service = CodexObservationService(native, runs, provider)
    monitor = CodexPRRecoveryMonitor(runs, service, provider, store, lambda _: pytest.fail("No PR to queue"), poll_interval=0, grace_period=0)
    await monitor.tick(asyncio.Event())
    del s.branches.heads[TARGET]
    await monitor.tick(asyncio.Event())
    assert store.get(REPO, task).state is RecoveryOutcome.COMPLETION_GRACE and not provider.posts
    s.branches.heads[TARGET] = "c" * 40
    await monitor.tick(asyncio.Event())
    assert provider.posts == [(task, f"{task}~asst_1", "Create PR", False)]
    assert store.get(REPO, task).state is RecoveryOutcome.REMINDER_ACCEPTED
    assert len(s.argv) == 1
