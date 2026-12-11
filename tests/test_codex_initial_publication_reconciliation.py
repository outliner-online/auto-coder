"""Offline observer-to-recovery regressions for initial publication incidents."""

import asyncio
from dataclasses import replace

import httpx
import pytest

from auto_coder.codex_observation import CodexObservationService, PullRequestPresence
from auto_coder.codex_pr_recovery import CodexPRRecoveryMonitor, RecoveryOutcome
from auto_coder.codex_wham_client import CodexWhamClient
from tests.test_codex_pr_recovery import TASK, poll, setup


@pytest.fixture
def boundary(tmp_path, monkeypatch):
    run, observations, _, store, clock, handed_off, monitor = setup(tmp_path)
    github = observations.github
    state = {"prs": [], "head_prs": [], "timeline": [], "details": {}, "posts": [], "turns": [], "payload": {}}

    def get(_client, request):
        assert request.url.host == "chatgpt.com"
        if request.method == "POST":
            state["posts"].append(request.read())
            return httpx.Response(202, json={})
        assert request.method == "GET"
        if request.url.path.endswith("/turns"):
            return httpx.Response(200, json={"turns": state["turns"]})
        assert request.url.path.endswith("/" + TASK)
        return httpx.Response(200, json=state["payload"])

    monkeypatch.setattr("httpx.HTTPTransport.handle_request", get)
    monkeypatch.setattr("auto_coder.codex_wham_client.load_codex_oauth_credentials", lambda **_: type("Credentials", (), {"access_token": "offline", "account_id": "offline"})())
    monkeypatch.setattr(github, "get_issue_timeline_strict", lambda *_: state["timeline"], raising=False)
    monkeypatch.setattr(github, "get_open_pull_requests_strict", lambda *_: state["prs"], raising=False)
    monkeypatch.setattr(github, "get_pull_request_metadata_strict", lambda _, number: state["details"][number], raising=False)

    def exact_heads(repository, head_repository, head_ref):
        assert (repository, head_repository, head_ref) == (run.repo_name, run.publication_head_repository, run.publication_head_ref)
        return state["head_prs"]

    monkeypatch.setattr(github, "get_pull_requests_for_head_strict", exact_heads, raising=False)
    wham = CodexWhamClient()
    monitor.wham = wham
    monitor.observations = CodexObservationService(github, monitor.runs, wham)

    def turn(suffix, role, parent, text=None):
        inner = {"id": f"{TASK}~{suffix}", "role": role, "turn_status": "completed", "previous_turn_id": f"{TASK}~{parent}" if parent else None}
        if text is not None:
            inner["input_items"] = [{"type": "message", "role": "user", "content": [{"content_type": "text", "text": text}]}]
        return inner

    def activity(continued=False, publication="not_created", text="Create PR"):
        turns = [turn("user_1", "user", None, "Implement issue"), turn("asst_1", "assistant", "user_1")]
        if continued:
            turns += [turn("user_2", "user", "asst_1", text), turn("asst_2", "assistant", "user_2")]
        state["turns"] = turns
        state["payload"] = {"task": {"id": TASK, "environment_id": run.environment_id}, "current_user_turn": turns[-2], "current_assistant_turn": turns[-1]}
        turns[-1].update(pull_request_status=publication, pull_request_data=None, direct_push_pushed_commit_sha=None)
        # A success narrative is deliberately powerless.
        turns[-1]["summary"] = "Successfully created the pull request"

    def advance():
        clock.value += 120
        poll(monitor)

    activity()
    return run, store, monitor, state, activity, advance, handed_off


def candidate(run, number=6108, state="closed", body="Fixes #6105"):
    return {"number": number, "state": state, "body": body, "html_url": f"https://github.com/{run.repo_name}/pull/{number}", "head": {"ref": "other-task", "repo": {"full_name": run.repo_name}}, "base": {"ref": run.base_branch, "repo": {"full_name": run.repo_name}}}


