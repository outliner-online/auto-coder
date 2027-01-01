"""Offline operator CLI against real job, dispatch, adoption, role and owner stores."""

import json
from dataclasses import replace
from functools import partial
from html import unescape
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from click.testing import CliRunner

from auto_coder.automation_config import AutomationConfig
from auto_coder.cli import main
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_context import extract_linked_issues_from_pr_body, merge_closing_issue_references
from auto_coder.issue_job_finalizer import IssueJobFinalizer, PrCreationEvidence, publication_attempt_marker
from auto_coder.local_job_handoff import LocalJobKind, LocalJobState, LocalJobStore
from auto_coder.local_job_workspace_cleanup import authenticated_successful_disposition
from auto_coder.opensandbox_ci_repair import original_publication
from auto_coder.opensandbox_issue import OPENSANDBOX_DURABLE_OUTPUT, OPENSANDBOX_PROVIDER, _Broker
from auto_coder.opensandbox_session_binding import SessionPublication
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition
from tests.test_controller_issue_pr_auth import RenewableProvider
from tests.test_issue_job_finalizer import _publication_authority, _retained_publication, admitted_job

REPO = "outliner-online/outliner"
HEAD = "c4e3b7d8910f4ebf9dde8a024bbec8ecfd6b30bd"
LEGACY = "Failed to create PR for issue #6300: GitHub request failed: remote_error"


HOST = "host-operator:" + "a" * 64


