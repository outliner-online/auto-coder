"""Send and reconcile a grouped specification merge across distinct native Git histories."""

import asyncio
import json
from dataclasses import replace
from threading import Event

import httpx
import pytest

from auto_coder.github_controller_auth import ControllerCredential, ControllerIdentity
from auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, MergeOperationStore
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.specification_merge import SpecificationMergeService
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import PullRequestMergeRoutes
from auto_coder.util.github_request_outcome import DiagnosticTransport
from tests.test_specification_adoption import MEMBERS, SECTION_CONTENTS, GroupScenario, switch_to_amendment
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_use_real_commands")]


class MergeScenario(GroupScenario):
    async def prepare(self, monkeypatch, *, amendment=False):
        if amendment:
            previous, review = await self.reviewed()
            assert (await self.adoption.authorize(self.engine, review)).status == "authorized"
            prior_sha = self.merge(previous)
            self.previous = self.adoption.reconcile(previous.binding_id).revisions
            switch_to_amendment(self, monkeypatch, prior_sha)
            contents = {n: {**content, "implementation_guidance": content["implementation_guidance"] + "\n\nRevised requirements for this member."} for n, content in SECTION_CONTENTS.items()}
            binding, ticket = await self.reviewed("formal-amendment", contents)
        else:
            binding, ticket = await self.reviewed()
        self.binding = binding
        self.spec_ref = "refs/heads/" + binding.head_ref
        self.head = ticket.identity.head_sha
        self.sends = []
        self.hidden = False
        self.drop_response = False
        self.reject = False
        self.method = "squash"
        self.identity = MergeOperationIdentity("https://api.github.com", SPEC, binding.pr_number)
        self.store = MergeOperationStore(self.db.with_name("native-merges.db"))
        self.planning.api.repos.get = lambda *_: {"full_name": SPEC, "id": PAIR.specification.repository_id, "allow_squash_merge": True}
        self.planning.pr.update(title="Proposed grouped specification", merged=False, draft=False, mergeable=True, mergeable_state="clean")
        self.routes = PullRequestMergeRoutes(SPEC, binding.pr_number, self.head, (), False, False)
        self.planning.get_pr_merge_routes_strict = self.read_routes
        self.planning.get_pr_automation_history_strict = self.commit_history
        self.planning._credential_for = self.credential
        self.planning.get_authenticated_controller_identity = lambda _: ControllerIdentity("planning-controller[bot]", account_id=92, app_id=91)
        native_read = self.planning.get_pull_request_metadata_strict

        def read(repository, number):
            if self.hidden:
                raise OSError("Specification PR readback unavailable")
            return native_read(repository, number)

        self.planning.get_pull_request_metadata_strict = read
        transport = DiagnosticTransport(httpx.MockTransport(self.native_merge))
        self.http = httpx.Client(transport=transport)
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: self.http)
        return await self.current()

    def commit_history(self, repository, number):
        assert (repository, number) == (SPEC, self.binding.pr_number)
        commits = tuple(PRCommit(sha, git(self.spec_root, "log", "-1", "--format=%B", sha)) for sha in git(self.spec_root, "rev-list", self.base + ".." + self.spec_ref).splitlines())
        return PRCommitHistory(git(self.spec_root, "rev-parse", self.spec_ref), len(commits), commits)

    @staticmethod
    def credential(repository, permissions):
        assert (repository, permissions) == (SPEC, {"contents": "write"})
        return ControllerCredential("planning-controller", "app", repository=SPEC, permissions=(("contents", "write"),), app_id=91, installation_id=93)

    def read_routes(self, repository, number):
        assert (repository, number) == (SPEC, self.binding.pr_number)
        return self.routes

    def native_merge(self, request):
        assert request.method == "PUT"
        assert request.url.host == "api.github.com"
        assert request.url.path == f"/repos/{SPEC}/pulls/{self.binding.pr_number}/merge"
        assert request.headers["Authorization"].endswith("planning-controller")
        data = json.loads(request.content)
        assert data == {"merge_method": self.method, "sha": self.head}
        assert self.reopen().store.possible_spec_merge(self.binding.binding_id).head_sha == data["sha"]
        self.sends.append((SPEC, self.binding.pr_number, data["sha"]))
        if self.reject:
            return httpx.Response(422, json={"message": "Merge rejected by planning branch"}, request=request)
        result = self.merge(self.binding)
        self.planning.pr["merged_by"] = {"login": "planning-controller[bot]", "id": 92, "type": "Bot"}
        if self.drop_response:
            self.hidden = True
            raise httpx.ReadError("Native merge response lost", request=request)
        return httpx.Response(200, json={"merged": True, "sha": result}, request=request)

    def sender(self):
        return SpecificationMergeService(self.reopen(), self.store)