@pytest.mark.parametrize("lifecycle", ["closed", "open"])
def test_unrelated_history_cannot_block_existing_one_shot(boundary, monkeypatch, lifecycle):
    run, store, monitor, state, _, advance, _ = boundary
    pr = candidate(run, state=lifecycle)
    state["details"][6108] = pr
    state["prs"] = [pr] if lifecycle == "open" else []
    state["timeline"] = [{"event": "cross-referenced", "source": {"issue": {"number": 6108, "html_url": pr["html_url"], "pull_request": {}}}}]
    # This other Issue's authority is unavailable. It must never be consulted.
    monkeypatch.setattr("auto_coder.codex_pr_attribution.resolve_codex_pr_origin", lambda *_args, **_kwargs: pytest.fail("unrelated candidate reached attribution"))
    poll(monitor)
    assert store.get(run.repo_name, TASK).state is RecoveryOutcome.COMPLETION_GRACE
    advance()
    assert store.get(run.repo_name, TASK).state is RecoveryOutcome.REMINDER_ACCEPTED
    assert len(state["posts"]) == 1
    advance()
    assert len(state["posts"]) == 1


@pytest.mark.parametrize("disposition", ["UNAVAILABLE", "CONFLICT"])
@pytest.mark.parametrize("evidence", ["closing", "head", "task", "connected"])
def test_relevant_unavailable_authority_remains_ambiguous(boundary, monkeypatch, evidence, disposition):
    from auto_coder.codex_pr_attribution import AttributionDisposition, AttributionResult

    run, store, monitor, state, _, advance, _ = boundary
    pr = candidate(run)
    if evidence == "closing":
        pr["body"] = f"Fixes #{run.issue_number}"
    elif evidence == "head":
        pr["head"]["ref"] = run.publication_head_ref
    elif evidence == "task":
        pr["body"] = run.task_url or f"https://chatgpt.com/codex/tasks/{TASK}"
    else:
        state["timeline"] = [{"event": "connected", "source": {"issue": {"number": 6108, "html_url": pr["html_url"], "pull_request": {}}}}]
    state["prs"] = [pr]
    state["details"][6108] = pr
    monkeypatch.setattr("auto_coder.codex_pr_attribution.resolve_codex_pr_origin", lambda *_args, **_kwargs: AttributionResult(AttributionDisposition[disposition]))
    assert monitor.observations.observe(run).pull_request.presence is PullRequestPresence.AMBIGUOUS
    poll(monitor)
    advance()
    assert state["posts"] == []
    assert store.get(run.repo_name, TASK) is None


def test_exact_not_created_surfaces_manual_then_late_pr_reconciles_once(boundary):
    run, store, monitor, state, activity, advance, handed_off = boundary
    poll(monitor)
    advance()
    activity(True)
    advance()
    advance()
    record = store.get(run.repo_name, TASK)
    assert record.state is RecoveryOutcome.ATTENTION_NEEDED
    assert record.reason.startswith("manual_recovery_required:")
    for value in (TASK, f"{TASK}~asst_2", f"{TASK}~user_2", run.publication_head_ref, "transport failure reason unknown", "send budget exhausted", run.publication_head_repository):
        assert value in record.reason
    advance()
    assert len(state["posts"]) == 1
    late = candidate(run, 6121, "open", f"Fixes #{run.issue_number}")
    late["head"]["ref"] = run.publication_head_ref
    state["prs"] = [late]
    state["details"][6121] = late
    advance()
    record = store.get(run.repo_name, TASK)
    assert (record.state, record.pr_number, record.handoff_complete) == (RecoveryOutcome.PR_OBSERVED, 6121, True)
    advance()
    restarted = CodexPRRecoveryMonitor(monitor.runs, monitor.observations, monitor.wham, store, monitor.enqueue_pr, now=monitor.now, retirement_accounting=False)
    poll(restarted)
    assert handed_off == [6121]
    assert len(state["posts"]) == 1


