"""Settled manual publication through the ordinary retired-provider fence."""

import copy
import json
import shutil
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from auto_coder.cli_commands_pr_safety import pr_safety_group
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_job_finalizer import PublicationPendingReason
from auto_coder.issue_publication_recovery import recovery_evidence
from auto_coder.jules_competition_ledger import JulesCompetitionLedger
from auto_coder.local_job_handoff import LocalJobStore
from auto_coder.pr_processor import evaluate_retired_jules_ingress
from auto_coder.speculative_jules_lifecycle import ArtifactClassification, configure_speculative_jules_lifecycle, get_speculative_jules_lifecycle
from auto_coder.util.gh_cache import GitHubClient

from . import test_issue_publication_recovery as recovery_support
from .test_dashboard_observability import _assert_required_stage_visible, _mounted_detail
from .test_issue_job_finalizer import _finalizer
from .test_issue_job_workspace import git
from .test_issue_publication_recovery import NativeRecoveryFixture

recovery_case = recovery_support.recovery_case


class IngressNative(NativeRecoveryFixture):
    require_pr_publication_descendant_strict = GitHubClient.require_pr_publication_descendant_strict

    def api_for(self, *_args, **kwargs):
        api = super().api_for(*_args, **kwargs)
        if kwargs.get("required_permissions") == {"contents": "read"} and _args[0] == "owner/repo":
            api.repos.compare_commits = self.repos.compare_commits
        return api

    def get_pull_request_metadata_strict(self, repository, number):
        assert (repository, number) == ("owner/repo", 91)
        return copy.deepcopy(self.pr)


@pytest.fixture
def publication_ingress(recovery_case, monkeypatch):
    case = recovery_case
    # Exercise default production readers after a real persisted-store reopen.
    store = LocalJobStore()
    with case.store._connect() as source, store._connect() as destination:
        source.backup(destination)
    slots = ImplementationSlotRepository("owner/repo", 1)
    slots.storage_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(case.slots.storage_path, slots.storage_path)
    if case.slots.retired_storage_path.exists():
        shutil.copyfile(case.slots.retired_storage_path, slots.retired_storage_path)
    native = IngressNative(case.native.admitted, case.native.pr)
    native.pr["base"]["repo"]["id"] = 1
    native.pr["user"] = {"login": "fixture-personal-publisher"}
    native.pr["author"] = "fixture-personal-publisher"
    native.workspace = case.checkpoint.workspace
    native.comparison_error = False
    native.repos.compare_commits = lambda _o, _r, basehead: compare_native(native, basehead)
    native.find_pr_by_head_branch_strict = lambda *_: copy.deepcopy(native.pr)
    finalizer = _finalizer(store, slots, native.find_pr_by_head_branch_strict, case.forbidden("create"))
    finalizer._github = native
    assert finalizer.finalize(case.record.job_id).pending_reason is PublicationPendingReason.REMOTE_HEAD_CONFLICT
    monkeypatch.setattr("auto_coder.cli_commands_pr_safety.get_github_token_or_fail", lambda _: "fixture-token")
    monkeypatch.setattr("auto_coder.cli_commands_pr_safety.GitHubClient", lambda **_: native)
    monkeypatch.setattr("auto_coder.deployment_channel.validate_repository_ownership", lambda _: None)
    assert JulesCompetitionLedger().list_issue_numbers("owner/repo") == ()
    configure_speculative_jules_lifecycle(None)
    yield SimpleNamespace(case=case, native=native, store=store, slots=slots, finalizer=finalizer)
    configure_speculative_jules_lifecycle(None)


def recover_via_cli(fixture):
    request = fixture.case.request
    args = ["recover-issue-publication", "--repo", request.repository, "--job", request.job_id, "--pr", "91"]
    for field in ("expected_head", "expected_parent", "expected_result", "expected_owner", "expected_execution", "expected_adoption", "reason"):
        args += ["--" + field.replace("_", "-"), getattr(request, field)]
    result = CliRunner().invoke(pr_safety_group, args)
    assert result.exit_code == 0, result.output


