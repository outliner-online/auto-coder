"""Exercise Issue-origin drafting, registered observation and exact review with two Git histories."""

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.objective_evidence import ObjectiveAnchorStore, ObjectiveScopeSelection, extract_objective
from auto_coder.requirement_contract import NormativeRequirement
from auto_coder.specification_candidate_publication import SpecificationCandidatePublisher
from auto_coder.specification_candidates import SpecificationCandidateService
from auto_coder.specification_repository import SpecificationPairStore
from tests.specification_candidate_fixtures import author_content
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, PlanningGitHub, Reviewer, git, make_repo

pytestmark = pytest.mark.usefixtures("_use_real_commands")

ATTEMPT = "issue-17-attempt"
OBJECTIVE = "Retry cancelled jobs."
SOURCE = "github-issue-submission:17:original:issue-id=350:updated-at=2026-08-01"
DOCUMENT = f"""## Objective
{OBJECTIVE}

## Requirements
REQ-001: Retry a cancelled job and preserve its original input.

## Acceptance Scenarios
REQ-001: Cancel an admitted job and verify that its retry receives the initial input.

## Non-goals
Changing the retry policy for failed jobs.

## Initial Implementation Prompt
Extend the cancellation path in jobs.py and check the retried input.
"""
CONTENT = author_content("Retry a cancelled job and preserve its original input.", "Cancel an admitted job and verify that its retry receives the initial input.", non_goals="Changing the retry policy for failed jobs.", guidance="Extend the cancellation path in jobs.py and check the retried input.")

ALTERNATIVES = [
    {"label": "Retry once", "consequence": "A second cancellation ends the job."},
    {"label": "Retry twice", "consequence": "A second cancellation schedules one more attempt."},
]


class Product:
    """Only Issue and branch reads are available on the product-side boundary."""

    def __init__(self, checkout):
        self.checkout = checkout
        self.body = "## Objective\n" + OBJECTIVE

    def api_for(self, repository, **_kwargs):
        assert repository == PRODUCT
        return SimpleNamespace(git=SimpleNamespace(get_ref=self.get_ref))

    def get_ref(self, owner, name, ref):
        assert (owner + "/" + name, ref) == (PRODUCT, "heads/main")
        return {"ref": "refs/" + ref, "object": {"type": "commit", "sha": git(self.checkout, "rev-parse", "refs/" + ref)}}

    def get_issue_dispatch_snapshot_strict(self, repository, number):
        assert (repository, number) == (PRODUCT, 17)
        return {"id": 350, "number": number, "body": self.body, "state": "open"}

    def get_repository_branch(self, repository, branch):
        assert (repository, branch) == (PRODUCT, "main")
        return {"commit": {"sha": git(self.checkout, "rev-parse", branch)}}


class Planning(PlanningGitHub):
    def __init__(self, checkout):
        super().__init__(checkout)
        self.lose_create_response = False
        self.reviewer = Reviewer()
        self.required_check = None
        self.conversation = []
        self.api.repos.get_branch = self.branch_protection
        self.api.repos.get_branch_rules = lambda *_args, **_kw: []
        self.api.repos.get_collaborator_permission_level = lambda owner, repo, login: {"permission": "write", "user": {"id": 97, "login": login}}
        self.api.repos.get_combined_status_for_ref = lambda _o, _r, sha, **_kw: {"sha": sha, "total_count": 0, "statuses": []}

    def get_ref(self, owner, repo, ref):
        observed = super().get_ref(owner, repo, ref)
        return {"ref": "refs/" + ref, "object": {"type": "commit", **observed["object"]}}

    def branch_protection(self, owner, name, branch):
        assert (owner + "/" + name, branch) == (SPEC, "planned")
        if self.required_check is None:
            return {"name": branch, "protected": False}
        return {"name": branch, "protected": True, "protection": {"required_status_checks": {"contexts": ["planning-format"]}}}

    def get_repository_branch(self, repository, branch):
        assert (repository, branch) == (SPEC, "planned")
        return {"commit": {"sha": git(self.path, "rev-parse", branch)}}

    def get_pr_reviews_strict(self, repo, number, *, require_complete):
        assert (repo, number, require_complete) == (SPEC, 61, True)
        return [{"id": index, "user": {"login": "reviewer[bot]"}, "state": "COMMENTED", "commit_id": head, "body": body} for index, (_repo, _n, head, body) in enumerate(self.reviewer.history, 1)]

    def get_check_runs_for_ref_strict(self, repo, sha):
        assert repo == SPEC
        if self.required_check is None:
            return []
        return [{"name": "planning-format", "head_sha": sha, "status": "completed", "conclusion": self.required_check}]

    def get_pr_review_threads_strict(self, repo, number):
        assert (repo, number) == (SPEC, 61)
        return []

    def get_pr_comments_strict(self, repo, number):
        assert (repo, number) == (SPEC, 61)
        return list(self.conversation)