@pytest.mark.parametrize("variation", ["unrelated", "stale", "missing_status", "conflicting_status", "foreign", "incomplete"])
def test_uncertain_continuation_cannot_confirm_absence_or_resend(boundary, variation):
    run, store, monitor, state, activity, advance, _ = boundary
    poll(monitor)
    advance()
    activity(True, text="Please explain" if variation == "unrelated" else "Create PR")
    if variation == "stale":
        state["payload"]["current_assistant_turn"] = state["turns"][1]
    elif variation == "missing_status":
        state["payload"]["current_assistant_turn"].pop("pull_request_status")
    elif variation == "conflicting_status":
        state["payload"]["current_assistant_turn"]["pull_request_status"] = "created"
    elif variation == "foreign":
        state["turns"][-1]["id"] = "task_foreign~asst_2"
    elif variation == "incomplete":
        state["turns"].pop(0)
    advance()
    advance()
    assert store.get(run.repo_name, TASK).state is RecoveryOutcome.REMINDER_ACCEPTED
    assert len(state["posts"]) == 1


def test_changed_expected_head_during_observation_blocks_action(boundary, monkeypatch):
    run, store, monitor, state, _, advance, _ = boundary

    def changed(*_):
        monitor.runs.save(replace(run, publication_head_ref="changed"))
        return []

    monkeypatch.setattr(monitor.observations.github, "get_open_pull_requests_strict", changed)
    result = monitor.observations.observe(run)
    assert result.errors
    asyncio.run(monitor._poll(run, asyncio.Event()))
    assert state["posts"] == []
    assert store.get(run.repo_name, TASK) is None


def test_incomplete_github_read_blocks_send(boundary, monkeypatch):
    run, store, monitor, state, _, advance, _ = boundary

    def unavailable(*_):
        raise PermissionError("offline strict read unavailable")

    monkeypatch.setattr(monitor.observations.github, "get_issue_timeline_strict", unavailable)
    result = monitor.observations.observe(run)
    assert result.pull_request.presence is PullRequestPresence.UNKNOWN
    assert result.errors == ("GitHub observation unavailable: PermissionError",)
    poll(monitor)
    advance()
    assert store.get(run.repo_name, TASK) is None
    assert state["posts"] == []


def test_late_task_url_with_wrong_head_cannot_override_original_role(boundary):
    run, store, monitor, state, activity, advance, handed_off = boundary
    poll(monitor)
    advance()
    activity(True)
    advance()
    advance()
    pr = candidate(run, 6122, "open", f"Fixes #{run.issue_number}\nhttps://chatgpt.com/codex/tasks/{TASK}")
    state["prs"] = [pr]
    state["details"][6122] = pr
    advance()
    assert monitor.observations.observe(run).pull_request.presence is PullRequestPresence.AMBIGUOUS
    assert store.get(run.repo_name, TASK).state is RecoveryOutcome.ATTENTION_NEEDED
    assert handed_off == []
    assert len(state["posts"]) == 1


@pytest.mark.parametrize("conflict", ["issue", "task", "attempt"])
def test_relevant_verified_origin_must_match_original_binding(boundary, monkeypatch, conflict):
    from auto_coder.codex_pr_attribution import AttributionDisposition, AttributionResult, CodexPrOrigin

    run, store, monitor, state, _, advance, _ = boundary
    pr = candidate(run)
    pr["head"]["ref"] = run.publication_head_ref
    state["prs"] = [pr]
    state["details"][6108] = pr
    origin = CodexPrOrigin(run.repo_name, 6108, run.issue_number, run.provider, TASK, run.backend_name, run.attempt, run.launch_identity, "retained", 1)
    origin = replace(origin, **{"issue_number": 6105} if conflict == "issue" else {"task_id": "other-task"} if conflict == "task" else {"attempt": 1})
    monkeypatch.setattr("auto_coder.codex_pr_attribution.resolve_codex_pr_origin", lambda *_args, **_kwargs: AttributionResult(AttributionDisposition.VERIFIED, origin))
    assert monitor.observations.observe(run).pull_request.presence is PullRequestPresence.AMBIGUOUS
    poll(monitor)
    advance()
    assert state["posts"] == []
    assert store.get(run.repo_name, TASK) is None