def ingress(fixture, supplied=None):
    pr = copy.deepcopy(fixture.native.pr) if supplied is None else supplied
    with get_trace_collector().start_execution(repository="owner/repo", item_type="pr", item_number=91, origin="pr-pending-work-resumption"):
        decision = evaluate_retired_jules_ingress(fixture.native, "owner/repo", pr)
    return decision, pr


def compare_native(native, basehead):
    """Expose real temporary Git ancestry through the controlled native API."""
    if native.comparison_error:
        raise RuntimeError("native compare unavailable")
    base, head = basehead.split("...")
    merge_base = git(native.workspace, "merge-base", base, head)
    commits = git(native.workspace, "rev-list", "--reverse", f"{base}..{head}").splitlines()
    behind = git(native.workspace, "rev-list", "--count", f"{head}..{base}")
    return {"status": "ahead" if merge_base == base else "diverged", "base_commit": {"sha": base}, "merge_base_commit": {"sha": merge_base}, "ahead_by": len(commits), "behind_by": int(behind), "commits": [{"sha": sha} for sha in commits]}


@pytest.mark.parametrize("recovery_case", ["codex", "codex-exec-cloud"], indirect=True)
def test_cli_settled_recovery_reaches_real_empty_history_ingress(publication_ingress):
    fixture = publication_ingress
    get_trace_collector().clear()
    record = fixture.store.get(fixture.case.record.job_id)
    assert fixture.store.record_effect(fixture.finalizer._claim(record), "push", "indeterminate", "original indeterminate push observation")
    original_push = fixture.store.get_effect_strict(record.job_id, record.execution_incarnation, "push")
    baseline, _ = ingress(fixture)
    assert baseline.classification is ArtifactClassification.UNKNOWN
    assert not baseline.allow_ordinary_processing
    assert "empty history" in baseline.reason
    collector = get_trace_collector()
    deferred = [event for event in collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=91).events if event.kind == EventKind.STAGE_RESULT and event.stage_id == "pr.speculative-jules-authority"]
    assert len(deferred) == 1 and deferred[0].outcome == "deferred"
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", 91)
    _assert_required_stage_visible(diagram, "speculative Jules authority")
    recover_via_cli(fixture)
    fixture.store = LocalJobStore()
    configure_speculative_jules_lifecycle(None)
    decision, pr = ingress(fixture)
    assert decision.allow_ordinary_processing, decision.reason
    assert decision.classification is ArtifactClassification.LEGACY
    assert pr["_verified_non_jules_pr_origin"].startswith("operator-recovery:")
    assert "_verified_codex_pr_origin" not in pr
    after = [event for event in collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=91).events if event.kind == EventKind.STAGE_RESULT and event.stage_id == "pr.speculative-jules-authority"]
    assert after == deferred
    assert fixture.store.get_effect_strict(record.job_id, record.execution_incarnation, "push") == original_push
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


def test_supplied_only_recovery_and_role_do_not_supply_provenance(publication_ingress):
    fixture = publication_ingress
    # The authentic automatic finalizer already ran; no operator grant exists.
    supplied = copy.deepcopy(fixture.native.pr)
    supplied["_verified_non_jules_pr_origin"] = "operator-recovery:supplied"
    supplied["operator_recovery"] = {"state": "completed", "request": fixture.case.request.__dict__}
    decision = evaluate_retired_jules_ingress(fixture.native, "owner/repo", supplied, refresh_metadata=False)
    assert not decision.allow_ordinary_processing
    assert decision.classification is ArtifactClassification.UNKNOWN
    assert "_verified_non_jules_pr_origin" not in supplied
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


