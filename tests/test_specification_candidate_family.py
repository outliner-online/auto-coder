"""Review and adopt submitted family groups across independent product and specification Git histories."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from auto_coder.automation_config import AutomationConfig
from auto_coder.managed_family import FamilyBlocked, FamilyPlan, ManagedFamilyAuthority, ManagedFamilyStore, _digest
from auto_coder.managed_specification_workflow import ManagedSpecificationWorkflow
from auto_coder.objective_evidence import ObjectiveAnchorStore
from auto_coder.specification_adoption import SpecificationAdoptionService
from auto_coder.specification_candidate_publication import SpecificationCandidatePublisher
from auto_coder.specification_candidates import SpecificationCandidateService
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.specification_work_state import WorkStateStore
from tests.specification_candidate_fixtures import author_content
from tests.test_managed_family import FamilyNative
from tests.test_specification_adoption import GroupScenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_candidates import CONTENT, Planning, Scenario

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_use_real_commands")]


def validated_family_review(data):
    family = data["family"]
    return dict(plan_id=family["plan_id"], repository=data["specification_repository"], candidate_head=data["candidate_head"], children=[m["issue"] for m in family["children"]], selected=family["selected"], ownership="validated", contradictions="validated", dependencies="validated")


class FamilyPlanning(Planning):
    """Keep multiple real Git branches and independent native PRs in the same S."""

    def __init__(self, checkout):
        super().__init__(checkout)
        self.prs = {}

    def open_pr(self, owner, repo, **fields):
        self.pr = None
        pr = super().open_pr(owner, repo, **fields)
        pr["number"] = 60 + self.creations
        for side in ("base", "head"):
            pr[side]["repo"]["id"] = PAIR.specification.repository_id
        self.prs[pr["number"]] = pr
        return pr

    def find_pr_by_head_branch_strict(self, repository, branch):
        assert repository == SPEC
        return next((pr for pr in self.prs.values() if pr["head"]["ref"] == branch), None)

    def get_pull_request_metadata_strict(self, repository, number):
        self.pr = self.prs[number]
        return super().get_pull_request_metadata_strict(repository, number)

    def get_pr_reviews_strict(self, repo, number, *, require_complete):
        assert repo == SPEC and require_complete
        return [{"id": i, "user": {"login": "reviewer[bot]"}, "state": "COMMENTED", "commit_id": head, "body": body} for i, (r, n, head, body) in enumerate(self.reviewer.history, 1) if (r, n) == (repo, number)]

    def get_pr_review_threads_strict(self, repo, number):
        assert repo == SPEC and number in self.prs
        return []

    def get_pr_comments_strict(self, repo, number):
        return self.get_pr_review_threads_strict(repo, number)


class SubmittedGroup(Scenario):
    def __init__(self, root, *, submit=True):
        super().__init__(root)
        self.db = root / "family-work.sqlite3"
        self.work = WorkStateStore(self.db)
        self.native = FamilyNative(PAIR, 7, (17, 19, 23), dependencies={19: (23,)})
        self.planning = FamilyPlanning(self.spec_root)
        self.reopen()
        if submit:
            self.plan = self.authority.submit(PRODUCT, 7, "family-submission", pair=PAIR, groups=((17, 19), (23,)), capture_submission=True)
        self.verdict = {}
        self.result = "ready"
        self.findings = []

    def reopen(self):
        self.work = WorkStateStore(self.db)
        self.authority = ManagedFamilyAuthority(self.native, store=ManagedFamilyStore(self.work), pairs=SpecificationPairStore())
        self.service = SpecificationCandidateService(PRODUCT, self.product, self.planning, self.product_root, self.spec_root, family_authority=self.authority, prompt_runner=self.answer)
        self.service.publisher = SpecificationCandidatePublisher(self.planning, reviewer_for=lambda _: self.planning.reviewer)
        self.adoption = SpecificationAdoptionService(self.service, self.work)
        self.engine = type(self.engine)(self.planning)

    def answer(self, prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        self.prompts.append(data)
        group = data["family"]["selected"]
        response = {"status": "written", "documents": {}, "findings": [], "choices": [], "source_evidence": [{"path": "jobs.py", "start_line": 2, "end_line": 2}]}
        if data["operation"] == "draft":
            response["documents"] = {str(n): CONTENT for n in group}
        else:
            assert data["operation"] == "review"
            response.update(status=self.result, findings=self.findings, family_review={**validated_family_review(data), **self.verdict})
        return json.dumps(response)

    def publish(self, group):
        attempt = self.plan.group_attempt(group)
        op = self.service.register_formal_change(self.work, group, attempt, {n: self.work.work(PRODUCT, n).generation for n in group})
        result = self.service.author_registered(self.work, op.binding.binding_id)
        assert result.status == "submitted", result
        return result.binding

    async def review(self, binding):
        await self.engine._reconcile_registered_planning_prs(PRODUCT)
        observation = next(x for x in self.engine.current_planning_pr_observations(PRODUCT, "specification") if x.binding_id == binding.binding_id)
        return await self.service.assess(self.engine, observation)

    def edit(self, binding, n):
        self.spec_ref = "refs/heads/" + binding.head_ref
        text = git(self.spec_root, "show", f"{self.spec_ref}:changes/{n}.md") + "\nReview the updated public outcome.\n"
        return self.edit_spec(f"changes/{n}.md", text)

    def merge(self, binding):
        self.planning.pr = self.planning.prs[binding.pr_number]
        return GroupScenario.merge(self, binding)


async def test_group_findings_survive_restart_and_only_corrected_group_is_adopted(tmp_path):
    env = SubmittedGroup(tmp_path)
    sibling = env.publish((23,))
    group = env.publish((17, 19))
    env.result = "blocked"
    env.findings = ["#19 and #23 impose contradictory behavior on the same job."]
    env.verdict = {"contradictions": "blocked"}
    blocked = await env.review(group)
    assert blocked.status == "blocked" and "#23" in blocked.detail
    data = env.prompts[-1]
    assert data["candidate_head"] == git(env.spec_root, "rev-parse", group.head_ref)
    assert set(data["documents"]) == {"17", "19"} and data["family"]["parent"]["issue"] == 7
    assert [(m["issue"], m["dependencies"]) for m in data["family"]["children"]] == [(17, []), (19, [23]), (23, [])]
    (contract,) = data["family"]["sibling_contracts"]
    assert (contract["issue"], contract["repository"], contract["pr_number"], contract["path"]) == (23, SPEC, sibling.pr_number, "changes/23.md")
    assert contract["document"] == git(env.spec_root, "show", contract["reviewed_head"] + ":changes/23.md") + "\n"
    env.reopen()
    assert (await env.review(group)).status == "blocked"
    receipt = env.service.state.family_receipt(blocked.ticket)
    assert receipt.checks == {"ownership": "validated", "dependencies": "validated", "contradictions": "blocked"}
    retained = receipt.scope["sibling_contracts"][0]
    assert retained["reviewed_head"] == contract["reviewed_head"] and "document" not in retained and len(retained["document_sha256"]) == 64
    assert (await env.adoption.authorize(env.engine, blocked.ticket)).status == "pending"
    assert all(env.work.work(PRODUCT, n).adopted is None for n in group.members)
    env.result, env.verdict, env.findings = "ready", {}, []
    env.edit(group, 19)
    ready = await env.review(group)
    assert ready.status == "ready" and ready.ticket.identity.family_digest and ready.ticket != blocked.ticket
    assert (await env.adoption.authorize(env.engine, ready.ticket)).status == "authorized"
    integrated = env.merge(group)
    env.reopen()
    adopted = env.adoption.reconcile(group.binding_id)
    assert adopted.status == "adopted", adopted.reason
    assert [(a.issue_number, a.path, a.commit) for a in adopted.revisions] == [(17, "changes/17.md", integrated), (19, "changes/19.md", integrated)]
    assert env.adoption.reconcile(group.binding_id).revisions == adopted.revisions
    assert not env.work.work(PRODUCT, 7).adopted and not env.work.work(PRODUCT, 23).adopted


@pytest.mark.parametrize("fault", ["omitted-child", "wrong-S", "unresolved", "missing-edge", "wrong-group"])
async def test_generic_ready_cannot_override_unresolved_or_misdirected_family_verdict(tmp_path, fault):
    env = SubmittedGroup(tmp_path)
    group = env.publish((17, 19))
    env.verdict = {"omitted-child": {"children": [17, 19]}, "wrong-S": {"repository": PRODUCT}, "unresolved": {"ownership": "unresolved"}, "missing-edge": {"dependencies": "blocked"}, "wrong-group": {"selected": [19]}}[fault]
    reviewed = await env.review(group)
    assert reviewed.status == "deferred" and reviewed.ticket and not env.service.state.ready(reviewed.ticket)
    assert not env.planning.reviewer.history


async def test_external_merge_cannot_adopt_after_an_independent_sibling_head_changed(tmp_path):
    env = SubmittedGroup(tmp_path)
    sibling = env.publish((23,))
    group = env.publish((17, 19))
    first = await env.review(group)
    assert first.status == "ready"
    env.edit(sibling, 23)
    assert not await env.service.ready_for_adoption(env.engine, first.ticket)
    current = await env.review(group)
    assert current.ticket.identity.head_sha == first.ticket.identity.head_sha
    assert current.ticket.identity.family_digest != first.ticket.identity.family_digest
    assert (await env.adoption.authorize(env.engine, current.ticket)).status == "authorized"
    env.merge(group)
    env.edit(sibling, 23)
    env.reopen()
    pending = env.adoption.reconcile(group.binding_id)
    assert pending.status == "pending" and "sibling" in pending.reason
    assert all(env.work.work(PRODUCT, n).adopted is None for n in group.members)


async def test_remote_family_change_fences_ready_and_unsubmitted_group_cannot_register(tmp_path):
    env = SubmittedGroup(tmp_path)
    for n in (7, 17, 23):
        SpecificationPairStore().bind(n, "unapproved", PAIR)
    with pytest.raises(FamilyBlocked):
        env.service.register_formal_change(env.work, (17, 23), "unapproved", {17: 0, 23: 0})
    with pytest.raises(FamilyBlocked):
        env.service.register_formal_change(env.work, (7,), "unapproved", {7: 0})
    group = env.publish((17, 19))
    env.native.issues[23]["state"] = "closed"
    ready = await env.review(group)
    assert ready.status == "ready"  # Undrafted, closed sibling still contributes its fixed Objective.
    env.native.offline.add(23)
    assert (await env.review(group)).status == "deferred"
    assert not env.service.state.ready(ready.ticket)
    env.native.offline.clear()
    env.native.children[7] = (17, 19)
    assert (await env.review(group)).status == "blocked"


async def test_sibling_integration_cleanup_and_closed_issue_keep_exact_family_evidence(tmp_path):
    env = SubmittedGroup(tmp_path)
    sibling = env.publish((23,))
    group = env.publish((17, 19))
    ready = await env.review(group)
    sister_ready = await env.review(sibling)
    assert (await env.adoption.authorize(env.engine, sister_ready.ticket)).status == "authorized"
    integrated = env.merge(sibling)
    assert env.adoption.reconcile(sibling.binding_id).status == "adopted"
    git(env.spec_root, "read-tree", integrated)
    git(env.spec_root, "update-index", "--force-remove", "changes/23.md")
    deletion = git(env.spec_root, "commit-tree", git(env.spec_root, "write-tree"), "-p", integrated, data="Settle the sibling")
    git(env.spec_root, "update-ref", "refs/heads/planned", deletion, integrated)
    env.native.issues[23]["state"] = "closed"
    env.reopen()
    env.service.confirm_review_sources(group, PAIR, ready.ticket)
    fresh = await env.review(group)
    assert fresh.status == "ready" and fresh.ticket.identity.family_digest == ready.ticket.identity.family_digest
    assert env.prompts[-1]["family"]["sibling_contracts"][0]["document"] == git(env.spec_root, "show", integrated + ":changes/23.md") + "\n"


async def test_wrong_native_s_repository_id_blocks_reviews_without_any_outbound_finding(tmp_path):
    env = SubmittedGroup(tmp_path)
    group = env.publish((17, 19))
    env.planning.prs[group.pr_number]["head"]["repo"]["id"] = PAIR.implementation.repository_id
    result = await env.review(group)
    assert result.status == "blocked" and not env.planning.reviewer.history
    assert env.work.work(PRODUCT, 17).adopted is None


async def test_cold_product_object_cache_uses_only_p_scoped_read_on_each_review_entry_point(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from auto_coder.github_controller_auth import ControllerCredential
    from auto_coder.util.gh_cache import GitHubClient

    env = SubmittedGroup(tmp_path)
    grants = []
    fetches = []

    def grant(repo, permissions):
        grants.append((repo, permissions))
        return ControllerCredential("fixture-scoped-product-read", "app", repository=repo)

    scoped = GitHubClient(auth_provider=SimpleNamespace(credential_for=grant), repository=PRODUCT)
    monkeypatch.setattr(scoped, "api_for", env.product.api_for)
    env.service.product = scoped
    real_run = subprocess.run

    def fetch_fixture(args, **kw):
        if "fetch" in args:
            assert args[-2:] == [f"https://github.com/{PRODUCT}.git", env.source]
            assert kw["env"]["AUTO_CODER_GIT_READ_HEADER"].startswith("Authorization: Basic ")
            fetches.append(kw["cwd"])
            return real_run(["git", "fetch", "--no-tags", "--no-write-fetch-head", "--", str(env.product_root), env.source], cwd=kw["cwd"], capture_output=True)
        return real_run(args, **kw)

    monkeypatch.setattr(subprocess, "run", fetch_fixture)

    def cold(name):
        root = tmp_path / name
        root.mkdir()
        git(root, "init", "-q")
        git(root, "remote", "add", "origin", f"https://github.com/{PRODUCT}.git")
        env.service.product_checkout = root
        return root

    drafting = cold("private-product-drafting")
    group = env.publish((17, 19))
    reviewing = cold("private-product-review")
    assert (await env.review(group)).status == "ready"
    assert fetches == [drafting, reviewing] and grants == [(PRODUCT, {"contents": "read"})] * 2
    assert git(reviewing, "rev-parse", env.source + "^{commit}") == env.source


async def test_external_merge_after_observed_dependency_aba_cannot_resurrect_old_pass(tmp_path):
    env = SubmittedGroup(tmp_path)
    group = env.publish((17, 19))
    ready = await env.review(group)
    assert (await env.adoption.authorize(env.engine, ready.ticket)).status == "authorized"
    env.native.children[7] = (17, 19)
    assert not await env.service.ready_for_adoption(env.engine, ready.ticket)
    env.native.children[7] = (17, 19, 23)
    env.merge(group)
    env.reopen()
    result = env.adoption.reconcile(group.binding_id)
    assert result.status == "pending" and all(env.work.work(PRODUCT, n).adopted is None for n in group.members)


async def test_remote_sibling_publication_after_a_lost_create_is_never_treated_as_undrafted(tmp_path, monkeypatch):
    env = SubmittedGroup(tmp_path)
    group = env.publish((17, 19))
    attempt = env.plan.group_attempt((23,))
    operation = env.service.register_formal_change(env.work, (23,), attempt, {23: env.work.work(PRODUCT, 23).generation})
    # No S branch or PR yet. The known sibling's fixed Objective is sufficient for independent review.
    assert (await env.review(group)).status == "ready"
    with monkeypatch.context() as lost:

        def lose_confirmation(_self, *_args, **_kw):
            raise TimeoutError("Controller interrupted after the native create")

        lost.setattr("auto_coder.workflow_pr_binding.WorkflowPrBindingRepository.confirm", lose_confirmation)
        with pytest.raises(TimeoutError):
            env.service.author_registered(env.work, operation.binding.binding_id)
    assert env.planning.creations == 2
    env.reopen()
    result = await env.review(group)
    assert result.status == "deferred" and "23" in result.detail
    assert env.service.author_registered(env.work, operation.binding.binding_id).status == "submitted"
    assert env.planning.creations == 2
    assert (await env.review(group)).status == "ready"
    assert env.prompts[-1]["family"]["sibling_contracts"][0]["issue"] == 23


def registered_workflow(env, monkeypatch):
    workflow = ManagedSpecificationWorkflow(env.native, AutomationConfig(), env.work)
    monkeypatch.setattr(workflow, "_pair", lambda *_: PAIR)
    monkeypatch.setattr("auto_coder.managed_specification_workflow.specification_candidates_for_pair", lambda *_: env.service)
    return workflow


async def test_complete_submitted_text_survives_restart_and_is_reviewed_at_each_head(tmp_path, monkeypatch):
    env = SubmittedGroup(tmp_path, submit=False)
    env.native = FamilyNative(PAIR, 17)
    native = env.native.issues[17]
    native["title"] = "Bound cleanup for @operators"
    native["body"] = (
        "## Objective\r\nClean up completed test runs.\r\n\r\n"
        "## Operational boundary\r\nStop only processes owned by that run. Leave unrelated processes running.\r\n\r\n"
        "## Acceptance\r\nKeep the required CI guard and its bounded test selection.\r\n\r\n"
        "## Notes\r\n```text\r\nexact @reference café  \r\n```\r\n"
    )
    expected = {
        "repository": PRODUCT,
        "issue_number": 17,
        "native_issue_id": native["id"],
        "source_identity": f"managed-family-submission:original:issue-id={native['id']}:updated-at={native['updated_at']}",
        "title": native["title"],
        "body": native["body"],
    }
    env.reopen()
    workflow = registered_workflow(env, monkeypatch)
    # Accept the plan and simulate an asynchronous handoff before authoring.
    plan = workflow.authority.submit(PRODUCT, 17, "original", pair=PAIR, capture_submission=True)
    native.update(title="Edited title", body="## Objective\nClean up completed test runs.\n\n## Notes\nEdited body.", updated_at="2026-11-04T09:00:00Z")
    env.reopen()
    workflow = registered_workflow(env, monkeypatch)
    assert workflow.authority.submit(PRODUCT, 17, "original", pair=PAIR, capture_submission=True) == plan

    cleanup = "Terminate test-run-owned workers and preserve every outside process."
    ci = "Retain the mandatory CI check and continue running the same targeted tests."

    def content(requirement):
        return author_content(requirement, "Finish a test run with a separate process present, then inspect that process and the required CI run.", non_goals="Changes to unrelated workflows.", guidance="Inspect the completed-run cleanup path in jobs.py.")

    def answer(prompt):
        instructions, evidence = prompt.split("Exact candidate input:\n")
        assert "A material omission, weakening, contradiction or expansion blocks readiness" in instructions
        data = json.loads(evidence)
        env.prompts.append(data)
        assert data["original_submitted_issues"] == [expected]
        assert data["members"] == [{"issue_number": 17, "objective": "Clean up completed test runs.", "source_identity": expected["source_identity"]}]
        reply = dict(status="written", documents={}, findings=[], choices=[], source_evidence=[{"path": "jobs.py", "start_line": 2, "end_line": 2}])
        if data["operation"] == "draft":
            reply["documents"] = {"17": content(cleanup)}
        elif data["operation"] == "repair":
            assert data["findings"] in (
                ["The candidate drops the required CI guard or its bounded test selection."],
                ["The cleanup boundary for unrelated processes is omitted or contradicted."],
            )
            reply["documents"] = {"17": content(f"{cleanup} {ci}")}
        else:
            document = data["documents"]["17"]
            source = data["original_submitted_issues"][0]["body"]
            if "Leave unrelated processes running." in source and cleanup not in document:
                reply.update(status="repair", findings=["The cleanup boundary for unrelated processes is omitted or contradicted."])
            elif "Keep the required CI guard and its bounded test selection." in source and ci not in document:
                reply.update(status="repair", findings=["The candidate drops the required CI guard or its bounded test selection."])
            else:
                reply.update(status="ready")
        return json.dumps(reply)

    env.service.prompt_runner = answer
    publication = workflow.advance(plan).groups[0]
    assert publication.status == "submitted", publication
    op = env.work.specification_for_attempt(PAIR, plan.group_attempt((17,)))
    binding = op.binding
    original_head = git(env.spec_root, "rev-parse", binding.head_ref)
    repaired = await env.review(binding)
    assert repaired.status == "repaired"
    assert [p["operation"] for p in env.prompts] == ["draft", "review", "repair"]
    assert [p["candidate_head"] for p in env.prompts] == [None, original_head, original_head]
    ready = await env.review(binding)
    assert ready.status == "ready"
    assert ready.ticket.identity.head_sha != original_head
    env.spec_ref = "refs/heads/" + binding.head_ref
    reviewed_doc = git(env.spec_root, "show", f"{env.spec_ref}:changes/17.md")
    for bad in ("Clean up test processes.", "Terminate all workers, including unrelated processes."):
        changed_head = env.edit_spec("changes/17.md", reviewed_doc.replace(cleanup, bad) + "\n")
        assert not await env.service.ready_for_adoption(env.engine, ready.ticket)
        result = await env.review(binding)
        assert result.status == "repaired", result
        assert [p["candidate_head"] for p in env.prompts[-2:]] == [changed_head, changed_head]
        assert "cleanup boundary" in result.detail
    prompt_count, review_count = len(env.prompts), len(env.planning.reviewer.history)
    env.edit_spec("changes/17.md", reviewed_doc + "\n" + "é" * 65536)
    oversized = await env.review(binding)
    assert oversized.status == "deferred" and "review prompt exceeds" in oversized.detail
    assert (len(env.prompts), len(env.planning.reviewer.history)) == (prompt_count, review_count)
    assert env.work.work(PRODUCT, 17).adopted is None


async def test_group_draft_and_review_use_only_the_selected_members_original_text(tmp_path):
    env = SubmittedGroup(tmp_path)
    originals = {n: (env.native.issues[n]["title"], env.native.issues[n]["body"]) for n in (17, 19)}
    for number in originals:
        env.native.issues[number]["title"] = "Mutable title"
        env.native.issues[number]["body"] += "\n## Context\nLater unrelated edit."
    env.reopen()
    binding = env.publish((17, 19))
    assert (await env.review(binding)).status == "ready"
    for prompt in env.prompts:
        evidence = prompt["original_submitted_issues"]
        assert {row["issue_number"]: (row["title"], row["body"]) for row in evidence} == originals
        assert [(row["issue_number"], row["native_issue_id"]) for row in evidence] == [(17, 10017), (19, 10019)]


@pytest.mark.parametrize("fault", ["missing", "foreign-member", "older-attempt", "oversized"])
async def test_registered_work_defers_incomplete_original_before_candidate_publication(tmp_path, monkeypatch, fault):
    env = SubmittedGroup(tmp_path, submit=False)
    env.native = FamilyNative(PAIR, 17)
    env.reopen()
    workflow = registered_workflow(env, monkeypatch)
    native = env.native.issues[17]
    if fault == "oversized":
        native["body"] += "\n## Context\n" + "é" * 65536
        plan = workflow.authority.submit(PRODUCT, 17, "original", pair=PAIR, capture_submission=True)
    else:
        # Seed an old Objective-only submission or a mismatched retained record.
        ObjectiveAnchorStore(PRODUCT).capture_submission(17, native["body"], "historical-anchor")
        (member,) = workflow.authority._members(PRODUCT, workflow.authority._stable_issues(PRODUCT, 17), capture_request=None if fault == "missing" else "original")
        if fault == "foreign-member":
            member = replace(member, submission=replace(member.submission, issue_number=19))
        elif fault == "older-attempt":
            member = replace(member, submission=replace(member.submission, source_identity=member.submission.source_identity.replace(":original:", ":older:")))
        draft = FamilyPlan("", PAIR, member, (), ((17,),), "original")
        plan = workflow.plans.accept(replace(draft, plan_id=_digest(draft, None)), workflow.authority.pairs, None)
    result = workflow.advance(plan).groups[0]
    assert result.status == "deferred"
    assert ("transport budget" if fault == "oversized" else "Complete original submitted Issue text is unavailable") in result.detail
    assert not env.prompts and not env.planning.prs and not env.planning.reviewer.history
    assert env.work.work(PRODUCT, 17).adopted is None


@pytest.mark.parametrize(
    "case_id,missing",
    [
        ("submitted-owned-process-boundary-omitted", "owned-process boundary"),
        ("submitted-ci-guard-omitted", "CI guard and focused selection"),
        ("submitted-title-only-boundary-omitted", "cleanup exit status"),
        ("submitted-boundaries-preserved-in-equivalent-wording", None),
    ],
)
async def test_group_review_compares_each_condition_in_the_shared_semantic_fixture(tmp_path, case_id, missing):
    path = Path(__file__).resolve().parents[1] / "prompt-evals/targets/specification-candidate/cases/original-issue-fidelity.yaml"
    cases = {row["vars"]["id"]: row["vars"] for row in yaml.safe_load(path.read_text())}
    case = cases[case_id]
    equivalent = cases["submitted-boundaries-preserved-in-equivalent-wording"]
    env = SubmittedGroup(tmp_path, submit=False)
    (env.product_root / "retry.py").write_text(case["source"])
    git(env.product_root, "add", "retry.py")
    git(env.product_root, "commit", "-qm", "Use the shared semantic fixture source")
    env.native = FamilyNative(PAIR, 7, (17, 19))
    native = env.native.issues[17]
    native.update(title=case["issue_title"], body=case["issue_body"])
    env.reopen()
    env.plan = env.authority.submit(PRODUCT, 7, "shared-semantic-fixture", pair=PAIR, capture_submission=True)

    def content(fields):
        requirements = [line.split(": ", 1) for line in fields["requirements"].splitlines()]
        acceptance = [line.split(": ", 1) for line in fields["acceptance"].splitlines()]
        return {
            "requirements": [{"id": req_id, "text": text} for req_id, text in requirements],
            "acceptance_scenarios": [{"requirement_ids": [req_id], "text": text} for req_id, text in acceptance],
            "non_goals": fields["exclusions"],
            "implementation_guidance": fields["plan"],
        }

    def answer(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        env.prompts.append(data)
        source, sibling = data["original_submitted_issues"]
        assert (source["issue_number"], source["title"], source["body"]) == (17, case["issue_title"], case["issue_body"])
        assert (sibling["issue_number"], sibling["body"]) == (19, env.native.issues[19]["body"])
        result = dict(status="written", documents={}, findings=[], choices=[], source_evidence=[{"path": "retry.py", "start_line": 1, "end_line": 1}])
        if data["operation"] == "review":
            assert "Stop only processes owned by the completed run" in source["body"]
            assert "Keep the required CI guard" in source["body"]
            assert "exit status" in source["title"] and "exit status" not in source["body"]
            document = data["documents"]["17"]
            names = ("owned-process boundary", "CI guard and focused selection", "cleanup exit status")
            expected_lines = zip(names, equivalent["requirements"].splitlines(), equivalent["acceptance"].splitlines())
            omitted = [name for name, requirement, acceptance in expected_lines if requirement not in document or acceptance not in document]
            result.update(status="repair" if omitted else "ready", findings=omitted, family_review=validated_family_review(data))
        else:
            result["documents"] = {"17": content(case if data["operation"] == "draft" else equivalent), "19": CONTENT}
        return json.dumps(result)

    env.service.prompt_runner = answer
    binding = env.publish((17, 19))
    first = await env.review(binding)
    if missing is None:
        assert first.status == "ready"
        assert [data["operation"] for data in env.prompts] == ["draft", "review"]
    else:
        assert first.status == "repaired", first
        assert first.detail == missing
        assert env.prompts[-1]["findings"] == [missing]
        assert (await env.review(binding)).status == "ready"
        assert [data["operation"] for data in env.prompts] == ["draft", "review", "repair", "review"]