@pytest.mark.parametrize("amendment", [False, True], ids=["initial", "amendment"])
async def test_current_group_sends_only_to_planning_and_adopts_its_native_integration(tmp_path, monkeypatch, amendment):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch, amendment=amendment)
    p = git(env.product_root, "rev-parse", "main")
    outcome = await env.sender().advance(env.engine, seen)
    assert outcome.status == "adopted", outcome.reason
    integrated = git(env.spec_root, "rev-parse", "planned")
    assert [r.issue_number for r in outcome.revisions] == list(MEMBERS)
    assert all((r.commit, r.head_sha) == (integrated, env.head) for r in outcome.revisions)
    assert env.sends == [(SPEC, env.binding.pr_number, env.head)]
    if amendment:
        for old, new in zip(env.previous, outcome.revisions):
            assert env.reopen().store.history(PRODUCT, new.issue_number) == (old, new)
    assert env.store.get(env.identity).effect(EffectName.MERGE).receipt.merge_commit_sha == integrated
    assert env.store.get(MergeOperationIdentity("https://api.github.com", PRODUCT, 61)) is None
    assert git(env.product_root, "rev-parse", "main") == p
    assert all(env.product.get_issue_dispatch_snapshot_strict(PRODUCT, n)["state"] == "open" for n in MEMBERS)


