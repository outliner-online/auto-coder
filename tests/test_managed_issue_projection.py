"""Exercise managed product Issue readback across separate controller instances and lost remote writes."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.managed_issue_projection import DesiredIssueProjection, ManagedIssueProjector
from auto_coder.specification_cleanup import CleanupResult
from auto_coder.specification_cleanup_state import CleanupRecord
from auto_coder.specification_work_state import AdoptedRevision, FinalTarget, TerminalDecision, WorkConflict
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC

A, B, H, MERGED, CLEAN = (c * 40 for c in "abcde")


class ProjectionGitHub:
    def __init__(self, repository, repository_id, number, *, already_closed=False):
        self.repository = repository
        self.repo = {"id": repository_id, "full_name": repository}
        self.number = number
        self.issue = {"id": 1000 + number, "number": number, "url": f"https://api.github.com/repos/{repository}/issues/{number}", "state": "closed" if already_closed else "open", "state_reason": "completed" if already_closed else None, "body": "Keep the original Objective unchanged."}
        self.comments, self.events, self.writes = [], [], []
        self.lose_create = self.lose_edit = self.lose_close = self.hide_comments = False
        self.on_create = self.on_edit = self.on_close = lambda: None
        self.timeline_error = False
        self.actor = ControllerIdentity("controller[bot]", account_id=141, app_id=94)
        if already_closed:
            self.events.append({"id": 1, "event": "closed", "actor": {"id": 57}})

    def _assert_repo(self, owner, repo):
        assert owner + "/" + repo == self.repository

    def api_for(self, repository, *, required_permissions, **kwargs):
        assert repository == self.repository
        if required_permissions == {"issues": "write"}:
            return SimpleNamespace(issues=SimpleNamespace(update=self.close))
        assert required_permissions == {"issues": "read"} and kwargs.get("extra_headers") == {"Cache-Control": "no-cache"}
        return SimpleNamespace(repos=SimpleNamespace(get=self.get_repository), issues=SimpleNamespace(get=self.get_issue))

    def get_repository(self, owner, repo):
        self._assert_repo(owner, repo)
        return dict(self.repo)

    def get_issue(self, owner, repo, n):
        self._assert_repo(owner, repo)
        assert n == self.number
        return dict(self.issue)

    def get_authenticated_controller_identity(self, repo):
        assert repo == self.repository
        return self.actor

    def get_issue_comments_strict(self, repo, n):
        assert (repo, n) == (self.repository, self.number)
        return [] if self.hide_comments else deepcopy(self.comments)

    def get_issue_timeline_strict(self, repo, n):
        assert (repo, n) == (self.repository, self.number)
        if self.timeline_error:
            raise OSError("Timeline unavailable")
        return deepcopy(self.events)

    def add_comment_to_issue(self, repo, n, body):
        assert (repo, n) == (self.repository, self.number)
        self.writes.append(("create", n, body))
        self.comments.append({"id": 5000 + len(self.comments), "user": {"id": self.actor.account_id, "login": self.actor.login}, "body": body})
        self.on_create()
        if self.lose_create:
            self.lose_create = False
            raise TimeoutError("Lost create response")

    def update_comment_for_issue(self, repo, comment_id, body):
        assert repo == self.repository
        comment = next(item for item in self.comments if item["id"] == comment_id)
        assert comment["user"]["id"] == self.actor.account_id
        self.writes.append(("edit", comment_id, body))
        comment["body"] = body
        self.on_edit()
        if self.lose_edit:
            self.lose_edit = False
            raise TimeoutError("Lost edit response")

    def close(self, owner, repo, n, *, state, state_reason):
        self._assert_repo(owner, repo)
        assert n == self.number and state == "closed"
        self.issue.update(state=state, state_reason=state_reason)
        self.writes.append(("close", n, state_reason))
        self.events.append({"id": len(self.events) + 1, "event": "closed", "actor": {"id": self.actor.account_id}})
        self.on_close()
        if self.lose_close:
            self.lose_close = False
            raise TimeoutError("Lost close response")

    def reopen(self):
        self.issue.update(state="open", state_reason="reopened")
        self.events.append({"id": len(self.events) + 1, "event": "reopened", "actor": {"id": 92}})


def projection(*, kind="pr", cleanup="pending", reason=""):
    revisions = tuple(AdoptedRevision(f"adoption-{i}", PRODUCT, 17, PAIR, SPEC, 24 + i, H, sha, "changes/17.md") for i, sha in enumerate((A, B)))
    if kind == "cancelled":
        terminal = TerminalDecision(PRODUCT, 17, "cancelled", "cancel-17", revisions[-1].adoption_id, None, "", "Operator stopped this work")
    else:
        target = FinalTarget(kind, PRODUCT, "main", H, None if kind == "no_change" else 15, "" if kind == "no_change" else "implementation-15", "proof-17")
        terminal = TerminalDecision(PRODUCT, 17, "delivered", "deliver-17", revisions[-1].adoption_id, target, H if kind == "no_change" else MERGED, "")
    record = CleanupRecord("cleanup-17", terminal, PAIR, revisions[-1], status=cleanup, reason=reason, binding_id="cleanup-binding", pr_number=61, result_sha=CLEAN if cleanup in {"merged", "already_clean"} else "")
    return DesiredIssueProjection(PAIR.implementation.repository_id, terminal, revisions, CleanupResult(PRODUCT, 17, cleanup, reason, record), ())


def run(path, github, desired, refresh=None):
    return ManagedIssueProjector(github, path).project(desired, refresh=refresh or (lambda: desired))


def test_delivery_published_before_cleanup_and_already_native_closed_issue_not_closed_again(tmp_path):
    path = tmp_path / "work.sqlite"
    gh = ProjectionGitHub(PRODUCT, 41, 17, already_closed=True)
    pending = projection(reason="Planning checks remain in progress")
    assert ManagedIssueProjector(gh, path).status(pending.terminal).status == "pending" and not path.exists()
    first = run(path, gh, pending)
    assert first.status == "confirmed" and first.closure_confirmed and not first.settlement_confirmed
    body = gh.comments[0]["body"]
    assert "Verified implementation merge" in body and "Awaiting confirmed specification cleanup" in body and "Settled." not in body
    for link in (f"{PRODUCT}/pull/15", f"{PRODUCT}/commit/{MERGED}", f"{SPEC}/pull/24", f"{SPEC}/pull/25", f"{SPEC}/pull/61", f"{SPEC}/blob/{A}/changes/17.md", f"{SPEC}/blob/{B}/changes/17.md"):
        assert link in body
    final = projection(cleanup="merged")
    # Cleanup committed elsewhere. Its status cannot elevate the old pending comment.
    assert final.cleanup.settled and not ManagedIssueProjector(gh, path).status(final.terminal).settlement_confirmed
    result = run(path, gh, final)
    assert result.settlement_confirmed
    assert result.status == "confirmed" and result.closure_confirmed and result.comment_id == first.comment_id
    assert [x[0] for x in gh.writes] == ["create", "edit"]
    assert "Settled." in gh.comments[0]["body"] and f"{SPEC}/commit/{CLEAN}" in gh.comments[0]["body"]
    assert run(path, gh, pending, refresh=lambda: final) == result
    assert [x[0] for x in gh.writes] == ["create", "edit"] and gh.issue["body"] == "Keep the original Objective unchanged."


@pytest.mark.parametrize(("kind", "close_reason"), [("pr", "completed"), ("no_change", "completed"), ("cancelled", "not_planned")])
def test_only_positive_cleanup_closes_once_with_disposition_and_no_product_pr_invention(tmp_path, kind, close_reason):
    path = tmp_path / "journal"
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    desired = projection(kind=kind, cleanup="already_clean")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(path, gh, desired), range(2)))
    assert results[0] == results[1] and results[0].closure_confirmed
    assert [w[0] for w in gh.writes] == ["create", "close", "edit"] and gh.writes[1][2] == close_reason
    body = gh.comments[0]["body"]
    assert "Awaiting" not in body and "Already clean" in body
    if kind == "cancelled":
        assert desired.terminal.reason in body and "Verified implementation" not in body
    if kind == "no_change":
        assert f"{PRODUCT}/commit/{H}" in body and f"{PRODUCT}/pull/" not in body


def test_lost_comment_and_late_edit_reconcile_exact_body_before_newer_facts(tmp_path):
    path = tmp_path / "work.sqlite"
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    pending = projection()
    gh.lose_create = True
    assert run(path, gh, pending).status == "pending"
    gh.hide_comments = True
    final = projection(cleanup="merged")
    assert run(path, gh, final).status == "pending" and [w[0] for w in gh.writes] == ["create"]
    gh.hide_comments, gh.lose_edit = False, True
    assert run(path, gh, final).status == "pending" and [w[0] for w in gh.writes] == ["create", "edit"]
    assert run(path, gh, final).status == "confirmed"
    assert [w[0] for w in gh.writes] == ["create", "edit", "close", "edit"]


def test_lost_close_immediate_manual_reopen_survives_restart_without_second_close(tmp_path):
    path = tmp_path / "work.sqlite"
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    desired = projection(cleanup="merged")
    gh.lose_close = True
    gh.on_close = gh.reopen
    assert run(path, gh, desired).status == "pending"
    gh.timeline_error = True
    assert run(path, gh, desired).status == "pending"
    gh.timeline_error = False
    result = run(path, gh, desired)
    assert result.status == "reopened" and result.closure_confirmed
    assert ManagedIssueProjector(None, path).status(desired.terminal) == result
    assert gh.issue["state"] == "open" and [x[0] for x in gh.writes].count("close") == 1
    assert "subsequently reopened" in gh.comments[0]["body"]


def test_authoritative_manual_reopen_and_restored_spec_keep_historical_close(tmp_path):
    path = tmp_path / "work.sqlite"
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    desired = projection(cleanup="merged")
    assert run(path, gh, desired).closure_confirmed
    gh.reopen()
    assert run(path, gh, desired).status == "reopened"
    discrepancy = replace(desired, cleanup=replace(desired.cleanup, status="conflict", reason="Terminal file was restored", record=replace(desired.cleanup.record, discrepancy="Restored")))
    result = run(path, gh, discrepancy)
    assert result.status == "reopened" and result.closure_confirmed
    assert "Awaiting confirmed specification cleanup" in gh.comments[0]["body"] and "Terminal file was restored" in gh.comments[0]["body"]
    assert f"{SPEC}/blob/{B}/changes/17.md" in gh.comments[0]["body"]
    assert [x[0] for x in gh.writes].count("close") == 1


@pytest.mark.parametrize("fault", ["repo", "native_issue", "issue_id", "pr", "wrong_cleanup", "wrong_history"])
def test_colliding_or_inconsistent_native_work_never_mutates_issue(tmp_path, fault):
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    desired = projection(cleanup="merged")
    if fault == "repo":
        gh.repo["id"] = 73
    if fault == "native_issue":
        gh.issue["url"] = f"https://api.github.com/repos/{SPEC}/issues/17"
    if fault == "issue_id":
        desired = replace(desired, issue_id=gh.issue["id"] + 1)
    if fault == "pr":
        gh.issue["pull_request"] = {}
    if fault == "wrong_cleanup":
        desired = replace(desired, cleanup=replace(desired.cleanup, repository=SPEC))
    if fault == "wrong_history":
        desired = replace(desired, adoptions=(replace(desired.adoptions[-1], path="changes/19.md"),))
    assert run(tmp_path / "work", gh, desired).status == "conflict" and not gh.writes


def test_foreign_comment_cannot_claim_status_or_be_edited_and_duplicate_own_comments_conflict(tmp_path):
    path = tmp_path / "journal"
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    pending = projection()
    assert run(path, gh, pending).status == "confirmed"
    official = deepcopy(gh.comments[0])
    copied = {**official, "id": 8001, "user": {"id": 74, "login": "outsider"}}
    gh.comments.insert(0, copied)
    updated = replace(pending, predecessor=f"{PRODUCT}#2", successors=(f"https://github.com/{PRODUCT}/issues/41",))
    assert run(path, gh, updated).status == "confirmed"
    assert gh.comments[0] == copied and f"{PRODUCT}/issues/41" in gh.comments[1]["body"]
    gh.comments.append({**gh.comments[1], "id": 8002})
    calls = len(gh.writes)
    assert run(path, gh, updated).status == "conflict" and len(gh.writes) == calls


def test_disposition_refresh_before_native_close_defers_superseded_cleanup(tmp_path):
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    final, changed = projection(cleanup="merged"), projection(reason="Stale cleanup evidence")
    current = [final]
    gh.on_create = lambda: current.__setitem__(0, changed)
    result = run(tmp_path / "work", gh, final, refresh=lambda: current[0])
    assert result.status == "pending" and gh.issue["state"] == "open" and [w[0] for w in gh.writes] == ["create"]
    assert run(tmp_path / "work", gh, changed).status == "confirmed"
    assert "Awaiting confirmed specification cleanup" in gh.comments[0]["body"]


@pytest.mark.parametrize("evidence", ["matching", "other_repository", "missing"])
def test_first_observation_after_native_close_and_manual_reopen_does_not_reclose(tmp_path, evidence):
    desired = projection(cleanup="merged")
    gh = ProjectionGitHub(PRODUCT, 41, 17, already_closed=True)
    if evidence != "missing":
        repository = PRODUCT if evidence == "matching" else SPEC
        gh.events[-1].update(commit_id=MERGED, commit_url=f"https://api.github.com/repos/{repository}/commits/{MERGED}")
    gh.reopen()
    result = run(tmp_path / "journal", gh, desired)
    assert result.status == ("reopened" if evidence == "matching" else "pending")
    assert result.closure_confirmed == (evidence == "matching")
    assert not any(write[0] == "close" for write in gh.writes) and gh.issue["state"] == "open"


def test_historical_specification_and_abandoned_amendment_links_are_qualified_and_deduplicated(tmp_path):
    from auto_coder.workflow_pr_binding import WorkflowPrBinding

    gh = ProjectionGitHub(PRODUCT, 41, 17)
    desired = projection()
    binding = WorkflowPrBinding("spec", SPEC, "planned", SPEC, "spec-branch", "specification", (17, 19), "spec-attempt", "withdrawn", 46, None, 1, PRODUCT, SPEC, "planned")
    product = replace(binding, binding_id="impl", purpose="implementation", members=(17,), repository=PRODUCT, head_repository=PRODUCT, target_branch="main", pr_number=28)
    desired = replace(desired, specifications=(binding, replace(binding, pr_number=24)), implementations=(product,))
    assert run(tmp_path / "journal", gh, desired).status == "confirmed"
    body = gh.comments[0]["body"]
    assert body.count(f"https://github.com/{SPEC}/pull/24") == 1
    assert f"https://github.com/{SPEC}/pull/46" in body and f"https://github.com/{PRODUCT}/pull/28" in body


def test_unadopted_cancelled_work_records_no_artifact_reason_without_an_implementation_link(tmp_path):
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    base = projection(kind="cancelled")
    terminal = replace(base.terminal, adoption_id=None, reason="Operator cancellation\n</pre><!-- possible marker -->")
    record = CleanupRecord("no-adopted-spec", terminal, PAIR, None, status="no_artifact")
    desired = replace(base, terminal=terminal, adoptions=(), cleanup=CleanupResult(PRODUCT, 17, "no_artifact", "", record))
    result = run(tmp_path / "journal", gh, desired)
    assert result.status == "confirmed" and result.closure_confirmed
    body = gh.comments[0]["body"]
    assert "No artifact was adopted" in body and "Operator cancellation" in body and "/pull/" not in body
    assert "&lt;/pre&gt;&lt;!-- possible marker --&gt;" in body and gh.writes[1][2] == "not_planned"


@pytest.mark.parametrize(("kind", "native_reason"), [("pr", "not_planned"), ("cancelled", "completed"), ("pr", None)])
def test_already_closed_mismatched_reason_publishes_product_facts_and_flags_discrepancy(tmp_path, kind, native_reason):
    gh = ProjectionGitHub(PRODUCT, 41, 17, already_closed=True)
    gh.issue["state_reason"] = native_reason
    desired = projection(kind=kind, cleanup="merged")
    result = run(tmp_path / "journal", gh, desired)
    assert result.status == "conflict" and not result.closure_confirmed
    assert [w[0] for w in gh.writes] == ["create"] and gh.issue["state_reason"] == native_reason
    assert "differs from the ordered work disposition" in gh.comments[0]["body"] and "Settled." not in gh.comments[0]["body"]
    assert ("Verified implementation merge" if kind == "pr" else "Cancelled.") in gh.comments[0]["body"]
    gh.reopen()
    assert run(tmp_path / "journal", gh, desired).status == "conflict" and gh.issue["state"] == "open"


def test_projector_native_identity_claim_can_precede_operator_intake_and_is_refreshed_before_writes(tmp_path):
    path = tmp_path / "journal"
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    desired = projection(cleanup="merged")
    current = [desired]
    observations = []

    def observe(repo, n, native_id):
        assert not gh.writes
        observations.append((repo, n, native_id))
        current[0] = replace(desired, issue_id=native_id)

    result = ManagedIssueProjector(gh, path, observe_issue_id=observe).project(desired, refresh=lambda: current[0])
    assert observations == [(PRODUCT, 17, gh.issue["id"])] and result.settlement_confirmed


def test_competing_operator_identity_prevents_every_projection_effect(tmp_path):
    gh = ProjectionGitHub(PRODUCT, 41, 17)
    desired = projection(cleanup="merged")

    def observe(repo, n, native_id):
        raise WorkConflict("Operator already bound a different native Issue")

    result = ManagedIssueProjector(gh, tmp_path / "journal", observe_issue_id=observe).project(desired, refresh=lambda: desired)
    assert result.status == "conflict" and not result.settlement_confirmed and gh.writes == []
