"""Offline synchronous publication, ordinary correction and provider transport."""

import copy
import hashlib
import json
import os
import shutil
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from auto_coder import pr_processor
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.codex_exec_cloud_push import _origin as canonical_cloud_origin
from auto_coder.execution_trace import EventKind
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_execution_boundary import get_current_local_execution_boundary
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobStore
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_review_repair import LocalReviewRepairStore, local_review_repair_db_path
from auto_coder.muse_background_observation import bind_muse_job_observation
from auto_coder.pr_correction_job import PRCorrectionJobAdapter
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
from auto_coder.pr_processor import _check_github_actions_status
from auto_coder.pr_repair_dispatch import RepairKind
from auto_coder.utils import CommandExecutor
from auto_coder.worktree_utils import isolated_local_llm_worktree
from tests import test_codex_exec_cloud_client as cloud
from tests import test_recovered_synchronous_review_correction as support
from tests.test_cloud_issue_followup import NativeHistory
from tests.test_codex_exec_cloud_client import DONE, START, THREAD, THREAD_ID, _message, _result
from tests.test_codex_exec_cloud_push import _assert_bootstrap, _route_fixture_git_transfers
from tests.test_issue_job_finalizer import _completed_job, _finalizer, _pr_snapshot
from tests.test_issue_job_workspace import git
from tests.test_issue_publication_recovery_ingress import IngressNative, compare_native
from tests.test_local_pr_repair_job import snapshot

native_target_test_script = support.native_target_test_script
pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep", "repair_controller_identity")


client = cloud.client


@pytest.fixture
def published(tmp_path, monkeypatch, client, request):
    resumed = getattr(request, "param", False)
    incident = resumed == "outliner"
    operator_incident = resumed == "outliner-6282-followup"
    failed_ci_incident = resumed == "outliner-6282" or operator_incident
    if incident or failed_ci_incident:
        resumed = False
    queued = resumed == "queued"
    if queued:
        resumed = False
    adapter = None
    thread_id = "6b2d2fee-bba0-83ee-a49f-30f880f8b09f" if operator_incident else THREAD_ID
    history = NativeHistory(monkeypatch, thread_id)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    def implement(store, job, workspace, prompt):
        remote = tmp_path / "publication.git"
        scratch = tmp_path / "implementation"
        git(tmp_path, "clone", "--branch", "main", str(remote), str(scratch))
        (scratch / "value.txt").write_text("implemented\n")
        git(scratch, "add", "value.txt")
        staged = git(scratch, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", git(scratch, "write-tree"), "-p", job.source_commit, "-m", "fixture implementation")
        git(remote, "fetch", str(scratch), staged)

        def send(argv, **kwargs):
            if resumed:
                assert argv[-3:] == ["resume", THREAD_ID, "-"]
            else:
                assert "--env" in argv and "resume" not in argv
            payload = kwargs["stdin_text"]
            ref = payload.split("Reserved new ref: ")[1].splitlines()[0]
            git(remote, "update-ref", ref, staged, "0" * 40)
            reply = f"PUSHED_COMMIT: {staged}\nACTION_SUMMARY: implemented exact result"
            if resumed:
                reply += f" [local checks passed | hosted pending: {job.cloud_hosted_check}]"
                history("followup", payload, reply, "completed")
            else:
                history("first", payload, reply)
            output = _result(dict(THREAD, thread_id=thread_id), START, _message(reply), DONE)
            kwargs["stdout_observer"](output.stdout.encode())
            return output

        monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(remote))
        with isolated_local_llm_worktree(workspace), bind_muse_job_observation(store, job, job.runner_owner, authorize_entry=adapter.authorize_provider_entry if adapter else None), monkeypatch.context() as transport:
            transport.setattr(CommandExecutor, "run_command", staticmethod(send))
            return client._run_llm_cli(prompt)

    if resumed:
        from auto_coder.issue_job_workspace import IssueJobSource, IssueJobWorkspaceProducer
        from tests.test_codex_exec_cloud_push import _admit_followup

        root, _ = support.finalizer_support.repository(tmp_path)
        (root / "baseline.txt").write_text("baseline\n")
        git(root, "add", "baseline.txt")
        git(root, "commit", "-m", "fixture baseline")
        remote = tmp_path / "publication.git"
        git(tmp_path, "clone", "--bare", str(root), str(remote))
        git(root, "remote", "set-url", "origin", str(remote))
        monkeypatch.chdir(root)
        monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_: 0)
        monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(remote))
        monkeypatch.setattr("auto_coder.cloud_issue_followup._origin", lambda *_: str(remote))
        previous = LocalJobStore(tmp_path / "jobs.sqlite3")
        slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json", tmp_path / "retired.json")
        claim, old, adapter = _admit_followup(client, previous, slots, root, tmp_path, history, include_ui=resumed == "ui")
        assert previous.mark_provider_entered(claim)

        def invoke(workspace, prompt):
            git(workspace, "config", "user.name", "Fixture")
            git(workspace, "config", "user.email", "test@example.org")
            return implement(previous, previous.get(claim.record.job_id), workspace, prompt)

        checkpoint = IssueJobWorkspaceProducer(previous, tmp_path / "jobs", slots).execute(claim, IssueJobSource("owner/repo", root, "main", "issue-42"), invoke)
        assert previous.get(old.job_id) == old
    else:
        root, remote, previous, slots, checkpoint = _completed_job(tmp_path, number=6239 if failed_ci_incident else 6221 if incident else 41, work_branch="issue-6239-attempt-0" if failed_ci_incident else "", backend_name="hosted", provider=implement)
    store = LocalJobStore()
    with previous._connect() as old, store._connect() as new:
        old.backup(new)
    current = ImplementationSlotRepository("owner/repo", 1)
    current.storage_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(slots.storage_path, current.storage_path)
    created = []

    def create(job, summary):
        pr = _pr_snapshot(6282 if failed_ci_incident else 6270 if incident else 91, job.work_branch, job.target_number)
        pr["head"]["sha"] = git(remote, "rev-parse", job.work_branch)
        if not failed_ci_incident:
            pr["body"] += "\n<!-- auto-coder:local-llm -->"
        pr.update(state="open", user={"login": "fixture", "id": 100, "type": "User"}, author="fixture")
        created.append(pr)

    finalizer = _finalizer(store, current, lambda *_: created[0] if created else None, create)
    result = finalizer.finalize(checkpoint.job_id)
    assert result.disposition == "published", result
    assert len(created) == 1
    source = store.get(checkpoint.job_id)
    native = IngressNative(finalizer._github, created[0])
    native.expected_branch = source.work_branch
    native.pr["base"]["repo"]["id"] = 1
    native.workspace = remote
    native.comparison_error = False
    native.repos.compare_commits = lambda _o, _r, basehead: compare_native(native, basehead)
    native.find_pr_by_head_branch_strict = lambda *_: native.pr
    case = SimpleNamespace(record=source, checkpoint=checkpoint, remote=remote, request=SimpleNamespace(expected_parent=source.source_commit))
    fixture = SimpleNamespace(case=case, native=native, store=LocalJobStore(), root=root, calls=[])
    support.configure_ordinary_fixture(fixture, monkeypatch)
    fixture.history = history
    fixture.queued = queued
    return fixture


def ci_authority(fixture):
    if hasattr(fixture, "diagnostic_authority"):
        return fixture.diagnostic_authority
    pr = fixture.native.pr
    head = pr["head"]["sha"]
    observation = snapshot()
    authority = CIRepairAuthority(True, "failure", head, replace(observation, subject=replace(observation.subject, pr_number=91, head_sha=head)))
    return authority


def offer_ci(fixture, monkeypatch, *, ordinary=False):
    pr = fixture.native.pr
    authority = ci_authority(fixture)
    monkeypatch.setattr(pr_processor, "_get_github_actions_logs", lambda *_a, **_k: pytest.fail("Cloud CI diagnostics must not search legacy logs"))
    monkeypatch.setattr(pr_processor, "check_pr_repair_exhaustion", lambda *_a, **_k: None)
    with pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(fixture.store, getattr(fixture, "execution", "execution-91"))):
        if ordinary:
            monkeypatch.setattr(pr_processor, "current_ci_failure_authority", lambda *_a, **_k: nullcontext(authority))
            monkeypatch.setattr(pr_processor, "_check_github_actions_status", support.authoritative_ci_status(success=False, ids=[1]))

            def detail(*_a, **_k):
                if hasattr(fixture, "advance"):
                    fixture.advance()
                    del fixture.advance
                return SimpleNamespace(failed_checks=[{"name": "fixture"}])

            monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", detail)
            if getattr(fixture, "upgraded", False):
                return upgraded_observation(fixture)
            return support.ordinary(fixture, local_repair_context=pr_processor.LocalPRRepairContext(fixture.store, getattr(fixture, "execution", "execution-91")))
        return pr_processor._offer_selected_local_pr_repair("owner/repo", pr, RepairKind.CI_FAILURE, fixture.native, ci_authority=authority, failed_checks=({"name": "fixture"},))


def run_job(fixture, job):
    store = LocalJobStore()
    adapters = build_pr_local_job_adapters(fixture.native, fixture.config, store, repository_path=fixture.root)
    runner = LocalJobRunner(store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters=adapters, job_ids=frozenset({job.job_id}))
    try:
        return runner.poll()
    finally:
        runner.close(wait=True)


def legacy_ci(fixture, monkeypatch):
    """Persist the old ordinary offer before same-thread routing was available."""
    from auto_coder.implementation_slots import ImplementationOwner

    repo = "owner/repo"
    owner = ImplementationOwner("issue", fixture.case.record.target_number)
    slots = ImplementationSlotRepository(repo, 1)
    fixture.native.pr.update(merged=False, merged_at=None)
    fixture.native.get_issue = lambda repo, number: {"number": number, "state": "open"}
    execution = slots.start_execution(owner, implementation_pr=91)
    assert execution
    fixture.execution = execution
    with monkeypatch.context() as before:
        before.setattr(pr_processor, "_selected_local_backend_name", lambda *_: "hosted")
        before.setattr(pr_processor, "_select_recovered_review_repair_route", lambda *_a, **_k: pr_processor.ReviewRepairRouteDecision(pr_processor.ReviewRepairRouteDisposition.CLOUD, "legacy"))
        result = offer_ci(fixture, before, ordinary=True)
        assert any("Durably admitted" in action for action in result.actions_taken), result.actions_taken
    (old,) = LocalJobStore().discover_unsettled()
    assert "recovered_origin" not in json.loads(old.invocation_input)
    assert old.implementation_execution_id == execution and not old.provider_entered
    return old, owner


def upgraded_observation(fixture):
    from unittest.mock import patch

    from auto_coder.automation_engine import AutomationEngine, Candidate
    from tests.test_local_pr_repair_engine_entry import _production_scope

    engine = AutomationEngine(fixture.native, fixture.config)
    engine.local_job_store = LocalJobStore()
    collector = support.get_trace_collector()
    collector.clear()
    with _production_scope(engine), patch.object(pr_processor, "LabelManager") as labels:
        labels.return_value.__enter__.return_value = True
        engine._check_and_handle_closed_branch = lambda *_: True
        candidate = Candidate("pr", dict(fixture.native.pr), 0)
        if getattr(fixture, "watch", False):
            import threading

            from auto_coder.entity_invalidation import EntityIdentity
            from auto_coder.util.gh_cache import GitHubClient

            queue = engine.invalidations
            identity = EntityIdentity("owner/repo", "pr", 91)
            if not queue.pending_count("owner/repo"):
                assert queue.invalidate(identity)
            claim = queue.claim("owner/repo")
            assert claim and claim.identity == identity and queue.begin_processing(claim)
            fixture.native.get_pr_details = GitHubClient.get_pr_details.__get__(fixture.native)
            candidate = engine._create_candidate_from_single("owner/repo", "pr", 91, propagate_errors=True)
            assert candidate
            candidate.invalidation_generation = claim.generation
            assert queue.ensure_ci_watch("owner/repo", 91, fixture.native.pr["head"]["sha"], now=0)
            with patch("auto_coder.entity_invalidation.time") as clock:
                clock.time.return_value = fixture.tick
                assert engine._promote_ci_watches("owner/repo", threading.Event()) == 0
                assert queue.claim("owner/repo") is None
        result = engine._process_single_candidate_unified("owner/repo", candidate, fixture.config, origin="worker")
        if getattr(fixture, "watch", False):
            assert not queue.complete(claim)
            assert queue.promote_due_ci_watches("owner/repo", now=fixture.tick) == 1
            fixture.tick += 300
        fixture.events = collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=91).events
        return result


def stage_correction(fixture, head):
    source = fixture.case.record
    remote = fixture.case.remote
    scratch = fixture.root
    git(scratch, "fetch", "origin", source.work_branch)
    if fixture.queued:
        git(scratch, "fetch", str(remote), head)
    git(scratch, "read-tree", head)
    (scratch / "value.txt").write_text("corrected fixture value\n")
    git(scratch, "add", "value.txt")
    staged = git(scratch, "commit-tree", git(scratch, "write-tree"), "-p", head, "-m", "fixture delivery")
    git(fixture.case.remote, "fetch", str(scratch), staged)
    return staged


def disconnect(observer):
    output = replace(_result(THREAD, START), success=False, returncode=1, stderr="app-server stream disconnected: Cloud stream ended. Reopen the conversation to reconnect.")
    observer.settled_disconnect = observer.allow_recovery
    return output