async def test_unreadable_sent_group_holds_all_members_until_exact_integrated_bytes_after_restart(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    env.drop_response = True
    first = await env.sender().advance(env.engine, seen)
    assert first.status == "pending"
    binding_id = env.binding.binding_id
    ordering = env.reopen()
    assert ordering.withdraw(binding_id, "Owner withdrew amendment").status == "pending"
    assert all(ordering.store.work(PRODUCT, n).hold == binding_id for n in MEMBERS)
    assert (await env.sender().advance(env.engine, seen)).status == "pending"
    env.hidden = False
    closed = await env.current()
    assert closed.merged and closed.state == "closed"
    confirmed = await env.sender().advance(env.engine, closed)
    assert confirmed.status == "pending" and "correlated" in confirmed.reason
    effect = env.store.get(env.identity).effect(EffectName.MERGE)
    assert effect.state is EffectState.DELIVERY_UNKNOWN and effect.receipt is None
    assert (await env.sender().advance(env.engine, closed)).status == "pending"
    assert env.sends == [(SPEC, 61, env.head)]


@pytest.mark.parametrize("fault", ["head", "outside-path", "wrong-target", "closed-member", "pending-check", "choice", "incomplete-verdict", "body-closer", "native-closer", "queued", "wrong-route", "withdraw-before-wire", "verdict-before-wire", "close-before-wire"])
async def test_rejected_or_stale_specification_group_never_reaches_merge_transport(tmp_path, monkeypatch, fault):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    p = git(env.product_root, "rev-parse", "main")
    if fault in {"head", "outside-path"}:
        env.edit_spec("changes/17.md" if fault == "head" else "src/app.py", "Unapproved change")
    elif fault == "wrong-target":
        git(env.spec_root, "branch", "other", "planned")
        env.planning.pr["base"]["ref"] = "other"
    elif fault == "closed-member":
        read = env.product.get_issue_dispatch_snapshot_strict
        env.product.get_issue_dispatch_snapshot_strict = lambda repo, n: {**read(repo, n), "state": "closed" if n == 19 else "open"}
    elif fault == "pending-check":
        env.planning.required_check = "failure"
    elif fault in {"choice", "incomplete-verdict"}:
        previous = env.service.state.history(seen.binding_id)[-1].ticket
        members = previous.identity.members if fault == "choice" else previous.identity.members[:1]
        changed = env.service.state.observe(replace(previous.identity, members=members, inputs_digest="different", delivery_id="new"))
        if fault == "choice":
            assert env.service.state.record(changed, "choice", "Requires product decision", options=("A", "B"))
        else:
            assert env.service.state.record(changed, "ready", "Only the first member was approved")
    elif fault == "body-closer":
        env.planning.pr["body"] += "\nThis change fixes https://github.com/example/application/issues/17"
    elif fault == "native-closer":
        env.routes = replace(env.routes, closing_issues=((PRODUCT, 17),))
    elif fault == "queued":
        env.routes = replace(env.routes, queued=True)
    elif fault == "wrong-route":
        env.routes = replace(env.routes, repository=PRODUCT)
    else:

        def withdraw(repository, number):
            if fault == "withdraw-before-wire":
                assert env.reopen().withdraw(seen.binding_id, "Owner withdrew before transport").status == "withdrawn"
            elif fault == "close-before-wire":
                read_member = env.product.get_issue_dispatch_snapshot_strict
                env.product.get_issue_dispatch_snapshot_strict = lambda repo, n: {**read_member(repo, n), "state": "closed" if n == 19 else "open"}
            else:
                env.service.state.invalidate(seen.binding_id)
            return env.read_routes(repository, number)

        env.planning.get_pr_merge_routes_strict = withdraw
    outcome = await env.sender().advance(env.engine, seen)
    assert outcome.status == "pending" and outcome.reason
    assert env.sends == []
    assert git(env.spec_root, "rev-parse", "planned") == env.base
    assert git(env.product_root, "rev-parse", "main") == p
    assert all(env.reopen().store.work(PRODUCT, n).adopted is None for n in MEMBERS)


async def test_definitively_rejected_group_can_be_withdrawn_without_repeating_the_put(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    env.reject = True
    result = await env.sender().advance(env.engine, seen)
    assert result.status == "pending" and "rejected" in result.reason
    assert env.reopen().store.possible_spec_merge(seen.binding_id) is None
    assert env.reopen().withdraw(seen.binding_id, "Rejected planning change").status == "withdrawn"
    assert (await env.sender().advance(env.engine, seen)).status == "withdrawn"
    assert env.sends == [(SPEC, 61, env.head)]
    assert git(env.spec_root, "rev-parse", "planned") == env.base


async def test_commit_closer_is_rejected_even_when_candidate_files_and_fresh_review_pass(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    await env.prepare(monkeypatch)
    tree = git(env.spec_root, "rev-parse", env.head + "^{tree}")
    new = git(env.spec_root, "commit-tree", tree, "-p", env.head, data="Fixes example/application#19")
    git(env.spec_root, "update-ref", env.spec_ref, new, env.head)
    env.head = new
    env.routes = replace(env.routes, head_sha=new)
    env.expect("review", "ready")
    accepted = await env.service.assess(env.engine, await env.current())
    assert accepted.status == "ready" and accepted.ticket.identity.head_sha == new
    result = await env.sender().advance(env.engine, await env.current())
    assert result.status == "pending" and "closing directive" in result.reason
    assert env.sends == []
    assert git(env.spec_root, "rev-parse", "planned") == env.base


async def test_conflicting_own_response_cannot_settle_the_group_or_repeat_the_request(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    wrong = env.base

    def wrong_receipt(request):
        response = env.native_merge(request)
        assert response.is_success
        return httpx.Response(200, json={"merged": True, "sha": wrong}, request=request)

    http = httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(wrong_receipt)))
    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: http)
    first = await env.sender().advance(env.engine, seen)
    assert first.status == "pending" and "receipt disagrees" in first.reason
    assert git(env.spec_root, "rev-parse", "planned") != wrong
    restart = await env.sender().advance(env.engine, await env.current())
    assert restart.status == "pending" and "receipt disagrees" in restart.reason
    assert env.sends == [(SPEC, 61, env.head)]
    assert all(env.reopen().store.work(PRODUCT, n).adopted is None for n in MEMBERS)


@pytest.mark.parametrize("recovered_unknown", [False, True], ids=["still-running", "restart-unknown"])
async def test_crash_after_adapter_reservation_before_work_claim_can_be_proven_unsent(tmp_path, monkeypatch, recovered_unknown):
    class ProcessExited(BaseException):
        pass

    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)

    def exit_before_claim(*args):
        raise ProcessExited

    with monkeypatch.context() as crash:
        crash.setattr(WorkStateStore, "claim_spec_merge", exit_before_claim)
        with pytest.raises(ProcessExited):
            await env.sender().advance(env.engine, seen)
    assert env.sends == []
    assert env.reopen().store.possible_spec_merge(seen.binding_id) is None
    original = env.store.get(env.identity).effect(EffectName.MERGE)
    if recovered_unknown:
        env.store.recover_after_restart(repository=SPEC)
    resumed = await env.sender().advance(env.engine, seen)
    assert resumed.status == "adopted", resumed.reason
    assert env.store.get_attempt(env.identity, EffectName.MERGE, original.generation, original.attempt_id).outcome.removeprefix("stale_") == "confirmed_unsent"
    assert env.sends == [(SPEC, 61, env.head)]