def invoke_retry(monkeypatch, record, head, visible, posts, case, *, operator_client=None):
    """Drive the root command and real controller transport with local native responses."""
    repo = record.repository
    prefix = f"/repos/{repo}"
    provider = RenewableProvider()
    if case == "missing_auth":
        provider.tokens = ["", ""]
    github = GitHubClient(auth_provider=provider, repository=repo)
    github.get_pr_closing_issues = lambda *_: [record.target_number]
    branch_reads = []
    late = case in {"late_during_send", "late_lookup_failure", "late_disappears", "late_replaced"}

    def respond(_transport, request):
        path = request.url.path
        if path == "/moved":
            pytest.fail("Retry followed a redirect")
        if operator_client is not None:
            assert path not in {"/user", prefix}
            assert request.headers["Authorization"].startswith("Bearer installation-")
        if request.method == "GET":
            if path == "/user":
                return httpx.Response(200, json={"type": "User", "login": "operator"})
            if path == prefix:
                return httpx.Response(200, json={"full_name": repo, "permissions": {"push": case != "unauthorized"}})
            if case == "missing_auth":
                pytest.fail("Anonymous publication lookup")
            if path == prefix + "/pulls":
                assert request.url.params["head"] == repo.split("/")[0] + ":" + record.work_branch
                assert request.url.params["state"] == "all"
                branch_reads.append(path)
                if case in {"malformed_link", "foreign_link", "gap", "filter", "paged", "page_conflict", "lost_auth", "last_only"} and "page" not in request.url.params:
                    target = "https://api.github.com/repositories/1/pulls?page=2"
                    if case == "foreign_link":
                        target = "https://api.github.com/repos/other/repo/pulls?page=2"
                    if case == "filter":
                        target += "&state=open"
                    if case == "gap":
                        target = target.replace("page=2", "page=3")
                    if case == "lost_auth":
                        provider.tokens = ["", ""]
                    relation = "last" if case == "last_only" else "next"
                    link = "broken" if case == "malformed_link" else f'<{target}>; rel="{relation}"'
                    return httpx.Response(200, json=[visible] if case == "page_conflict" else [], headers={"Link": link})
                if "page" in request.url.params:
                    assert request.url.params["page"] == "2" and request.url.params["per_page"] == "100"
                    if case not in {"paged", "page_conflict"}:
                        pytest.fail("Followed an invalid or unauthenticated page")
                    return httpx.Response(200, json=[visible if case == "paged" else {**visible, "number": 99}])
                if len(branch_reads) >= 3:
                    if case == "late_lookup_failure":
                        return httpx.Response(503, json={})
                    if case == "late_disappears":
                        visible.clear()
                    if case == "late_replaced":
                        visible["number"] = 18
                if case == "association_conflict" and len(branch_reads) > 1:
                    return httpx.Response(200, json=[visible, {**visible, "number": 99}])
                if case == "lookup" or (case == "last_lookup" and len(branch_reads) == 2):
                    return httpx.Response(503, json={})
                if late and len(branch_reads) == 1:
                    return httpx.Response(200, json=[])
                return httpx.Response(200, json=[visible] * (2 if case == "duplicate" else 1) if visible else [])
            if path == prefix + f"/commits/{head}/pulls":
                if case == "paged":
                    return httpx.Response(200, json=[])
                if case in {"truncated", "commit_conflict"}:
                    if "page" in request.url.params:
                        assert request.url.params["per_page"] == "100"
                        return httpx.Response(200, json=[{"number": 99}] if case == "commit_conflict" else [])
                    target = str(request.url).split("?")[0]
                    link = f'<{target}?page=2>; rel="next"'
                    if case == "truncated":
                        link += f', <{target}?page=3>; rel="last"'
                    return httpx.Response(200, json=[], headers={"Link": link})
                if case == "commit_lookup":
                    return httpx.Response(503, json={})
                if late and len(branch_reads) == 1:
                    return httpx.Response(200, json=[])
                return httpx.Response(200, json=[{"number": 99}] if case == "conflict" else [visible] if visible else [])
            if path == prefix + "/git/ref/heads/" + record.work_branch:
                return httpx.Response(200, json={"ref": "refs/heads/" + record.work_branch, "object": {"type": "commit", "sha": "f" * 40 if (case == "last_head" and branch_reads) or (case == "rest_race" and posts) else head}})
            if path in {prefix + "/pulls/17", prefix + "/pulls/18"}:
                return httpx.Response(200, json=visible)
            if case == "summary_pr_reference" and path == prefix + "/issues/42":
                return httpx.Response(200, json={"number": 42, "pull_request": {}})
            assert path == prefix + f"/issues/{record.target_number}", path
            return httpx.Response(200, json={"number": record.target_number, "title": "Retained implementation"})
        assert (request.method, path) == ("POST", prefix + "/pulls")
        assert request.headers["Authorization"] == "Bearer installation-two"
        payload = json.loads(request.read())
        posts.append(payload)
        if case in {"redirect_307", "redirect_308"}:
            return httpx.Response(int(case[-3:]), headers={"Location": "/moved", "X-GitHub-Request-Id": "T655:91"}, json=publication(record, head))
        if case == "remote_error":
            return httpx.Response(502, headers={"X-GitHub-Request-Id": "T655:91"}, json={"message": "private error"})
        if case == "lost":
            raise httpx.ReadTimeout("private timeout", request=request)
        visible.update(publication(record, head))
        visible["body"] = payload["body"]
        if case == "changed_after":
            visible["head"]["sha"] = "f" * 40
        return httpx.Response(201, json=visible)

    def forbidden(*args, **kwargs):
        pytest.fail("Retry invoked a model or repeated implementation, commit or push")

    with monkeypatch.context() as scope, _publication_authority(record, github) as native:
        scope.setattr(httpx.HTTPTransport, "handle_request", respond)
        scope.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", forbidden)
        scope.setattr("auto_coder.issue_job_finalizer.git_commit_with_retry", forbidden)
        scope.setattr("auto_coder.issue_job_finalizer.git_push", forbidden)
        scope.setattr(LocalJobStore, "mark_provider_entered", forbidden)
        scope.setattr("auto_coder.util.gh_cache.create_controller_client", lambda repository, **kw: github if repository == repo else native)
        if case == "preparation":

            def fail_preparation(*_):
                raise RuntimeError("preparation failed")

            scope.setattr(github, "get_issue_strict", fail_preparation)
        if operator_client is not None:
            from auto_coder.issue_processor import publish_issue_job_pr

            scope.delenv("GITHUB_TOKEN", raising=False)
            scope.delenv("GH_TOKEN", raising=False)
            store = LocalJobStore()
            publisher = partial(publish_issue_job_pr, github=github, config=AutomationConfig(repo_name=repo), store=store)
            finalizer = IssueJobFinalizer(store, ImplementationSlotRepository(repo, 1), github.find_pr_by_head_branch_strict, publisher, github=github)
            return finalizer.retry_pr_creation(record, head, operator_client)
        selector = ["--job", record.job_id] if case == "late" else ["--issue", str(record.target_number)]
        return CliRunner().invoke(main, ["pr-safety", "retry-issue-pr-creation", "--repo", repo, *selector, "--expected-head", head], env={"GITHUB_TOKEN": "fixture-operator"})


