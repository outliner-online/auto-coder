"""Exercise the registered operator command and production pending-review lane."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from auto_coder import external_correction as external
from auto_coder import pr_processor as worker
from auto_coder.automation_config import AutomationConfig
from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, CanonicalPRBlockerLedger
from auto_coder.ci_observation import CIConclusion, WorkflowExecutionIdentity, WorkflowObservation
from auto_coder.cli import main
from auto_coder.durable_repair_allowance import RepairAllowanceLedger
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobStore
from auto_coder.local_review_repair import LocalReviewRepairClaim, LocalReviewRepairStore, admit_local_repair_allowance, local_review_repair_db_path
from auto_coder.local_review_validation import LocalRepairVerificationStore
from auto_coder.pr_correction_job import offer_pr_correction_job
from auto_coder.util.gh_cache import PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment
from tests.ci_observation_fakes import authoritative_ci_status
from tests.test_local_review_validation import _disposition, verification_case  # noqa: F401


def retain_failed_job(request, directory, backend="codex"):
    repo = request.repository
    ledger = RepairAllowanceLedger()
    authority, _ = admit_local_repair_allowance(request, ledger)
    store = LocalReviewRepairStore(local_review_repair_db_path(repo))
    jobs = LocalJobStore()
    job = offer_pr_correction_job(request, backend, store=jobs)
    claim = jobs.claim(job.job_id)
    assert jobs.mark_provider_entered(claim)
    owner = LocalReviewRepairClaim(True, "executing", request.attempt_id, int(job.owner_incarnation))
    assert jobs.bind_workspace(
        claim,
        workspace_path=directory,
        source_commit=request.head_sha,
        source_ref=request.head_ref,
        work_branch=request.head_ref,
        publication_remote="origin",
        owner_incarnation=job.upstream_incarnation,
        owner_generation=job.owner_generation,
    )
    assert store.mark_invocation_entered(request, owner, local_job_id=job.job_id)
    authority.mark_invocation()
    reason = "local backend returned CANNOT_FIX"
    assert store.transition(request, owner, "terminal_failure", reason=reason)
    authority.mark_completion(code_changed=False, evidence=reason)
    artifact = jobs.persist_result_artifact(claim, InvocationOutcome.CANNOT_FIX, '{"phase":"terminal_failure"}')
    assert jobs.record_result(claim, InvocationOutcome.CANNOT_FIX, artifact.artifact_id)
    assert jobs.mark_downstream_pending(claim)
    assert jobs.settle(claim)
    return ledger, authority, store, jobs


@pytest.fixture
def failed(verification_case, tmp_path, monkeypatch):
    directory, head, targets, identities, original, *_ = verification_case
    monkeypatch.setenv("HOME", str(tmp_path))
    request = replace(original, feedback_identities=identities[:1])
    repo = request.repository
    ledger, authority, store, jobs = retain_failed_job(request, directory)
    blockers = CanonicalPRBlockerLedger()
    ns = (external.ORIGIN, repo, 42)
    snapshot = blockers.initialize_namespace(*ns)
    blockers.admit_blocker(*ns, "strong", snapshot.ledger_revision, BlockerAdmissionPayload(category="strong", aliases=(BlockerAlias("strong_audit_finding", "round:original"), BlockerAlias("github_root_comment", "1"))))
    client = MagicMock()
    from auto_coder.github_controller_auth import ControllerIdentity

    client.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder-bot", account_id=20)
    client.get_pr_comments_strict.return_value = []
    data = {"number": 42, "state": "open", "merged": False, "body": "<!-- auto-coder:local-llm -->", "head": {"sha": head, "ref": request.head_ref, "repo": {"full_name": repo}}, "base": {"ref": "main", "repo": {"full_name": repo}}}
    client.get_pull_request_metadata_strict.return_value = data
    client.get_pull_request_head_sha_strict.return_value = head
    client.get_pr_reviews_strict.return_value = []
    marker = "<!-- auto-coder-two-tier-finding:v1:" + "a" * 64 + ":" + "b" * 64 + " -->\n"
    client.get_pr_review_threads_strict.return_value = [ReviewThread(id=t.thread_id, comments=[ReviewThreadComment(database_id=t.root_comment_database_id, author_login=t.root_author_login, body=marker + t.original_finding)]) for t in targets]
    monkeypatch.setattr("auto_coder.cli_commands_pr_repair.GitHubClient", lambda **kwargs: client)
    monkeypatch.setattr(external, "get_origin_push_url", lambda _: "https://github.com/owner/repo.git")
    monkeypatch.setattr(external, "_remote_head", lambda *_: (True, head))
    client.get_pull_request_routing_metadata_strict.return_value = PullRequestRoutingMetadata(external.ORIGIN, repo, 42, "open", data["body"], repo, request.head_ref, head, "author")
    monkeypatch.setattr(worker, "resolve_reviewer_app_identity", lambda _: SimpleNamespace(login=targets[0].root_author_login, matches_login=lambda login: login == targets[0].root_author_login))
    ci = authoritative_ci_status(ids=[50689531935])(repo, data)
    ci.observation = replace(ci.observation, subject=replace(ci.observation.subject, api_origin=external.ORIGIN), facts=(WorkflowObservation(WorkflowExecutionIdentity("9", "50689531935", 1), CIConclusion.SUCCESS),))
    monkeypatch.setattr(external, "_check_github_actions_status", lambda *_: ci)
    spec = external.ExternalCorrection(repo, 42, authority.generation_id, identities[0].split(":")[-1], head, "operator-1", 50689531935)
    return SimpleNamespace(
        directory=directory,
        head=head,
        identities=identities,
        request=request,
        repo=repo,
        ledger=ledger,
        authority=authority,
        store=store,
        jobs=jobs,
        ns=ns,
        client=client,
        data=data,
        ci=ci,
        spec=spec,
    )


def command(spec, apply=False):
    args = ["pr-repair", "bind-external", "--repo", spec.repository, "--pr", str(spec.pr), "--generation", spec.generation, "--blocker", spec.blocker, "--expected-head", spec.expected_head, "--request-id", spec.request_id, "--run-id", str(spec.run_id)]
    return CliRunner().invoke(main, args + (["--apply"] if apply else []), env={"GITHUB_TOKEN": "test"})


def test_cli_and_pending_worker(failed, monkeypatch, tmp_path, _use_real_commands):
    f = failed
    spec = f.spec
    before = f.store.get(f.request)
    monkeypatch.setattr(worker, "_get_claimed_review_thread_state", lambda *a, **kw: worker.ClaimedReviewThreadGateState())
    monkeypatch.setattr(worker, "get_linked_issues_context", lambda *_: "original contract")
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: SimpleNamespace(backend_manager=MagicMock()))
    invoke = MagicMock(return_value=json.dumps({"thread_dispositions": [_disposition("target-1", "STILL_VALID")]}))
    monkeypatch.setattr("auto_coder.local_review_validation.run_llm_prompt", invoke)
    publish = MagicMock(return_value=SimpleNamespace(success=True))
    monkeypatch.setattr(worker, "publish_adversarial_review", publish)
    actions = []

    def process():
        worker._verify_pending_local_correction(f.client, f.repo, f.data, AutomationConfig(), actions, None)

    process()
    assert "completed correction has no retained result commit" in str(actions)
    invoke.assert_not_called()
    with sqlite3.connect(f.ledger.database_path) as allowance, sqlite3.connect(external.default_canonical_pr_blocker_db_path()) as canonical:
        versions = [db.execute("PRAGMA data_version").fetchone() for db in (allowance, canonical)]
        result = command(spec)
        assert [db.execute("PRAGMA data_version").fetchone() for db in (allowance, canonical)] == versions
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "preview"
    assert json.loads(result.stdout)["evidence"]["incarnation"] == before.incarnation
    assert f.store.external_evidence(replace(f.request, head_sha=f.head), before, spec.generation) is None
    for status in ("bound", "already-bound"):
        result = command(spec, True)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["status"] == status
    assert f.store.get(f.request) == before
    assert f.ledger.get_snapshot(*f.ns).epoch == f.authority.epoch
    # The service checkout has never seen the separately published child.
    from tests.test_local_review_repair import _git

    _git(f.directory, "update-ref", "refs/pull/42/head", f.head)
    fresh = tmp_path / "fresh-worker"
    fresh.mkdir()
    _git(fresh, "init")
    origin = "https://github.com/owner/repo.git"
    _git(fresh, "remote", "add", "origin", origin)
    _git(fresh, "config", f"url.{f.directory.as_uri()}.insteadOf", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("AUTO_CODER_WORKSPACE_ROOT", str(fresh))
    monkeypatch.chdir(tmp_path)
    assert _git(fresh, "cat-file", "--batch-all-objects", "--batch-check") == ""
    from auto_coder.execution_trace import TraceCollector, get_trace_collector
    from tests.test_dashboard_observability import _mounted_detail

    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    config = AutomationConfig()
    config.ENABLE_ADVERSARIAL_VALIDATION = True
    config.AUTO_MERGE = True
    with (
        patch.object(worker, "check_github_actions_and_exit_if_in_progress", return_value=True),
        patch.object(worker, "_get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch.object(worker, "_check_github_actions_status", return_value=f.ci),
        patch.object(worker, "run_adversarial_validation") as broad,
        patch.object(worker, "_merge_pr") as merge,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as repair,
        collector.start_execution(f.repo, "pr", 42, origin="worker"),
    ):
        actions = worker._handle_pr_merge(f.client, f.repo, f.data, config, {})
    broad.assert_not_called()
    repair.assert_not_called()
    merge.assert_not_called()
    with patch("auto_coder.dashboard.ui") as ui:
        _mounted_detail(ui, "pr", 42)
    assert any("operator-1" in str(call) and "local-validation-scoped" in str(call) for call in ui.table.call_args_list), actions
    assert _git(fresh, "cat-file", "-t", f.head) == "commit"
    assert invoke.call_count == 1, actions
    assert invoke.call_args.kwargs["is_noedit"] is True
    assert "Original counterexample 1" in invoke.call_args.args[0] and "Original counterexample 2" not in invoke.call_args.args[0]
    assert publish.call_count == 2
    assert f.ledger.get_snapshot(*f.ns).get_blocker_allowance(f.identities[0]).failed_count == 1
    path = f.store.path.with_name("local_review_verifications.sqlite3")
    assert LocalRepairVerificationStore(path).get(spec.generation, f.head).attempt == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT attempt,published FROM verification_history").fetchall() == [(0, 1)]


def test_concurrent_binding(failed):
    f = failed
    with ThreadPoolExecutor(2) as pool:
        statuses = list(pool.map(lambda _: external.bind_external(f.client, f.spec, True)[0], range(2)))
    assert sorted(statuses) == ["already-bound", "bound"]
    with pytest.raises(ValueError, match="Conflicting"):
        external.bind_external(f.client, replace(f.spec, request_id="different"), True)


@pytest.mark.parametrize("failure", ["head", "race", "fork", "closed", "branch", "generation", "blocker", "repo", "origin", "tip", "parent", "ci", "run", "thread", "owner", "active", "indeterminate", "job"])
def test_refuses_unproven_or_changed_authority(failed, monkeypatch, failure):
    f = failed
    spec = f.spec
    if failure == "head":
        spec = replace(spec, expected_head=f.request.head_sha)
    elif failure == "race":
        f.client.get_pull_request_metadata_strict.side_effect = [f.data, {**f.data, "state": "closed"}]
    elif failure == "fork":
        f.data["head"]["repo"]["full_name"] = "another/repo"
    elif failure == "closed":
        f.data["state"] = "closed"
    elif failure == "branch":
        f.data["head"]["ref"] = "other"
    elif failure == "generation":
        spec = replace(spec, generation="gen_other")
    elif failure == "blocker":
        spec = replace(spec, blocker="0" * 64)
    elif failure == "repo":
        spec = replace(spec, repository="owner/other")
    elif failure == "origin":
        monkeypatch.setattr(external, "get_origin_push_url", lambda _: "https://github.com/other/repo.git")
    elif failure == "tip":
        monkeypatch.setattr(external, "_remote_head", lambda *_: (True, f.request.head_sha))
    elif failure == "parent":
        monkeypatch.setattr(external.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=f.head + " " + f.request.head_sha + " " + "f" * 40))
    elif failure == "ci":
        f.ci.observation = None
    elif failure == "run":
        spec = replace(spec, run_id=234)
    elif failure == "thread":
        f.client.get_pr_review_threads_strict.return_value = []
    elif failure == "owner":
        with sqlite3.connect(f.jobs.path) as db:
            db.execute("UPDATE local_jobs SET owner_generation='other'")
    elif failure == "job":
        with sqlite3.connect(f.jobs.path) as db:
            db.execute("UPDATE local_jobs SET state='paused'")
    else:
        other = replace(f.request, head_sha=f.head)
        claim = f.store.admit(other)
        assert claim.admitted
        if failure == "indeterminate":
            assert f.store.transition(other, claim, "indeterminate")
    result = command(spec, True)
    expected = {
        "head": "Expected open same-repository PR",
        "race": "Expected open same-repository PR",
        "fork": "Expected open same-repository PR",
        "closed": "Expected open same-repository PR",
        "branch": "Expected open same-repository PR",
        "generation": "Expected one exact unsettled",
        "blocker": "Expected one exact unsettled",
        "repo": "Required retained state is missing",
        "origin": "Unexpected origin",
        "tip": "Expected origin branch tip",
        "parent": "Expected origin branch tip",
        "ci": "Current exact-head CI",
        "run": "Missing successful workflow",
        "thread": "Original unresolved thread",
        "owner": "Missing retained correction",
        "job": "Another correction is active",
        "active": "Another correction is active",
        "indeterminate": "Another correction is active",
    }
    assert result.exit_code == 1 and expected[failure] in result.output, result.output
    assert f.store.external_evidence(replace(f.request, head_sha=f.head), f.store.get(f.request), spec.generation) is None
    assert f.ledger.get_snapshot(*f.ns).epoch == f.authority.epoch


@pytest.mark.parametrize("state", ["executing", "unconfirmed", "different"])
def test_cannot_replace_other_verifications(failed, state):
    f = failed
    path = f.store.path.with_name("local_review_verifications.sqlite3")
    verification = LocalRepairVerificationStore(path)
    key = (f.spec.generation, f.head)
    assert verification.claim(*key)
    if state != "executing":
        from auto_coder.adversarial_validator import AdversarialValidationResult, UnverifiedLocalRepair

        result = AdversarialValidationResult(result="INCONCLUSIVE", unverified_local_repairs=[UnverifiedLocalRepair(f.identities[0], reason="model failed")])
        verification.complete(*key, result)
        if state == "different":
            assert verification.mark_published(*key, verification.get(*key).response)
    before = verification.get(*key)
    result = command(f.spec, True)
    assert result.exit_code == 1 and "not a confirmed missing-result report" in result.output
    assert verification.get(*key) == before


@pytest.mark.parametrize("change", ["head", "run", "active", "root"])
def test_worker_revalidates_before_using_bound_evidence(failed, change, monkeypatch):
    monkeypatch.setattr(worker, "isolated_pr_head_worktree", lambda *_: nullcontext(failed.directory))
    f = failed
    assert command(f.spec, True).exit_code == 0
    if change == "head":
        f.data["head"]["sha"] = "f" * 40
        f.client.get_pull_request_head_sha_strict.return_value = "f" * 40
    elif change == "run":
        f.ci.success = False
    elif change == "active":
        assert f.store.admit(replace(f.request, head_sha=f.head)).admitted
    else:
        f.client.get_pr_review_threads_strict.return_value = []
    with patch("auto_coder.local_review_validation.run_llm_prompt") as invoke, patch.object(worker, "publish_adversarial_review") as publish:
        actions = []
        worker._verify_pending_local_correction(f.client, f.repo, f.data, AutomationConfig(), actions, None)
        assert "Local repair verification failed" in str(actions)
    invoke.assert_not_called()
    publish.assert_not_called()
    assert f.ledger.get_snapshot(*f.ns).epoch == f.authority.epoch


def test_external_reviewer_failure_never_replays_model_or_grants_approval(failed, monkeypatch):
    f = failed
    assert command(f.spec, True).exit_code == 0
    monkeypatch.setattr(worker, "_get_claimed_review_thread_state", lambda *a, **kw: worker.ClaimedReviewThreadGateState())
    monkeypatch.setattr(worker, "isolated_pr_head_worktree", lambda *_: nullcontext(f.directory))
    monkeypatch.setattr(worker, "get_linked_issues_context", lambda *_: "original contract")
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: SimpleNamespace(backend_manager=MagicMock()))
    with (
        patch("auto_coder.local_review_validation.run_llm_prompt", side_effect=RuntimeError("reviewer interrupted")) as invoke,
        patch.object(worker, "publish_adversarial_review", return_value=SimpleNamespace(success=True)) as publish,
        patch.object(worker, "resolve_addressed_review_threads") as close,
    ):
        for _ in range(2):
            actions = []
            worker._verify_pending_local_correction(f.client, f.repo, f.data, AutomationConfig(), actions, None)
            assert "reviewer interrupted" in str(actions)
        invoke.assert_called_once()
        publish.assert_called_once()
        close.assert_not_called()
    assert f.ledger.get_snapshot(*f.ns).epoch == f.authority.epoch


@pytest.mark.parametrize("change", ["plain", "swapped", "wrong_generation", "wrong_incarnation", "prefix", "suffix", "leading_zero", "upstream_only"])
def test_owner_requires_exact_workspace_token(failed, change):
    f = failed
    incarnation = f.store.get(f.request).incarnation
    generation = f.spec.generation
    token = f"{incarnation}:{generation}"
    bad = {
        "plain": str(incarnation),
        "swapped": f"{generation}:{incarnation}",
        "wrong_generation": f"{incarnation}:gen_other",
        "wrong_incarnation": f"{incarnation+1}:{generation}",
        "prefix": "bad:" + token,
        "suffix": token + ":bad",
        "leading_zero": "0" + token,
        "upstream_only": token + ":bad",
    }[change]
    with sqlite3.connect(f.jobs.path) as db:
        assert db.execute("SELECT owner_incarnation,upstream_incarnation FROM local_jobs").fetchall() == [(token, token)]
        db.execute("UPDATE local_jobs SET owner_incarnation=?, upstream_incarnation=?", (token if change == "upstream_only" else bad, token if change == "plain" else bad))
    result = command(f.spec, True)
    assert result.exit_code == 1 and "Correction owner or settled result mismatch" in result.output
    f.client.get_pull_request_metadata_strict.assert_not_called()


@pytest.mark.parametrize("ledger", ["allowance", "canonical"])
def test_preview_rejects_incomplete_schema_without_repair(failed, ledger):
    path = failed.ledger.database_path if ledger == "allowance" else external.default_canonical_pr_blocker_db_path()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE operation_journal")
        db.commit()
        before = db.execute("PRAGMA data_version").fetchone()
        result = command(failed.spec)
        assert db.execute("PRAGMA data_version").fetchone() == before
        assert db.execute("SELECT name FROM sqlite_master WHERE name='operation_journal'").fetchall() == []
        assert result.exit_code == 1


@pytest.mark.parametrize("case", ["ordinary", "external", "readback", "base", "attempt", "pending", "policy", "ordinary_policy"])
def test_scoped_writer_final_authority(failed, monkeypatch, case):
    """Keep the App writer, history reconciliation and both effect checks real."""
    from auto_coder import github_app_reviewer as app

    f = failed
    bound = not case.startswith("ordinary")
    f.data["base"]["sha"] = "b" * 40
    if bound:
        applied = command(f.spec, True)
        assert applied.exit_code == 0, applied.output
    monkeypatch.setattr(worker, "_get_claimed_review_thread_state", lambda *a, **kw: worker.ClaimedReviewThreadGateState())
    monkeypatch.setattr(worker, "isolated_pr_head_worktree", lambda *_: nullcontext(f.directory))
    monkeypatch.setattr(worker, "get_linked_issues_context", lambda *_: "original contract")
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: SimpleNamespace(backend_manager=MagicMock()))
    invoke = MagicMock(return_value=json.dumps({"thread_dispositions": [_disposition("target-1", "ADDRESSED")]}))
    monkeypatch.setattr("auto_coder.local_review_validation.run_llm_prompt", invoke)
    monkeypatch.setattr(app, "load_reviewer_app_config", lambda **kw: app.ReviewerAppConfig(app_id="7"))
    monkeypatch.setattr(app.GitHubAppReviewer, "_installation_token", lambda *_: "fixture")
    monkeypatch.setattr(app.GitHubAppReviewer, "get_identity", lambda _: app.ReviewerAppIdentity("auto-coder-reviewer[bot]", 7))
    calls = []
    posts = []
    pr = "/repos/owner/repo/pulls/42"

    def request(self, method, path, token, json=None):
        calls.append((method, path))
        if method == "GET" and path == pr:
            return SimpleNamespace(json=lambda: f.data)
        if method == "GET" and path == pr + "/comments?per_page=100&page=1":
            if case == "base":
                f.data["base"]["sha"] = "c" * 40
            return SimpleNamespace(json=lambda: [])
        if method == "POST" and path == pr + "/reviews":
            posts.append(json)
            if case == "readback":
                raise RuntimeError("response lost after submission")
            return SimpleNamespace(json=lambda: {"id": 12})
        pytest.fail(f"Unexpected reviewer request {method} {path}")

    monkeypatch.setattr(app.GitHubAppReviewer, "_request", request)
    original = f.ci.observation
    checks = []

    def policy(*args):
        checks.append(args)
        if len(checks) == 2:
            if case in {"attempt", "pending"}:
                run = original.facts[0]
                f.ci.observation = replace(original, facts=(replace(run, execution=replace(run.execution, attempt=2)),))
            if case.endswith("policy"):
                return "automation paused"
        return ""

    monkeypatch.setattr(worker, "_pr_automation_new_effect_refusal", policy)
    store = LocalRepairVerificationStore(f.store.path.with_name("local_review_verifications.sqlite3"))
    actions = []

    def process():
        worker._verify_pending_local_correction(f.client, f.repo, f.data, AutomationConfig(), actions, None)
        return store.get(f.spec.generation, f.head)

    if case == "pending":
        assert store.claim(f.spec.generation, f.head)
    with patch.object(worker, "resolve_addressed_review_threads") as closure:
        checkpoint = process()
        assert calls[:2] == [("GET", pr), ("GET", pr + "/comments?per_page=100&page=1")], actions
        assert len(checks) == (1 if case == "base" else 2), actions
        if case == "pending":
            assert checkpoint.phase == "executing" and not checkpoint.diagnostic_published
        else:
            assert checkpoint.phase == "completed" and checkpoint.publication_started
        if case == "readback":
            assert not checkpoint.published and len(posts) == 1
            assert f.ledger.get_snapshot(*f.ns).epoch == f.authority.epoch
            f.client.get_pr_reviews_strict.return_value = [{**posts[0], "user": {"login": "auto-coder-reviewer[bot]"}}]
            assert process() == replace(checkpoint, published=True)
            assert len(posts) == 1 and len(checks) == 2
            assert f.ledger.get_snapshot(*f.ns).get_outstanding_generation() is None
        elif case in {"ordinary", "external"}:
            assert checkpoint.published and len(posts) == 1, actions
            assert (posts[0]["event"], posts[0]["commit_id"]) == ("COMMENT", f.head)
            assert "local-repair-validation" in posts[0]["body"]
            assert (f.ledger.get_snapshot(*f.ns).get_outstanding_generation() is None) == bound
        else:
            assert posts == []
            assert not checkpoint.published
            assert f.ledger.get_snapshot(*f.ns).epoch == f.authority.epoch
            f.data["base"]["sha"] = "b" * 40
            f.ci.observation = original
            assert process() == checkpoint
            assert len(calls) == 2
            assert f.ledger.get_snapshot(*f.ns).epoch == f.authority.epoch
        closure.assert_not_called()
    assert invoke.call_count == int(bound and case != "pending")