def test_expected_ref_without_repository_remains_uncertain(boundary):
    run, store, monitor, state, _, advance, _ = boundary
    pr = candidate(run)
    pr["head"] = {"ref": run.publication_head_ref, "repo": None}
    state["prs"] = [pr]
    state["details"][6108] = pr
    assert monitor.observations.observe(run).pull_request.presence is PullRequestPresence.AMBIGUOUS
    poll(monitor)
    advance()
    assert state["posts"] == []
    assert store.get(run.repo_name, TASK) is None


@pytest.mark.parametrize("variation", ["missing", "task_wide", "display_only", "pr_data", "missing_pr_data", "typed_id", "native_status", "diff_conflict", "display_conflict"])
def test_only_exact_native_assistant_metadata_can_confirm_absence(boundary, monkeypatch, variation):
    run, store, monitor, state, activity, advance, _ = boundary
    poll(monitor)
    advance()
    activity(True)
    native = state["payload"]["current_assistant_turn"]
    if variation in {"missing", "task_wide", "display_only"}:
        native.pop("pull_request_status")
        if variation == "task_wide":
            state["payload"]["pull_request_status"] = "not_created"
        elif variation == "display_only":
            # A synthetic summary is an explicit negative input, never a fixture
            # establishing publication metadata or a successful control.
            state["payload"]["task_status_display"] = {"latest_turn_status_display": {"turn_status": "completed"}, "latest_turn_pr_status": "not_created"}
    elif variation == "pr_data":
        native["pull_request_data"] = {"url": "https://github.com/owner/repo/pull/6127"}
    elif variation == "missing_pr_data":
        native.pop("pull_request_data")
    elif variation == "native_status":
        native["turn_status"] = "in_progress"
    elif variation == "diff_conflict":
        state["payload"]["current_diff_task_turn"] = {**native, "pull_request_status": "created"}
    elif variation == "display_conflict":
        state["payload"]["task_status_display"] = {"latest_turn_status_display": {"turn_status": "in_progress"}}
    else:
        get_task = monitor.wham.get_task

        def mismatched(task_id):
            task = get_task(task_id)
            return replace(task, current_assistant_turn=replace(task.current_assistant_turn, id=f"{TASK}~other"))

        monkeypatch.setattr(monitor.wham, "get_task", mismatched)
    advance()
    advance()
    assert store.get(run.repo_name, TASK).state is RecoveryOutcome.REMINDER_ACCEPTED
    assert len(state["posts"]) == 1


@pytest.mark.parametrize("other", ["none", "historical_and_current", "other_issue", "other_repository", "foreign_closing"])
def test_exact_task_url_unresolved_blocks_recovery_without_claiming_ownership(boundary, other):
    from auto_coder.codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository

    run, store, monitor, state, _, advance, handed_off = boundary
    pr = candidate(run, 6130, "open", f"https://chatgpt.com/codex/tasks/{TASK}")
    if other == "other_issue":
        pr["body"] += "\nFixes #6105"
    elif other in {"other_repository", "foreign_closing"}:
        pr["base"]["repo"]["full_name"] = "elsewhere/repo"
        pr["html_url"] = "https://github.com/elsewhere/repo/pull/6130"
        if other == "foreign_closing":
            pr["body"] += f"\nFixes #{run.issue_number}"
    elif other == "historical_and_current":
        historical = candidate(run)
        unrelated = candidate(run, 6140, "open", "Fixes #6107")
        state["details"].update({6108: historical, 6140: unrelated})
        state["prs"] = [unrelated]
        state["timeline"] = [{"event": "cross-referenced", "source": {"issue": {"number": 6108, "html_url": historical["html_url"], "pull_request": {}}}}]
    state["prs"].append(pr)
    state["details"][6130] = pr
    result = monitor.observations.observe(run)
    assert (result.pull_request.presence, result.pull_request.number, result.errors) == (PullRequestPresence.AMBIGUOUS, None, ())
    poll(monitor)
    advance()
    assert store.get(run.repo_name, TASK) is None
    assert state["posts"] == []
    assert handed_off == []
    assert CodexPrAttributionRepository(run.repo_name).get(6130).disposition is AttributionDisposition.UNRESOLVED


