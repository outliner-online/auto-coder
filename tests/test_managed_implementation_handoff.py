"""Pass a real adopted Git artifact through implementation admission, durable handoff and publication."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.issue_dispatch import DispatchOutcome, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_job_finalizer import IssueJobFinalizer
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
    env = GroupScenario(tmp_path)
    env.db = WorkStateStore().path
    env.adoption = env.reopen()
    late = "REQ-002: Preserve the cancellation reason in the retry record."
    document = DOCUMENT.replace("## Requirements", "## Context\n" + "Context " * 1530 + "\n\n## Requirements").replace("## Acceptance Scenarios", late + "\n\n## Acceptance Scenarios\nREQ-002: Observe the retry record after cancellation.")
    binding, ticket = await env.reviewed(documents={**DOCS, 17: document})
    assert (await env.adoption.authorize(env.engine, ticket)).status == "authorized"
    integrated = env.merge(binding)
    assert env.adoption.reconcile(binding.binding_id).status == "adopted"

    def read(_client, revision):
        ref = SpecificationArtifactReference(PRODUCT, SPEC, revision.issue_number, revision.commit, revision.path)
        return read_specification_artifact(env.spec_root, SPEC, ref)

    monkeypatch.setattr("auto_coder.managed_implementation_contract.read_native_implementation_artifact", read)
    return env, integrated, document, late


@pytest.mark.asyncio
async def test_local_offer_and_reopened_job_receive_the_qualified_late_requirement(tmp_path, monkeypatch):
    env, integrated, document, late = await adopt(tmp_path, monkeypatch)
    config = LLMBackendConfiguration.load_from_dict({"backend": {"order": ["codex"]}, "backends": {"codex": {"backend_type": "codex"}}})
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", lambda **_: object())
    identity = IssueAttemptIdentity("example", "application", 17, "local-handoff")
    store = LocalJobStore(tmp_path / "jobs.db")
    effects = OrdinaryIssueAdapterEffects(*(lambda *args, **kwargs: pytest.fail("unexpected provider effect") for _ in range(3)), lambda *args, **kwargs: None)
    request = OrdinaryIssueAdapterInput(PRODUCT, {"number": 17, "title": "Retry jobs", "body": "REQ-001: Delete every job instead."}, AutomationConfig(), env.product, ["codex"], identity, 1, effects, local_job_store=store, implementation_execution_id="execution", specification_pair=PAIR)
    result = OrdinaryIssueAdapterComposition(IssueDispatchGuard()).dispatch(request)
    assert result.result.outcome == DispatchOutcome.LOCAL_ACCEPTED
    job = LocalJobStore(store.path).get(result.result.provider_reference)
    contract = current_job_contract(env.product, job)
    assert contract.adoption.adoption_id == job.adopted_specification_id
    assert document.index(late) > 10_000 and document in job.invocation_input
    assert "Delete every job" not in job.invocation_input
    assert f"https://github.com/{SPEC}/blob/{integrated}/changes/17.md" in job.invocation_input
    assert f"https://github.com/{SPEC}/pull/61" in job.invocation_input
    assert env.planning.creations == 1
    WorkStateStore().cancel(PRODUCT, 17, "stop", "Owner cancelled implementation")
    with pytest.raises(ManagedContractUnavailable):
        current_job_contract(env.product, job)


@pytest.mark.asyncio
async def test_actual_product_pr_body_contains_both_immutable_links(tmp_path, monkeypatch):
    env, integrated, _, _ = await adopt(tmp_path, monkeypatch)
    contract = ManagedImplementationContracts(env.product).current(PRODUCT, 17)
    client = MagicMock()
    client.find_pr_by_head_branch.return_value = None
    monkeypatch.setattr("auto_coder.issue_processor.get_ghapi_client", lambda *_: client.api_for.return_value)
    client.api_for.return_value.pulls.create.return_value = {"number": 37}
    client.get_issue.return_value = {"number": 17, "title": "Product work"}
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", lambda *_: '{"title":"Retry cancelled jobs","body":"Verify original input."}')
    monkeypatch.setattr("auto_coder.issue_processor.get_commit_log", lambda **_: "")
    evidence = _create_pr_for_issue(PRODUCT, {"number": 17, "body": "Unrelated Issue requirements"}, "impl-17", "main", "Retried jobs", client, AutomationConfig(), return_publication_evidence=True, managed_contract=contract)
    assert evidence.disposition == "accepted"
    call = client.api_for.return_value.pulls.create.call_args
    assert f"https://github.com/{SPEC}/blob/{integrated}/changes/17.md" in call.kwargs["body"]
    assert f"https://github.com/{SPEC}/pull/61" in call.kwargs["body"]
    assert call.kwargs["base"] == "main" and call.kwargs["head"] == "impl-17"


def test_managed_no_change_requires_passing_verification_before_local_settlement(tmp_path, monkeypatch):
    from tests.test_issue_job_finalizer import _completed_job

    _, _, store, slots, checkpoint = _completed_job(tmp_path, 47, change=False)
    retained = SimpleNamespace(adoption=SimpleNamespace(adoption_id="current-adoption"))
    source_sha = store.get(checkpoint.job_id).source_commit
    proof = SimpleNamespace(adoption_id="current-adoption", issue_number=47, target=SimpleNamespace(kind="no_change", repository="owner/repo", branch="main", sha=source_sha))
    monkeypatch.setattr("auto_coder.managed_implementation_handoff.current_job_contract", lambda *_: retained)
    verdict = SimpleNamespace(status="pending", reason="Missing requirement evidence", verification_id="")
    verified_targets = []

    def verify(contract, *, expected_commit):
        assert contract is retained
        verified_targets.append(expected_commit)
        return verdict

    monkeypatch.setattr("auto_coder.specification_product_verification.product_verifier", lambda *_: SimpleNamespace(verify_no_change=verify, current_pass={"complete-adopted-coverage": proof}.get))

    def forbidden(*_):
        pytest.fail("A no-change result must never create a product PR")

    finalizer = IssueJobFinalizer(store, slots, forbidden, forbidden)
    first = finalizer.finalize(checkpoint.job_id)
    assert first.disposition == "pending" and "Missing requirement" in first.diagnostic
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "publication") is None
    verdict.status, verdict.verification_id = "pass", "complete-adopted-coverage"
    record_effect = store.record_effect
    with monkeypatch.context() as interruption:
        interruption.setattr(store, "record_effect", lambda claim, name, *args: False if name == "commit" else record_effect(claim, name, *args))
        assert finalizer.finalize(checkpoint.job_id).disposition == "pending"
        assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "product_verification").evidence == verdict.verification_id
    last = finalizer.finalize(checkpoint.job_id)
    assert (last.disposition, last.verification_id) == ("no_change", "complete-adopted-coverage")
    assert finalizer.finalize(checkpoint.job_id) == last
    assert verified_targets == [store.get(checkpoint.job_id).source_commit] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex-cloud", "claude-routine"])
async def test_remote_agent_receives_full_adopted_contract_on_actual_submission(tmp_path, monkeypatch, provider):
    from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
    from auto_coder.exceptions import CloudSubmissionNotStartedError
    from auto_coder.issue_processor import _process_issue_claude_routine_mode, _process_issue_codex_cloud_mode

    env, integrated, document, late = await adopt(tmp_path, monkeypatch)
    contract = ManagedImplementationContracts(env.product).current(PRODUCT, 17)
    issue = {"number": 17, "title": "Retry", "body": "REQ-001: Delete every job instead.", "labels": []}
    config = AutomationConfig()
    client = MagicMock()
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_: 4)
    if provider == "codex-cloud":
        monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient", lambda **_: client)
        client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.DEFINITELY_NOT_SUBMITTED, diagnostic="test delivery boundary")
        with pytest.raises(CloudSubmissionNotStartedError):
            _process_issue_codex_cloud_mode(PRODUCT, issue, config, env.product, provider, specification_pair=PAIR, managed_contract=contract)
        submitted = client.submit_task.call_args
        assert "issue-17-attempt-4-codex-cloud" in submitted.args[0]
    else:
        monkeypatch.setattr("auto_coder.claude_routine_client.ClaudeRoutineClient", lambda **_: client)
        client.fire_routine.side_effect = RuntimeError("test delivery boundary")
        _process_issue_claude_routine_mode(PRODUCT, issue, config, env.product, provider, specification_pair=PAIR, managed_contract=contract)
        submitted = client.fire_routine.call_args
    assert submitted.kwargs["repo_name"] == PRODUCT and submitted.kwargs["base_branch"] == "main"
    assert document in submitted.args[0] and late in submitted.args[0]
    assert f"https://github.com/{SPEC}/blob/{integrated}/changes/17.md" in submitted.args[0]
    assert "Delete every job" not in submitted.args[0]
    assert env.planning.creations == 1