def publication(record, head):
    return {
        "number": 17,
        "state": "open",
        "merged": False,
        "user": {"login": "alice", "id": 42, "type": "User"},
        "body": f"{publication_attempt_marker(record.job_id)}\nCloses #{record.target_number}",
        "head": {"repo": {"full_name": record.repository}, "ref": record.work_branch, "sha": head},
        "base": {"repo": {"full_name": record.repository}, "ref": record.implementation_target_branch, "sha": record.source_commit},
    }


def test_retry_renders_retained_summary_as_literal_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = f"ACTION_SUMMARY: Updated review related to #42. Fixed GH-42 and closed https://github.com/{REPO}/issues/42. Printed </pre> & **done**."
    store, slots, claim = _retained_publication(tmp_path, monkeypatch, REPO, head=HEAD, output=output)
    record = store.get(claim.record.job_id)
    initial = IssueJobFinalizer(store, slots, lambda *_: None, lambda *_: PrCreationEvidence("unknown", LEGACY), github=admitted_job(REPO, record.target_number).github)
    assert initial.finalize(record.job_id).disposition == "pending"

    posts = []
    result = invoke_retry(monkeypatch, record, HEAD, {}, posts, "summary_pr_reference")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["pr_number"] == 17
    assert len(posts) == 1
    body = posts[0]["body"]
    assert unescape(body.split("<pre>", 1)[1].split("</pre>", 1)[0]) == output
    assert extract_linked_issues_from_pr_body(body) == [record.target_number]
    assert merge_closing_issue_references(body, REPO) == {(REPO, record.target_number)}


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "preparation",
        "missing_auth",
        "lost_auth",
        "paged",
        "page_conflict",
        "truncated",
        "commit_conflict",
        "rest_race",
        "association_conflict",
        "malformed_link",
        "last_only",
        "foreign_link",
        "filter",
        "gap",
        "git_race",
        "late",
        "late_during_send",
        "late_lookup_failure",
        "late_disappears",
        "late_replaced",
        "redirect_307",
        "redirect_308",
        "second_closure",
        "qualified_closure",
        "title_closure",
        "ordinary_mention",
        "lost",
        "remote_error",
        "accepted",
        "owner",
        "selector",
        "wrong_base",
        "wrong_repo",
        "wrong_issue",
        "changed",
        "missing",
        "last_head",
        "conflict",
        "duplicate",
        "unmarked",
        "wrong_sha",
        "closed",
        "lookup",
        "last_lookup",
        "commit_lookup",
        "unauthorized",
        "changed_after",
    ],
)
def test_retained_opensandbox_cli(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    for key in ("ISSUE", "SESSION_ISSUE"):
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_" + key, REPO + "#6300")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_PR", REPO + "#17")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", "fixture@sha256:" + "e" * 64)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(tmp_path / "fixture.sock"))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", "1001")
    bindings = []
    monkeypatch.setattr(_Broker, "bind_session", lambda _, binding: bindings.append(binding))
    store, slots, claim = _retained_publication(tmp_path, monkeypatch, REPO, number=6300, attempt="2", execution_id="d" * 32, backend=OPENSANDBOX_PROVIDER, head=HEAD, branch="issue-6300-attempt-2", output=OPENSANDBOX_DURABLE_OUTPUT)
    record = store.get(claim.record.job_id)
    job, execution = record.job_id, record.execution_incarnation
    native = admitted_job(REPO, 6300).github
    initial = IssueJobFinalizer(store, slots, lambda *_: None, lambda *_: PrCreationEvidence("unknown", LEGACY), github=native)
    assert initial.finalize(job).disposition == "pending"
    store = LocalJobStore()

    def effect(name):
        return store.get_effect_strict(job, execution, name)

    assert effect("pr_dispatch").evidence == LEGACY
    assert effect("pr").evidence == "PR creation is not authoritatively confirmed"
    commit, push = effect("commit"), effect("push")
    posts = []
    restarted = IssueJobFinalizer(store, slots, lambda *_: None, lambda *_: pytest.fail("automatic resend"), github=native)
    assert restarted.finalize(job).disposition == "pending"
    assert effect("pr").evidence == "PR creation is not authoritatively confirmed"
    visible = (
        publication(record, HEAD)
        if case
        in {
            "paged",
            "page_conflict",
            "association_conflict",
            "late",
            "late_during_send",
            "late_lookup_failure",
            "late_disappears",
            "late_replaced",
            "second_closure",
            "qualified_closure",
            "title_closure",
            "ordinary_mention",
            "unmarked",
            "wrong_sha",
            "closed",
            "duplicate",
            "conflict",
            "wrong_base",
            "wrong_repo",
            "wrong_issue",
        }
        else {}
    )
    if case == "owner":
        slots.release(ImplementationOwner("issue", 6300))
        assert slots.reserve_new(ImplementationOwner("issue", 6300))
    if case == "accepted":
        assert store.record_effect(claim, "pr_dispatch", "completed", "accepted:91")
    if case == "selector":
        monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_SESSION_ISSUE", raising=False)
        monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_REPOSITORY", raising=False)
    if case == "wrong_base":
        visible["base"]["ref"] = "other"
    if case == "wrong_repo":
        visible["head"]["repo"]["full_name"] = "other/outliner"
    if case == "wrong_issue":
        visible["body"] = visible["body"].replace("#6300", "#6301")
    if case == "second_closure":
        visible["body"] += "\nCloses #6301"
    if case == "qualified_closure":
        visible["body"] += ", other/project#6300"
    if case == "title_closure":
        visible["title"] = "Fixes https://github.com/outliner-online/outliner/issues/6301"
    if case == "ordinary_mention":
        visible["body"] += "\nRelated issue #6301"
    if case == "unmarked":
        visible["body"] = "Closes #6300"
    if case == "wrong_sha":
        visible["head"]["sha"] = "f" * 40
    if case == "closed":
        visible["state"] = "closed"
    if case in {"changed", "missing", "git_race"}:
        original = IssueJobFinalizer._git

        reads = []

        def drift(workspace, *args):
            result = original(workspace, *args)
            if args[0] == "ls-remote":
                reads.append(args)
                if case != "git_race" or len(reads) > 1:
                    result.stdout = "" if case == "missing" else result.stdout.replace(HEAD, "f" * 40)
            return result

        monkeypatch.setattr(IssueJobFinalizer, "_git", staticmethod(drift))
    collector = get_trace_collector()
    collector.clear()
    result = invoke_retry(monkeypatch, record, HEAD, visible, posts, case)
    success = case in {"success", "paged", "late", "late_during_send", "ordinary_mention", "selector"}
    assert result.exit_code == (0 if success else 1), (result.output, result.exception)
    assert len(posts) == int(case in {"success", "selector", "lost", "changed_after", "rest_race", "remote_error", "redirect_307", "redirect_308"}), result.output
    assert (effect("commit"), effect("push")) == (commit, push)
    assert effect("operator_recovery") is None
    assert store.get(job).execution_incarnation == execution
    events = [event for event in collector.get_snapshot(repository=REPO, item_type="issue", item_number=6300).events if event.stage_id == "issue.local-publication-finalization" and event.kind == EventKind.STAGE_RESULT]
    assert [event.outcome for event in events] == ["completed" if success else "deferred"]
    assert events[0].facts["pr_creation_retry"] is True
    assert events[0].facts["job_id"] == job
    if case in {"success", "lost"}:
        from tests.test_dashboard_observability import _mounted_detail

        with patch("auto_coder.dashboard.ui") as ui:
            diagram = _mounted_detail(ui, "issue", 6300, REPO)
        assert "Operator Issue PR creation retry" in diagram
        assert f"outcome: {events[0].outcome}" in diagram
    owner = next(row for row in slots.snapshot().owners if row.owner == ImplementationOwner("issue", 6300))
    role = initial.publication_ledger(REPO, store).get_by_pr(17)
    if not success:
        assert role.binding is None and owner.implementation_prs == () and bindings == []
        assert effect("association") is None and effect("opensandbox_session") is None
        assert store.get(job).state == LocalJobState.DOWNSTREAM_EFFECTS_PENDING
        if case in {"preparation", "last_lookup", "last_head", "missing_auth", "lost_auth", "git_race", "missing"}:
            assert (effect("pr_dispatch").state, effect("pr_dispatch").evidence) == ("indeterminate", LEGACY)
            assert restarted.finalize(job).disposition == "pending"
            assert effect("pr").evidence == "PR creation is not authoritatively confirmed"
            assert effect("push") == push
        if case == "accepted":
            assert effect("pr_dispatch").evidence == "accepted:91"
        if case in {"late_lookup_failure", "late_disappears", "late_replaced"}:
            dispatch = effect("pr_dispatch")
            assert (dispatch.state, dispatch.evidence) == ("completed", "reconciled:17")
            assert initial.publication_ledger(REPO, store).get_by_pr(18).binding is None
            assert invoke_retry(monkeypatch, store.get(job), HEAD, {}, posts, "success").exit_code == 1
            assert effect("pr_dispatch") == dispatch and not posts and not bindings
        if case in {"remote_error", "redirect_307", "redirect_308"}:
            dispatch = effect("pr_dispatch")
            assert dispatch.state == "indeterminate"
            details = json.loads(dispatch.evidence)
            expected = (502, "remote_error") if case == "remote_error" else (int(case[-3:]), "redirect")
            assert (details["status"], details["classification"]) == expected
            assert (details["github_request_id"], details["delivery"]) == ("T655:91", "http_response_received")
            assert "private error" not in dispatch.evidence + result.output
        if case == "lost":
            dispatch = effect("pr_dispatch")
            assert dispatch.state == "indeterminate"
            assert json.loads(dispatch.evidence)["delivery"] == "indeterminate_after_possible_send"
            assert "private timeout" not in dispatch.evidence
            assert json.loads(effect("pr_create_retry").evidence)[0]["previous_evidence"] == LEGACY
            with patch.object(native, "get_branch_tip_sha_strict", return_value=HEAD, create=True), patch.object(native, "get_pull_requests_for_head_strict", return_value=[], create=True), patch.object(native, "get_pull_request_numbers_for_commit", return_value=[], create=True):
                assert IssueJobFinalizer(LocalJobStore(), slots, lambda *_: None, lambda *_: pytest.fail("automatic resend"), github=native).finalize(job).disposition == "pending"
            assert effect("pr_dispatch") == dispatch
            assert invoke_retry(monkeypatch, record, HEAD, visible, posts, "success").exit_code == 0
            assert len(posts) == 2 and len(bindings) == 1
            assert json.loads(effect("pr_create_retry").evidence)[1]["previous_evidence"] == dispatch.evidence
        return
    assert json.loads(result.stdout)["pr_number"] == 17
    assert json.loads(effect("pr_create_retry").evidence) == [{"operator": "operator", "head": HEAD, "previous_state": "indeterminate", "previous_evidence": LEGACY}]
    if posts:
        assert (posts[0]["head"], posts[0]["base"]) == (record.work_branch, "main")
        assert publication_attempt_marker(job) in posts[0]["body"]
        assert "<!-- auto-coder:local-llm -->" in posts[0]["body"] and "Closes #6300" in posts[0]["body"]
    assert role.disposition == WorkflowBindingDisposition.CONFIRMED
    assert role.binding.publication_attempt == job and role.binding.implementation_adoption == record.adopted_specification_id
    assert owner.implementation_prs == (17,)
    assert effect("pr_dispatch").evidence == ("accepted:17" if posts else "reconciled:17")
    assert effect("opensandbox_session").evidence == f"17:{HEAD}"
    assert authenticated_successful_disposition(store, store.get(job)) == (record.result_reference, f"published:17:{HEAD}")
    repair = replace(record, kind=LocalJobKind.PR_CI_FAILURE, target_number=17)
    assert bindings == [SessionPublication(REPO, 6300, job, execution, record.source_commit, 17, record.work_branch, HEAD)]
    assert original_publication(store, repair, REPO, record.work_branch) == bindings[0]


@pytest.mark.parametrize("operator", ["", "  ", None])
def test_worker_refuses_missing_operator(tmp_path, monkeypatch, operator):
    monkeypatch.chdir(tmp_path)
    store, slots, claim = _retained_publication(tmp_path, monkeypatch, REPO)
    record = store.get(claim.record.job_id)
    client = SimpleNamespace(issue_publication_operator_strict=lambda repo: operator)
    result = invoke_retry(monkeypatch, record, "b" * 40, {}, [], "success", operator_client=client)
    assert result.disposition == "pending"
    assert "Authenticated operator identity is unavailable" in result.diagnostic
    assert store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_create_retry") is None


def test_non_retry_commit_correlation_preserves_link_controls(monkeypatch):
    requests = []
    resource = f"https://api.github.com/repos/{REPO}/commits/{HEAD}/pulls"

    def respond(_transport, request):
        requests.append(str(request.url))
        if len(requests) == 1:
            link = f'<https://api.github.com/repositories/1/commits/{HEAD}/pulls?page=3&per_page=50>; rel="next"'
            return httpx.Response(200, json=[{"number": 17}], headers={"Link": link})
        return httpx.Response(200, json=[{"number": 18}])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    github = GitHubClient(auth_provider=RenewableProvider(), repository=REPO)
    assert github.get_pull_request_numbers_for_commit(REPO, HEAD) == [17, 18]
    assert requests == [resource + "?per_page=100", resource + "?page=3&per_page=50"]
