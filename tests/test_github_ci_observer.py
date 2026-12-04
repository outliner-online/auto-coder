from types import SimpleNamespace

from auto_coder.ci_observation import ObservationAvailability, WorkflowObservation
from auto_coder.github_ci_observer import approve_waiting_deployment, ci_read_phase, observe_ci


class Actions:
    def __init__(self):
        self.reads = 0
        self.reviews = 0

    def list_workflow_runs_for_repo(self, owner, repo, **kwargs):
        self.reads += 1
        return {
            "workflow_runs": [
                {
                    "id": 20,
                    "workflow_id": 7,
                    "run_attempt": 2,
                    "head_sha": "head",
                    "status": "completed",
                    "conclusion": "success",
                    "name": "CI",
                    "executed_test_targets": ["tests/test_feature.py::test_case"],
                }
            ]
        }

    def get_workflow_run(self, owner, repo, run_id):
        return {"id": run_id, "run_attempt": 2, "head_sha": "head", "status": "waiting"}

    def get_pending_deployments_for_run(self, owner, repo, run_id):
        return [{"environment": {"id": 3}}]

    def review_pending_deployments_for_run(self, owner, repo, run_id, **kwargs):
        self.reviews += 1


class Checks:
    def __init__(self):
        self.reads = 0

    def list_for_ref(self, owner, repo, **kwargs):
        self.reads += 1
        return {"check_runs": [{"id": 9, "app": {"id": 4}, "head_sha": "head", "status": "completed", "conclusion": "success", "name": "CI"}]}


def test_phase_reuses_real_targeted_adapter_reads_and_preserves_identity():
    api = SimpleNamespace(actions=Actions(), checks=Checks())
    with ci_read_phase("selection"):
        first = observe_ci(api, "credential", "owner/repo", 12, "head")
        second = observe_ci(api, "credential", "owner/repo", 12, "head")
    assert first is second
    assert first.availability is ObservationAvailability.KNOWN
    assert api.actions.reads == 1
    assert api.checks.reads == 1
    workflow = next(f for f in first.facts if isinstance(f, WorkflowObservation))
    assert (workflow.execution.workflow_id, workflow.execution.run_id, workflow.execution.attempt) == ("7", "20", 2)
    assert workflow.successful_test_targets == ("tests/test_feature.py::test_case",)


def test_new_read_phase_changes_authority_identity_without_changing_provider_facts():
    api = SimpleNamespace(actions=Actions(), checks=Checks())
    with ci_read_phase("first-review-round"):
        first = observe_ci(api, "credential", "owner/repo", 12, "head")
    with ci_read_phase("corrected-review-round"):
        second = observe_ci(api, "credential", "owner/repo", 12, "head")

    assert first.cycle_id != second.cycle_id
    assert first.subject == second.subject
    assert first.facts == second.facts
    assert api.actions.reads == 2
    assert api.checks.reads == 2


def test_personal_clients_do_not_share_observation_in_one_read_phase(monkeypatch):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.util.gh_cache import GitHubClient
    from auto_coder.util.github_action import _check_github_actions_status

    first_api = SimpleNamespace(actions=Actions(), checks=Checks())
    second_api = SimpleNamespace(actions=Actions(), checks=Checks())
    clients = [GitHubClient(token="first"), GitHubClient(token="second")]
    monkeypatch.setattr(GitHubClient, "api_for", lambda self, *args, **kwargs: first_api if self is clients[0] else second_api)
    pr = {"number": 12, "head": {"sha": "head"}}
    with ci_read_phase("personal-isolation"):
        _check_github_actions_status("owner/repo", pr, AutomationConfig(), github_client=clients[0])
        _check_github_actions_status("owner/repo", pr, AutomationConfig(), github_client=clients[1])
    assert first_api.actions.reads == second_api.actions.reads == 1
    assert first_api.checks.reads == second_api.checks.reads == 1


def test_partial_source_never_becomes_complete_or_cached_success():
    api = SimpleNamespace(actions=Actions(), checks=Checks())
    api.actions.list_workflow_runs_for_repo = lambda *args, **kwargs: {"wrong": []}
    snapshot = observe_ci(api, "other-credential", "owner/repo", 12, "head")
    assert snapshot.availability is ObservationAvailability.PARTIAL
    assert not snapshot.complete
    assert snapshot.facts == ()


def test_approval_is_explicit_fresh_and_confirmed_delivery_is_not_repeated():
    api = SimpleNamespace(actions=Actions(), checks=Checks())
    assert approve_waiting_deployment(api, "approval-credential", "owner/repo", 20, 2, "head", new_effect_allowed=lambda: False) is False
    assert api.actions.reviews == 0
    assert approve_waiting_deployment(api, "approval-credential", "owner/repo", 20, 2, "head") is True
    assert approve_waiting_deployment(api, "approval-credential", "owner/repo", 20, 2, "head") is True
    assert api.actions.reviews == 1
