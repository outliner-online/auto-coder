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
from auto_coder.local_job_handoff import LocalJobKind, LocalJobStore
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.muse_background_observation import bind_muse_job_observation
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
    with pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(fixture.store, "execution-91")):
        if ordinary:
            monkeypatch.setattr(pr_processor, "current_ci_failure_authority", lambda *_a, **_k: nullcontext(authority))
            monkeypatch.setattr(pr_processor, "_check_github_actions_status", support.authoritative_ci_status(success=False, ids=[1]))

            def detail(*_a, **_k):
                if hasattr(fixture, "advance"):
                    fixture.advance()
                    del fixture.advance
                return SimpleNamespace(failed_checks=[{"name": "fixture"}])

            monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", detail)
            return support.ordinary(fixture, local_repair_context=pr_processor.LocalPRRepairContext(fixture.store, "execution-91"))
        return pr_processor._offer_selected_local_pr_repair("owner/repo", pr, RepairKind.CI_FAILURE, fixture.native, ci_authority=authority, failed_checks=({"name": "fixture"},))


def run_job(fixture, job):
    store = LocalJobStore()
    adapters = build_pr_local_job_adapters(fixture.native, fixture.config, store, repository_path=fixture.root)
    runner = LocalJobRunner(store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters=adapters, job_ids=frozenset({job.job_id}))
    try:
        return runner.poll()
    finally:
        runner.close(wait=True)


@pytest.mark.parametrize(
    "published,kind",
    [(False, kind) for kind in ("review", "ci", "no_change", "stale_ci", "ci_unavailable", "ci_advance", "ci_busy", "ci_conflict", "ci_lost_owner", "published_review", "unknown", "mismatch", "stale", "busy", "unavailable")]
    + [(True, kind) for kind in ("ci", "review", "unknown", "busy", "wrong_request", "missing_check", "wrong_answer", "wrong_refusal")]
    + [("ui", "review"), ("queued", "ci")],
    indirect=["published"],
)
def test_original_thread(published, monkeypatch, kind):
    fixture = published
    source = fixture.case.record
    head = fixture.native.pr["head"]["sha"]
    tested = head
    cloud_ci = kind in ("ci", "no_change", "stale_ci", "ci_unavailable", "ci_advance", "ci_busy", "ci_conflict", "ci_lost_owner")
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
        scratch = fixture.root
        git(scratch, "fetch", "origin", source.work_branch)
        if fixture.queued:
            git(scratch, "fetch", str(remote), head)
        git(scratch, "read-tree", head)
        (scratch / "value.txt").write_text("corrected fixture value\n")
        git(scratch, "add", "value.txt")
        staged = git(scratch, "commit-tree", git(scratch, "write-tree"), "-p", head, "-m", "fixture delivery")
        git(fixture.case.remote, "fetch", str(scratch), staged)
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
    if cloud_ci:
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
            with fixture.store._connect() as db:
                assert db.execute("UPDATE local_job_effects SET evidence='accepted:92' WHERE name='pr_dispatch' AND job_id=?", (source.job_id,)).rowcount == 1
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


@pytest.mark.parametrize("fault", ["none", "foreign", "gap", "assignment", "receipt", "thread", "later_head", "lost_receipt"])
def test_manual_child_verification(published, monkeypatch, tmp_path, fault):
    """Legacy explicit-local correction on a controller-published Cloud PR."""
    from unittest.mock import patch

    from auto_coder import external_correction as external
    from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, CanonicalPRBlockerLedger
    from auto_coder.github_app_reviewer import ReviewerAppIdentity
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
    with (
        patch("auto_coder.local_review_validation.run_llm_prompt", return_value=json.dumps({"thread_dispositions": [_disposition(f.thread.id, "STILL_VALID")]})) as review,
        patch.object(pr_processor, "publish_adversarial_review", return_value=SimpleNamespace(success=True)) as publish,
        patch.object(pr_processor, "resolve_addressed_review_threads") as closure,
        patch.object(pr_processor, "run_adversarial_validation") as broad,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as offer,
        patch.object(pr_processor, "_merge_pr") as merge,
    ):
        processed = support.ordinary(f)
    if fault in {"lost_receipt", "later_head"}:
        assert "Local repair verification failed" in str(processed.actions_taken), processed.actions_taken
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
    assert ledger.get_snapshot(*ns).get_blocker_allowance(identity).failed_count == 1
    assert repairs.get(request) == before and jobs.get(source.job_id) == source
    assert jobs.get_effect_strict(source.job_id, source.execution_incarnation, "push").evidence == baseline
    assert jobs.get_effect_strict(before.local_job_id, jobs.get(before.local_job_id).execution_incarnation, "push") is None
    normal_refusal()