@pytest.mark.parametrize(
    "published,kind",
    [(False, kind) for kind in ("upgrade", "upgrade_watch", "upgrade_counters", "upgrade_restart", "review", "ci", "no_change", "stale_ci", "ci_unavailable", "ci_advance", "ci_busy", "ci_conflict", "ci_lost_owner", "published_review", "unknown", "mismatch", "stale", "busy", "unavailable")]
    + [(True, kind) for kind in ("ci", "review", "unknown", "busy", "wrong_request", "missing_check", "wrong_answer", "wrong_refusal")]
    + [("ui", "review"), ("queued", "ci"), (False, "disconnected_ci"), (False, "disconnected_ci_lost_owner")]
    + [(True, kind) for kind in ("review_no_edit_verified", "review_no_edit_unverified", "review_no_edit_wrong_base", "review_no_edit_staged", "review_same_summary_with_edit", "review_refusal_with_stage")]
    + [(False, "ci_exact_no_change")]
    + [("queued", "diagnostics-available"), (False, "diagnostics-dns"), (False, "diagnostics-wrong-attempt"), (False, "diagnostics-projection")],
    indirect=["published"],
)
def test_original_thread(published, monkeypatch, kind):
    fixture = published
    replay = None
    if kind.startswith("diagnostics-"):
        from auto_coder.ci_repair_authority import current_ci_failure_authority
        from tests.test_opensandbox_ci_diagnostics import outliner_6338_replay, projection_replay

        diagnostic_case = kind.removeprefix("diagnostics-")
        pr = fixture.native.pr
        coordinates = dict(repository="owner/repo", pr_number=91, head=pr["head"]["sha"])
        replay = projection_replay(**coordinates) if diagnostic_case == "projection" else outliner_6338_replay(diagnostic_case, **coordinates)
        with current_ci_failure_authority(replay, "owner/repo", 91, replay.head) as authority:
            assert authority.allowed
            fixture.diagnostic_authority = authority
        api_for = fixture.native.api_for
        fixture.native.api_for = lambda *args, **kwargs: replay if {"actions", "checks"} <= kwargs.get("required_permissions", {}).keys() else api_for(*args, **kwargs)
        fixture.native.authority_key_for = replay.authority_key_for
        kind = "ci"
    lost_after_send = kind == "disconnected_ci_lost_owner"
    disconnected = kind == "disconnected_ci" or lost_after_send
    if disconnected:
        kind = "ci"
    source = fixture.case.record
    head = fixture.native.pr["head"]["sha"]
    tested = head
    cloud_ci = kind in ("upgrade", "upgrade_watch", "upgrade_counters", "upgrade_restart", "ci", "no_change", "ci_exact_no_change", "stale_ci", "ci_unavailable", "ci_advance", "ci_busy", "ci_conflict", "ci_lost_owner")
    stale_publication = kind in ("stale_ci", "ci_unavailable")
    if fixture.queued or kind == "no_change":
        # Prepare B before moving the branch at the selected handoff boundary.
        remote = fixture.case.remote
        head = git(remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit-tree", git(remote, "rev-parse", tested + "^{tree}"), "-p", tested, "-m", "newer PR head")
    original = CommandExecutor.run_command
    calls = fixture.calls
    answer = "NO_CHANGE" if kind in ("no_change", "ci_exact_no_change", "ci_advance") else "CANNOT_FIX"
    review_summary = "ACTION_SUMMARY: Declined the mandatory production-bundle test. No changes were needed."
    review_staging = kind in {"review_same_summary_with_edit", "review_refusal_with_stage", "review_no_edit_staged"}
    if review_staging:
        staged = stage_correction(fixture, head)
    if kind == "review_same_summary_with_edit":
        answer = f"PUSHED_COMMIT: {staged}\n{review_summary}"
    if kind in {"review_no_edit_verified", "review_no_edit_wrong_base", "review_no_edit_staged"}:
        reply_base = "a" * 40 if kind == "review_no_edit_wrong_base" else head
        answer = f"BASE_COMMIT: {reply_base}\n{review_summary}\n<<<PATCH>>>\n<<<END_PATCH>>>"
    if kind == "review_no_edit_unverified":
        answer = review_summary
    # A previous correction receipt for this PR cannot become its origin.
    with fixture.store._connect() as db:
        db.execute("INSERT INTO codex_cloud_starts VALUES (?,?,?,?,?,?,?,?,?,?,?)", ("prior", "other", "/prior", "prior-repair", "owner/repo", 91, "prior", "other", "", "55555555-5555-5555-5555-555555555555", "observed"))
    if stale_publication or kind in ("ci", "published_review"):
        staged = stage_correction(fixture, head)
        answer = f"PUSHED_COMMIT: {staged}\nACTION_SUMMARY: Corrected fixture output"

    history = fixture.history
    if kind == "wrong_request":
        with fixture.store._connect() as db:
            db.execute("UPDATE cloud_issue_sends SET request_sha256=?", ("a" * 64,))
    if kind == "missing_check":
        history.rows["followup"].pop(1)
    if kind == "wrong_answer":
        history.rows["followup"][-1] = history.rows["followup"][-1].replace(b"implemented exact result", b"implemented wrong result")
    if kind == "wrong_refusal":
        history.rows["original"][-1] = history.rows["original"][-1].replace(b"CANNOT_FIX", b"other text")
    if kind == "busy":
        history("other", "Unrelated turn", "Other answer")
    if kind == "unavailable":
        history.status = 2

    def lose_ci_owner():
        with fixture.store._connect() as db:
            assert db.execute("UPDATE local_job_effects SET evidence='accepted:92' WHERE name='pr_dispatch' AND job_id=?", (source.job_id,)).rowcount == 1

    def command(argv, *args, **kwargs):
        if argv[0] != "fixture-codex":
            return original(argv, *args, **kwargs)
        calls.append((argv, kwargs["stdin_text"]))
        if kind == "review_no_edit_verified":
            assert f"BASE_COMMIT: {head}\nACTION_SUMMARY: your explanation\n<<<PATCH>>>\n<<<END_PATCH>>>" in kwargs["stdin_text"]
            assert "Leave the reserved ref unused. Do not commit or push." in kwargs["stdin_text"]
        if (stale_publication or kind in ("ci", "published_review") or review_staging) and len(calls) == 1:
            ref = calls[-1][1].split("Reserved new ref: ")[1].splitlines()[0]
            git(fixture.case.remote, "update-ref", ref, staged, "0" * 40)
        reply = answer if len(calls) == 1 else "CANNOT_FIX"
        history("repair" if len(calls) == 1 else "review", kwargs["stdin_text"] if kind != "mismatch" else "different request", reply)
        output = _result(THREAD, START) if kind == "unknown" else _result(THREAD, START, _message(reply), DONE)
        if disconnected and len(calls) == 1:
            output = disconnect(kwargs["stdout_observer"])
            if lost_after_send:
                lose_ci_owner()
        kwargs["stdout_observer"](output.stdout.encode())
        boundary = get_current_local_execution_boundary()
        boundary.record_direct_process_completion(boundary.binding.invocation_id)
        boundary.record_violation_observation(boundary.binding.invocation_id)
        return output

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
    if kind == "no_change":

        def advance():
            git(remote, "update-ref", "refs/heads/" + source.work_branch, head, tested)
            fixture.native.pr["head"]["sha"] = head

        fixture.advance = advance
    if kind in ("upgrade", "upgrade_watch", "upgrade_counters", "upgrade_restart"):
        old, owner = legacy_ci(fixture, monkeypatch)
        fixture.upgraded = True
        if kind == "upgrade_watch":
            import time

            fixture.watch = True
            fixture.tick = time.time() + 300
        observations = []

        def current_failure(*args, **kwargs):
            # The first strict read has already completed. Only unrelated REST
            # fields change while the controller verifies the same failure.
            if kind == "upgrade_counters":
                fixture.native.pr.update(comments=7, review_comments=3, updated_at="2026-12-21T14:24:00Z")
                observations.append(fixture.native.pr["comments"])
            return nullcontext(ci_authority(fixture))

        monkeypatch.setattr("auto_coder.ci_repair_authority.current_ci_failure_authority", current_failure)
        if kind == "upgrade_restart":
            running = LocalJobStore().claim(old.job_id, "runner")
            assert running.acquired
            old = running.record
            with monkeypatch.context() as interrupted:

                def crash(*args):
                    raise RuntimeError("release acknowledgement interrupted")

                interrupted.setattr(LocalJobStore, "confirm_ci_release", crash)
                stopped = offer_ci(fixture, interrupted, ordinary=True)
                assert stopped.repair_result is None and not calls
                assert LocalJobStore().pending_ci_release("owner/repo", 91)["job_id"] == old.job_id
                assert not LocalJobStore().mark_provider_entered(running)
        result = offer_ci(fixture, monkeypatch, ordinary=True)
        if kind == "upgrade_counters":
            assert observations == [7]
        assert LocalJobStore().pending_ci_release("owner/repo", 91) is None
        assert result.repair_result and result.repair_result.local_handoff, (result.actions, result.error, result.target_reason)
        releases = [event.facts for event in fixture.events if (event.facts or {}).get("admission_status") == "superseded"]
        if kind == "upgrade_restart":
            assert releases == []
        else:
            assert len(releases) == 1 and releases[0]["job_id"] == old.job_id
            assert releases[0]["reason"] == "CI_ORIGIN_UPGRADED" and releases[0]["provider_started"] is False
            assert releases[0]["current_head"] == releases[0]["prior_head"] == head
            from unittest.mock import patch

            from tests.test_dashboard_observability import _mounted_detail

            with patch("auto_coder.dashboard.ui") as ui:
                _mounted_detail(ui, "pr", 91)
                rows = [row for call in ui.table.call_args_list for row in call.kwargs.get("rows", [])]
                assert any("CI_ORIGIN_UPGRADED" in row.get("facts", "") and old.job_id in row["facts"] for row in rows)
        retired = LocalJobStore().get(old.job_id)
        assert retired == replace(old, state=type(old.state).SETTLED)
        (replacement,) = LocalJobStore().discover_unsettled()
        with fixture.store._connect() as db:
            assert db.execute("SELECT successor_attempt FROM local_ci_route_upgrades WHERE job_id=?", (old.job_id,)).fetchone()[0] == replacement.upstream_attempt
            assert db.execute("SELECT COUNT(*) FROM local_ci_retirements WHERE job_id=? AND released_at IS NOT NULL", (old.job_id,)).fetchone()[0] == 1
        assert replacement.job_id != old.job_id and replacement.upstream_incarnation == old.upstream_incarnation
        assert ImplementationSlotRepository("owner/repo", 1).active_execution_ids(owner) == (replacement.implementation_execution_id,)
        offer_ci(fixture, monkeypatch, ordinary=True)
        assert LocalJobStore().discover_unsettled() == (replacement,)
    elif cloud_ci:
        with monkeypatch.context() as ci:
            result = offer_ci(fixture, ci, ordinary=True)
            assert any("Durably admitted" in action for action in result.actions_taken), result.actions_taken
            assert any(event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("backend") == "hosted" for event in fixture.events)
            if kind != "no_change":
                offer_ci(fixture, ci, ordinary=True)
        monkeypatch.setattr("auto_coder.ci_repair_authority.current_ci_failure_authority", lambda *_a, **_k: nullcontext(ci_authority(fixture)))
        monkeypatch.setattr(pr_processor, "_get_github_actions_logs", lambda *_a, **_k: pytest.fail("Cloud CI diagnostics must not search legacy logs"))
    else:
        result = support.ordinary(fixture)
        assert any("durable job" in action for action in result.actions_taken), result.actions_taken
        support.ordinary(fixture)
    (job,) = LocalJobStore().discover_unsettled()
    assert job.kind == (LocalJobKind.PR_CI_FAILURE if cloud_ci else LocalJobKind.PR_REVIEW_CORRECTION)
    if kind == "review":
        assert any(event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("route_disposition") == "RECOVERED_SYNCHRONOUS" for event in fixture.events)
    assert json.loads(job.invocation_input)["recovered_origin"] == f"cloud-publication:{THREAD_ID}:{source.job_id}"
    if fixture.queued:
        assert fixture.store.get_pr_repair_claim(job.job_id).head_sha == tested
        git(remote, "update-ref", "refs/heads/" + source.work_branch, head, tested)
        fixture.native.pr["head"]["sha"] = head
    if kind == "stale":
        fixture.native.pr["head"]["sha"] = "a" * 40
    if cloud_ci:
        # Only the original PR input is available. A second request would
        # encounter a newer HEAD or fail while the native claim is pending.
        read = fixture.native.get_pull_request_metadata_strict
        reads = []
        claiming = False
        if kind == "ci_unavailable":
            from auto_coder import cloud_followup_history

            read_history = cloud_followup_history.read_history

            def enter_claim(*args, **kwargs):
                nonlocal claiming
                claiming = True
                return read_history(*args, **kwargs)

            monkeypatch.setattr(cloud_followup_history, "read_history", enter_claim)

        def metadata(repository, number):
            reads.append((repository, number))
            result = read(repository, number)
            if claiming:
                raise RuntimeError("unexpected PR reconciliation")
            if kind == "stale_ci" or (kind != "ci_unavailable" and len(reads) > 1):
                result["head"]["sha"] = "a" * 40
            return result

        monkeypatch.setattr(fixture.native, "get_pull_request_metadata_strict", metadata)
        if kind == "ci_conflict":
            with fixture.store._connect() as db:
                assert db.execute("UPDATE codex_cloud_starts SET thread_id=? WHERE execution_id='prior'", (THREAD_ID,)).rowcount == 1
        if kind == "ci_lost_owner":
            lose_ci_owner()
        if kind == "ci_busy":
            history("other", "Unrelated turn", "Other answer")
        if kind == "ci_advance":
            from auto_coder import cloud_followup_history

            native_history = cloud_followup_history.read_history
            remote = fixture.case.remote
            advanced = git(remote, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", git(remote, "rev-parse", head + "^{tree}"), "-p", head, "-m", "concurrent advance")

            def advance_during_claim(*args, **kwargs):
                if not calls:
                    git(remote, "update-ref", "refs/heads/" + source.work_branch, advanced, head)
                return native_history(*args, **kwargs)

            monkeypatch.setattr(cloud_followup_history, "read_history", advance_during_claim)
    with monkeypatch.context() as execution:
        if cloud_ci and kind != "ci_unavailable":

            def unexpected_read(*args, **kwargs):
                reads.append(("unexpected reconciliation", 91))
                raise RuntimeError("CI route already admitted")

            for method in ("get_pull_request_routing_metadata_strict", "get_issue_publication_pr_strict", "get_pr_automation_history_strict"):
                execution.setattr(fixture.native, method, unexpected_read, raising=False)
            execution.setattr(pr_processor, "_select_recovered_review_repair_route", unexpected_read)
        run_job(fixture, job)
    if cloud_ci:
        monkeypatch.setattr(fixture.native, "get_pull_request_metadata_strict", read)
        if kind == "ci_unavailable":
            assert claiming and len(calls) == 1, reads
        assert reads == [("owner/repo", 91)]
    completed = fixture.store.get(job.job_id)
    if kind in ("stale", "ci_busy", "ci_conflict", "ci_lost_owner", "busy", "unavailable", "wrong_request", "missing_check", "wrong_answer", "wrong_refusal"):
        assert calls == []
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
        with fixture.store._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM codex_cloud_starts WHERE job_id=?", (job.job_id,)).fetchone()[0] == 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='cloud_pr_sends'").fetchone():
                assert db.execute("SELECT COUNT(*) FROM cloud_pr_sends WHERE job_id=?", (job.job_id,)).fetchone()[0] == 0
        return
    if kind in ("upgrade", "upgrade_watch", "upgrade_counters", "upgrade_restart"):
        assert run_job(fixture, job) == 0
        assert LocalJobStore().get(job.job_id) == completed
    assert len(calls) == 1, completed
    argv, prompt = calls[0]
    if fixture.queued:
        assert tested in prompt and completed.source_commit == head != tested
        assert fixture.store.get_pr_repair_claim(job.job_id).head_sha == head
    assert argv == ["fixture-codex", "exec", "--cloud", "--json", "resume", THREAD_ID, "-"]
    assert head in prompt and source.invocation_input not in prompt
    if cloud_ci:
        assert f"Tested SHA: {tested}" in prompt
        assert "https://github.com/owner/repo/pull/91" in prompt
        if replay is None:
            assert "https://github.com/owner/repo/" + ("runs/1" if kind == "no_change" else "actions/runs/202/attempts/1") in prompt
        else:
            expected_links = [f"https://github.com/owner/repo/actions/runs/{replay.run_id}/attempts/1", *(f"https://github.com/owner/repo/runs/{check}" for check in replay.check_data)]
            assert prompt.partition("Failed CI:\n")[2].split("\n\n", 1)[0].splitlines() == expected_links
        assert "NO_CHANGE" in prompt
    if kind in ("no_change", "ci_exact_no_change"):
        assert completed.source_commit == head
        assert (head == tested) is (kind == "ci_exact_no_change")
        assert completed.invocation_outcome.value == "no_change"
        publisher = build_pr_repair_finalizer(fixture.native, LocalJobStore(), lambda *_: pytest.fail("unexpected CI wake"))
        for _ in range(2):
            assert publisher.finalize(job.job_id).disposition.value == "no_change"
        artifact = fixture.store.get_execution_result_artifact(job.job_id, completed.execution_incarnation)
        manifest = json.loads(artifact.output)
        assert manifest["changed_files"] == []
        assert json.loads(manifest["observed_output"])["actions"][-1].startswith("NO_CHANGE:")
        assert fixture.store.get_effect_strict(job.job_id, completed.execution_incarnation, "commit") is None
        assert not fixture.store.repair_push_attempts("owner/repo", 91, 250)
        assert fixture.thread.comments[0].body == "Correct the retained value regression"
    if replay is not None and diagnostic_case == "projection":
        from tests.test_opensandbox_ci_diagnostics import assert_projected_failure_records

        assert_projected_failure_records(prompt)
        focus = prompt.partition("Failed test files reported by CI (focused local checks apply to these only):\n")[2]
        assert "- tests/test_sum.py\n" in focus
        assert "- tests/test_cart.py\n" in focus
        assert "- e2e/cart.spec.ts\n" in focus
    elif replay is not None:
        from tests.test_opensandbox_ci_diagnostics import KANBAN_TARGET, NEW_3B_TARGET, NEW_4_TARGET, TABLES_TARGET, assert_outliner_6338_evidence

        assert_outliner_6338_evidence(prompt, replay, diagnostic_case)
        focus = prompt.partition("Failed test files reported by CI (focused local checks apply to these only):\n")[2]
        for target in (TABLES_TARGET, NEW_3B_TARGET, NEW_4_TARGET):
            assert (f"- {target}\n" in focus) is (diagnostic_case != "dns")
        assert (f"- {KANBAN_TARGET}\n" in focus) is (diagnostic_case != "wrong-attempt")
    else:
        assert ('"jobs": []' if cloud_ci else "Correct the retained value regression") in prompt
    assert run_job(fixture, job) == 0
    assert len(calls) == 1
    if lost_after_send:
        with fixture.store._connect() as db:
            assert [row[0] for row in db.execute("SELECT native_turn FROM cloud_pr_sends")] == [None]
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
        return
    if stale_publication:
        fixture.native.pr["head"]["sha"] = "a" * 40
        publisher = build_pr_repair_finalizer(fixture.native, LocalJobStore(), lambda *_: pytest.fail("stale CI wake"))
        assert publisher.finalize(job.job_id).disposition.value == "stale"
        for effect in ("commit", "push", "ci_wake"):
            assert fixture.store.get_effect_strict(job.job_id, completed.execution_incarnation, effect) is None
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
    elif kind == "ci_advance":
        assert completed.invocation_outcome.value == "no_change"
        assert git(remote, "rev-parse", source.work_branch) == advanced
    elif kind in {"published_review", "review_same_summary_with_edit"}:
        advanced = git(fixture.case.remote, "rev-parse", source.work_branch)
        assert advanced != head and git(fixture.case.remote, "rev-parse", advanced + "^") == head
        fixture.native.pr["head"]["sha"] = advanced
        route = pr_processor._select_review_repair_route("owner/repo", fixture.native.pr, fixture.native)
        assert route.recovered_origin == json.loads(job.invocation_input)["recovered_origin"], route
    else:
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
    if kind == "review" or kind.startswith(("review_no_edit_", "review_same_summary_", "review_refusal_")):
        from auto_coder.durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger

        expected_outcome, phase, terminal = {
            "review": (InvocationOutcome.CANNOT_FIX, "terminal_failure", "CANNOT_FIX"),
            "review_refusal_with_stage": (InvocationOutcome.CANNOT_FIX, "terminal_failure", "CANNOT_FIX"),
            "review_no_edit_verified": (InvocationOutcome.COMPLETED, "completed_no_change", review_summary),
            "review_same_summary_with_edit": (InvocationOutcome.COMPLETED, "awaiting_validation", review_summary),
            "review_no_edit_unverified": (InvocationOutcome.FAILED, "indeterminate", None),
            "review_no_edit_wrong_base": (InvocationOutcome.FAILED, "indeterminate", None),
            "review_no_edit_staged": (InvocationOutcome.FAILED, "indeterminate", None),
        }[kind]
        assert completed.invocation_outcome is expected_outcome
        review = LocalReviewRepairStore(local_review_repair_db_path("owner/repo")).get(PRCorrectionJobAdapter._request(completed))
        assert review.phase == phase
        artifact = json.loads(fixture.store.get_result_artifact(completed.result_reference).output)
        assert artifact["phase"] == phase and artifact.get("terminal_response") == terminal
        assert artifact["published"] is (phase == "awaiting_validation")
        generation = RepairAllowanceLedger().get_snapshot("https://api.github.com", "owner/repo", 91).get_outstanding_generation()
        assert generation.lifecycle_state is (GenerationLifecycleState.CONFIRMED_DELIVERED if phase == "indeterminate" else GenerationLifecycleState.PENDING_REVALIDATION)
        if kind in {"review_no_edit_unverified", "review_no_edit_wrong_base"}:
            assert "Invalid Cloud delivery receipt" in completed.diagnostic
        if kind == "review_no_edit_staged":
            assert "Cloud delivery remote refs changed or unavailable" in completed.diagnostic
        if kind == "review_no_edit_verified":
            reserved = prompt.split("Reserved new ref: ")[1].splitlines()[0]
            assert git(fixture.case.remote, "for-each-ref", reserved) == ""
    if kind in ("unknown", "mismatch"):
        assert pr_processor._select_review_repair_route("owner/repo", fixture.native.pr, fixture.native).disposition == pr_processor.ReviewRepairRouteDisposition.UNAVAILABLE
        assert not offer_ci(fixture, monkeypatch).receipt
    if kind == "ci":
        native = fixture.native
        read = native.get_pull_request_metadata_strict

        def refresh(*args):
            native.pr["head"]["sha"] = git(fixture.case.remote, "rev-parse", source.work_branch)
            return read(*args)

        native.get_pull_request_metadata_strict = refresh
        publisher = build_pr_repair_finalizer(native, LocalJobStore(), lambda *_: True)
        publication = publisher.finalize(job.job_id)
        assert publication.disposition.value == "published", (publication, completed)
        advanced = native.pr["head"]["sha"]
        assert advanced != head and git(fixture.case.remote, "rev-parse", advanced + "^") == head
        result = support.ordinary(fixture)
        assert any("durable job" in action for action in result.actions_taken), result.actions_taken
        (review,) = LocalJobStore().discover_unsettled()
        assert review.kind == LocalJobKind.PR_REVIEW_CORRECTION
        run_job(fixture, review)
        assert len(calls) == 2 and calls[1][0] == argv
        assert advanced in calls[1][1] and "Correct the retained value regression" in calls[1][1]
    with fixture.store._connect() as db:
        prefix = ["first"]
        if source.cloud_predecessor:
            prior, turn = db.execute("SELECT prior_turns, native_turn FROM cloud_issue_sends WHERE job_id=?", (source.job_id,)).fetchone()
            assert turn == "followup"
            prefix = [turn, *json.loads(prior)]
            assert prefix[-1] == "original"
        sends = [(row[0], json.loads(row[1]), row[2]) for row in db.execute("SELECT thread_id, prior_turns, native_turn FROM cloud_pr_sends ORDER BY rowid")]
        expected = [(THREAD_ID, prefix, None if kind in ("unknown", "mismatch", "review_no_edit_unverified", "review_no_edit_wrong_base") else "repair")]
        if kind == "ci":
            expected.append((THREAD_ID, ["repair", *prefix], "review"))
        assert sends == expected


@pytest.mark.parametrize("fault", ["foreign", "missing", "conflict", "stale", "orphan", "unowned", "dispatch", "executor"])
def test_no_marker_fallback(published, monkeypatch, fault):
    from auto_coder.cloud_pr_followup import has_unbound_publication
    from auto_coder.workflow_pr_binding import WorkflowBindingDisposition

    fixture = published
    pr = fixture.native.pr
    pr["body"] += f" https://chatgpt.com/codex/tasks/{THREAD_ID}"
    with fixture.store._connect() as db:
        if fault == "orphan":
            ledger = pr_processor.WorkflowPrBindingRepository("owner/repo")
            role = ledger.get_by_pr(pr["number"])
            assert role.disposition is WorkflowBindingDisposition.CONFIRMED
            assert role.binding is not None and role.binding.publication_attempt == fixture.case.record.job_id
            ledger.path.unlink()
            assert ledger.get_by_pr(pr["number"]).disposition is WorkflowBindingDisposition.NOT_FOUND
        elif fault == "unowned":
            old = pr["head"]["sha"]
            pr["head"]["sha"] = git(fixture.case.remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit-tree", git(fixture.case.remote, "rev-parse", old + "^{tree}"), "-p", old, "-m", "unowned advance")
        elif fault == "executor":
            db.execute("UPDATE codex_cloud_starts SET executor_token='other'")
        elif fault == "dispatch":
            db.execute("UPDATE local_job_effects SET evidence='accepted:92' WHERE name='pr_dispatch'")
        elif fault == "foreign":
            pr["head"]["repo"]["full_name"] = "other/repo"
        elif fault == "missing":
            db.execute("DELETE FROM codex_cloud_starts")
        elif fault == "conflict":
            db.execute("UPDATE codex_cloud_starts SET requested_thread=thread_id")
        else:
            pr["head"]["sha"] = "a" * 40
    if fault == "orphan":
        assert has_unbound_publication("owner/repo", pr["number"])
    decision = pr_processor._select_review_repair_route("owner/repo", pr, fixture.native)
    assert decision.disposition == pr_processor.ReviewRepairRouteDisposition.UNAVAILABLE
    if fault == "unowned":
        # A verified descendant is eligible for CI inspection only.
        route = pr_processor._select_recovered_review_repair_route("owner/repo", pr, fixture.native, None, ci=True)
        assert route.disposition == pr_processor.ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS
        return
    if fault == "missing":
        assert decision.defer_correction
    assert not offer_ci(fixture, monkeypatch).receipt
    assert fixture.store.discover_unsettled() == ()


@pytest.mark.parametrize("published", [True], indirect=True)
@pytest.mark.parametrize("fault", ["predecessor", "start", "requested", "unconfirmed", "disconnect", "execution", "staging"])
def test_resumed_publication_requires_complete_lineage(published, monkeypatch, fault):
    source = published.case.record
    with published.store._connect() as db:
        if fault == "predecessor":
            db.execute("UPDATE local_jobs SET result_reference='' WHERE job_id=?", (source.cloud_predecessor,))
        elif fault == "start":
            db.execute("DELETE FROM codex_cloud_starts WHERE job_id=?", (source.cloud_predecessor,))
        elif fault == "requested":
            db.execute("UPDATE codex_cloud_starts SET requested_thread='' WHERE job_id=?", (source.job_id,))
        elif fault == "unconfirmed":
            db.execute("UPDATE cloud_issue_sends SET native_turn=NULL")
        elif fault == "disconnect":
            db.execute("UPDATE cloud_issue_sends SET readback_commit=?", ("a" * 40,))
        elif fault == "execution":
            db.execute("UPDATE cloud_issue_sends SET execution_id='other'")
        else:
            db.execute("UPDATE cloud_issue_sends SET staging_ref='refs/heads/other'")
    decision = pr_processor._select_review_repair_route("owner/repo", published.native.pr, published.native)
    assert decision.disposition == pr_processor.ReviewRepairRouteDisposition.UNAVAILABLE
    assert decision.defer_correction
    assert not offer_ci(published, monkeypatch).receipt
    assert LocalJobStore().discover_unsettled() == ()


@pytest.mark.parametrize(
    "fault", ["delivery", "entered", "entry_race", "intent", "sent", "start", "head", "base", "closed", "merged", "number", "author", "pending", "labels_unavailable", "draft", "unmergeable", "body", "route_changed", "owner", "missing", "conflict", "native", "obsolete", "unavailable"]
)
def test_upgrade_refusals(published, monkeypatch, fault):
    from auto_coder.automation_engine import AutomationEngine, Candidate
    from auto_coder.cloud_manager import CloudManager
    from auto_coder.implementation_slots import ImplementationOwner

    f = published
    old, owner = legacy_ci(f, monkeypatch)
    store = LocalJobStore()
    engine = AutomationEngine(f.native, f.config)
    engine.local_job_store = store
    slots = ImplementationSlotRepository("owner/repo", 3)
    unrelated = ImplementationOwner("pr", 93)
    other = slots.start_execution(unrelated)
    assert other
    candidate = Candidate("pr", dict(f.native.pr), 0)
    if fault == "delivery":
        from auto_coder.entity_invalidation import CIWebhookDelivery, EntityIdentity

        queue = engine.invalidations
        assert queue.invalidate(EntityIdentity("owner/repo", "pr", 91))
        claim = queue.claim("owner/repo")
        assert claim and queue.begin_processing(claim)
        candidate.invalidation_generation = claim.generation
    authority = ci_authority(f)
    attempts = []
    original = store.retire_ci_repair
    if fault in ("entered", "entry_race"):
        running = store.claim(old.job_id, "runner")
        assert running.acquired
        if fault == "entered":
            assert store.mark_provider_entered(running)
    if fault == "missing":
        pr_processor.WorkflowPrBindingRepository("owner/repo").path.unlink()
    if fault == "conflict":
        CloudManager("owner/repo").cloud_file_path.write_text("issue_number,session_id,provider\n91,other,codex-cloud\n")
    if fault == "native":
        f.history("extra", "other request", "untracked answer")
    if fault == "owner":
        candidate_owner = unrelated
    else:
        candidate_owner = owner

    def check(*args, **kwargs):
        if fault == "delivery":
            assert queue.accept_ci_delivery(CIWebhookDelivery("owner/repo", "new", "workflow_run", "completed", (91,), authority.head_sha), now=0)
            assert queue.promote_due_ci("owner/repo") == 1
        if fault in ("head", "base"):
            f.native.pr[fault]["sha"] = "a" * 40
        if fault == "closed":
            f.native.pr["state"] = "closed"
        if fault == "merged":
            f.native.pr["merged"] = True
        if fault == "number":
            f.native.pr["number"] = 92
        if fault == "author":
            f.native.pr["user"]["id"] = 777
        if fault == "pending":
            f.native.pr["labels"] = [{"name": "pending"}]
        if fault == "labels_unavailable":
            f.native.pr.pop("labels")
        if fault == "unmergeable":
            f.native.pr["mergeable"] = False
        if fault == "draft":
            f.native.pr["draft"] = True
        if fault == "body":
            f.native.pr["body"] += "\nCloses #92"
        if fault == "route_changed":
            with store._connect() as db:
                assert db.execute("UPDATE local_job_effects SET evidence='accepted:92' WHERE name='pr_dispatch' AND job_id=?", (f.case.record.job_id,)).rowcount == 1
        if fault == "obsolete":
            (fact,) = authority.snapshot.facts
            newer = replace(fact, execution=replace(fact.execution, run_id="303"))
            return nullcontext(replace(authority, snapshot=replace(authority.snapshot, facts=(newer,))))
        return nullcontext(replace(authority, allowed=fault != "unavailable"))

    def interleave(*args, **kwargs):
        attempts.append(args[0].job_id)
        if fault == "entry_race":
            assert store.mark_provider_entered(running)
        with store._connect() as db:
            if fault in ("intent", "sent"):
                db.execute("CREATE TABLE cloud_pr_sends(job_id TEXT PRIMARY KEY,execution_id TEXT,origin TEXT,thread_id TEXT,prior_turns TEXT,request_sha256 TEXT,native_turn TEXT)")
                db.execute("INSERT INTO cloud_pr_sends VALUES (?,?,?,?,?,?,?)", (old.job_id, "execution", f.case.record.job_id, THREAD_ID, '["first"]', "digest", "repair" if fault == "sent" else None))
            if fault == "start":
                db.execute("INSERT INTO codex_cloud_starts VALUES (?,?,?,?,?,?,?,?,?,?,?)", ("other", "invocation", "workspace", old.job_id, "owner/repo", 91, "execution", "runner", "", None, "unknown"))
        return original(*args, **kwargs)

    monkeypatch.setattr("auto_coder.ci_repair_authority.current_ci_failure_authority", check)
    monkeypatch.setattr(store, "retire_ci_repair", interleave)
    assert not engine._reconcile_ci_retirement("owner/repo", candidate, slots, candidate_owner, False)
    assert attempts == ([old.job_id] if fault in ("entry_race", "intent", "sent", "start") else [])
    assert slots.active_execution_ids(owner) == (old.implementation_execution_id,)
    assert slots.active_execution_ids(unrelated) == (other,)
    assert store.pending_ci_release("owner/repo", 91) is None
    (current,) = LocalJobStore().discover_unsettled()
    assert current == (replace(running.record, provider_entered=True) if fault in ("entered", "entry_race") else old)
    assert f.calls == []
    with store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM local_ci_route_upgrades").fetchone()[0] == 0
        if fault in ("intent", "sent"):
            assert db.execute("SELECT native_turn FROM cloud_pr_sends WHERE job_id=?", (old.job_id,)).fetchone()[0] == ("repair" if fault == "sent" else None)


@pytest.mark.parametrize("fault", ["none", "addressed", "restart", "foreign", "gap", "assignment", "receipt", "thread", "later_head", "lost_receipt", "review_attempt", "review_owner", "review_base", "review_route", "publish_run"])
def test_manual_child_verification(published, monkeypatch, tmp_path, fault):
    """Legacy explicit-local correction on a controller-published Cloud PR."""
    from unittest.mock import patch

    from auto_coder import external_correction as external
    from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, CanonicalPRBlockerLedger
    from auto_coder.github_app_reviewer import ReviewerAppIdentity
    from auto_coder.github_ci_observer import ci_read_phase
    from auto_coder.local_review_repair import LocalReviewRepairRequest
    from tests.test_external_correction import command, retain_failed_job
    from tests.test_local_review_validation import _disposition

    f = published
    source = f.case.record
    native = f.native
    native.token = "fixture"
    pr = native.pr
    pr["merged"] = False
    baseline = pr["head"]["sha"]
    workspace = f.case.checkpoint.workspace
    if fault == "gap":
        baseline = git(workspace, "commit-tree", git(workspace, "rev-parse", baseline + "^{tree}"), "-p", baseline, "-m", "unreceipted intermediate commit")
    marker = "<!-- auto-coder-two-tier-finding:v1:" + "a" * 64 + ":" + "b" * 64 + " -->\n"
    f.thread.comments[0] = replace(f.thread.comments[0], body=marker + "Strong original finding", author_login="fixture-reviewer[bot]")
    ns = (external.ORIGIN, "owner/repo", 91)
    blockers = CanonicalPRBlockerLedger()
    snapshot = blockers.initialize_namespace(*ns)
    blockers.admit_blocker(*ns, "strong", snapshot.ledger_revision, BlockerAdmissionPayload(category="IMPLEMENTATION", aliases=(BlockerAlias("strong_audit_finding", "round:original"), BlockerAlias("github_root_comment", "201"))))
    identity = pr_processor._review_feedback_identity("owner/repo#91:local:", f.thread, 0)
    request = LocalReviewRepairRequest("owner/repo", 91, "owner/repo", source.work_branch, baseline, (identity,), "retained", adopted_specification_id="wrong" if fault == "assignment" else source.adopted_specification_id)
    ledger, authority, repairs, jobs = retain_failed_job(request, workspace, source.backend_name)
    before = repairs.get(request)
    assert request.recovered_origin == "" and request.base_sha == ""
    native.workspace = workspace
    head = git(workspace, "commit-tree", git(workspace, "rev-parse", source.source_commit + "^{tree}"), "-p", baseline, "-m", "separate correction")
    pr["head"]["sha"] = head
    native.get_pull_request_head_sha_strict = lambda *_: pr["head"]["sha"]
    monkeypatch.setattr(external, "get_origin_push_url", lambda _: "https://github.com/owner/repo.git")
    monkeypatch.setattr(external, "_remote_head", lambda *_: (True, head))
    monkeypatch.setattr("auto_coder.cli_commands_pr_repair.GitHubClient", lambda **_: native)
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _: ReviewerAppIdentity("fixture-reviewer[bot]", 7))
    run = {"id": 50689531935, "workflow_id": 8, "run_attempt": 1, "status": "completed", "conclusion": "success", "event": "pull_request", "head_sha": head}
    native.actions = SimpleNamespace(list_workflow_runs_for_repo=lambda *a, **kw: {"workflow_runs": [run], "total_count": 1})
    native.checks = SimpleNamespace(list_for_ref=lambda *a, **kw: {"check_runs": [], "total_count": 0})
    monkeypatch.setattr(pr_processor, "_check_github_actions_status", external._check_github_actions_status)
    spec = external.ExternalCorrection("owner/repo", 91, authority.generation_id, identity.split(":")[-1], head, "manual-91", 50689531935)

    def normal_refusal():
        route = pr_processor._select_review_repair_route("owner/repo", pr, native)
        assert route.disposition is pr_processor.ReviewRepairRouteDisposition.UNAVAILABLE
        assert route.defer_correction and "Cloud PR head lacks exact controller publication history" in route.reason, route

    normal_refusal()

    def lose_receipt():
        with jobs._connect() as db:
            assert db.execute("DELETE FROM local_job_effects WHERE name='push' AND job_id=?", (source.job_id,)).rowcount == 1

    if fault == "receipt":
        lose_receipt()
    if fault == "foreign":
        pr["head"]["repo"]["full_name"] = "other/repo"
    if fault == "thread":
        with jobs._connect() as db:
            assert db.execute("UPDATE codex_cloud_starts SET executor_token='wrong' WHERE job_id=?", (source.job_id,)).rowcount == 1
    if fault in {"foreign", "receipt", "gap", "assignment", "thread"}:
        rejected = command(spec, True)
        reason = "Expected open same-repository PR" if fault == "foreign" else "PR correction origin changed"
        assert rejected.exit_code == 1 and reason in rejected.output, rejected.output
        assert repairs.external_evidence(replace(request, head_sha=head), before, spec.generation) is None
        assert ledger.get_snapshot(*ns).epoch == authority.epoch
        return
    actions = []
    with patch.object(pr_processor, "publish_adversarial_review", return_value=SimpleNamespace(success=True)):
        pr_processor._verify_pending_local_correction(native, "owner/repo", pr, f.config, actions, None)
    assert "completed correction has no retained result commit" in str(actions)
    preview = command(spec)
    assert preview.exit_code == 0, preview.output
    proof = json.loads(preview.stdout)["evidence"]
    assert (proof["verification_source_job"], proof["baseline"], proof["recovered_origin"]) == (source.job_id, baseline, "")
    assert command(spec, True).exit_code == 0
    normal_refusal()
    if fault == "lost_receipt":
        lose_receipt()
    if fault == "later_head":
        pr["head"]["sha"] = git(workspace, "commit-tree", git(workspace, "rev-parse", head + "^{tree}"), "-p", head, "-m", "later head")
        run["head_sha"] = pr["head"]["sha"]
    checkout = tmp_path / "verification-head"
    git(workspace, "worktree", "add", "--detach", str(checkout), head)
    monkeypatch.setattr(pr_processor, "isolated_pr_head_worktree", lambda *_: nullcontext(checkout))
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: SimpleNamespace(backend_manager=object()))
    f.config.ENABLE_ADVERSARIAL_VALIDATION = True

    addressed = fault in {"addressed", "restart"}
    canonical_before = blockers.get_snapshot(*ns)

    def review_response(*args, **kwargs):
        if fault == "review_attempt":
            run["run_attempt"] += 1
        elif fault == "review_route":
            lose_receipt()
        elif fault == "review_owner":
            f.thread.comments[0] = replace(f.thread.comments[0], author_login="somebody-else")
        elif fault == "review_base":
            pr["base"]["ref"] = "another-branch"
        return json.dumps({"thread_dispositions": [_disposition(f.thread.id, "ADDRESSED" if addressed else "STILL_VALID")]})

    def publish_response(*args, **kwargs):
        if fault in {"publish_run", "restart"}:
            run["id"] += 1
        return SimpleNamespace(success=True)

    with (
        ci_read_phase("worker"),
        patch("auto_coder.local_review_validation.run_llm_prompt", side_effect=review_response) as review,
        patch.object(pr_processor, "publish_adversarial_review", side_effect=publish_response) as publish,
        patch.object(pr_processor, "resolve_addressed_review_threads") as closure,
        patch.object(pr_processor, "run_adversarial_validation") as broad,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as offer,
        patch.object(pr_processor, "_merge_pr") as merge,
    ):
        processed = support.ordinary(f)
        if fault == "restart":
            assert "Local repair verification failed" in str(processed.actions_taken)
            assert ledger.get_snapshot(*ns).epoch == authority.epoch
            run["id"] = spec.run_id
            processed = support.ordinary(f)
    if fault.startswith(("review_", "publish_")):
        review.assert_called_once()
        from auto_coder.local_review_validation import LocalRepairVerificationStore

        checkpoint = LocalRepairVerificationStore(repairs.path.with_name("local_review_verifications.sqlite3")).get(spec.generation, head)
        assert checkpoint.phase == "completed"
        assert checkpoint.published == checkpoint.publication_started == (fault == "publish_run")
        assert publish.call_count == int(fault == "publish_run")
        assert "Local repair verification failed" in str(processed.actions_taken), processed.actions_taken
        closure.assert_not_called()
        offer.assert_not_called()
        broad.assert_not_called()
        merge.assert_not_called()
        assert repairs.get(request) == before and ledger.get_snapshot(*ns).epoch == authority.epoch
        return
    if fault in {"lost_receipt", "later_head"}:
        assert ("Missing ordinary controller publication receipts" if fault == "lost_receipt" else "Local repair verification failed") in str(processed.actions_taken), processed.actions_taken
        review.assert_not_called()
        publish.assert_not_called()
        offer.assert_not_called()
        broad.assert_not_called()
        merge.assert_not_called()
        assert repairs.get(request) == before and ledger.get_snapshot(*ns).epoch == authority.epoch
        return
    assert review.call_count == 1, processed.actions_taken
    assert any(event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("external_correction_source_job") == source.job_id and event.facts["external_correction_request_id"] == spec.request_id for event in f.events)
    assert review.call_args.kwargs["is_noedit"] is True
    publish.assert_called_once()
    closure.assert_not_called()
    broad.assert_not_called()
    offer.assert_not_called()
    merge.assert_not_called()
    report = publish.call_args.args[3]
    assert report.result == "INCONCLUSIVE" and not report.allows_auto_merge
    assert report.external_correction_request_id == spec.request_id
    assert processed.target_reason == "Scoped local correction verification completed; full PR validation is still required"
    assert processed.final_gate is None and processed.repair_result is None
    assert all(event.stage_id != "pr.review-thread-closure" for event in f.events)
    allowance = ledger.get_snapshot(*ns)
    assert allowance.get_outstanding_generation() is None
    assert allowance.get_blocker_allowance(identity).failed_count == (0 if addressed else 1)
    if addressed:
        settlement = allowance.get_generation(spec.generation).get_settlement(identity)
        assert settlement.settlement.value == "CORRECTED" and not settlement.charged
        assert blockers.get_snapshot(*ns) == canonical_before
        assert canonical_before.get_open_blockers() == canonical_before.get_blockers_for_alias("github_root_comment", "201")
        assert not f.thread.is_resolved
        gate = pr_processor._get_claimed_review_thread_state(native, "owner/repo", 91, config=f.config)
        assert f.thread in gate.blocking_unresolved, gate
    assert repairs.get(request) == before and jobs.get(source.job_id) == source
    assert jobs.get_effect_strict(source.job_id, source.execution_incarnation, "push").evidence == baseline
    assert jobs.get_effect_strict(before.local_job_id, jobs.get(before.local_job_id).execution_incarnation, "push") is None
    normal_refusal()


