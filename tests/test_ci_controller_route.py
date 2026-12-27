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
    store.get.return_value = job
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


@pytest.mark.parametrize("backend,selector", [("codex", "owner/repo#17"), (OPENSANDBOX_PROVIDER, "owner/repo#18")])
def test_controller_ci_route_refuses_backend_or_selector_substitution(tmp_path, monkeypatch, backend, selector):
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_PR", selector)
    job = LocalJobRecord(
        job_id="job",
        kind=LocalJobKind.PR_CI_FAILURE,
        repository="owner/repo",
        target_number=17,
        upstream_attempt="attempt",
        upstream_incarnation="generation",
        backend_name=backend,
        input_identity="input",
        invocation_input="{}",
        state=LocalJobState.RUNNING,
        execution_incarnation="run",
        runner_owner="runner",
    )
    store = Mock()
    store.get.return_value = job
    store.get_pr_repair_claim.return_value = SimpleNamespace(failed_check_identities=("failure",))
    github = Mock()
    adapter = pr_local_job_runtime.build_pr_local_job_adapters(github, SimpleNamespace(), store, repository_path=tmp_path)[LocalJobKind.PR_CI_FAILURE]
    prepare = Mock()
    monkeypatch.setattr(adapter._workspace, "prepare", prepare)
    checkpoint = Mock()
    with pytest.raises(LocalJobProviderEntryRefused, match="exact OpenSandbox CI repair route changed"):
        adapter.invoke_at_provider_entry(job, checkpoint)
    prepare.assert_not_called()
    checkpoint.assert_not_called()
    assert not github.mock_calls