async def test_unclaimed_live_sender_cannot_regain_an_attempt_retired_by_recovery(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    waiting, resume = Event(), Event()
    claim = WorkStateStore.claim_spec_merge

    def pause_before_first_claim(work, binding, ticket, attempt):
        if not waiting.is_set():
            waiting.set()
            assert resume.wait(timeout=15)
        return claim(work, binding, ticket, attempt)

    monkeypatch.setattr(WorkStateStore, "claim_spec_merge", pause_before_first_claim)
    original = asyncio.create_task(env.sender().advance(env.engine, seen))
    try:
        assert await asyncio.to_thread(waiting.wait, 10)
        other = await env.sender().advance(env.engine, seen)
        assert other.status == "adopted", other.reason
    finally:
        resume.set()
    assert (await original).status == "pending"
    assert env.sends == [(SPEC, 61, env.head)]


async def test_unknown_operation_without_this_bindings_send_provenance_stays_pending(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    env.store.get_or_create(env.identity, expected_head_sha=env.head, merge_method="squash", reviewer_identity="", approval_credential_role="", needs_approval=False)
    original = env.store.reserve_attempt(env.identity, EffectName.MERGE)
    assert original.granted
    env.store.recover_after_restart(repository=SPEC)
    resumed = await env.sender().advance(env.engine, seen)
    assert resumed.status == "pending" and "Unattributed" in resumed.reason
    assert env.sends == []
    assert env.store.get(env.identity).effect(EffectName.MERGE).attempt_id == original.attempt_id


async def test_definitive_rejection_can_use_a_newly_required_method_after_fresh_authorization(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    env.reject = True
    assert (await env.sender().advance(env.engine, seen)).status == "pending"
    env.reject = False
    assert (await env.sender().advance(env.engine, seen)).status == "pending"
    assert len(env.sends) == 1
    rejected = env.store.get(env.identity).effect(EffectName.MERGE)
    env.planning.api.repos.get = lambda *_: {"full_name": SPEC, "id": PAIR.specification.repository_id, "allow_merge_commit": True}
    pending = await env.sender().advance(env.engine, seen)
    assert pending.status == "pending" and pending.reason == "Native rejection requires a corrected repository policy or an explicit retry"
    assert env.store.get(env.identity).effect(EffectName.MERGE) == rejected
    assert len(env.sends) == 1
    env.method = "merge"
    env.planning.api.repos.get = lambda *_: {"full_name": SPEC, "id": PAIR.specification.repository_id, "allow_squash_merge": False, "allow_merge_commit": True}
    finished = await env.sender().advance(env.engine, seen)
    assert finished.status == "adopted", finished.reason
    assert env.sends == [(SPEC, 61, env.head)] * 2


async def test_member_objective_edit_after_authorization_requires_fresh_candidate_and_owner_choice(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    service = env.sender()
    original = service.adoption.authorize
    calls = 0

    async def edit_after_freeze(*args):
        nonlocal calls
        outcome = await original(*args)
        calls += 1
        if calls == 2:
            assert outcome.status == "authorized"
            env.product.body = "## Objective\nApply an entirely different owner objective."
        return outcome

    monkeypatch.setattr(service.adoption, "authorize", edit_after_freeze)
    result = await service.advance(env.engine, seen)
    assert calls == 2 and result.status == "pending"
    assert env.sends == [] and git(env.spec_root, "rev-parse", "planned") == env.base
    decision = await env.service.assess(env.engine, await env.current())
    assert decision.status == "decision_required"
    assert await env.service.choose(env.engine, decision.ticket, decision.options[0], "owner:keep-confirmed-scope")
    env.expect("review", "ready")
    approved = await env.service.assess(env.engine, await env.current())
    assert approved.status == "ready"
    completed = await env.sender().advance(env.engine, await env.current())
    assert completed.status == "adopted", completed.reason
    assert env.sends == [(SPEC, 61, env.head)]


async def test_retryable_app_attempt_acquires_account_evidence_without_rewriting_history(tmp_path, monkeypatch):
    from auto_coder.merge_operation_state import EffectSenderBinding

    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    env.store.get_or_create(env.identity, expected_head_sha=env.head, merge_method="squash", reviewer_identity="", approval_credential_role="", needs_approval=False)
    old_binding = EffectSenderBinding("controller", "https://api.github.com", SPEC, 91, 93, "planning-controller[bot]")
    original = env.store.reserve_app_attempt(env.identity, EffectName.MERGE, old_binding, attempt_scope="specification:" + seen.binding_id)
    assert original.granted
    assert env.store.record_confirmed_unsent(env.identity, EffectName.MERGE, original.attempt_id, original.generation)
    outcome = await env.sender().advance(env.engine, seen)
    assert outcome.status == "adopted", outcome.reason
    assert env.sends == [(SPEC, 61, env.head)]
    assert env.store.get_attempt(env.identity, EffectName.MERGE, original.generation, original.attempt_id).sender_binding == old_binding
    assert env.store.get(env.identity).effect(EffectName.MERGE).sender_binding.bot_account_id == 92


async def test_late_correlated_response_can_confirm_a_previously_unknown_specification_send(tmp_path, monkeypatch):
    env = MergeScenario(tmp_path)
    seen = await env.prepare(monkeypatch)
    integrated, respond = Event(), Event()

    def delayed_response(request):
        response = env.native_merge(request)
        integrated.set()
        assert respond.wait(timeout=15)
        return response

    with httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(delayed_response))) as http:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: http)
        sending = asyncio.create_task(env.sender().advance(env.engine, seen))
        try:
            assert await asyncio.to_thread(integrated.wait, 10)
            env.store.recover_after_restart(repository=SPEC)
            closed = await env.current()
            pending = await env.sender().advance(env.engine, closed)
            assert pending.status == "pending" and "correlated" in pending.reason
            effect = env.store.get(env.identity).effect(EffectName.MERGE)
            assert effect.state is EffectState.DELIVERY_UNKNOWN and effect.receipt is None
        finally:
            respond.set()
        finished = await sending
    assert finished.status == "adopted", finished.reason
    confirmed = env.store.get(env.identity).effect(EffectName.MERGE)
    assert confirmed.state is EffectState.CONFIRMED_COMPLETE
    assert confirmed.receipt.merge_commit_sha == git(env.spec_root, "rev-parse", "planned")
    assert env.sends == [(SPEC, 61, env.head)]