@pytest.mark.parametrize("changed", ["body", "head"])
def test_durable_origin_remains_relevant_without_mutable_markers(boundary, changed):
    run, _, monitor, state, _, _, _ = boundary
    pr = candidate(run, 6127, "open", f"Fixes #{run.issue_number}")
    pr["head"]["ref"] = run.publication_head_ref
    state["prs"] = [pr]
    state["details"][6127] = pr
    assert monitor.observations.observe(run).pull_request.presence is PullRequestPresence.PR_PRESENT
    # This closed PR has neither a timeline edge nor an open-list entry.
    state["prs"] = []
    pr["state"] = "closed"
    pr["body"] = "Edited description"
    if changed == "head":
        pr["head"]["ref"] = "different-head"
    result = monitor.observations.observe(run)
    assert result.errors == ()
    assert result.pull_request.presence is (PullRequestPresence.PREVIOUSLY_PUBLISHED if changed == "body" else PullRequestPresence.AMBIGUOUS)


def test_unlinked_closed_exact_head_is_not_negative_publication_evidence(boundary):
    run, store, monitor, state, _, advance, handed_off = boundary
    pr = candidate(run, 6127, "closed", f"Fixes #{run.issue_number}")
    pr["head"]["ref"] = run.publication_head_ref
    state["head_prs"] = [pr]
    state["details"][6127] = pr
    poll(monitor)
    record = store.get(run.repo_name, TASK)
    assert (record.state, record.pr_number, record.handoff_complete) == (RecoveryOutcome.PR_OBSERVED, 6127, True)
    advance()
    assert state["posts"] == []
    assert handed_off == []


def test_published_native_control_overrides_provider_not_created(boundary):
    run, store, monitor, state, activity, advance, handed_off = boundary
    activity(True)
    pr = candidate(run, 6127, "open", f"Fixes #{run.issue_number}")
    pr["head"]["ref"] = run.publication_head_ref
    state["prs"] = [pr]
    state["details"][6127] = pr
    assert monitor.observations.observe(run).execution.publication_status == "not_created"
    poll(monitor)
    assert store.get(run.repo_name, TASK).state is RecoveryOutcome.PR_OBSERVED
    assert handed_off == [6127]
    advance()
    assert state["posts"] == []


@pytest.mark.parametrize("change", ["late_pr", "github_unavailable", "binding", "superseded", "assistant"])
def test_terminal_absence_refreshes_after_bounded_graph_read(boundary, monkeypatch, change):
    run, store, monitor, state, activity, advance, handed_off = boundary
    poll(monitor)
    advance()
    activity(True)
    advance()  # Anchor the exact continuation's grace period.
    original = monitor.wham.get_task_turns
    changed = False

    def graph(task_id, **kwargs):
        nonlocal changed
        turns = original(task_id, **kwargs)
        if not changed:
            changed = True
            if change == "late_pr":
                pr = candidate(run, 6127, "open", f"Fixes #{run.issue_number}")
                pr["head"]["ref"] = run.publication_head_ref
                state["prs"] = [pr]
                state["details"][6127] = pr
            elif change == "github_unavailable":

                def unavailable(*_):
                    raise PermissionError("strict read unavailable")

                monkeypatch.setattr(monitor.observations.github, "get_open_pull_requests_strict", unavailable)
            elif change == "binding":
                monitor.runs.save(replace(run, publication_head_ref="changed"))
            elif change == "superseded":
                monitor.runs.save(replace(run, attempt=run.attempt + 1, task_id="task_e_11111111111111111111111111111111"))
            else:
                state["payload"]["current_assistant_turn"] = {"id": f"{TASK}~new", "role": "assistant", "turn_status": "in_progress"}
        return turns

    monkeypatch.setattr(monitor.wham, "get_task_turns", graph)
    advance()
    assert changed
    assert store.get(run.repo_name, TASK).state is RecoveryOutcome.REMINDER_ACCEPTED
    assert len(state["posts"]) == 1
    if change == "late_pr":
        advance()
        assert store.get(run.repo_name, TASK).state is RecoveryOutcome.PR_OBSERVED
        assert handed_off == [6127]
        assert len(state["posts"]) == 1