@pytest.mark.parametrize(
    "published,case",
    [
        (False, case)
        for case in (
            "terminal_gap",
            "terminal_owner",
            "terminal_receipt",
            "terminal_head",
            "terminal_generation",
            "terminal_reason",
            "terminal_context",
            "crash_late",
            "crash_staged",
            "crash_handoff",
            "identity_retry",
            "crash_owner",
            "crash_receipt",
            "crash_dirty",
            "crash_head",
            "crash_intent",
            "immediate",
            "immediate_terminal_gap",
            "immediate_terminal_owner",
            "immediate_terminal_head",
            "immediate_terminal_receipt",
            "immediate_terminal_unsealed",
            "immediate_staged",
            "immediate_wrong_ref",
            "late",
            "staged",
            "staged_no_change",
            "lease",
            "stale",
            "wrong",
            "duplicate",
            "active",
            "missing",
            "access",
            "owner",
            "prefix",
            "attempt",
            "wrong_ref",
            "thread",
            "malformed",
        )
    ]
    + [("ui", "late")],
    indirect=["published"],
)
def test_disconnected_review(published, monkeypatch, case):
    immediately_available = case.startswith("immediate")
    case = "late" if case == "immediate" else case.removeprefix("immediate_")
    fixture = published
    original = CommandExecutor.run_command
    source = fixture.case.record
    head = fixture.native.pr["head"]["sha"]
    history = fixture.history
    answer = "CANNOT_FIX"
    if case == "malformed":
        answer = "ACTION_SUMMARY: no receipt"
    if case in ("staged", "lease", "stale", "wrong_ref", "crash_staged", "crash_handoff", "identity_retry", "crash_dirty", "crash_head"):
        staged = stage_correction(fixture, head)
        answer = f"PUSHED_COMMIT: {staged}\nACTION_SUMMARY: Corrected fixture output"
    if case == "staged_no_change":
        answer = f"BASE_COMMIT: {head}\nACTION_SUMMARY: Declined the mandatory production-bundle test. No changes were needed.\n<<<PATCH>>>\n<<<END_PATCH>>>"

    def command(argv, *args, **kwargs):
        if argv[0] != "fixture-codex":
            return original(argv, *args, **kwargs)
        fixture.calls.append(argv)
        payload = kwargs["stdin_text"]
        if answer.startswith("PUSHED_COMMIT:"):
            ref = payload.split("Reserved new ref: ")[1].splitlines()[0]
            git(fixture.case.remote, "update-ref", ref, head if case == "wrong_ref" else staged, "0" * 40)
        if case != "missing":
            history("repair", payload + "!" if case == "wrong" else payload, answer)
        if case == "duplicate":
            history("other", payload, answer)
        history.status = 1 if immediately_available else 2
        # Exclude implementation history checked before the correction send.
        history.calls.clear()
        observer = kwargs["stdout_observer"]
        output = disconnect(observer)
        observer(output.stdout.encode())
        boundary = get_current_local_execution_boundary()
        boundary.record_direct_process_completion(boundary.binding.invocation_id)
        boundary.record_violation_observation(boundary.binding.invocation_id)
        return output

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
    support.ordinary(fixture)
    (job,) = fixture.store.discover_unsettled()
    run_job(fixture, job)
    completed = fixture.store.get(job.job_id)
    artifact = fixture.store.get_execution_result_artifact(job.job_id, completed.execution_incarnation)
    assert completed.invocation_outcome == InvocationOutcome.FAILED
    assert history.calls == []
    claim = LocalJobClaim(completed, True)
    assert fixture.store.record_effect(claim, "pr-validation-wake", "completed", "fixture wake")
    assert fixture.store.settle(claim, "PR validation wake scheduled")
    jobs = LocalJobStore()
    request = PRCorrectionJobAdapter._request(job)
    repairs = LocalReviewRepairStore(local_review_repair_db_path(job.repository))
    before = repairs.get(request)
    assert before.phase == "indeterminate"
    with jobs._operation_connection() as db:
        if case == "thread":
            db.execute("UPDATE codex_cloud_starts SET thread_id=? WHERE job_id=?", ("55555555-5555-5555-5555-555555555555", job.job_id))
        if case == "attempt":
            db.execute("UPDATE codex_cloud_starts SET execution_incarnation='other' WHERE job_id=?", (job.job_id,))
        if case == "prefix":
            db.execute("UPDATE cloud_pr_sends SET prior_turns='[\"other\"]'")
        assert db.execute("SELECT native_turn FROM cloud_pr_sends").fetchone()[0] is None
    if case == "stale":
        fixture.native.pr["head"]["sha"] = "a" * 40
    if case == "lease":
        remote = fixture.case.remote
        advanced = git(remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit-tree", git(remote, "rev-parse", head + "^{tree}"), "-p", head, "-m", "concurrent advance")
        enter = LocalReviewRepairStore.mark_publication_send_entered

        def advance(store, current, expected):
            git(remote, "update-ref", "refs/heads/" + source.work_branch, advanced, head)
            return enter(store, current, expected)

        monkeypatch.setattr(LocalReviewRepairStore, "mark_publication_send_entered", advance)
    if case == "access":

        def denied():
            raise PermissionError

        monkeypatch.setattr("auto_coder.codex_exec_cloud_history._metadata", denied)
    if case == "owner":
        read = history.unary_unary

        def move(path):
            if path.endswith("/ListItems"):
                with jobs._operation_connection() as db:
                    db.execute("UPDATE local_jobs SET runner_owner='other' WHERE job_id=?", (job.job_id,))
            return read(path)

        monkeypatch.setattr(history, "unary_unary", move)
    history.status = 2 if case == "active" else 1
    history.split = case == "wrong"
    history.calls.clear()
    if case.startswith("terminal_"):
        from auto_coder.durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger

        def snapshot_allowance():
            return RepairAllowanceLedger().get_snapshot("https://api.github.com", job.repository, job.target_number)

        interrupted = []

        def fail_completion(authority, *, code_changed, evidence):
            interrupted.append((repairs.get(request).phase, authority.generation_id, code_changed, evidence))
            raise RuntimeError("lost allowance settlement after terminal transition")

        with monkeypatch.context() as fault:
            fault.setattr("auto_coder.local_review_repair.LocalRepairAllowanceAuthority.mark_completion", fail_completion)
            support.ordinary(fixture)
        refusal = "local backend returned CANNOT_FIX"
        assert interrupted == [("terminal_failure", job.owner_generation, False, refusal)]
        terminal = repairs.get(request)
        assert (terminal.phase, terminal.reason, terminal.result_sha, terminal.publication_started) == ("terminal_failure", refusal, "", False)
        assert history.calls == ["list", "repair", "list"]
        with jobs._operation_connection() as db:
            assert tuple(db.execute("SELECT s.native_turn,r.answer FROM cloud_pr_sends s JOIN cloud_pr_recoveries r USING(job_id,execution_id,native_turn)").fetchone()) == ("repair", "CANNOT_FIX")
            binding = db.execute("SELECT digest FROM cloud_pr_review_receipts WHERE job_id=?", (job.job_id,)).fetchone()[0]
            assert binding
            if case == "terminal_unsealed":
                db.execute("DELETE FROM cloud_pr_review_receipts WHERE job_id=?", (job.job_id,))
            if case == "terminal_owner":
                db.execute("UPDATE local_jobs SET runner_owner='other' WHERE job_id=?", (job.job_id,))
            if case == "terminal_receipt":
                db.execute("UPDATE cloud_pr_recoveries SET answer='other'")
            if case == "terminal_generation":
                db.execute("UPDATE local_jobs SET owner_generation='other' WHERE job_id=?", (job.job_id,))
        if case == "terminal_reason":
            with repairs._connect() as db:
                db.execute("UPDATE local_review_repair_attempts SET reason='different failure' WHERE attempt_id=?", (request.attempt_id,))
            terminal = repairs.get(request)
        if case == "terminal_context":
            with RepairAllowanceLedger()._connect() as db:
                db.execute("UPDATE generations SET covered_blocker_ids_json='[]' WHERE generation_id=?", (job.owner_generation,))
        if case == "terminal_head":
            fixture.native.pr["head"]["sha"] = "a" * 40
        delivered = snapshot_allowance()
        assert delivered.get_outstanding_generation().lifecycle_state == GenerationLifecycleState.CONFIRMED_DELIVERED
        history.calls.clear()
        fixture.events.clear()

        def forbidden(*args, **kwargs):
            pytest.fail("terminal recovery must not prepare another delivery or publish")

        monkeypatch.setattr("auto_coder.codex_exec_cloud_push.CloudDelivery.for_execution", forbidden)
        monkeypatch.setattr("auto_coder.local_review_repair._send_pending_publication", forbidden)
        support.ordinary(fixture)
        settled = snapshot_allowance()
        if case == "terminal_gap":
            generation = settled.get_outstanding_generation()
            assert generation.lifecycle_state == GenerationLifecycleState.PENDING_REVALIDATION
            assert generation.generation_id == job.owner_generation
            assert generation.completion_code_changed is False
            assert settled.epoch == delivered.epoch + 1
            assert [(event.outcome, event.facts["local_phase"]) for event in fixture.events if event.stage_id == "pr.repair-delegation"] == [("failed", "terminal_failure")]
        else:
            assert settled == delivered
        support.ordinary(fixture)
        assert snapshot_allowance() == settled
        with jobs._operation_connection() as db:
            assert [tuple(row) for row in db.execute("SELECT s.native_turn,r.answer FROM cloud_pr_sends s JOIN cloud_pr_recoveries r USING(job_id,execution_id,native_turn)")] == [("repair", "other" if case == "terminal_receipt" else "CANNOT_FIX")]
            if case != "terminal_unsealed":
                assert db.execute("SELECT digest FROM cloud_pr_review_receipts WHERE job_id=?", (job.job_id,)).fetchone()[0] == binding
        assert repairs.get(request) == terminal
        assert jobs.get_execution_result_artifact(job.job_id, completed.execution_incarnation) == artifact
        assert history.calls == []
        assert fixture.calls == [["fixture-codex", "exec", "--cloud", "--json", "resume", THREAD_ID, "-"]]
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
        return
    if case == "identity_retry":
        from auto_coder.controller_git_identity import ControllerGitIdentityError

        attempts = []

        def unavailable(repository, workspace):
            attempts.append(repository)
            raise ControllerGitIdentityError("temporarily unavailable")

        with monkeypatch.context() as fault:
            fault.setattr("auto_coder.pr_repair_finalizer.PRRepairJobFinalizer.commit_environment", staticmethod(unavailable))
            support.ordinary(fixture)
        assert attempts == [request.repository]
        assert repairs.get(request) == before
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
        assert git(before.workspace_path, "write-tree") == git(fixture.case.remote, "rev-parse", staged + "^{tree}")
        assert history.calls == ["list", "repair", "list"]
        case = "staged"
    crashed = case.startswith("crash_")
    if crashed:
        interrupted = []

        def interrupt(*args, **kwargs):
            with LocalJobStore()._operation_connection() as db:
                interrupted.append(tuple(db.execute("SELECT s.native_turn,r.answer FROM cloud_pr_sends s JOIN cloud_pr_recoveries r USING(job_id,execution_id,native_turn)").fetchone()))
            raise RuntimeError("lost consumer after durable native receipt")

        with monkeypatch.context() as fault:
            if case == "crash_handoff":
                from auto_coder import cloud_pr_followup

                recover = cloud_pr_followup.recover_correction

                def before_handoff(*args, **kwargs):
                    recover(*args, **kwargs)
                    interrupt()

                fault.setattr(cloud_pr_followup, "recover_correction", before_handoff)
            else:
                fault.setattr("auto_coder.pr_correction_job.recover_confirmed_local_review_repair", interrupt)
            support.ordinary(fixture)
        assert interrupted == [("repair", answer)]
        assert repairs.get(request) == before
        if case == "crash_handoff":
            assert git(before.workspace_path, "status", "--porcelain") == ""
        assert history.calls == ["list", "repair", "list"]
        with jobs._operation_connection() as db:
            if case == "crash_owner":
                db.execute("UPDATE local_jobs SET runner_owner='moved' WHERE job_id=?", (job.job_id,))
            if case == "crash_receipt":
                db.execute("UPDATE cloud_pr_recoveries SET native_turn='other'")
            if case == "crash_intent":
                db.execute("UPDATE cloud_pr_sends SET request_sha256=?", ("a" * 64,))
        if case == "crash_head":
            fixture.native.pr["head"]["sha"] = "a" * 40
        if case == "crash_dirty":
            from pathlib import Path

            (Path(before.workspace_path) / "value.txt").write_text("unrelated edit")
        case = {"crash_late": "late", "crash_staged": "staged", "crash_handoff": "staged"}.get(case, case)
    support.ordinary(fixture)
    after = repairs.get(request)
    valid = crashed or case in ("late", "staged", "staged_no_change", "lease")
    if case == "late":
        assert (after.phase, after.reason, after.result_sha) == ("terminal_failure", "local backend returned CANNOT_FIX", "")
        assert any(event.stage_id == "pr.repair-delegation" and event.outcome == "failed" and event.facts["local_phase"] == "terminal_failure" for event in fixture.events)
    elif case == "lease":
        assert after.phase == "publication_pending"
        assert git(remote, "rev-parse", source.work_branch) == advanced != after.result_sha
    elif case == "staged":
        assert after.phase == "awaiting_validation"
        assert any(event.stage_id == "pr.repair-delegation" and event.outcome == "deferred" and event.facts["local_phase"] == "awaiting_validation" for event in fixture.events)
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == after.result_sha != head
        assert git(fixture.case.remote, "rev-parse", after.result_sha + "^") == head
        assert git(fixture.case.remote, "show", after.result_sha + ":value.txt") == "corrected fixture value"
        fixture.native.pr["head"]["sha"] = after.result_sha
    elif case == "staged_no_change":
        assert after.phase == "completed_no_change" and after.result_sha == head
        assert after.publication_send_state == "not_entered"
    else:
        assert after == before
    if case not in ("staged", "lease"):
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
    if case == "wrong":
        assert history.calls == ["list", "repair"]
    if case in ("active", "duplicate", "missing", "prefix"):
        assert history.calls == ["list"]
    if case in ("attempt", "stale", "thread"):
        assert history.calls == []
    if case in ("late", "staged", "staged_no_change", "owner"):
        assert history.calls == ["list", "repair", "list"]
    if case == "owner":
        assert jobs.get(job.job_id).runner_owner == "other"
    support.ordinary(fixture)
    if crashed:
        assert history.calls == ["list", "repair", "list"]
    assert repairs.get(request) == after
    assert run_job(fixture, job) == 0
    assert fixture.calls == [["fixture-codex", "exec", "--cloud", "--json", "resume", THREAD_ID, "-"]]
    assert jobs.get_execution_result_artifact(job.job_id, completed.execution_incarnation) == artifact
    assert jobs.get(source.job_id) == source
    with jobs._operation_connection() as db:
        assert [row[0] for row in db.execute("SELECT native_turn FROM cloud_pr_sends")] == ["repair" if valid else None]
        if case == "crash_receipt":
            assert db.execute("SELECT native_turn FROM cloud_pr_recoveries").fetchone()[0] == "other"
        elif valid:
            assert [tuple(row) for row in db.execute("SELECT job_id,native_turn,answer FROM cloud_pr_recoveries")] == [(job.job_id, "repair", answer)]
        else:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='cloud_pr_recoveries'").fetchone()


@pytest.mark.parametrize("published", ["outliner"], indirect=True)
@pytest.mark.parametrize("fault", ["none", "wrong-pr", "missing-result", "moved-head"])
def test_controller_publication_ordinary_review_ingress(published, monkeypatch, fault):
    """Replay #6270 using isolated stores, a synthetic repository and the reported head."""
    f = published
    source = f.case.record
    assert (source.target_number, source.diagnostic) == (6221, "pr:6270")
    sha = "8b37b41a687dc2e20def81d90a782be985c325f4"
    pr = f.native.pr
    pr.update(merged=False, body="Closes #6221", author="controller[bot]", user={"login": "controller[bot]", "id": 321})
    f.native.get_authenticated_controller_identity = lambda _: ControllerIdentity("controller[bot]", 321)
    pr["head"]["sha"] = sha
    # Substitute the incident SHA for the random local fixture commit on both sides.
    with f.store._connect() as db:
        assert db.execute("UPDATE local_job_effects SET evidence=? WHERE job_id=? AND name IN ('commit','push') AND state='completed'", (sha, source.job_id)).rowcount == 2
        if fault == "wrong-pr":
            db.execute("UPDATE local_job_effects SET evidence='6271' WHERE job_id=? AND name='association'", (source.job_id,))
        if fault == "missing-result":
            db.execute("DELETE FROM local_job_results WHERE job_id=?", (source.job_id,))
    if fault == "moved-head":
        f.native.before_read = lambda: pr["head"].update(sha="b" * 40)
    reads = []
    monkeypatch.setattr(type(f.native), "get_pr_review_threads_strict", lambda _, repo, number: reads.append((repo, number)) or [])
    effects = []

    def forbidden(*args, **kwargs):
        effects.append(args)
        pytest.fail("No external effect permitted")

    for method in ("create_pull_request", "merge_pull_request", "send_message"):
        monkeypatch.setattr(f.native, method, forbidden, raising=False)
    for method in ("_send_followup_with_quota_admission", "_offer_selected_local_pr_repair"):
        monkeypatch.setattr(pr_processor, method, forbidden)
    with monkeypatch.context() as review:
        review.setattr(pr_processor, "_merge_pr", forbidden)
        result = support.ordinary(f)
    assert f.store.discover_unsettled_strict() == ()
    assert effects == []
    if fault == "none":
        assert result.pr_data["_verified_pr_origin"] == f"controller-publication:{source.job_id}", result
        assert ("owner/repo", 6270) in reads, result
    else:
        assert result.outcome.value == "deferred", result
        assert reads == []
        assert any(event.stage_id == "pr.origin-validation" and event.outcome == "deferred" for event in f.events)

    # Exercise the merge entry independently of the scoped review above.
    f.config.review_without_merge_pr_url = None
    f.native.token = None
    preflight_reads = []
    allowance_reads = []

    def fresh_pr(owner, repository, number):
        preflight_reads.append(number)
        return f.native.get_pull_request_metadata_strict(f"{owner}/{repository}", number)

    def stop_before_effects(repo, number):
        allowance_reads.append((repo, number))
        raise RuntimeError("stop after publication preflight")

    pr["head"]["sha"] = sha
    api = SimpleNamespace(pulls=SimpleNamespace(get=fresh_pr, merge=forbidden))
    monkeypatch.setattr("auto_coder.util.gh_cache.get_ghapi_client", lambda _: api)
    monkeypatch.setattr("auto_coder.merge_operation_adapter.attempt_merge", forbidden)
    monkeypatch.setattr("auto_coder.merge_operation_adapter.attempt_approval", forbidden)
    monkeypatch.setattr(pr_processor, "check_pr_repair_exhaustion", stop_before_effects)
    native_reads = f.native.native_reads
    if fault == "none":
        assert f.config.AUTO_MERGE is False
        assert pr_processor._merge_pr("owner/repo", 6270, {}, f.config, github_client=f.native, expected_head_sha=sha) is False
        assert f.native.native_reads == native_reads
        assert preflight_reads == allowance_reads == effects == []

    # Only a merge-enabled invocation reaches publication preflight.
    f.config.AUTO_MERGE = True
    assert pr_processor._merge_pr("owner/repo", 6270, {}, f.config, github_client=f.native, expected_head_sha=sha) is False
    if fault in {"none", "moved-head"}:
        assert f.native.native_reads > native_reads
    assert preflight_reads == [6270]
    assert allowance_reads == ([("owner/repo", 6270)] if fault == "none" else [])
    assert effects == []


@pytest.mark.parametrize(
    "published,case",
    [
        ("outliner-6282", case)
        for case in (
            "current",
            "runner",
            "runner-legacy",
            "runner-legacy-missing-actor",
            "runner-legacy-malformed-actor",
            "runner-legacy-missing-type",
            "runner-legacy-missing-id",
            "runner-legacy-contradictory-type",
            "runner-legacy-rebound-actor",
            "runner-legacy-human-rebound",
            "runner-wrong-id",
            "runner-human",
            "runner-missing-actor",
            "runner-unknown",
            "runner-base",
            "runner-rate-limit",
            "runner-ci",
            "runner-missing-proof",
            "runner-missing-origin",
            "runner-rebound",
            "runner-late-id",
            "wrong-id",
            "wrong-login",
            "unknown",
            "foreign-bot",
            "stale",
            "closed",
            "late-id",
            "late-base",
            "late-proof",
        )
    ]
    + [("outliner-6282-followup", f"runner-followup-{case}") for case in ("confirm", "uncertain", "wrong-head", "wrong-base", "wrong-branch", "wrong-pr", "wrong-thread", "extra-turn", "active", "green-ci", "late-git-head", "history-close", "history-rebase", "history-git-head", "checkout-locked")],
    indirect=["published"],
)
def test_outliner_6282_ordinary_ci_admission(published, monkeypatch, case):
    """Replay PR/CI admission and, for runner cases, stop at simulated Cloud transport."""
    from unittest.mock import patch

    from auto_coder import local_pr_repair_job
    from auto_coder.automation_engine import AutomationEngine, Candidate
    from auto_coder.util.gh_cache import GitHubClient

    f = published
    source = f.case.record
    pr = f.native.pr
    runner_case = case.startswith("runner")
    followup_case = case.startswith("runner-followup-")
    thread_id = f.history.thread_id
    sha = pr["head"]["sha"] if runner_case else "54efd05f6d07259fa73f22e3b952afdce22b5303"
    login = "autocoder-controller[bot]"
    account_id = 361397398
    assert (pr["number"], source.target_number, source.work_branch) == (6282, 6239, "issue-6239-attempt-0")
    pr.update(
        merged=False,
        author=login,
        user={"login": login, "id": account_id, "type": "Bot"},
        body="<!-- auto-coder-publication-attempt:v1:c47d8962a8dc2cd3f6bdfb9544692234f1c66505ac944fa06fbf5982afdda901 -->\n\nCloses #6239",
    )
    pr["head"]["sha"] = sha
    if not runner_case:
        pr["base"]["sha"] = "01aa277fa76c16213506a7d1e984a70b01ae4a7b"
    assert not pr_processor._has_local_implementation_origin(pr)
    with f.store._connect() as db:
        assert db.execute("UPDATE local_job_effects SET evidence=? WHERE job_id=? AND name IN ('commit','push') AND state='completed'", (sha, source.job_id)).rowcount == 2
    identity = ControllerIdentity("other-controller[bot]" if case == "wrong-login" else login, account_id + (case == "wrong-id"))
    f.native.get_authenticated_controller_identity = lambda _: None if case == "unknown" else identity
    f.native.get_issue = lambda _, number: {"number": number, "state": "open"}
    f.native.get_issue_details = lambda *_a, **_k: {"number": 6239, "state": "open"}
    f.native.get_issue_strict = f.native.get_issue
    f.native.get_connected_prs = lambda *_a, **_k: [6282]
    if case == "foreign-bot":
        pr.update(author="unrelated[bot]", user={"login": "unrelated[bot]", "id": 42})
    elif case == "stale":
        f.native.before_read = lambda: pr["head"].update(sha="b" * 40)
    elif case == "closed":
        pr["state"] = "closed"

    def get_native_pr(method, url, **_kwargs):
        assert (method, url) == ("GET", "https://api.github.com/repos/owner/repo/pulls/6282")
        metadata = copy.deepcopy(pr)
        metadata.pop("author", None)
        assert "_verified_pr_origin" not in metadata
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: metadata)

    f.native._credential_for = lambda *_: SimpleNamespace(token="fixture-token")
    f.native.get_pull_request_metadata_strict = GitHubClient.get_pull_request_metadata_strict.__get__(f.native)
    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", get_native_pr)

    run = {"id": 51611096476, "workflow_id": 219345642, "run_attempt": 1, "head_sha": sha, "event": "pull_request", "name": "CI", "status": "completed", "conclusion": "failure", "updated_at": "2026-12-24T15:25:23Z"}
    failures = [
        {"name": "integration-test / integration-test", "id": 159524617854},
        {"name": "unit-test / unit shard 1 of 2", "id": 159524617921},
    ]

    def workflow_runs(owner, repository, head_sha, **_kwargs):
        assert (f"{owner}/{repository}", head_sha) == ("owner/repo", sha)
        return {"workflow_runs": [dict(run)], "total_count": 1}

    def workflow_jobs(_owner, _repository, run_id, **_kwargs):
        assert run_id == run["id"]
        return {"jobs": [dict(item, conclusion="failure", status="completed") for item in failures], "total_count": len(failures)}

    api = SimpleNamespace(
        checks=SimpleNamespace(list_for_ref=lambda *_a, **_k: {"check_runs": [], "total_count": 0}),
        actions=SimpleNamespace(list_workflow_runs_for_repo=workflow_runs, get_workflow_run=lambda *_: dict(run), list_jobs_for_workflow_run=workflow_jobs),
    )
    api_for = f.native.api_for
    f.native.api_for = lambda *args, **kwargs: api if "actions" in kwargs.get("required_permissions", {}) else api_for(*args, **kwargs)
    monkeypatch.setattr(type(f.native), "authority_key_for", lambda *_a, **_k: "offline", raising=False)
    monkeypatch.setattr(pr_processor, "_check_github_actions_status", _check_github_actions_status)

    routes = []
    select_route = pr_processor._select_recovered_review_repair_route

    def observe_route(repository, metadata, *args, **kwargs):
        route = select_route(repository, metadata, *args, **kwargs)
        if kwargs.get("ci"):
            routes.append((metadata.get("_verified_pr_origin"), route))
        return route

    monkeypatch.setattr(pr_processor, "_select_recovered_review_repair_route", observe_route)
    if case.startswith("runner-legacy"):
        offer = local_pr_repair_job.offer_local_pr_repair_job

        def offer_legacy(request, *args, **kwargs):
            # The old envelope omitted the actor pin before durable identity was derived.
            detail = json.loads(request.invocation_input)
            assert detail.pop("controller_ci_author") == [login, account_id]
            return offer(replace(request, invocation_input=json.dumps(detail, sort_keys=True)), *args, **kwargs)

        monkeypatch.setattr(local_pr_repair_job, "offer_local_pr_repair_job", offer_legacy)
    if case.startswith("late-"):
        offer = local_pr_repair_job.offer_local_pr_repair_job
        strict_metadata = f.native.get_pull_request_metadata_strict

        def changed_metadata(*args, **kwargs):
            metadata = strict_metadata(*args, **kwargs)
            if case == "late-id":
                metadata["user"]["id"] += 1
            elif case == "late-base":
                metadata["base"]["sha"] = "b" * 40
            return metadata

        def offer_with_changed_evidence(*args, **kwargs):
            if case == "late-proof":
                with f.store._connect() as db:
                    assert db.execute("DELETE FROM local_job_effects WHERE job_id=? AND name='pr_dispatch'", (source.job_id,)).rowcount == 1
            with monkeypatch.context() as final_read:
                final_read.setattr(f.native, "get_pull_request_metadata_strict", changed_metadata)
                return offer(*args, **kwargs)

        monkeypatch.setattr(local_pr_repair_job, "offer_local_pr_repair_job", offer_with_changed_evidence)

    def forbidden(*_args, **_kwargs):
        pytest.fail("Provider submission is outside this admission replay")

    monkeypatch.setattr(pr_processor, "_send_followup_with_quota_admission", forbidden)
    f.config.AUTO_MERGE_DEPENDABOT_PRS = True
    f.config.review_without_merge_pr_url = None
    monkeypatch.chdir(f.root)
    engine = AutomationEngine(f.native, f.config)
    engine.local_job_store = f.store
    engine._check_and_handle_closed_branch = lambda *_: True
    collector = support.get_trace_collector()
    collector.clear()
    with patch.object(pr_processor, "LabelManager") as labels, patch("auto_coder.automation_engine.LabelManager") as outer_labels:
        labels.return_value.__enter__.return_value = True
        outer_labels.return_value.__enter__.return_value = True
        result = engine._process_single_candidate("owner/repo", Candidate("pr", copy.deepcopy(pr), 0))

    assert f.store.get_dependabot_repair_participation_strict("owner/repo", 6282) is None
    events = collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=6282).events
    if case == "current" or runner_case or case.startswith("late-"):
        assert routes and routes[0][0] is None, (result.actions, result.error, result.target_reason)
        assert routes[0][1].recovered_origin == f"cloud-publication:{thread_id}:{source.job_id}"
    if case == "current" or runner_case:
        assert result.repair_result and result.repair_result.local_handoff, (result.actions, result.error, result.target_reason, [(event.stage_id, (event.facts or {}).get("reason")) for event in events])
        reopened = LocalJobStore()
        (job,) = reopened.discover_unsettled_strict()
        assert job.state.value == "pending"
        assert (job.repository, job.target_number, job.kind, job.backend_name, job.provider_entered) == ("owner/repo", 6282, LocalJobKind.PR_CI_FAILURE, "hosted", False)
        claim = reopened.get_pr_repair_claim(job.job_id)
        assert claim and (claim.head_ref, claim.head_sha, claim.base_ref, claim.base_identity) == (source.work_branch, sha, "main", pr["base"]["sha"])
        payload = json.loads(job.invocation_input)
        assert payload["recovered_origin"] == f"cloud-publication:{thread_id}:{source.job_id}"
        assert payload["adopted_specification_id"] == source.adopted_specification_id
        detail = json.loads(payload["invocation_input"])
        assert {item["job_id"] for item in detail["failed_checks"]} == {item["id"] for item in failures}
        assert detail["ci_tested_sha"] == sha
        assert detail["failed_ci_urls"] == ["https://github.com/owner/repo/actions/runs/51611096476/attempts/1"]
        assert claim.failed_check_identities == ("workflow:219345642:run:51611096476:attempt:1",)
        assert result.repair_result.local_handoff.job_id == job.job_id
        assert any(event.stage_id == "pr.repair-delegation" and event.facts.get("admission_status") == "admitted" and event.facts.get("job_id") == job.job_id for event in events)
        assert not any(event.stage_id == "pr.dependency-bot-admission" for event in events)
        if runner_case:
            if case.startswith("runner-legacy"):
                assert "controller_ci_author" not in detail
                assert job.input_identity == hashlib.sha256(job.invocation_input.encode()).hexdigest()
            if case == "runner-legacy-missing-actor":
                pr.pop("user")
                pr.pop("author")
            elif case == "runner-legacy-malformed-actor":
                pr["user"] = {"login": "invalid login", "type": "User", "id": True}
            elif case == "runner-legacy-missing-type":
                del pr["user"]["type"]
            elif case == "runner-legacy-missing-id":
                del pr["user"]["id"]
            elif case == "runner-legacy-contradictory-type":
                pr["user"]["type"] = "User"
            elif case == "runner-legacy-human-rebound":
                pr["user"] = {"login": "unrelated", "type": "User", "id": 42}
            elif case in {"runner-wrong-id", "runner-legacy-rebound-actor"}:
                pr["user"]["id"] += 1
            elif case == "runner-human":
                pr["user"] = {"login": "unrelated", "id": 42}
            elif case == "runner-missing-actor":
                pr.pop("user")
                pr.pop("author")
            elif case == "runner-unknown":
                f.native.get_authenticated_controller_identity = lambda _: None
            elif case == "runner-base":
                pr["base"]["sha"] = "b" * 40
            elif case == "runner-rate-limit":
                from auto_coder.github_request_governor import GitHubRequestDeferred
                from auto_coder.util.github_request_outcome import GitHubRequestContext

                context = GitHubRequestContext("op", "attempt", "github-ci-observer", "https://api.github.com", "GET", "read", "/repos/{repo}/pulls/{number}", "owner/repo", "pr:6282", strict_read=True)

                native_reads = 0

                def deferred_read(*args, **kwargs):
                    nonlocal native_reads
                    native_reads += 1
                    # Allow prompt input and current CI authority. Defer the strict runner route read.
                    if native_reads <= 2:
                        return get_native_pr(*args, **kwargs)
                    raise GitHubRequestDeferred(context, "rate_limit_cooldown", retry_at=1893456000.0)

                monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", deferred_read)
            elif case == "runner-ci":
                run["run_attempt"] = 2
            elif case == "runner-missing-proof":
                with reopened._connect() as db:
                    assert db.execute("DELETE FROM local_job_effects WHERE job_id=? AND name='pr_dispatch'", (source.job_id,)).rowcount == 1
            elif case in {"runner-rebound", "runner-missing-origin"}:
                if case == "runner-missing-origin":
                    del payload["recovered_origin"]
                else:
                    payload["recovered_origin"] = f"cloud-publication:55555555-5555-4555-8555-555555555555:{source.job_id}"
                with reopened._connect() as db:
                    assert db.execute("UPDATE local_jobs SET invocation_input=? WHERE job_id=?", (json.dumps(payload), job.job_id)).rowcount == 1
                job = reopened.get(job.job_id)
            elif case == "runner-late-id":
                from auto_coder import cloud_pr_followup

                claim_correction = cloud_pr_followup.claim_correction

                def late_author_change(*args, **kwargs):
                    pr["user"]["id"] += 1
                    return claim_correction(*args, **kwargs)

                monkeypatch.setattr(cloud_pr_followup, "claim_correction", late_author_change)

            monkeypatch.setattr(pr_processor, "_get_github_actions_logs", lambda *_a, **_k: pytest.fail("Cloud CI diagnostics must not search legacy logs"))
            original = CommandExecutor.run_command

            def command(argv, *args, **kwargs):
                if argv[0] != "fixture-codex":
                    return original(argv, *args, **kwargs)
                f.calls.append((argv, kwargs["stdin_text"]))
                reply = "CANNOT_FIX"
                turn = "01a2aa10-324f-710d-8aae-d17bd0bcc1f2" if followup_case else "repair"
                f.history(turn, kwargs["stdin_text"], reply)
                output = _result(dict(THREAD, thread_id=thread_id), START, _message(reply), DONE)
                kwargs["stdout_observer"](output.stdout.encode())
                boundary = get_current_local_execution_boundary()
                boundary.record_direct_process_completion(boundary.binding.invocation_id)
                boundary.record_violation_observation(boundary.binding.invocation_id)
                return output

            monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
            run_job(f, job)
            completed = reopened.get(job.job_id)
            if followup_case:
                finalizer = build_pr_repair_finalizer(f.native, reopened, lambda *_: pytest.fail("refusal cannot publish"), ImplementationSlotRepository("owner/repo", 1))
                finalizer.finalize(job.job_id)
                if case == "runner-followup-green-ci":
                    run["conclusion"] = "success"
                _exercise_operator_cli(f, monkeypatch, reopened.get(job.job_id), case.removeprefix("runner-followup-"), original)
            elif case in {"runner", "runner-legacy"}:
                ((argv, prompt),) = f.calls
                assert argv == ["fixture-codex", "exec", "--cloud", "--json", "resume", THREAD_ID, "-"]
                assert f"Tested SHA: {sha}" in prompt and detail["failed_ci_urls"][0] in prompt
                assert completed.provider_entered and completed.invocation_outcome is InvocationOutcome.CANNOT_FIX
            else:
                assert not f.calls, completed.diagnostic
                if case != "runner-late-id":
                    assert completed.state.value == "pending" and not completed.provider_entered
                    if case == "runner-rate-limit":
                        assert "rate_limit_cooldown" in completed.diagnostic
                else:
                    assert completed.provider_entered and completed.invocation_outcome is InvocationOutcome.FAILED
                with reopened._connect() as db:
                    assert db.execute("SELECT COUNT(*) FROM codex_cloud_starts WHERE job_id=?", (job.job_id,)).fetchone()[0] == 0
    elif case.startswith("late-"):
        assert result.repair_result and result.repair_result.local_handoff is None
        reason = "PR head/base identity changed" if case == "late-base" else "ownership or repair allowance"
        assert reason in result.repair_result.reason
        assert LocalJobStore().discover_unsettled_strict() == ()
        assert any(event.stage_id == "pr.repair-delegation" and event.facts.get("admission_status") == "deferred" and reason in event.facts.get("reason", "") for event in events)
    else:
        if case == "stale":
            reason = "Manual publication ingress observation is stale"
        elif case == "closed":
            reason = "Manual publication native PR coordinates changed"
        else:
            reason = "Cloud publication bot author does not match the authenticated Controller"
        assert result.outcome.value == "deferred"
        assert reason in result.target_reason
        assert result.repair_result is None
        assert f.store.discover_unsettled_strict() == ()
        assert any(event.stage_id == "pr.origin-validation" and reason in event.facts.get("reason", "") for event in events)
        assert not any(event.stage_id == "pr.repair-delegation" for event in events)


