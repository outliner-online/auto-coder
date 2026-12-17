"""Pass a real adopted Git artifact through implementation admission, durable handoff and publication."""

from unittest.mock import MagicMock

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.issue_dispatch import DispatchOutcome, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_processor import _create_pr_for_issue
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.local_job_handoff import LocalJobStore
from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
from auto_coder.managed_implementation_handoff import current_job_contract
from auto_coder.ordinary_issue_adapter import OrdinaryIssueAdapterComposition, OrdinaryIssueAdapterEffects, OrdinaryIssueAdapterInput
from auto_coder.specification_artifact import SpecificationArtifactReference, read_specification_artifact
from auto_coder.specification_work_state import WorkStateStore
from tests.test_specification_adoption import DOCS, GroupScenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC
from tests.test_specification_candidates import DOCUMENT

pytestmark = pytest.mark.usefixtures("_use_real_commands")


async def adopt(tmp_path, monkeypatch):
    from tests.test_managed_implementation_contract import DOCUMENT, Scenario

    env = Scenario(tmp_path, runtime=True)
    late = "REQ-002: Record the late requirement completely."
    assert DOCUMENT.index(late) > 10_000
    return env, env.commit, DOCUMENT, late


def provider_receipt(env):
    attempt = "provider"
    incarnation = env.claim(attempt)
    contract = env.contracts().resolve_attempt(PRODUCT, 17, attempt, incarnation=incarnation)
    return dict(managed_contract=contract, implementation_attempt=attempt, implementation_incarnation=incarnation)


def _assert_named_test_reporting(prompt: str) -> None:
    assert prompt.count("stable, descriptive native test name or ID") == 1
    assert "existing CI command or reporter records each name and actual outcome (passed, failed or skipped)" in prompt
    assert "searchable output or already supplied structured results" in prompt
    assert "never print or echo claims" in prompt
    assert "Preserve exit status and gates" in prompt
    assert "Do not add reruns, API calls or downloads" in prompt


@pytest.mark.asyncio
async def test_local_offer_and_reopened_job_receive_the_qualified_late_requirement(tmp_path, monkeypatch):
    env, integrated, document, late = await adopt(tmp_path, monkeypatch)
    config = LLMBackendConfiguration.load_from_dict({"backend": {"order": ["codex"]}, "backends": {"codex": {"backend_type": "codex"}}})
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", lambda **_: object())
    identity = IssueAttemptIdentity("example", "application", 17, "local-handoff")
    store = LocalJobStore(tmp_path / "jobs.db")
    effects = OrdinaryIssueAdapterEffects(*(lambda *args, **kwargs: pytest.fail("unexpected provider effect") for _ in range(3)), lambda *args, **kwargs: None)
    request = OrdinaryIssueAdapterInput(PRODUCT, {"number": 17, "title": "Retry jobs", "body": "REQ-001: Delete every job instead."}, AutomationConfig(), env.github, ["codex"], identity, 1, effects, local_job_store=store, implementation_execution_id="execution", specification_pair=PAIR)
    result = OrdinaryIssueAdapterComposition(IssueDispatchGuard()).dispatch(request)
    assert result.result.outcome == DispatchOutcome.LOCAL_ACCEPTED
    job = LocalJobStore(store.path).get(result.result.provider_reference)
    contract = current_job_contract(env.github, job)
    assert contract.adoption.adoption_id == job.adopted_specification_id
    _assert_named_test_reporting(job.invocation_input)
    assert document.index(late) > 10_000 and document in job.invocation_input
    assert "Delete every job" not in job.invocation_input
    assert f"https://github.com/{SPEC}/blob/{integrated}/changes/17.md" in job.invocation_input
    assert f"https://github.com/{SPEC}/pull/70" in job.invocation_input
    WorkStateStore().cancel(PRODUCT, 17, "stop", "Owner cancelled implementation")
    with pytest.raises(ManagedContractUnavailable):
        current_job_contract(env.github, job)