@pytest.mark.parametrize("change", ["body_only", "head", "repository", "task", "attempt", "receipt", "retired_role", "conflict", "unavailable"])
def test_retained_publication_revalidates_role_when_fresh_markers_are_unresolved(boundary, monkeypatch, change):
    import json

    from auto_coder.codex_pr_attribution import AttributionDisposition, AttributionResult, CodexPrAttributionRepository
    from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository

    run, store, monitor, state, _, _, handed_off = boundary
    number = 6127
    pr = candidate(run, number, "open", f"Fixes #{run.issue_number}")
    pr["head"]["ref"] = run.publication_head_ref
    state["prs"] = [pr]
    state["details"][number] = pr
    assert monitor.observations.observe(run).pull_request.presence is PullRequestPresence.PR_PRESENT
    registry = CodexPrAttributionRepository(run.repo_name)
    original = registry.get(number)
    ledger = WorkflowPrBindingRepository(run.repo_name)
    role = ledger.get_by_pr(number)
    # Latest main intentionally returns UNRESOLVED when current closing markers
    # vanish. The ordinary observer must independently revalidate the retained
    # confirmed role; it must not turn that result into blanket permission.
    disposition = {"conflict": AttributionDisposition.CONFLICT, "unavailable": AttributionDisposition.UNAVAILABLE}.get(change, AttributionDisposition.UNRESOLVED)
    monkeypatch.setattr("auto_coder.codex_pr_attribution.resolve_codex_pr_origin", lambda *_args, **_kwargs: AttributionResult(disposition))
    state["prs"] = []
    pr.update(state="closed", body="Edited description")
    state["head_prs"] = [pr]
    if change == "head":
        pr["head"]["ref"] = "other-head"
    elif change == "repository":
        pr["base"]["repo"]["full_name"] = "other/repository"
    elif change in {"task", "attempt"}:
        data = json.loads(registry.path.read_text())
        data["bindings"][str(number)]["task_id" if change == "task" else "attempt"] = "other-task" if change == "task" else run.attempt + 1
        registry.path.write_text(json.dumps(data))
    elif change == "receipt":

        def unavailable_receipt(*_args, **_kwargs):
            raise PermissionError("Current source receipt unavailable")

        monkeypatch.setattr("auto_coder.managed_implementation_handoff.require_cloud_issue_receipt", unavailable_receipt)
    elif change == "retired_role":
        ledger.retire(role.binding.binding_id)
    result = monitor.observations.observe(run)
    assert result.errors == ()
    assert result.pull_request.presence is (PullRequestPresence.PREVIOUSLY_PUBLISHED if change == "body_only" else PullRequestPresence.AMBIGUOUS)
    poll(monitor)
    if change == "body_only":
        record = store.get(run.repo_name, TASK)
        assert (record.state, record.pr_number, record.handoff_complete) == (RecoveryOutcome.PR_OBSERVED, number, True)
        assert registry.get(number) == original
        assert ledger.get_by_pr(number) == role
    else:
        assert store.get(run.repo_name, TASK) is None
    assert state["posts"] == []
    assert handed_off == []