class Scenario:
    def __init__(self, root):
        self.product_root = root / "application"
        self.spec_root = root / "planning"
        make_repo(self.product_root, PRODUCT, "main")
        (self.product_root / "jobs.py").write_text("def cancel(job):\n    return job.input\n")
        git(self.product_root, "add", "jobs.py")
        git(self.product_root, "commit", "-qm", "Cancellation entry")
        self.source = git(self.product_root, "rev-parse", "HEAD")
        self.base = make_repo(self.spec_root, SPEC, "planned")
        self.product = Product(self.product_root)
        self.planning = Planning(self.spec_root)
        self.confirmed = (OBJECTIVE, SOURCE)
        self.responses = []
        self.prompts = []
        SpecificationPairStore().bind(17, ATTEMPT, PAIR)
        self.restart()

    def restart(self):
        self.engine = AutomationEngine(self.planning)
        self.service = SpecificationCandidateService(PRODUCT, self.product, self.planning, self.product_root, self.spec_root, prompt_runner=self.answer)
        self.service.publisher = SpecificationCandidatePublisher(self.planning, reviewer_for=lambda _repo: self.planning.reviewer)

    def confirm(self):
        ObjectiveAnchorStore(PRODUCT).capture_submission(17, self.product.body, SOURCE, title="Retry cancelled jobs")

    def expect(self, operation, status, **kwargs):
        self.responses.append((operation, {"status": status, "documents": {}, "findings": [], "choices": [], "source_evidence": [{"path": "jobs.py", "start_line": 2, "end_line": 2}], **kwargs}))

    def answer(self, prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        self.prompts.append(data)
        operation, response = self.responses.pop(0)
        assert data["operation"] == operation and data["source_revision"] == self.source
        assert data["specification_repository"] == SPEC and data["implementation_repository"] == PRODUCT
        assert data["members"] == [{"issue_number": 17, "objective": self.confirmed[0], "source_identity": self.confirmed[1]}]
        return json.dumps(response)

    def author(self):
        self.confirm()
        self.expect("draft", "written", documents={"17": CONTENT})
        submitted = self.service.author((17,), ATTEMPT)
        assert submitted.status == "submitted" and submitted.binding.repository == SPEC and submitted.binding.members == (17,)
        self.spec_ref = "refs/heads/" + submitted.binding.head_ref
        return submitted

    def edit_spec(self, path, contents):
        old = git(self.spec_root, "rev-parse", self.spec_ref)
        git(self.spec_root, "read-tree", old)
        blob = git(self.spec_root, "hash-object", "-w", "--stdin", data=contents)
        git(self.spec_root, "update-index", "--add", "--cacheinfo", "100644", blob, path)
        new = git(self.spec_root, "commit-tree", git(self.spec_root, "write-tree"), "-p", old, data="Independent planning edit")
        git(self.spec_root, "update-ref", self.spec_ref, new, old)
        return new

    async def current(self):
        await self.engine._reconcile_registered_planning_prs(PRODUCT)
        (observation,) = self.engine.current_planning_pr_observations(PRODUCT, "specification")
        return observation


@pytest.fixture
def scenario(tmp_path: Path):
    return Scenario(tmp_path)


def test_missing_or_edited_objective_cannot_become_draft_authority(scenario):
    env = scenario
    result = env.service.author((17,), ATTEMPT)
    assert result.status == "decision_required" and env.planning.pr is None and not env.prompts
    env.confirm()
    env.product.body = "## Objective\nRetry all failed jobs."
    env.restart()
    choice = env.service.author((17,), ATTEMPT)
    assert choice.status == "decision_required" and OBJECTIVE in choice.detail and "Retry all failed jobs." in choice.detail
    assert choice.request_id and not env.prompts and env.planning.pr is None
    assert env.service.choose_draft((17,), ATTEMPT, choice.request_id, choice.options[0], "owner-comment:keep-original")
    env.expect("draft", "written", documents={"17": CONTENT})
    submitted = env.service.author((17,), ATTEMPT)
    assert submitted.status == "submitted"
    assert env.prompts[-1]["owner_selection"] == choice.options[0]
    assert OBJECTIVE in git(env.spec_root, "show", submitted.binding.head_ref + ":changes/17.md")
    assert git(env.product_root, "rev-parse", "main") == env.source


def test_typed_draft_publishes_exact_contract_with_false_success_analysis_only_in_guidance(scenario):
    env = scenario
    env.confirm()
    analysis = "Permitted false-success exposure: none in this example."
    env.expect("draft", "written", documents={"17": {**CONTENT, "implementation_guidance": CONTENT["implementation_guidance"] + "\n\n" + analysis}})
    submitted = env.service.author((17,), ATTEMPT)
    assert submitted.status == "submitted"
    head = git(env.spec_root, "rev-parse", submitted.binding.head_ref)
    snapshot = env.service.publisher.snapshot(submitted.binding, env.spec_root, head)
    assert snapshot.invalid_contracts == () and snapshot.changed_paths == ("changes/17.md",)
    artifact = snapshot.artifacts[17]
    assert artifact.text == DOCUMENT + "\n" + analysis + "\n"
    assert artifact.manifest.explicit_contract_valid
    assert artifact.manifest.requirements == (NormativeRequirement("REQ-001", "Retry a cancelled job and preserve its original input."),)
    assert artifact.text.split("## Acceptance Scenarios\n")[1].split("\n\n## Non-goals")[0] == "REQ-001: Cancel an admitted job and verify that its retry receives the initial input."
    assert artifact.text.split("## Initial Implementation Prompt\n")[1].endswith(analysis + "\n")
    assert not env.service.state.history(submitted.binding.binding_id)
    assert not env.planning.reviewer.history


@pytest.mark.asyncio
async def test_typed_repair_keeps_legacy_prose_evidence_but_renders_analysis_outside_contract(scenario):
    env = scenario
    binding = env.author().binding
    analysis = "Permitted false-success exposure: none in this example."
    invalid = DOCUMENT.replace("\n\n## Acceptance Scenarios", "\n" + analysis + "\n\n## Acceptance Scenarios")
    bad = env.edit_spec("changes/17.md", invalid)
    env.expect("review", "ready")
    env.expect("repair", "written", documents={"17": {**CONTENT, "implementation_guidance": CONTENT["implementation_guidance"] + "\n\n" + analysis}})
    repaired = await env.service.assess(env.engine, await env.current())
    assert repaired.status == "repaired"
    head = git(env.spec_root, "rev-parse", env.spec_ref)
    snapshot = env.service.publisher.snapshot(binding, env.spec_root, head)
    assert snapshot.artifacts[17].text == DOCUMENT + "\n" + analysis + "\n"
    assert snapshot.artifacts[17].manifest.requirements == (NormativeRequirement("REQ-001", "Retry a cancelled job and preserve its original input."),)
    assert env.prompts[-2]["documents"]["17"] == invalid and env.prompts[-1]["documents"]["17"] == invalid
    assert env.service.publisher.previous_documents(binding, env.spec_root, head) == {17: invalid}
    assert [(record.ticket.identity.head_sha, record.status) for record in env.service.state.history(binding.binding_id)] == [(bad, "repair")]


@pytest.mark.asyncio
async def test_content_authoring_and_repair_publish_only_original_objective_with_all_sections(scenario):
    env = scenario
    env.confirm()
    env.expect("draft", "written", documents={"17": CONTENT})
    submitted = env.service.author((17,), ATTEMPT)
    assert submitted.status == "submitted"
    env.spec_ref = "refs/heads/" + submitted.binding.head_ref
    published = git(env.spec_root, "show", env.spec_ref + ":changes/17.md")
    assert published == DOCUMENT.strip()
    assert extract_objective(published).text == OBJECTIVE
    assert SOURCE not in published and "Authoring notes" not in published
    # The #3107 H1/copied-Objective/source-note shape is an invalid published
    # artifact. Independent review must inspect those bytes, without shaping.
    source_note = "Source note: the Objective comes from the recorded owner submission."
    observed = DOCUMENT.replace(OBJECTIVE, OBJECTIVE + "\n\n" + source_note).replace("## ", "# ")
    assert sum(line.startswith("# ") for line in observed.splitlines()) == 5
    changed = env.edit_spec("changes/17.md", observed)
    env.expect("review", "ready")
    env.expect("repair", "written", documents={"17": CONTENT})
    result = await env.service.assess(env.engine, await env.current())
    assert result.status == "repaired"
    repaired = git(env.spec_root, "show", env.spec_ref + ":changes/17.md")
    assert repaired == DOCUMENT.strip() and extract_objective(repaired).text == OBJECTIVE
    assert source_note not in repaired and SOURCE not in repaired
    assert env.prompts[-2]["documents"]["17"] == observed
    assert any("confirmed Objective" in finding for finding in env.prompts[-1]["findings"])
    assert [(r.ticket.identity.head_sha, r.status) for r in env.service.state.history(submitted.binding.binding_id)] == [(changed, "repair")]
    assert [p["operation"] for p in env.prompts] == ["draft", "review", "repair"]


@pytest.mark.asyncio
async def test_changed_published_objective_is_rejected_and_repaired_from_confirmed_intent(scenario):
    env = scenario
    binding = env.author().binding
    changed = env.edit_spec("changes/17.md", DOCUMENT.replace(OBJECTIVE, "Retry all failed jobs."))
    env.expect("review", "ready")
    env.expect("repair", "written", documents={"17": CONTENT})
    result = await env.service.assess(env.engine, await env.current())
    assert result.status == "repaired"
    assert git(env.spec_root, "show", env.spec_ref + ":changes/17.md") == DOCUMENT.strip()
    assert "Retry all failed jobs." in env.prompts[-2]["documents"]["17"]
    assert env.prompts[-1]["members"][0]["objective"] == OBJECTIVE
    assert any("confirmed Objective" in finding for finding in env.prompts[-1]["findings"])
    assert [(r.ticket.identity.head_sha, r.status) for r in env.service.state.history(binding.binding_id)] == [(changed, "repair")]


@pytest.mark.asyncio
@pytest.mark.parametrize("requirement,finding", [("REQ-001: Retry all failed jobs.", "REQ-001 expands the confirmed cancellation-only scope to failed jobs."), ("REQ-001: Retry a cancelled job.", "REQ-001 permits false success by discarding the original input on retry.")])
async def test_rendered_content_still_requires_independent_semantic_review(scenario, requirement, finding):
    env = scenario
    env.confirm()
    env.expect("draft", "written", documents={"17": {**CONTENT, "requirements": [{"id": "REQ-001", "text": requirement.removeprefix("REQ-001: ")}]}})
    submitted = env.service.author((17,), ATTEMPT)
    assert submitted.status == "submitted"
    env.spec_ref = "refs/heads/" + submitted.binding.head_ref
    published = git(env.spec_root, "show", env.spec_ref + ":changes/17.md")
    assert requirement in published and extract_objective(published).text == OBJECTIVE
    assert not env.service.state.history(submitted.binding.binding_id)
    env.expect("review", "repair", findings=[finding])
    env.expect("repair", "written", documents={"17": CONTENT})
    result = await env.service.assess(env.engine, await env.current())
    assert result.status == "repaired"
    assert finding in env.prompts[-1]["findings"]
    assert git(env.spec_root, "show", env.spec_ref + ":changes/17.md") == DOCUMENT.strip()
    assert all(record.status == "repair" for record in env.service.state.history(submitted.binding.binding_id))


def test_malformed_json_draft_is_not_published_or_retried(scenario):
    env = scenario
    env.confirm()
    calls = []

    def malformed(prompt):
        calls.append(prompt)
        return '{"status":"written","documents":'

    env.service.prompt_runner = malformed
    with pytest.raises(json.JSONDecodeError):
        env.service.author((17,), ATTEMPT)
    assert len(calls) == 1
    assert env.planning.pr is None and env.planning.creations == 0 and env.planning.cas_writes == 0
    assert git(env.spec_root, "rev-parse", "planned") == env.base


def test_missing_anchor_still_gates_authoring_after_restart(scenario):
    env = scenario
    for _ in range(2):
        env.restart()
        result = env.service.author((17,), ATTEMPT)
        assert result.status == "decision_required"
        assert not env.prompts and env.planning.pr is None


@pytest.mark.asyncio
async def test_registered_candidate_repairs_then_reviews_exact_new_head_from_pinned_source(scenario):
    env = scenario
    binding = env.author().binding
    bad = env.edit_spec("changes/17.md", DOCUMENT.replace("REQ-001: Cancel", "REQ-009: Cancel"))
    # Move P independently. The specification must still cite the admitted source.
    (env.product_root / "jobs.py").write_text("def cancel(job):\n    return None\n")
    git(env.product_root, "commit", "-qam", "Change product after submission")
    later = git(env.product_root, "rev-parse", "main")
    env.expect("review", "ready")
    env.expect("repair", "written", documents={"17": CONTENT})
    result = await env.service.assess(env.engine, await env.current())
    assert result.status == "repaired"
    corrected = git(env.spec_root, "rev-parse", env.spec_ref)
    assert git(env.spec_root, "rev-parse", corrected + "^") == bad
    assert git(env.spec_root, "show", corrected + ":changes/17.md") == DOCUMENT.strip()
    assert [p["candidate_head"] for p in env.prompts] == [None, bad, bad]
    assert "REQ" in " ".join(env.prompts[-1]["findings"])
    assert not any(record.status == "ready" for record in env.service.state.history(binding.binding_id))

    env.restart()
    env.expect("review", "ready")
    await env.current()
    ready = await env.service.assess_next(env.engine)
    assert ready.status == "ready" and ready.ticket.identity.head_sha == corrected
    assert await env.service.ready_for_adoption(env.engine, ready.ticket)
    assert [(repository, number, head) for repository, number, head, _body in env.planning.reviewer.history] == [(SPEC, 61, bad), (SPEC, 61, corrected)]
    assert [(entry.ticket.identity.head_sha, entry.status) for entry in env.service.state.history(binding.binding_id)] == [(bad, "repair"), (corrected, "ready")]
    assert git(env.product_root, "rev-parse", "main") == later and git(env.product_root, "ls-tree", "main", "changes") == ""
    assert git(env.spec_root, "rev-parse", "planned") == env.base and env.planning.creations == 1


@pytest.mark.asyncio
async def test_material_owner_choice_rejects_stale_reply_and_preserves_current_selection(scenario):
    env = scenario
    env.author()
    first = await env.current()
    env.expect("review", "decision", findings=["A second cancellation has two materially different outcomes."], choices=ALTERNATIVES)
    original = await env.service.assess(env.engine, first)
    assert original.status == "decision_required" and not await env.service.ready_for_adoption(env.engine, original.ticket)
    changed = env.edit_spec("changes/17.md", DOCUMENT.replace("and check", "and explicitly check"))
    assert not await env.service.choose(env.engine, original.ticket, original.options[0], "owner-comment:old")
    env.restart()
    env.expect("review", "decision", findings=["A second cancellation has two materially different outcomes."], choices=ALTERNATIVES)
    pending = await env.service.assess(env.engine, await env.current())
    assert pending.ticket.identity.head_sha == changed
    assert await env.service.choose(env.engine, pending.ticket, pending.options[0], "owner-comment:20")
    assert not await env.service.ready_for_adoption(env.engine, pending.ticket)
    env.expect("review", "ready")
    ready = await env.service.assess(env.engine, await env.current())
    assert ready.status == "ready" and env.prompts[-1]["owner_selection"] == pending.options[0]
    assert await env.service.ready_for_adoption(env.engine, ready.ticket)


@pytest.mark.asyncio
async def test_specification_check_failure_and_undeclared_file_revoke_readiness(scenario):
    env = scenario
    env.author()
    env.planning.required_check = "failure"
    env.expect("review", "ready")
    blocked = await env.service.assess(env.engine, await env.current())
    assert blocked.status == "blocked" and "planning-format" in blocked.detail
    env.planning.required_check = "success"
    env.expect("review", "ready")
    ready = await env.service.assess(env.engine, await env.current())
    assert ready.status == "ready" and await env.service.ready_for_adoption(env.engine, ready.ticket)
    bad_head = env.edit_spec("unrelated.txt", "This file is outside the declared member set.")
    assert not await env.service.ready_for_adoption(env.engine, ready.ticket)
    prompt_count = len(env.prompts)
    invalid = await env.service.assess(env.engine, await env.current())
    assert invalid.status == "blocked" and "declared" in invalid.detail
    assert env.planning.reviewer.history[-1][2] == bad_head
    assert len(env.prompts) == prompt_count


def test_scope_expansion_resumes_only_after_explicit_fresh_scope_preflight(scenario):
    env = scenario
    env.confirm()
    revised = "Retry failed and cancelled jobs."
    env.product.body = "## Objective\n" + revised
    pending = env.service.author((17,), ATTEMPT)
    assert env.service.choose_draft((17,), ATTEMPT, pending.request_id, pending.options[1], "owner-comment:request-preflight")
    result = env.service.author((17,), ATTEMPT)
    assert result.status == "decision_required" and env.planning.pr is None and not env.prompts
    now = datetime(2026, 8, 1, tzinfo=timezone.utc)
    owner = ObjectiveScopeSelection(issue_number=17, issue_id=350, request_id="scope-1", revision="issue-edit:4", objective=revised, owner_identity="owner", comment_id=800, comment_created_at=now.isoformat(), title="Broad retry", body=env.product.body)
    anchors = ObjectiveAnchorStore(PRODUCT)
    preflight = anchors.prepare_scope_decision(owner, now.timestamp())
    assert preflight.assessment == "replace_scope" and preflight.previous_text == OBJECTIVE
    assert env.service.author((17,), ATTEMPT).status == "decision_required" and env.planning.pr is None
    anchors.confirm_scope_decision(replace(owner, preflight_identity=preflight.preflight_identity, comment_id=801), now.timestamp())
    confirmed = anchors.require_confirmed_submission(17, env.product.body)
    assert confirmed.original_text == revised and confirmed.source_identity != SOURCE
    env.confirmed = (revised, confirmed.source_identity)
    env.restart()
    env.expect("draft", "written", documents={"17": {**CONTENT, "requirements": [{"id": "REQ-001", "text": "Retry a cancelled or failed job and preserve its original input."}], "non_goals": "Changing how jobs are admitted."}})
    assert env.service.author((17,), ATTEMPT).status == "submitted"
    assert env.prompts[-1]["owner_selection"] is None


@pytest.mark.asyncio
async def test_delayed_pass_after_native_head_change_is_never_published(scenario):
    env = scenario
    env.author()
    first = await env.current()

    def change_head_during_assessment(prompt):
        response = env.answer(prompt)
        env.edit_spec("changes/17.md", DOCUMENT.replace("initial input", "original input"))
        return response

    env.service.prompt_runner = change_head_during_assessment
    env.expect("review", "ready")
    result = await env.service.assess(env.engine, first)
    assert result.status == "deferred" and not env.planning.reviewer.history
    assert not env.service.state.history(first.binding_id)
    current = await env.current()
    assert current.head_sha != first.head_sha
    env.service.prompt_runner = env.answer
    env.expect("review", "ready")
    approved = await env.service.assess(env.engine, current)
    assert approved.status == "ready" and approved.ticket.identity.head_sha == current.head_sha


def test_unanswered_draft_choice_survives_restart_without_a_new_model_decision(scenario):
    env = scenario
    env.confirm()
    env.expect("draft", "decision", findings=["How many cancellations should terminate a job?"], choices=ALTERNATIVES)
    offered = env.service.author((17,), ATTEMPT)
    assert offered.status == "decision_required" and offered.request_id
    env.restart()
    # A subsequent model might assume the first option and produce a valid
    # document. No model call or planning publication may occur without a reply.
    env.expect("draft", "written", documents={"17": CONTENT})
    pending = env.service.author((17,), ATTEMPT)
    assert pending == offered
    assert env.planning.pr is None and len(env.prompts) == 1
    assert env.service.choose_draft((17,), ATTEMPT, pending.request_id, pending.options[0], "owner-comment:scope-7")
    assert env.service.author((17,), ATTEMPT).status == "submitted"
    assert env.prompts[-1]["owner_selection"] == pending.options[0]


@pytest.mark.asyncio
async def test_conversation_comment_wakes_a_ready_revision_and_reaches_current_review(scenario):
    env = scenario
    env.author()
    env.expect("review", "ready")
    ready = await env.service.assess(env.engine, await env.current())
    assert ready.status == "ready" and await env.service.ready_for_adoption(env.engine, ready.ticket)
    suggestion = "Increase the cancellation retry limit from three to five."
    env.planning.conversation.append({"id": 70, "body": suggestion, "user": {"login": "teammate"}, "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z"})
    refreshed = await env.current()
    assert refreshed.head_sha == ready.ticket.identity.head_sha and refreshed.delivery_id != ready.ticket.identity.delivery_id
    assert not await env.service.ready_for_adoption(env.engine, ready.ticket)
    env.expect("review", "decision", findings=["Increasing the limit changes the worst-case retry delay."], choices=ALTERNATIVES)
    prompted = await env.service.assess(env.engine, refreshed)
    assert prompted.status == "decision_required"
    assert any(suggestion in finding for finding in env.prompts[-1]["findings"])
    assert not await env.service.ready_for_adoption(env.engine, prompted.ticket)


@pytest.mark.asyncio
async def test_changed_check_cannot_discard_an_unanswered_choice_on_identical_spec_bytes(scenario):
    env = scenario
    env.author()
    env.planning.required_check = "failure"
    env.expect("review", "decision", findings=["Choose the behaviour after a second cancellation."], choices=ALTERNATIVES)
    first = await env.service.assess(env.engine, await env.current())
    assert first.status == "decision_required"
    env.restart()
    env.planning.required_check = "success"
    fresh = await env.current()
    assert fresh.delivery_id != first.ticket.identity.delivery_id and fresh.head_sha == first.ticket.identity.head_sha
    assert not await env.service.choose(env.engine, first.ticket, first.options[1], "owner-comment:old-checks")
    env.expect("review", "ready")
    pending = await env.service.assess(env.engine, fresh)
    assert pending.status == "decision_required" and pending.options == first.options and pending.ticket != first.ticket
    assert not await env.service.ready_for_adoption(env.engine, pending.ticket)
    assert await env.service.choose(env.engine, pending.ticket, pending.options[1], "owner-comment:current-checks")
    ready = await env.service.assess(env.engine, await env.current())
    assert ready.status == "ready" and env.prompts[-1]["owner_selection"] == pending.options[1]


class InterruptedRepair(BaseException):
    """Crash the worker between durable state and the caller's next instruction."""


def _expect_correcting_review(env):
    bad = env.edit_spec("changes/17.md", DOCUMENT.replace("REQ-001: Cancel", "REQ-009: Cancel"))
    corrected_text = DOCUMENT + "\nExercise retry with an input that changes after its first dispatch.\n"
    env.expect("review", "ready")
    env.expect("repair", "written", documents={"17": {**CONTENT, "implementation_guidance": CONTENT["implementation_guidance"] + "\n\nExercise retry with an input that changes after its first dispatch."}})
    return bad, corrected_text


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_applied", [False, True], ids=["after-payload-before-send", "native-push-reply-lost"])
async def test_restart_resumes_exact_repair_without_regenerating_its_documents(scenario, monkeypatch, remote_applied):
    env = scenario
    binding = env.author().binding
    bad, corrected_text = _expect_correcting_review(env)
    native_mutation = env.planning.graphql_query

    def interrupt(mutation, variables, **kwargs):
        assert variables["input"]["expectedHeadOid"] == bad
        if remote_applied:
            native_mutation(mutation, variables, **kwargs)
        raise InterruptedRepair

    with monkeypatch.context() as crash:
        crash.setattr(env.planning, "graphql_query", interrupt)
        with pytest.raises(InterruptedRepair):
            await env.service.assess(env.engine, await env.current())

    after_interrupt = git(env.spec_root, "rev-parse", env.spec_ref)
    assert (after_interrupt != bad) == remote_applied
    assert env.planning.cas_writes == int(remote_applied)
    assert [p["operation"] for p in env.prompts] == ["draft", "review", "repair"]
    assert [(r.ticket.identity.head_sha, r.status) for r in env.service.state.history(binding.binding_id)] == [(bad, "repair")]

    env.restart()
    if not remote_applied:
        # No model responses are queued. Re-evaluation or regeneration on the
        # old head would fail here even if it could produce the same bytes.
        resumed = await env.service.assess(env.engine, await env.current())
        assert resumed.status == "repaired" and resumed.binding.binding_id == binding.binding_id
    corrected = git(env.spec_root, "rev-parse", env.spec_ref)
    assert git(env.spec_root, "rev-parse", corrected + "^") == bad
    assert git(env.spec_root, "show", corrected + ":changes/17.md") == corrected_text.strip()
    assert env.planning.cas_writes == 1 and env.planning.creations == 1
    if remote_applied:
        assert corrected == after_interrupt
    assert not any(record.status == "ready" for record in env.service.state.history(binding.binding_id))

    env.expect("review", "ready")
    latest = await env.current()
    assert latest.head_sha == corrected
    reviewed = await env.service.assess(env.engine, latest)
    assert reviewed.status == "ready" and reviewed.ticket.identity.head_sha == corrected
    assert await env.service.ready_for_adoption(env.engine, reviewed.ticket)
    assert [(p["operation"], p["candidate_head"]) for p in env.prompts] == [("draft", None), ("review", bad), ("repair", bad), ("review", corrected)]
    assert [(repo, number, head) for repo, number, head, _ in env.planning.reviewer.history] == [(SPEC, 61, bad), (SPEC, 61, corrected)]
    assert git(env.spec_root, "rev-parse", env.spec_ref) == corrected and env.planning.cas_writes == 1
    assert git(env.product_root, "rev-parse", "main") == env.source and git(env.spec_root, "rev-parse", "planned") == env.base


@pytest.mark.asyncio
async def test_saved_repair_cannot_overwrite_an_independently_replaced_planning_head(scenario, monkeypatch):
    env = scenario
    env.author()
    bad, corrected_text = _expect_correcting_review(env)

    def stop_before_send(*_args, **_kwargs):
        raise InterruptedRepair

    with monkeypatch.context() as crash:
        crash.setattr(env.planning, "graphql_query", stop_before_send)
        with pytest.raises(InterruptedRepair):
            await env.service.assess(env.engine, await env.current())
    prior = await env.current()
    assert prior.head_sha == bad and env.planning.cas_writes == 0
    unrelated_edit = DOCUMENT + "\nFollow the operator's updated implementation guidance.\n"
    moved = env.edit_spec("changes/17.md", unrelated_edit)
    assert moved != bad and unrelated_edit != corrected_text
    env.restart()
    latest = await env.current()
    assert latest.head_sha == moved
    stale = await env.service.assess(env.engine, prior)
    assert stale.status in {"deferred", "decision_required", "blocked"}
    assert not env.responses and len(env.prompts) == 3 and env.planning.cas_writes == 0
    env.expect("review", "ready")
    current = await env.service.assess(env.engine, latest)
    assert current.status == "ready" and current.ticket.identity.head_sha == moved
    assert await env.service.ready_for_adoption(env.engine, current.ticket)
    assert env.prompts[-1]["documents"]["17"] == unrelated_edit
    assert env.planning.cas_writes == 0 and git(env.spec_root, "rev-parse", env.spec_ref) == moved


@pytest.mark.parametrize("failure", ["missing", "corrupted", "duplicate", "oversized"])
def test_controller_policy_failure_defers_without_draft_decision(scenario, monkeypatch, tmp_path, failure):
    from auto_coder import external_read_policy

    scenario.confirm()
    resource = tmp_path / "policy.md"
    original = external_read_policy._PREFLIGHT.read_bytes()
    if failure == "corrupted":
        resource.write_bytes(original.replace(b"- **Author:**", b"- **Unknown:**"))
    elif failure == "duplicate":
        resource.write_bytes(original * 2)
    elif failure == "oversized":
        resource.write_bytes(original + bytes(128 * 1024))
    monkeypatch.setattr(external_read_policy, "_PREFLIGHT", resource)
    scenario.service.prompt_runner = lambda _: pytest.fail("invalid policy reached model")
    result = scenario.service.author((17,), ATTEMPT)
    assert result.status == "deferred"
    assert result.detail.startswith("Auto-Coder controller policy 5c unavailable:")
    assert result.options == () and result.request_id == ""
    assert scenario.planning.creations == scenario.planning.cas_writes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["review", "repair"])
async def test_policy_loss_during_assessment_cannot_publish_or_offer_a_choice(scenario, monkeypatch, tmp_path, operation):
    from auto_coder import external_read_policy

    binding = scenario.author().binding
    head = git(scenario.spec_root, "rev-parse", scenario.spec_ref)
    missing = tmp_path / "missing.md"

    def review(prompt):
        assert operation == "repair"
        monkeypatch.setattr(external_read_policy, "_PREFLIGHT", missing)
        return scenario.answer(prompt)

    if operation == "review":
        monkeypatch.setattr(external_read_policy, "_PREFLIGHT", missing)
    else:
        scenario.expect("review", "repair", findings=["Restore the original limit."])
    scenario.service.prompt_runner = review
    result = await scenario.service.assess(scenario.engine, await scenario.current())
    assert result.status == "deferred"
    assert result.detail.startswith("Auto-Coder controller policy 5c unavailable:")
    assert result.options == () and result.request_id == ""
    assert not scenario.responses and not scenario.planning.reviewer.history
    assert scenario.service.state.history(binding.binding_id) == ()
    assert git(scenario.spec_root, "rev-parse", scenario.spec_ref) == head
