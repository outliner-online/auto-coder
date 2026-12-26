"""Reconcile real grouped specification histories through the registered PR review and adoption services."""

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from auto_coder.objective_evidence import ObjectiveAnchorStore
from auto_coder.specification_adoption import SpecificationAdoptionService
from auto_coder.specification_artifact import SpecificationArtifactFailure, read_specification_artifact
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrMemberIdentity, WorkflowPrPurpose
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_candidates import ATTEMPT, CONTENT, DOCUMENT, OBJECTIVE, Scenario

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_use_real_commands")]
MEMBERS = (17, 19)
DOCS = {number: DOCUMENT + f"\nInspect the behavior for Issue {number}.\n" for number in MEMBERS}
SECTION_CONTENTS = {number: {**CONTENT, "implementation_guidance": CONTENT["implementation_guidance"] + f"\n\nInspect the behavior for Issue {number}."} for number in MEMBERS}


class GroupScenario(Scenario):
    def __init__(self, root):
        super().__init__(root)
        self.db = root / "ordering.db"
        self.product.get_parent_issue_number_strict = lambda _repo, _number: 7
        self.product.get_issue_dispatch_snapshot_strict = lambda _repo, number: {"id": 1000 + number, "number": number, "body": self.product.body, "state": "open"}
        for number in MEMBERS:
            SpecificationPairStore().bind(number, ATTEMPT, PAIR)
            ObjectiveAnchorStore(PRODUCT).capture_submission(number, self.product.body, f"submission:{number}:issue-id={1000 + number}:updated-at=2026-08-01", title=f"Work {number}")
        self.adoption = self.reopen()

    def reopen(self):
        return SpecificationAdoptionService(self.service, WorkStateStore(self.db))

    def answer(self, prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        assert [row["issue_number"] for row in data["members"]] == list(MEMBERS)
        assert all(row["objective"] == OBJECTIVE for row in data["members"])
        operation, response = self.responses.pop(0)
        assert data["operation"] == operation
        return json.dumps(response)

    async def reviewed(self, attempt=ATTEMPT, contents=SECTION_CONTENTS):
        expected = {n: self.adoption.store.work(PRODUCT, n).generation for n in MEMBERS}
        registered = self.service.register_formal_change(self.adoption.store, MEMBERS, attempt, expected)
        self.expect("draft", "written", documents={str(n): content for n, content in contents.items()})
        binding = self.service.author_registered(self.adoption.store, registered.binding.binding_id).binding
        assert binding is not None and binding.member_family_issues == ((17, 7), (19, 7))
        self.planning.pr["head"]["repo"]["id"] = PAIR.specification.repository_id
        self.planning.pr["base"]["repo"]["id"] = PAIR.specification.repository_id
        self.expect("review", "ready")
        result = await self.service.assess(self.engine, await self.current())
        assert result.status == "ready" and result.ticket is not None
        return binding, result.ticket

    def merge(self, binding, *, change=None):
        head = git(self.spec_root, "rev-parse", binding.head_ref)
        git(self.spec_root, "read-tree", head)
        if change is not None:
            blob = git(self.spec_root, "hash-object", "-w", "--stdin", data=change)
            git(self.spec_root, "update-index", "--cacheinfo", "100644", blob, "changes/19.md")
        integrated = git(self.spec_root, "commit-tree", git(self.spec_root, "write-tree"), "-p", self.base, data="Squash merged the reviewed specifications")
        assert integrated != head
        git(self.spec_root, "update-ref", "refs/heads/planned", integrated, self.base)
        self.planning.pr.update(state="closed", merged=True, merge_commit_sha=integrated, merged_by={"login": "owner", "id": 97, "type": "User"})
        return integrated


def reserve_amendment(env, attempt):
    ledger = WorkflowPrBindingRepository(SPEC)
    new = ledger.reserve_grouped_specification(
        selected_members=tuple(WorkflowPrMemberIdentity(PRODUCT, n, 7) for n in MEMBERS),
        publication_attempt=attempt,
        target_branch="planned",
        head_ref="amendment/" + attempt,
        head_repository=SPEC,
        specification_repository=SPEC,
        specification_branch="planned",
    )
    assert new.disposition is WorkflowBindingDisposition.RESERVED and new.binding is not None
    store = env.reopen().store
    return store.register(new.binding, PAIR, {n: store.work(PRODUCT, n).generation for n in MEMBERS}).binding


async def test_exact_grouped_squash_waits_for_every_byte_and_survives_restart(tmp_path, monkeypatch):
    env = GroupScenario(tmp_path)
    binding, ticket = await env.reviewed()
    service = env.adoption
    assert service.reconcile(binding.binding_id).status == "pending"
    false_ticket = replace(ticket, generation=ticket.generation + 99)
    assert (await service.authorize(env.engine, false_ticket)).status == "pending"
    assert (await service.authorize(env.engine, ticket)).status == "authorized"
    assert service.reconcile(binding.binding_id).status == "pending"
    integrated = env.merge(binding)
    # Settlement can arrive after an unrelated target update and artifact removal.
    git(env.spec_root, "read-tree", integrated)
    git(env.spec_root, "update-index", "--force-remove", "changes/19.md")
    later = git(env.spec_root, "commit-tree", git(env.spec_root, "write-tree"), "-p", integrated, data="Unrelated later target state")
    git(env.spec_root, "update-ref", "refs/heads/planned", later, integrated)

    seen = []

    def interrupted(checkout, repo, ref):
        seen.append((ref.issue_number, ref.commit))
        if ref.issue_number == 19:
            return SpecificationArtifactFailure(ref, "read_failed", "Temporary object read interruption")
        return read_specification_artifact(checkout, repo, ref)

    with monkeypatch.context() as failures:
        failures.setattr("auto_coder.specification_adoption.read_specification_artifact", interrupted)
        pending = env.reopen().reconcile(binding.binding_id)
        assert pending.status == "pending" and "changes/19.md" in pending.reason
        assert seen == [(17, integrated), (19, integrated)]
        assert "changes/19.md" in env.reopen().store.specification(binding.binding_id).reason
        assert all(env.reopen().store.work(PRODUCT, n).adopted is None for n in MEMBERS)

    outcome = env.reopen().reconcile(binding.binding_id)
    assert outcome.status == "adopted"
    assert [(r.repository, r.issue_number, r.specification_repository, r.pr_number, r.commit, r.path) for r in outcome.revisions] == [(PRODUCT, n, SPEC, 61, integrated, f"changes/{n}.md") for n in MEMBERS]
    assert all(r.head_sha == ticket.identity.head_sha and r.commit != r.head_sha for r in outcome.revisions)
    for n, revision in zip(MEMBERS, outcome.revisions):
        assert env.reopen().store.work(PRODUCT, n).adopted == revision
    assert env.reopen().reconcile(binding.binding_id).revisions == outcome.revisions
    amendment = reserve_amendment(env, "new")
    assert all(env.reopen().store.work(PRODUCT, n).hold is not None for n in MEMBERS)
    assert env.reopen().withdraw(amendment.binding_id, "Repository owner withdrew the pending amendment").status == "withdrawn"
    assert env.reopen().reconcile(amendment.binding_id).status == "withdrawn"
    for n, prior in zip(MEMBERS, outcome.revisions):
        state = env.reopen().store.work(PRODUCT, n)
        assert state.hold is None and state.adopted == prior


@pytest.mark.parametrize("fault", ["repository", "repository-id", "branch", "reviewed-head", "unmerged", "missing-result", "member-bytes"])
async def test_conflicting_native_merge_or_member_content_never_adopts(tmp_path, monkeypatch, fault):
    env = GroupScenario(tmp_path)
    binding, ticket = await env.reviewed()
    assert (await env.adoption.authorize(env.engine, ticket)).status == "authorized"
    env.merge(binding, change=DOCS[19].replace("\n", "\r\n") if fault == "member-bytes" else None)
    original = env.planning.get_pull_request_metadata_strict

    def native(repo, number):
        payload = original(repo, number)
        if fault == "repository":
            payload["base"]["repo"] = {"full_name": PRODUCT, "id": PAIR.implementation.repository_id}
        elif fault == "repository-id":
            payload["base"]["repo"] = {"full_name": SPEC, "id": 999}
        elif fault == "branch":
            payload["base"]["ref"] = "unrelated"
        elif fault == "reviewed-head":
            payload["head"]["sha"] = env.base
        elif fault == "unmerged":
            payload["merged"] = False
        elif fault == "missing-result":
            payload["merge_commit_sha"] = None
        return payload

    monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", native)
    outcome = env.reopen().reconcile(binding.binding_id)
    assert outcome.status == "pending" and outcome.reason
    reopened = env.reopen().store
    assert all(reopened.work(PRODUCT, n).adopted is None for n in MEMBERS)
    assert reopened.specification(binding.binding_id).reason == outcome.reason


async def test_unpublished_group_can_be_rejected_and_stale_evidence_cannot_resurrect_it(tmp_path):
    env = GroupScenario(tmp_path)
    binding = reserve_amendment(env, "unconfirmed")
    pending = env.reopen().reconcile(binding.binding_id)
    assert pending.status == "pending" and pending.reason
    assert env.planning.pr is None
    rejected = env.reopen().withdraw(binding.binding_id, "Operator rejected the initial publication intent", rejected=True)
    assert rejected.status == "rejected"
    replacement = reserve_amendment(env, "replacement")
    replay = env.reopen().reconcile(binding.binding_id)
    assert replay.status == "rejected" and replay.revisions == ()
    for n in MEMBERS:
        assert env.reopen().store.work(PRODUCT, n).adopted is None
        active = WorkflowPrBindingRepository(SPEC).get_active(n, WorkflowPrPurpose.SPECIFICATION, implementation_repository=PRODUCT)
        assert active.binding == replacement


def switch_to_amendment(env, monkeypatch, first_sha):
    # The controlled S adapter now serves a different PR and review collection.
    env.planning.pr = None
    env.planning.reviewer.history.clear()
    create_pr = env.planning.api.pulls.create

    def successor(*args, **kwargs):
        response = create_pr(*args, **kwargs)
        response["number"] = 62
        return response

    monkeypatch.setattr(env.planning.api.pulls, "create", successor)
    for method in ("get_pr_reviews_strict", "get_pr_comments_strict", "get_pr_review_threads_strict"):
        read = getattr(env.planning, method)

        def read_successor(repo, number, *, _read=read, **kwargs):
            assert number == 62
            return _read(repo, 61, **kwargs)

        monkeypatch.setattr(env.planning, method, read_successor)
    env.restart()
    env.adoption = env.reopen()
    env.base = first_sha


async def test_group_amendment_replaces_history_without_reviving_an_old_adoption(tmp_path, monkeypatch):
    env = GroupScenario(tmp_path)
    binding, ticket = await env.reviewed()
    assert (await env.adoption.authorize(env.engine, ticket)).status == "authorized"
    first_sha = env.merge(binding)
    original = env.adoption.reconcile(binding.binding_id)
    assert original.status == "adopted"

    switch_to_amendment(env, monkeypatch, first_sha)
    amended = {n: {**content, "implementation_guidance": content["implementation_guidance"] + "\n\nUse the revised implementation instructions."} for n, content in SECTION_CONTENTS.items()}
    replacement, review = await env.reviewed("formal-amendment", amended)
    assert replacement.binding_id != binding.binding_id and review.identity.pr_number == 62
    assert (await env.adoption.authorize(env.engine, review)).status == "authorized"
    for n, old in zip(MEMBERS, original.revisions):
        state = env.reopen().store.work(PRODUCT, n)
        assert state.adopted == old and state.hold == replacement.binding_id

    second_sha = env.merge(replacement)
    next_version = env.reopen().reconcile(replacement.binding_id)
    assert next_version.status == "adopted" and all(r.commit == second_sha and r.pr_number == 62 for r in next_version.revisions)
    assert env.reopen().reconcile(binding.binding_id).revisions == original.revisions
    for n, new in zip(MEMBERS, next_version.revisions):
        state = env.reopen().store.work(PRODUCT, n)
        assert state.adopted == new and state.hold is None and new.commit != first_sha


async def test_new_blocking_assessment_of_same_head_revokes_old_freeze_before_native_merge(tmp_path):
    env = GroupScenario(tmp_path)
    binding, ticket = await env.reviewed()
    assert (await env.adoption.authorize(env.engine, ticket)).status == "authorized"
    env.planning.required_check = "failure"
    env.expect("review", "ready")
    rejected = await env.service.assess(env.engine, await env.current())
    assert rejected.status == "blocked" and rejected.ticket.identity.head_sha == ticket.identity.head_sha
    env.merge(binding)
    outcome = env.reopen().reconcile(binding.binding_id)
    assert outcome.status == "pending" and "superseded" in outcome.reason
    assert all(env.reopen().store.work(PRODUCT, n).adopted is None for n in MEMBERS)


@pytest.mark.parametrize("already_adopted", [False, True])
async def test_historical_review_without_original_text_cannot_admit_new_implementation(tmp_path, already_adopted):
    env = GroupScenario(tmp_path)
    binding, ticket = await env.reviewed()
    legacy = env.service.state.observe(replace(ticket.identity, submitted_issues_digest=""))
    assert env.service.state.record(legacy, "ready", "Historical passing review")
    snapshot = env.service.publisher.snapshot(binding, env.spec_root, ticket.identity.head_sha)
    digests = {n: sha256(artifact.text.encode()).hexdigest() for n, artifact in snapshot.artifacts.items()}
    env.adoption.store.authorize(binding.binding_id, legacy, digests)
    integrated = env.merge(binding)
    if already_adopted:
        old_revisions = env.adoption.store.adopt(binding.binding_id, legacy, integrated)
        assert env.reopen().reconcile(binding.binding_id).revisions == old_revisions
    else:
        result = env.reopen().reconcile(binding.binding_id)
        assert result.status == "pending"
        assert result.reason == "The passing review predates complete original Issue evidence"
        assert all(env.adoption.store.work(PRODUCT, number).adopted is None for number in MEMBERS)