@pytest.mark.asyncio
async def test_actual_product_pr_body_contains_both_immutable_links(tmp_path, monkeypatch):
    env, integrated, _, _ = await adopt(tmp_path, monkeypatch)
    receipt = provider_receipt(env)
    client = MagicMock()
    client.find_pr_by_head_branch.return_value = None
    monkeypatch.setattr("auto_coder.issue_processor.get_ghapi_client", lambda *_: client.api_for.return_value)
    client.api_for.return_value.pulls.create.return_value = {"number": 37}
    client.get_issue.return_value = {"number": 17, "title": "Product work"}
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", lambda *_: '{"title":"Retry cancelled jobs","body":"Verify original input."}')
    monkeypatch.setattr("auto_coder.issue_processor.get_commit_log", lambda **_: "")
    for method in ("get_issue_dispatch_snapshot_strict", "get_parent_issue_details_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict"):
        getattr(client, method).side_effect = getattr(env.github, method)
    publish_api = client.api_for.return_value
    client.api_for.side_effect = lambda repo, **kw: env.github.api_for(repo, **kw) if kw.get("required_permissions") == {"contents": "read"} else publish_api
    from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose

    WorkflowPrBindingRepository(PRODUCT).reserve(
        target_branch="main",
        head_repository=PRODUCT,
        head_ref="impl-17",
        purpose=WorkflowPrPurpose.IMPLEMENTATION,
        members=(17,),
        publication_attempt=receipt["implementation_attempt"],
        implementation_repository=PRODUCT,
        specification_repository=SPEC,
        specification_branch=PAIR.specification.target_branch,
    )
    evidence = _create_pr_for_issue(PRODUCT, {"number": 17, "body": "Unrelated Issue requirements"}, "impl-17", "main", "Retried jobs", client, AutomationConfig(), return_publication_evidence=True, **receipt)
    assert evidence.disposition == "accepted"
    call = client.api_for.return_value.pulls.create.call_args
    assert f"https://github.com/{SPEC}/blob/{integrated}/changes/17.md" in call.kwargs["body"]
    assert f"https://github.com/{SPEC}/pull/70" in call.kwargs["body"]
    assert call.kwargs["base"] == "main" and call.kwargs["head"] == "impl-17"


def test_managed_no_change_requires_passing_verification_before_local_settlement(tmp_path, monkeypatch):
    from tests.test_managed_no_change import Scenario

    env = Scenario(tmp_path, monkeypatch)
    env.accept_job(monkeypatch)
    job = env.job
    env.responses = [{"requirements": []}]
    failed = env.finalizer().finalize(job.job_id)
    assert failed.disposition == "pending" and failed.diagnostic
    assert env.jobs.get_effect(job.job_id, job.execution_incarnation, "commit") is None
    assert env.work.work(PRODUCT, 17).terminal is None

    env.responses = [env.evidence()]
    original = LocalJobStore.record_effect
    with monkeypatch.context() as patch:
        patch.setattr(LocalJobStore, "record_effect", lambda store, claim, name, *args: False if name == "commit" else original(store, claim, name, *args))
        assert env.finalizer().finalize(job.job_id).disposition == "pending"
    delivered = env.work.work(PRODUCT, 17).terminal
    receipt = env.jobs.get_effect(job.job_id, job.execution_incarnation, "product_verification")
    assert delivered.target.verification_id == receipt.evidence and delivered.result_sha == env.target
    replay = env.finalizer().finalize(job.job_id)
    assert (replay.disposition, replay.verification_id) == ("no_change", receipt.evidence)
    assert env.finalizer().finalize(job.job_id) == replay and env.responses == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex-cloud", "claude-routine"])
async def test_remote_agent_receives_full_adopted_contract_on_actual_submission(tmp_path, monkeypatch, provider):
    from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
    from auto_coder.exceptions import CloudSubmissionNotStartedError
    from auto_coder.issue_processor import _process_issue_claude_routine_mode, _process_issue_codex_cloud_mode

    env, integrated, document, late = await adopt(tmp_path, monkeypatch)
    receipt = provider_receipt(env)
    issue = {"number": 17, "title": "Retry", "body": "REQ-001: Delete every job instead.", "labels": []}
    config = AutomationConfig()
    client = MagicMock()
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_: 4)
    if provider == "codex-cloud":
        monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient", lambda **_: client)
        client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.DEFINITELY_NOT_SUBMITTED, diagnostic="test delivery boundary")
        with pytest.raises(CloudSubmissionNotStartedError):
            _process_issue_codex_cloud_mode(PRODUCT, issue, config, env.github, provider, specification_pair=PAIR, **receipt)
        submitted = client.submit_task.call_args
        assert "issue-17-attempt-4-codex-cloud" in submitted.args[0]
    else:
        monkeypatch.setattr("auto_coder.claude_routine_client.ClaudeRoutineClient", lambda **_: client)
        client.fire_routine.side_effect = RuntimeError("test delivery boundary")
        _process_issue_claude_routine_mode(PRODUCT, issue, config, env.github, provider, specification_pair=PAIR, **receipt)
        submitted = client.fire_routine.call_args
    assert submitted.kwargs["repo_name"] == PRODUCT and submitted.kwargs["base_branch"] == "main"
    _assert_named_test_reporting(submitted.args[0])
    assert document in submitted.args[0] and late in submitted.args[0]
    assert f"https://github.com/{SPEC}/blob/{integrated}/changes/17.md" in submitted.args[0]
    assert "Delete every job" not in submitted.args[0]