@pytest.mark.parametrize(
    "negative",
    [
        "missing_receipt",
        "pending_receipt",
        "missing_job",
        "missing_result",
        "changed_result",
        "missing_commit",
        "missing_association",
        "wrong_association",
        "reconciled_other_pr",
        "wrong_receipt_pr",
        "owner",
        "adoption",
        "local_admission",
        "native_repository",
        "native_base",
        "native_ref",
        "native_missing",
        "native_duplicate",
        "native_unavailable",
        "provider_conflict",
        "provider_unavailable",
    ],
)
def test_stale_or_uncorroborated_recovery_stays_unknown(publication_ingress, negative):
    fixture = publication_ingress
    recover_via_cli(fixture)
    record = fixture.store.get(fixture.case.record.job_id)
    with fixture.store._connect() as db:
        if negative in {"missing_receipt", "missing_commit", "missing_association"}:
            name = {"missing_receipt": "operator_recovery", "missing_commit": "commit", "missing_association": "association"}[negative]
            db.execute("DELETE FROM local_job_effects WHERE job_id=? AND name=?", (record.job_id, name))
        elif negative == "pending_receipt":
            db.execute("UPDATE local_job_effects SET state='pending' WHERE job_id=? AND name='operator_recovery'", (record.job_id,))
        elif negative == "missing_job":
            db.execute("DELETE FROM local_jobs WHERE job_id=?", (record.job_id,))
        elif negative == "missing_result":
            db.execute("DELETE FROM local_job_results WHERE job_id=?", (record.job_id,))
        elif negative == "changed_result":
            artifact = fixture.store.get_execution_result_artifact(record.job_id, record.execution_incarnation)
            manifest = json.loads(artifact.output)
            manifest["output"] = "Different retained terminal output"
            db.execute("UPDATE local_job_results SET output=? WHERE job_id=?", (json.dumps(manifest), record.job_id))
        elif negative == "wrong_association":
            db.execute("UPDATE local_job_effects SET evidence='92' WHERE job_id=? AND name='association'", (record.job_id,))
        elif negative == "reconciled_other_pr":
            db.execute("INSERT INTO local_job_effects VALUES (?, ?, 'pr_dispatch', 'completed', 'reconciled:92', 1)", (record.job_id, record.execution_incarnation))
        elif negative == "wrong_receipt_pr":
            saved = json.loads(fixture.store.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery").evidence)
            evidence = recovery_evidence(record, replace(fixture.case.request, pr_number=92), saved["operator"], saved["tree"])
            db.execute("UPDATE local_job_effects SET evidence=? WHERE job_id=? AND name='operator_recovery'", (evidence, record.job_id))
    if negative == "owner":
        fixture.slots.release(ImplementationOwner("issue", 41))
        assert fixture.slots.reserve_new(ImplementationOwner("issue", 41))
    elif negative == "adoption":
        fixture.native.admitted.issues[41]["id"] += 1
    elif negative == "local_admission":
        from auto_coder.issue_dispatch import IssueDispatchGuard

        with IssueDispatchGuard()._connect() as db:
            db.execute("UPDATE issue_dispatch_handoffs SET provider='jules' WHERE issue_number=41")
    elif negative == "native_repository":
        fixture.native.pr["base"]["repo"]["full_name"] = "other/repo"
    elif negative == "native_base":
        fixture.native.pr["base"]["ref"] = "other"
    elif negative == "native_ref":
        fixture.native.pr["head"]["ref"] = "other"
    elif negative == "native_missing":
        fixture.native.listed = []
    elif negative == "native_duplicate":
        fixture.native.listed *= 2
    elif negative == "native_unavailable":
        fixture.native.before_read = lambda: (_ for _ in ()).throw(RuntimeError("native PR unavailable"))
    elif negative in {"provider_conflict", "provider_unavailable"}:
        from auto_coder.codex_pr_attribution import CodexPrAttributionRepository, CodexPrOrigin

        registry = CodexPrAttributionRepository("owner/repo")
        if negative == "provider_conflict":
            registry.establish(CodexPrOrigin("owner/repo", 91, 41, "codex-cloud", "task_e_fixture_prior", "codex-cloud", 0, "prior", "prior native provider proof", 0))
        else:
            registry.path.parent.mkdir(parents=True, exist_ok=True)
            registry.path.write_text("unavailable registry")
    configure_speculative_jules_lifecycle(None)
    decision, pr = ingress(fixture)
    assert not decision.allow_ordinary_processing, decision
    assert decision.classification is ArtifactClassification.UNKNOWN
    assert "_verified_non_jules_pr_origin" not in pr
    assert "_verified_codex_pr_origin" not in pr
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


@pytest.mark.parametrize("lineage", ["correction", "unrelated", "unavailable", "head_changes"])
def test_continued_heads_require_native_lineage_and_current_assignment(publication_ingress, lineage):
    fixture = publication_ingress
    recover_via_cli(fixture)
    record = fixture.store.get(fixture.case.record.job_id)
    receipt = fixture.store.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery")
    workspace = fixture.case.checkpoint.workspace
    (workspace / "value.txt").write_text("ordinary correction\n")
    git(workspace, "add", "value.txt")
    tree = git(workspace, "write-tree")
    parent = fixture.case.request.expected_parent if lineage == "unrelated" else fixture.case.request.expected_head
    corrected = git(workspace, "commit-tree", tree, "-p", parent, "-m", "ordinary correction fixture")
    fixture.native.pr["head"]["sha"] = corrected
    fixture.native.comparison_error = lineage == "unavailable"
    if lineage == "head_changes":
        first = fixture.native.native_reads

        def change():
            if fixture.native.native_reads == first + 2:
                fixture.native.pr["head"]["sha"] = fixture.case.request.expected_head

        fixture.native.before_read = change
    decision, pr = ingress(fixture)
    assert decision.allow_ordinary_processing is (lineage == "correction"), decision.reason
    if lineage == "correction":
        assert pr["_verified_non_jules_pr_origin"].startswith("operator-recovery-continuation:")
        assert "_verified_codex_pr_origin" not in pr
    else:
        assert decision.classification is ArtifactClassification.UNKNOWN
        assert "_verified_non_jules_pr_origin" not in pr
    assert fixture.store.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery") == receipt
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


def install_retired_jules_binding(fixture):
    from auto_coder.jules_candidate_observation import CandidateObservation, EvidenceStatus, PullRequestIdentity, VerifiedPullRequest
    from auto_coder.jules_competition_ledger import CandidateBindingObservation, SpeculativeGenerationBundle

    ledger = JulesCompetitionLedger()
    created = ledger.create_generation("owner/repo", 41, "historical-generation", 0, SpeculativeGenerationBundle(candidate_ids=("historical",), issue_oracle_snapshot="original", issue_oracle_fingerprint="original", source_branch="main"))
    generation = created.generation_id
    claimed = ledger.claim_candidate_submission("owner/repo", 41, generation, "historical", "historical-claim", created.snapshot.epoch)
    accepted = ledger.record_candidate_accepted("owner/repo", 41, generation, "historical", "historical-accept", claimed.snapshot.epoch, "jules", "historical-session")
    lifecycle = get_speculative_jules_lifecycle(fixture.native)
    observations = lifecycle.classifier.adapter.store
    scope = observations.scope("owner/repo", 41, generation, "historical")
    read = observations.begin_read(scope)
    artifact = VerifiedPullRequest(PullRequestIdentity("owner/repo", 91), "owner/repo", "issue-41", fixture.case.request.expected_head, "owner/repo", "main", fixture.case.request.expected_parent)
    assert observations.publish(scope, CandidateObservation("owner/repo", 41, generation, "historical", "jules", "historical-session", read, evidence_status=EvidenceStatus.KNOWN, artifacts=(artifact,)))
    bound = ledger.record_candidate_binding("owner/repo", 41, generation, "historical", "historical-bind", accepted.snapshot.epoch, CandidateBindingObservation("owner/repo", 91, fixture.case.request.expected_head, fixture.case.request.expected_parent))
    ledger.retire_candidate("owner/repo", 41, generation, "historical", "historical-retire", bound.snapshot.epoch, "Previously retired provider ownership")
    configure_speculative_jules_lifecycle(None)


def test_confirmed_retired_jules_association_still_fences_settled_recovery(publication_ingress):
    fixture = publication_ingress
    recover_via_cli(fixture)
    install_retired_jules_binding(fixture)
    decision, pr = ingress(fixture)
    assert not decision.allow_ordinary_processing
    assert decision.classification is ArtifactClassification.RETIRED
    # Independent proof cannot erase the genuine historical candidate binding.
    assert pr["_verified_non_jules_pr_origin"].startswith("operator-recovery:")
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


def test_recovered_ingress_survives_workspace_disposal_and_rejects_supplied_stale_head(publication_ingress):
    fixture = publication_ingress
    recover_via_cli(fixture)
    stale = copy.deepcopy(fixture.native.pr)
    stale["head"]["sha"] = fixture.case.request.expected_result
    decision = evaluate_retired_jules_ingress(fixture.native, "owner/repo", stale, refresh_metadata=False)
    assert not decision.allow_ordinary_processing
    assert decision.classification is ArtifactClassification.UNKNOWN
    shutil.rmtree(fixture.case.checkpoint.workspace)
    configure_speculative_jules_lifecycle(None)
    decision, pr = ingress(fixture)
    assert decision.allow_ordinary_processing, decision.reason
    assert pr["_verified_non_jules_pr_origin"].startswith("operator-recovery:")
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


def test_prior_accepted_cloud_task_is_not_recovery_or_native_publication_proof(publication_ingress, monkeypatch):
    from auto_coder.cloud_run import CloudRun, CloudRunRepository
    from auto_coder.codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository

    fixture = publication_ingress
    calls = []

    def forbidden_send(*_args, **_kwargs):
        calls.append("cloud")
        raise AssertionError("Ingress must not send Cloud work")

    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient.submit_task", forbidden_send)
    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient.start_task", forbidden_send)
    run = CloudRun("owner/repo", 41, 0, "codex-cloud", task_id="task_e_fixture_prior", backend_name="codex-cloud", launch_identity="prior-accepted", publication_head_repository="owner/repo", publication_head_ref="issue-41")
    assert CloudRunRepository("owner/repo").save(run)
    before, pr = ingress(fixture)
    assert not before.allow_ordinary_processing
    assert before.classification is ArtifactClassification.UNKNOWN
    assert "_verified_non_jules_pr_origin" not in pr
    recover_via_cli(fixture)
    after, pr = ingress(fixture)
    assert after.allow_ordinary_processing, after.reason
    assert pr["_verified_non_jules_pr_origin"].startswith("operator-recovery:")
    assert "_verified_codex_pr_origin" not in pr
    assert CodexPrAttributionRepository("owner/repo").get(91).disposition is AttributionDisposition.UNRESOLVED
    # Normal processing next visits the projection boundary. Even a closing
    # reference plus an older accepted intent cannot relabel this local result.
    from auto_coder.pr_processor import _link_codex_cloud_pr_to_issue

    fixture.native.pr["body"] = "Closes #41"
    projection = _link_codex_cloud_pr_to_issue("owner/repo", copy.deepcopy(fixture.native.pr), fixture.native)
    assert projection.status == "not_applicable", projection.diagnostic
    assert not projection.confirmed
    assert fixture.native.pr["body"] == "Closes #41"
    assert CodexPrAttributionRepository("owner/repo").get(91).disposition is AttributionDisposition.UNRESOLVED
    assert calls == []
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}