def _exercise_operator_cli(f, monkeypatch, stopped, case, real_command):
    from pathlib import Path
    from unittest.mock import Mock

    from click.testing import CliRunner

    from auto_coder import cli_commands_main as commands
    from auto_coder import cloud_pr_followup
    from auto_coder.cli import main
    from auto_coder.llm_backend_config import get_llm_config
    from auto_coder.lock_manager import LockManager
    from auto_coder.operator_followup import ci_followup_attempt

    store, pr = f.store, f.native.pr
    checkout = f.root
    thread = f.history.thread_id
    assert stopped.state.value == "settled"
    assert stopped.invocation_outcome is InvocationOutcome.CANNOT_FIX
    with store._operation_connection() as db:
        assert tuple(db.execute("SELECT thread_id,native_turn FROM cloud_pr_sends WHERE job_id=?", (stopped.job_id,)).fetchone()) == (thread, "01a2aa10-324f-710d-8aae-d17bd0bcc1f2")
    f.calls.clear()
    refs_before = git(f.case.remote, "for-each-ref", "--format=%(refname) %(objectname)")

    def forbidden(*_a, **_kw):
        pytest.fail("The targeted CLI attempted unrelated PR processing, provider work or publication")

    monkeypatch.setattr(pr_processor, "_close_empty_pr", forbidden)
    monkeypatch.setattr(pr_processor, "_send_followup_with_quota_admission", forbidden)
    monkeypatch.setattr(pr_processor, "process_pull_request", forbidden)
    monkeypatch.setattr("auto_coder.automation_engine.process_pull_request", forbidden)
    auth = Mock(return_value=True)
    monkeypatch.setattr("auto_coder.auth_utils.verify_github_access", auth)
    monkeypatch.setattr("auto_coder.cli.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.cli.record_startup_options", lambda *_: None)
    git_dir = checkout / git(checkout, "rev-parse", "--git-dir")
    lock_path = git_dir / "auto-coder.lock"
    monkeypatch.setattr(commands, "get_llm_config", get_llm_config)
    monkeypatch.setattr(commands, "create_controller_client", lambda *_a, **_kw: f.native)
    for name in ("setup_logger", "setup_progress_footer_logging", "start_health_monitoring", "check_backend_prerequisites"):
        monkeypatch.setattr(commands, name, lambda *_a, **_kw: None)
    monkeypatch.chdir(checkout)
    url = "https://github.com/owner/repo.git"
    git(checkout, "remote", "set-url", "origin", url)
    _route_fixture_git_transfers(monkeypatch, checkout.parent, f.case.remote, url)
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", canonical_cloud_origin)
    receipt = checkout.parent / "cli-receipt.json"
    instruction = "Use the evidence from individual failed tests in the integration job and unit shard."
    answer = "NO_CHANGE"
    repair_turn = "01a2aa10-324f-710d-8aae-d17bd0bcc1f2"
    prior_reads = f.history.calls.count(repair_turn)
    final_authorizations = []

    if case == "confirm":
        claim = cloud_pr_followup.claim_correction

        def observe_final_claim(delivery, identity, payload):
            authorize = delivery.managed.authorize_entry
            assert authorize is not None

            def observe_authority(job):
                assert f.history.calls.count(repair_turn) == prior_reads + 2
                final_authorizations.append(job.job_id)
                return authorize(job)

            return claim(replace(delivery, managed=replace(delivery.managed, authorize_entry=observe_authority)), identity, payload)

        monkeypatch.setattr(cloud_pr_followup, "claim_correction", observe_final_claim)

    def command(argv, *args, **kwargs):
        if argv[0] != "fixture-codex":
            return real_command(argv, *args, **kwargs)
        assert argv == ["fixture-codex", "exec", "--cloud", "--json", "resume", thread, "-"]
        payload = kwargs["stdin_text"]
        assert instruction in payload
        assert "https://github.com/owner/repo/pull/6282" in payload
        assert "workflow:219345642:run:51611096476:attempt:1" in payload
        assert "51611096476/attempts/1" in payload
        assert f"Exact source commit: {stopped.source_commit}" in payload
        _assert_bootstrap(payload, "refs/heads/issue-6239-attempt-0", stopped.source_commit)
        with store._operation_connection() as db:
            rows = db.execute("SELECT thread_id,prior_turns,request_sha256,native_turn FROM cloud_pr_sends WHERE origin=? AND job_id<>?", (f.case.record.job_id, stopped.job_id)).fetchall()
            assert [tuple(row) for row in rows] == [(thread, json.dumps(list(reversed(f.history.rows))), hashlib.sha256(payload.encode()).hexdigest(), None)]
        if case == "confirm":
            assert len(final_authorizations) == 1
        f.calls.append((argv, payload))
        if case == "uncertain":
            output = _result(dict(THREAD, thread_id=thread), START)
        else:
            f.history("operator-followup", payload, answer)
            output = _result(dict(THREAD, thread_id=thread), START, _message(answer), DONE)
        kwargs["stdout_observer"](output.stdout.encode())
        boundary = get_current_local_execution_boundary()
        boundary.record_direct_process_completion(boundary.binding.invocation_id)
        boundary.record_violation_observation(boundary.binding.invocation_id)
        return output

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
    expected = ""
    target = 6282
    if case == "wrong-head":
        remote = f.case.remote
        tree = git(remote, "rev-parse", stopped.source_commit + "^{tree}")
        pr["head"]["sha"] = git(remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit-tree", tree, "-p", stopped.source_commit, "-m", "newer PR head")
        expected = "exact head and base"
    elif case == "wrong-base":
        pr["base"]["sha"] = "01aa277fa76c16213506a7d1e984a70b01ae4a7b"
        expected = "exact head and base"
    elif case == "wrong-branch":
        pr["head"]["ref"] = "wrong-branch"
        expected = "does not match its confirmed role"
    elif case == "wrong-pr":
        target = 6283
        expected = "Stopped job does not identify this PR"
    elif case == "wrong-thread":
        with store._operation_connection() as db:
            assert db.execute("UPDATE cloud_pr_sends SET thread_id=? WHERE job_id=?", ("22222222-2222-4222-8222-222222222222", stopped.job_id)).rowcount == 1
        expected = "thread has conflicting work"
    elif case == "extra-turn":
        f.history("unbound", "another request", "done")
        expected = "current work disagrees with publication"
    elif case == "active":
        f.history.status = 2
        expected = "thread activity"
    elif case == "green-ci":
        expected = "no current terminal failure"
    elif case == "late-git-head" or case.startswith("history-"):

        def advance_git_head():
            remote = f.case.remote
            tree = git(remote, "rev-parse", stopped.source_commit + "^{tree}")
            advanced = git(remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit-tree", tree, "-p", stopped.source_commit, "-m", "head changed before send")
            git(remote, "update-ref", "refs/heads/issue-6239-attempt-0", advanced, stopped.source_commit)

        if case == "late-git-head":
            claim = cloud_pr_followup.claim_correction

            def advance_then_claim(*args, **kwargs):
                advance_git_head()
                return claim(*args, **kwargs)

            monkeypatch.setattr(cloud_pr_followup, "claim_correction", advance_then_claim)
        else:
            unary_unary = f.history.unary_unary

            def observe_history(path):
                rpc = unary_unary(path)

                def read(*args, **kwargs):
                    before = f.history.calls.count(repair_turn)
                    response = rpc(*args, **kwargs)
                    if before == prior_reads + 1 and f.history.calls.count(repair_turn) == prior_reads + 2:
                        # The first read is admission. Change the live target while the claim is reading the historical repair turn.
                        if case == "history-close":
                            pr["state"] = "closed"
                        elif case == "history-rebase":
                            pr["base"]["sha"] = "01aa277fa76c16213506a7d1e984a70b01ae4a7b"
                        else:
                            advance_git_head()
                    return response

                return read

            monkeypatch.setattr(f.history, "unary_unary", observe_history)

    args = ["--force", "process-issues", "--repo", "owner/repo", "--only", f"https://github.com/owner/repo/pull/{target}", "--retry", "--no-auto-merge", "--disable-webhook", "--cloud-followup", stopped.job_id, "-", "--result-file", str(receipt)]
    collector = support.get_trace_collector()
    collector.clear()
    print("auto-coder", *args)
    if case == "checkout-locked":
        daemon_lock = LockManager()
        assert daemon_lock.acquire_lock()
        try:
            assert daemon_lock.lock_file_path == lock_path
            assert daemon_lock.get_lock_info()["pid"] == os.getpid()
            for form in ("styled", "plain", "unreadable"):
                if form == "unreadable":
                    lock_path.write_bytes(b"invalid lock metadata")
                locked = lock_path.read_bytes()
                with monkeypatch.context() as env:
                    if form == "plain":
                        env.setenv("NO_COLOR", "1")
                    else:
                        env.delenv("NO_COLOR", raising=False)
                    run = CliRunner().invoke(main, args, input=instruction, catch_exceptions=False)

                assert run.exit_code == 1, run.output
                if form == "unreadable":
                    assert "Legacy or unreadable repository lock" in run.output
                    assert "Recorded owner:" not in run.output
                else:
                    assert "Repository lifetime lock is held" in run.output
                    assert f"Recorded owner: PID {os.getpid()}," in run.output
                    assert "Legacy or unreadable" not in run.output
                assert lock_path.read_bytes() == locked
                auth.assert_not_called()
                assert not f.calls and not receipt.exists()
                assert store.pr_repair_for_attempt("owner/repo", 6282, LocalJobKind.PR_CI_FAILURE, ci_followup_attempt(stopped.job_id)) is None
                with store._operation_connection() as db:
                    assert db.execute("SELECT COUNT(*) FROM cloud_pr_sends WHERE origin=?", (f.case.record.job_id,)).fetchone()[0] == 1
                print(f"exit=1 decision=checkout locked form={form} sends=0")
        finally:
            daemon_lock.release_lock()
        return
    run = CliRunner().invoke(main, args, input=instruction, catch_exceptions=False)
    if case == "wrong-pr":
        assert run.exit_code == 1 and expected in run.output
        assert not f.calls
        print(f"exit={run.exit_code} decision={expected} sends=0")
        return
    assert run.exit_code == 0, run.output
    result = json.loads(Path(receipt).read_text())
    reason = result["target_reason"]
    print(f"exit={run.exit_code} decision={result['target_outcome']} reason={reason} sends={len(f.calls)}")
    followup = store.pr_repair_for_attempt("owner/repo", 6282, LocalJobKind.PR_CI_FAILURE, ci_followup_attempt(stopped.job_id))
    assert store.get(stopped.job_id) == stopped
    assert store.get(f.case.record.job_id) == f.case.record
    if case == "late-git-head" or case.startswith("history-"):
        assert result["target_outcome"] == "deferred"
        assert followup and followup.invocation_outcome is InvocationOutcome.FAILED
        assert not f.calls
        if case.startswith("history-"):
            assert f.history.calls.count(repair_turn) == prior_reads + 2
        with store._operation_connection() as db:
            assert db.execute("SELECT 1 FROM cloud_pr_sends WHERE job_id=?", (followup.job_id,)).fetchone() is None
            assert db.execute("SELECT 1 FROM codex_cloud_starts WHERE job_id=?", (followup.job_id,)).fetchone() is None
        return
    if expected:
        assert expected.lower() in reason.lower()
        assert not f.calls and not followup
        return
    assert result["target_outcome"] == "deferred" and len(f.calls) == 1
    assert followup and followup.provider_entered
    events = collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=6282).events
    starts = [event for event in events if event.kind == EventKind.EXECUTION_STARTED.value and event.stage_id == "pr.execution"]
    assert len(starts) == 1
    assert any(event.execution_id == starts[0].execution_id and event.stage_id == "pr.repair-delegation" and event.facts.get("admission_status") == "admitted" and event.facts.get("job_id") == followup.job_id for event in events)
    assert f.native.pr["head"]["sha"] == stopped.source_commit
    assert git(f.case.remote, "for-each-ref", "--format=%(refname) %(objectname)") == refs_before
    captured = json.loads(json.loads(followup.invocation_input)["invocation_input"])
    assert {check["job_id"] for check in captured["failed_checks"]} == {159524617854, 159524617921}
    with store._operation_connection() as db:
        assert tuple(db.execute("SELECT thread_id,native_turn FROM cloud_pr_sends WHERE job_id=?", (followup.job_id,)).fetchone()) == (thread, None if case == "uncertain" else "operator-followup")
    if case == "confirm":
        assert final_authorizations == [followup.job_id]
        assert followup.invocation_outcome is InvocationOutcome.NO_CHANGE
    retry = CliRunner().invoke(main, args, input=instruction, catch_exceptions=False)
    assert retry.exit_code == 0, retry.output
    repeated = json.loads(receipt.read_text())
    assert repeated["target_outcome"] == "deferred"
    assert "Reconcile" in repeated["target_reason"]
    assert len(f.calls) == 1
    print(f"repeat decision={repeated['target_reason']} sends=0")
