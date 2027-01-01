"""Production CI repair revalidation stops at a refusing checkpoint."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from auto_coder import ci_repair_authority, pr_local_job_runtime, pr_processor
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.local_job_handoff import DependabotRepairParticipation, LocalJobKind, LocalJobRecord, LocalJobState
from auto_coder.local_job_runner import LocalJobProviderEntryRefused
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER

_PARTIAL_AUTHORS = {
    "absent_user": {},
    "null_user": {"user": None},
    "absent_login": {"user": {"id": 42}},
    "null_login": {"user": {"login": None, "id": 42}},
    "empty_login": {"user": {"login": "", "id": 42}},
    "blank_login": {"user": {"login": "  ", "id": 42}},
    "invalid_login": {"user": {"login": 42}},
    "padded_bot": {"user": {"login": "other[bot] ", "id": 42}},
    "partial_bot": {"user": {"login": "other", "type": "Bot", "id": 42}},
    "alias_only": {"author": "alice"},
    "conflicting_author": {"author": "alice", "user": {"login": "other[bot]", "id": 42}},
    "missing_bot_id": {"user": {"login": "autocoder-controller[bot]"}, "author_id": 42},
}


@pytest.mark.parametrize(
    "case",
    [
        *_PARTIAL_AUTHORS,
        "controller",
        "human",
        "human_no_origin",
        "retired",
        "renovate",
        "explicit",
        "explicit_absent",
        "explicit_blocked",
        "incomplete",
        "foreign",
        "dependabot",
        "participating",
        "missing",
        "wrong",
        "unavailable",
        "origin",
        "guard",
        "head",
        "base",
        "closed",
        "metadata",
        "generation",
        "spec",
    ],
)
def test_controller_ci_route(tmp_path, monkeypatch, case):
    repo = "owner/repo"
    login = "autocoder-controller[bot]"
    head, base = "a" * 40, "b" * 40
    job = LocalJobRecord(
        repository=repo,
        target_number=17,
        job_id="job",
        execution_incarnation="run",
        runner_owner="runner",
        kind=LocalJobKind.PR_CI_FAILURE,
        upstream_attempt="attempt",
        upstream_incarnation="generation",
        backend_name="codex",
        input_identity="input",
        state=LocalJobState.RUNNING,
        invocation_input='{"explicit_local_checkout": true}' if case.startswith("explicit") else "{}",
        adopted_specification_id="spec",
    )
    store = Mock()
    store.path = tmp_path / "jobs.sqlite3"
    store.get.return_value = job
    store.issue_publications.return_value = ()
    participation = store.get_dependabot_repair_participation_strict
    participation.return_value = DependabotRepairParticipation(repo, 17, repo, "feature", head, repo, "main", base, "failure") if case == "participating" else None
    store.get_pr_repair_claim.return_value = SimpleNamespace(head_repository=repo, head_ref="feature", head_sha=head, base_repository=repo, base_ref="main", base_identity=base, failed_check_identities=("failure",))
    github = Mock()
    metadata = {
        "state": "closed" if case == "closed" else "open",
        "head": {"repo": {"full_name": repo}, "ref": "feature", "sha": "changed" if case == "head" else head},
        "base": {"repo": {"full_name": repo}, "ref": "main", "sha": "changed" if case == "base" else base},
        "body": "" if case in {"origin", "explicit", "human_no_origin", "participating"} else "<!-- auto-coder:local-llm -->",
        "user": {"login": {"human": "alice", "human_no_origin": "alice", "retired": "google-labs-jules[bot]", "renovate": "renovate[bot]", "foreign": "other[bot]", "dependabot": "dependabot[bot]", "participating": "dependabot[bot]"}.get(case, login), "id": 42},
    }
    if case in _PARTIAL_AUTHORS or case == "explicit_absent":
        del metadata["user"]
        metadata.update(_PARTIAL_AUTHORS.get(case, {}))
    github.get_pull_request_metadata_strict.return_value = metadata
    if case == "metadata":
        github.get_pull_request_metadata_strict.side_effect = RuntimeError("missing metadata")
    identity = github.get_authenticated_controller_identity
    identity.return_value = None if case == "missing" else ControllerIdentity(login, account_id=43 if case == "wrong" else 42)
    if case == "incomplete":
        identity.return_value = ControllerIdentity(login)
    if case in {"unavailable", "human", "explicit"}:
        identity.side_effect = RuntimeError("identity unavailable")
    guard = Mock(return_value=SimpleNamespace(allowed=case not in {"guard", "explicit_blocked"}))
    monkeypatch.setattr(pr_local_job_runtime, "assess_pr_automation", guard)
    contract = Mock(side_effect=RuntimeError("spec revoked") if case == "spec" else None)
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_repair", contract)
    authority = SimpleNamespace(allowed=True, failure_identities=("new" if case == "generation" else "failure",), reason="")
    monkeypatch.setattr(ci_repair_authority, "current_ci_failure_authority", Mock(return_value=nullcontext(authority)))
    correction = Mock()
    correction.entry_reads.side_effect = nullcontext
    correction.request.expected_head = head
    monkeypatch.setattr(pr_processor, "build_durable_ci_correction", Mock(return_value=correction))
    adapter = pr_local_job_runtime.build_pr_local_job_adapters(github, SimpleNamespace(), store, repository_path=tmp_path)[LocalJobKind.PR_CI_FAILURE]
    monkeypatch.setattr(adapter._workspace, "prepare", Mock())
    checkpoint = Mock(return_value=False)
    with pytest.raises(LocalJobProviderEntryRefused) as refusal:
        adapter.invoke_at_provider_entry(job, checkpoint)
    if case in {"controller", "human", "explicit", "explicit_absent", "participating"}:
        assert str(refusal.value) == "provider-entry checkpoint failed"
        checkpoint.assert_called_once_with()
        guard.assert_called_once_with(github, repo, 17)
    else:
        checkpoint.assert_not_called()
        expected = {
            "spec": "fresh PR route read unavailable: spec revoked",
            "metadata": "fresh PR route read unavailable: missing metadata",
            "unavailable": "fresh PR route read unavailable: identity unavailable",
            "generation": "selected CI failure generation changed",
        }
        assert str(refusal.value) == expected.get(case, "PR head, base, open state, or local repair route changed")
    if case in {"dependabot", "participating"}:
        participation.assert_called_once_with(repo, 17)
    else:
        participation.assert_not_called()
    if case in _PARTIAL_AUTHORS or case in {"participating", "human", "human_no_origin", "dependabot", "renovate", "origin", "explicit", "explicit_absent", "explicit_blocked", "generation", "spec", "metadata", "guard", "head", "base", "closed"}:
        identity.assert_not_called()
    else:
        identity.assert_called_once_with(repo)


@pytest.mark.parametrize("backend,publication_backend", [("codex", OPENSANDBOX_PROVIDER), (OPENSANDBOX_PROVIDER, "codex"), ("codex", None)])
def test_controller_ci_route_refuses_retained_provider_substitution(tmp_path, monkeypatch, backend, publication_backend):
    from auto_coder.local_job_handoff import LocalJobEffect
    from auto_coder.pr_processor import ReviewRepairRouteDecision, ReviewRepairRouteDisposition

    monkeypatch.setattr(pr_local_job_runtime, "assess_pr_automation", lambda *_: SimpleNamespace(allowed=True))
    monkeypatch.setattr(
        "auto_coder.pr_processor._select_recovered_review_repair_route",
        lambda *_args, **_kwargs: ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CLOUD, "fixture publication", backend_name=publication_backend or OPENSANDBOX_PROVIDER),
    )
    from dataclasses import replace

    job = LocalJobRecord(
        job_id="repair",
        kind=LocalJobKind.PR_CI_FAILURE,
        repository="owner/repo",
        target_number=17,
        upstream_attempt="attempt",
        upstream_incarnation="generation",
        backend_name=backend,
        input_identity="input",
        invocation_input='{"explicit_local_checkout": true}',
        state=LocalJobState.RUNNING,
        execution_incarnation="run",
        runner_owner="runner",
    )
    publication = replace(job, kind=LocalJobKind.ISSUE_IMPLEMENTATION, job_id="publication", target_number=3, backend_name="published-alias", state=LocalJobState.SETTLED)
    store = Mock()
    store.path = tmp_path / "jobs.sqlite3"
    store.get.return_value = job
    head, base = "a" * 40, "b" * 40
    store.get_pr_repair_claim.return_value = SimpleNamespace(
        head_repository=job.repository,
        head_ref="feature",
        head_sha=head,
        base_repository=job.repository,
        base_ref="main",
        base_identity=base,
        failed_check_identities=("failure",),
    )
    store.issue_publications.return_value = (publication,)
    monkeypatch.setattr("auto_coder.opensandbox_issue.retained_issue_handoff", lambda record: SimpleNamespace(provider=publication_backend) if record == publication and publication_backend else None)
    store.get_effect_strict.return_value = None
    if publication_backend is None:
        effect = LocalJobEffect(publication.job_id, publication.execution_incarnation, "opensandbox_session", "completed", f"{job.target_number}:{head}")
        store.get_effect_strict.side_effect = lambda job_id, incarnation, name: effect if (job_id, incarnation, name) == (effect.job_id, effect.execution_incarnation, effect.name) else None

    github = Mock()
    github.get_pull_request_metadata_strict.return_value = {
        "state": "open",
        "head": {"repo": {"full_name": job.repository}, "ref": "feature", "sha": head},
        "base": {"repo": {"full_name": job.repository}, "ref": "main", "sha": base},
    }
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_repair", Mock())
    correction = Mock()
    correction.return_value.entry_reads.side_effect = nullcontext
    correction.return_value.request.expected_head = head
    correction.return_value.controller_ci_authority = None
    authority = Mock(return_value=nullcontext(SimpleNamespace(allowed=True, failure_identities=("failure",))))
    monkeypatch.setattr(pr_processor, "build_durable_ci_correction", correction)
    monkeypatch.setattr(ci_repair_authority, "current_ci_failure_authority", authority)
    adapter = pr_local_job_runtime.build_pr_local_job_adapters(github, SimpleNamespace(), store, repository_path=tmp_path)[LocalJobKind.PR_CI_FAILURE]
    prepare = Mock()
    checkpoint = Mock()
    monkeypatch.setattr(adapter._workspace, "prepare", prepare)
    with pytest.raises(LocalJobProviderEntryRefused) as refusal:
        adapter.invoke_at_provider_entry(job, checkpoint)
    prepare.assert_not_called()
    assert "exact OpenSandbox CI repair route changed" in str(refusal.value)
    store.issue_publications.assert_called_once_with(job.repository, job.target_number)
    correction.assert_not_called()
    authority.assert_not_called()
    checkpoint.assert_not_called()
    assert not github.mock_calls


@pytest.mark.parametrize("publication_provider", [None, OPENSANDBOX_PROVIDER, "codex"], ids=["missing-provider", "opensandbox-alias", "local-alias"])
def test_controller_ci_route_checks_exact_product_role_before_preparation(tmp_path, monkeypatch, publication_provider):
    from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.issue_job_finalizer import IssueJobFinalizer
    from auto_coder.local_job_handoff import LocalJobOffer, LocalJobStore
    from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrPurpose

    job = LocalJobRecord(
        job_id="repair",
        kind=LocalJobKind.PR_CI_FAILURE,
        repository="owner/repo",
        target_number=17,
        upstream_attempt="attempt",
        upstream_incarnation="generation",
        backend_name="codex",
        input_identity="input",
        invocation_input="{}",
        state=LocalJobState.RUNNING,
        execution_incarnation="run",
        runner_owner="runner",
    )
    issue_number = 3
    job_store = LocalJobStore(tmp_path / "jobs.sqlite3")
    identity = IssueAttemptIdentity("owner", "repo", issue_number, "0")
    # A dispatch in a separate ledger leaves the product provider unverifiable.
    guard = IssueDispatchGuard() if publication_provider else IssueDispatchGuard(tmp_path / "lost-dispatch.sqlite3")
    offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, job.repository, issue_number, "0", "published-alias", "Implement the Issue")
    assert guard.reserve(identity, CandidateHandoff(offer.backend_name, publication_provider or OPENSANDBOX_PROVIDER)).admitted
    publication = job_store.offer_issue(offer, identity, guard)
    assert publication is not None
    assert job_store.issue_publications(job.repository, job.target_number) == ()

    store = Mock(wraps=job_store)
    store.path = job_store.path
    store.get.side_effect = lambda job_id: job if job_id == job.job_id else job_store.get(job_id)
    store.get_pr_repair_claim.return_value = SimpleNamespace(failed_check_identities=("failure",))
    ledger = IssueJobFinalizer.publication_ledger(job.repository, store)
    reserved = ledger.reserve(
        target_branch="main",
        head_repository=job.repository,
        head_ref="feature",
        purpose=WorkflowPrPurpose.IMPLEMENTATION,
        members=(publication.target_number,),
        publication_attempt=publication.job_id,
        specification_repository="owner/spec",
        specification_branch="main",
    )
    assert reserved.binding is not None
    confirmed = ledger.confirm(reserved.binding.binding_id, job.target_number, repository=job.repository, target_branch="main", head_repository=job.repository, head_ref="feature")
    assert confirmed.disposition is WorkflowBindingDisposition.CONFIRMED
    github = Mock()
    adapter = pr_local_job_runtime.build_pr_local_job_adapters(github, SimpleNamespace(), store, repository_path=tmp_path)[LocalJobKind.PR_CI_FAILURE]
    prepare = Mock(side_effect=RuntimeError("fixture preparation boundary"))
    checkpoint = Mock()
    monkeypatch.setattr(adapter._workspace, "prepare", prepare)

    expected = {None: "exact CI repair publication provider is unavailable", OPENSANDBOX_PROVIDER: "exact OpenSandbox CI repair route changed", "codex": "fixture preparation boundary"}
    with pytest.raises(LocalJobProviderEntryRefused, match=expected[publication_provider]):
        adapter.invoke_at_provider_entry(job, checkpoint)
    store.get.assert_any_call(publication.job_id)
    assert prepare.call_count == int(publication_provider == "codex")
    checkpoint.assert_not_called()
    assert not github.mock_calls
