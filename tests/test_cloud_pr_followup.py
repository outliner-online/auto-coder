"""Offline synchronous publication, ordinary correction and provider transport."""

import json
import shutil
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from auto_coder import pr_processor
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_execution_boundary import get_current_local_execution_boundary
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobStore
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_review_repair import LocalReviewRepairStore, local_review_repair_db_path
from auto_coder.muse_background_observation import bind_muse_job_observation
from auto_coder.pr_correction_job import PRCorrectionJobAdapter
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
from auto_coder.pr_repair_dispatch import RepairKind
from auto_coder.utils import CommandExecutor
from auto_coder.worktree_utils import isolated_local_llm_worktree
from tests import test_codex_exec_cloud_client as cloud
from tests import test_recovered_synchronous_review_correction as support
from tests.test_cloud_issue_followup import NativeHistory
from tests.test_codex_exec_cloud_client import DONE, START, THREAD, THREAD_ID, _message, _result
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
    queued = resumed == "queued"
    if queued:
        resumed = False
    adapter = None
    history = NativeHistory(monkeypatch)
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
            output = _result(THREAD, START, _message(reply), DONE)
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
        root, remote, previous, slots, checkpoint = _completed_job(tmp_path, backend_name="hosted", provider=implement)
    store = LocalJobStore()
    with previous._connect() as old, store._connect() as new:
        old.backup(new)
    current = ImplementationSlotRepository("owner/repo", 1)
    current.storage_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(slots.storage_path, current.storage_path)
    created = []

    def create(job, summary):
        pr = _pr_snapshot(91, job.work_branch, job.target_number)
        pr["head"]["sha"] = git(remote, "rev-parse", job.work_branch)
        pr["body"] += "\n<!-- auto-coder:local-llm -->"
        pr.update(state="open", user={"login": "fixture"}, author="fixture")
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
    pr = fixture.native.pr
    head = pr["head"]["sha"]
    observation = snapshot()
    authority = CIRepairAuthority(True, "failure", head, replace(observation, subject=replace(observation.subject, pr_number=91, head_sha=head)))
    return authority


def offer_ci(fixture, monkeypatch, *, ordinary=False):
    pr = fixture.native.pr
    authority = ci_authority(fixture)
    monkeypatch.setattr(pr_processor, "_get_github_actions_logs", lambda *_a, **_k: "Wrong value in fixture output")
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
        result = engine._process_single_candidate_unified("owner/repo", Candidate("pr", dict(fixture.native.pr), 0), fixture.config, origin="worker")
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
    [(False, kind) for kind in ("upgrade", "upgrade_counters", "upgrade_restart", "review", "ci", "no_change", "stale_ci", "ci_unavailable", "ci_advance", "ci_busy", "ci_conflict", "ci_lost_owner", "published_review", "unknown", "mismatch", "stale", "busy", "unavailable")]
    + [(True, kind) for kind in ("ci", "review", "unknown", "busy", "wrong_request", "missing_check", "wrong_answer", "wrong_refusal")]
    + [("ui", "review"), ("queued", "ci"), (False, "disconnected_ci"), (False, "disconnected_ci_lost_owner")],
    indirect=["published"],
)
def test_original_thread(published, monkeypatch, kind):
    fixture = published
    lost_after_send = kind == "disconnected_ci_lost_owner"
    disconnected = kind == "disconnected_ci" or lost_after_send
    if disconnected:
        kind = "ci"
    source = fixture.case.record
    head = fixture.native.pr["head"]["sha"]
    tested = head
    cloud_ci = kind in ("upgrade", "upgrade_counters", "upgrade_restart", "ci", "no_change", "stale_ci", "ci_unavailable", "ci_advance", "ci_busy", "ci_conflict", "ci_lost_owner")
    stale_publication = kind in ("stale_ci", "ci_unavailable")
    if fixture.queued or kind == "no_change":
        # Prepare B before moving the branch at the selected handoff boundary.
        remote = fixture.case.remote
        head = git(remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit-tree", git(remote, "rev-parse", tested + "^{tree}"), "-p", tested, "-m", "newer PR head")
    original = CommandExecutor.run_command
    calls = fixture.calls
    answer = "NO_CHANGE" if kind in ("no_change", "ci_advance") else "CANNOT_FIX"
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
        if (stale_publication or kind in ("ci", "published_review")) and len(calls) == 1:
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
    if kind in ("upgrade", "upgrade_counters", "upgrade_restart"):
        old, owner = legacy_ci(fixture, monkeypatch)
        fixture.upgraded = True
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
        monkeypatch.setattr(pr_processor, "_get_github_actions_logs", lambda *_a, **_k: "Wrong value in fixture output")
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
    if kind in ("upgrade", "upgrade_counters", "upgrade_restart"):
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
        assert "https://github.com/owner/repo/" + ("runs/1" if kind == "no_change" else "actions/runs/202/attempts/1") in prompt
        assert "NO_CHANGE" in prompt
    if kind == "no_change":
        assert completed.source_commit == head != tested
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
    assert ("Wrong value in fixture output" if cloud_ci else "Correct the retained value regression") in prompt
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
    elif kind == "published_review":
        advanced = git(fixture.case.remote, "rev-parse", source.work_branch)
        assert advanced != head and git(fixture.case.remote, "rev-parse", advanced + "^") == head
        fixture.native.pr["head"]["sha"] = advanced
        route = pr_processor._select_review_repair_route("owner/repo", fixture.native.pr, fixture.native)
        assert route.recovered_origin == json.loads(job.invocation_input)["recovered_origin"], route
    else:
        assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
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
        expected = [(THREAD_ID, prefix, None if kind in ("unknown", "mismatch") else "repair")]
        if kind == "ci":
            expected.append((THREAD_ID, ["repair", *prefix], "review"))
        assert sends == expected


@pytest.mark.parametrize("fault", ["foreign", "missing", "conflict", "stale", "orphan", "unowned", "dispatch", "executor"])
def test_no_marker_fallback(published, monkeypatch, fault):
    fixture = published
    pr = fixture.native.pr
    pr["body"] += f" https://chatgpt.com/codex/tasks/{THREAD_ID}"
    with fixture.store._connect() as db:
        if fault == "orphan":
            pr_processor.WorkflowPrBindingRepository("owner/repo").path.unlink()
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


@pytest.mark.parametrize("fault", ["entered", "entry_race", "intent", "sent", "start", "head", "base", "closed", "merged", "number", "author", "pending", "labels_unavailable", "draft", "unmergeable", "body", "route_changed", "owner", "missing", "conflict", "native", "obsolete", "unavailable"])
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
    if case in ("staged", "lease", "stale", "wrong_ref", "crash_staged", "crash_handoff", "crash_dirty", "crash_head"):
        staged = stage_correction(fixture, head)
        answer = f"PUSHED_COMMIT: {staged}\nACTION_SUMMARY: Corrected fixture output"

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
    valid = crashed or case in ("late", "staged", "lease")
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
    if case in ("late", "staged", "owner"):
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
