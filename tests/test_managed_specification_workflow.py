"""Drive a submitted product family through real Git specification PRs and implementation ownership."""

import asyncio
import base64
import hashlib
import json
import sqlite3
import subprocess
import threading
from contextlib import ExitStack
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from auto_coder.automation_config import AutomationConfig, Candidate, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli_commands_management import management_group
from auto_coder.execution_trace import EventKind, current_scope, get_trace_collector
from auto_coder.github_controller_auth import ControllerCredential, ControllerIdentity
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity
from auto_coder.issue_implementation_service import IssueImplementationPorts, IssueImplementationRequest, IssueImplementationService
from auto_coder.issue_stage_routing import implementation_classification
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.managed_specification_workflow import ManagedSpecificationWorkflow
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.specification_candidate_publication import SpecificationCandidatePublisher
from auto_coder.specification_candidates import SpecificationCandidateService
from auto_coder.specification_finalization import ProductFinalizationService
from auto_coder.specification_product_verification import ProductVerificationService
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import PullRequestMergeRoutes
from tests.test_managed_family import FamilyNative
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git, make_repo
from tests.test_specification_candidates import CONTENT, Planning
from tests.test_specification_product_verification import ProductGit

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class PlanningRepository(Planning):
    def __init__(self, checkout):
        super().__init__(checkout)
        self.pulls = {}
        self.api.repos.get = lambda *_: {"full_name": SPEC, "id": PAIR.specification.repository_id, "default_branch": "planned", "allow_squash_merge": True}

    def open_pr(self, owner, repo, **params):
        self.pr = None
        pr = super().open_pr(owner, repo, **params)
        number = 60 + self.creations
        pr.update(number=number, title=params["title"], draft=False, merged=False, mergeable=True, mergeable_state="clean")
        for field in ("head", "base"):
            pr[field]["repo"]["id"] = PAIR.specification.repository_id
        self.pulls[number] = pr
        return pr

    def get_pull_request_metadata_strict(self, repository, number):
        self.pr = self.pulls[number]
        return super().get_pull_request_metadata_strict(repository, number)

    def find_pr_by_head_branch_strict(self, repository, branch):
        assert repository == SPEC
        return next((pr for pr in self.pulls.values() if pr["head"]["ref"] == branch), None)

    def get_pr_reviews_strict(self, repo, number, *, require_complete):
        assert repo == SPEC and number in self.pulls and require_complete
        return [{"id": index, "user": {"login": "reviewer[bot]"}, "state": "COMMENTED", "commit_id": head, "body": body} for index, (_repo, n, head, body) in enumerate(self.reviewer.history, 1) if n == number]

    def get_pr_review_threads_strict(self, repo, number):
        assert repo == SPEC and number in self.pulls
        return []

    def get_pr_comments_strict(self, repo, number):
        assert repo == SPEC and number in self.pulls
        return list(self.conversation)

    def get_tree(self, owner, repo, tree):
        return {**super().get_tree(owner, repo, tree), "sha": tree}

    def get_blob(self, owner, repo, sha):
        assert owner + "/" + repo == SPEC
        data = subprocess.run(["git", "cat-file", "blob", sha], cwd=self.path, capture_output=True, check=True).stdout
        return {"sha": sha, "size": len(data), "encoding": "base64", "content": base64.b64encode(data).decode()}

    def get_pr_automation_history_strict(self, repository, number):
        pr = self.get_pull_request_metadata_strict(repository, number)
        head = pr["head"]["sha"]
        commits = tuple(PRCommit(sha, git(self.path, "log", "-1", "--format=%B", sha)) for sha in git(self.path, "rev-list", pr["base"]["sha"] + ".." + head).splitlines())
        return PRCommitHistory(head, len(commits), commits)

    def get_pr_merge_routes_strict(self, repository, number):
        pr = self.get_pull_request_metadata_strict(repository, number)
        return PullRequestMergeRoutes(repository, number, pr["head"]["sha"], (), False, False)

    def _credential_for(self, repository, permissions):
        assert repository == SPEC and permissions == {"contents": "write"}
        return ControllerCredential("test-specification-controller", "app", repository=SPEC, permissions=(("contents", "write"),), app_id=91, installation_id=93)

    def get_authenticated_controller_identity(self, repository):
        assert repository == SPEC
        return ControllerIdentity("test-specification-controller[bot]", account_id=92, app_id=91)


class FamilyProduct(FamilyNative):
    def __init__(self, directory, planning, *, root, children, dependencies):
        super().__init__(PAIR, root, children, dependencies)
        self.directory = directory
        self.planning = planning

    def get_repository(self, repository):
        assert repository in (PRODUCT, SPEC)
        return {"full_name": repository, "id": 41 if repository == PRODUCT else 42, "default_branch": "main" if repository == PRODUCT else "planned"}

    def get_repository_branch(self, repository, branch):
        checkout = self.directory if repository == PRODUCT else self.planning.path
        return {"commit": {"sha": git(checkout, "rev-parse", branch)}}

    def get_issue_hierarchy_generation_strict(self, repository, number):
        assert repository == PRODUCT
        return json.dumps([self.issues[number]["id"], self.issues[number]["updated_at"], self.parents[number], self.children[number]])

    def get_parent_issue_number_strict(self, repository, number):
        assert repository == PRODUCT
        return self.parents[number]

    def api_for(self, repo, **options):
        if repo == SPEC:
            return self.planning.api_for(repo, **options)
        assert repo == PRODUCT

        def ref(_o, _r, name):
            return {"ref": "refs/" + name, "object": {"type": "commit", "sha": git(self.directory, "rev-parse", "refs/" + name)}}

        return SimpleNamespace(repos=SimpleNamespace(get=lambda *_: self.get_repository(PRODUCT)), git=SimpleNamespace(get_ref=ref))

    def __getattr__(self, name):
        return getattr(self.planning, name)


class FamilyScenario:
    def __init__(self, directory, monkeypatch, children, dependencies, *, root=7):
        self.root = root
        self.p = directory / "application"
        self.s = directory / "planning"
        make_repo(self.p, PRODUCT, "main")
        (self.p / "outcomes.py").write_text("OUTCOME_19 = 19\nOUTCOME_23 = 23\n")
        git(self.p, "add", "outcomes.py")
        git(self.p, "commit", "-qm", "Expose existing outcomes")
        from auto_coder.merge_operation_state import MergeOperationStore

        monkeypatch.setattr("auto_coder.merge_operation_state._DEFAULT_STORE", MergeOperationStore(directory / "merge-operations.sqlite3"))
        self.product_head = git(self.p, "rev-parse", "main")
        self.spec_base = make_repo(self.s, SPEC, "planned")
        self.planning = PlanningRepository(self.s)
        self.github = FamilyProduct(self.p, self.planning, root=root, children=children, dependencies=dependencies)
        self.prompts = []
        self.sends = []
        self.merge_tree = None
        self.config = AutomationConfig(repo_name=PRODUCT)
        object.__setattr__(self.config, "SPECIFICATION_REPOSITORY", SPEC)
        self.workflow = ManagedSpecificationWorkflow(self.github, self.config)
        self.engine = AutomationEngine(self.github, self.config)
        monkeypatch.setattr("auto_coder.specification_merge_runtime.specification_candidates_for_pair", self.candidates)
        monkeypatch.setattr("auto_coder.managed_specification_workflow.specification_candidates_for_pair", self.candidates)
        self.transport = httpx.Client(transport=httpx.MockTransport(self.merge))
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: self.transport)
        monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda repository: self.github)
        monkeypatch.setattr("auto_coder.automation_config.AutomationConfig", lambda **_: self.config)

    def candidates(self, github, pair):
        assert github is self.github and pair == PAIR
        candidates = SpecificationCandidateService(PRODUCT, self.github, self.planning, self.p, self.s, prompt_runner=self.answer)
        candidates.publisher = SpecificationCandidatePublisher(self.planning, reviewer_for=lambda _: self.planning.reviewer)
        return candidates

    def answer(self, prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        self.prompts.append(data)
        answer = {"status": "written", "documents": {}, "findings": [], "choices": [], "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}]}
        if data["operation"] == "draft":
            answer["documents"] = {
                str(m["issue_number"]): {
                    **CONTENT,
                    "requirements": [{"id": "REQ-001", "text": f"Expose OUTCOME_{m['issue_number']} with value {m['issue_number']} in outcomes.py."}],
                    "acceptance_scenarios": [{"requirement_ids": ["REQ-001"], "text": f"Import outcomes and check OUTCOME_{m['issue_number']} equals {m['issue_number']}."}],
                }
                for m in data["members"]
            }
        else:
            assert data["operation"] == "review"
            answer["status"] = "ready"
            family = data["family"]
            if family["children"]:
                answer["family_review"] = {
                    "plan_id": family["plan_id"],
                    "repository": SPEC,
                    "candidate_head": data["candidate_head"],
                    "children": [m["issue"] for m in family["children"]],
                    "selected": family["selected"],
                    "ownership": "validated",
                    "contradictions": "validated",
                    "dependencies": "validated",
                }
        return json.dumps(answer)

    def merge(self, request, *, read=None):
        assert request.method == "PUT"
        number = int(request.url.path.split("/")[-2])
        assert request.url.path == f"/repos/{SPEC}/pulls/{number}/merge"
        pr = (read or self.planning.get_pull_request_metadata_strict)(SPEC, number)
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        assert json.loads(request.content) == {"sha": head, "merge_method": "squash"}
        self.sends.append(head)
        result = git(self.s, "commit-tree", self.merge_tree or git(self.s, "rev-parse", head + "^{tree}"), "-p", base, data="Integrate reviewed family")
        git(self.s, "update-ref", "refs/heads/planned", result, base)
        self.planning.pulls[number].update(merged=True, state="closed", merge_commit_sha=result, merged_by={"login": "test-specification-controller[bot]", "id": 92, "type": "Bot"})
        return httpx.Response(200, json={"merged": True, "sha": result}, request=request)

    def submit(self, *groups):
        args = ["submit-work", "--repo", PRODUCT, "--issue", str(self.root), "--request-id", "owner-family"]
        for group in groups:
            args.extend(["--group", group])
        outcome = CliRunner().invoke(management_group, args)
        assert outcome.exit_code == 0, (outcome.output, outcome.exception)
        return json.loads(outcome.output)


@pytest.mark.asyncio
async def test_submission_through_periodic_review_merge_and_fork_join_handoffs(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19, 23), {17: (19, 23)})
    report = env.submit()
    assert [(g["members"], g["status"], g["specification_pr"]) for g in report["groups"]] == [([17, 19, 23], "submitted", 61)], report
    assert env.submit()["plan_id"] == report["plan_id"]
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    await env.engine._advance_registered_specification_merges(PRODUCT)
    work = WorkStateStore()
    adopted = {n: work.work(PRODUCT, n).adopted for n in (17, 19, 23)}
    assert all(adopted.values()), [work.specification_for_attempt(PAIR, env.workflow.plans.by_root(PRODUCT, 7).group_attempt((17, 19, 23)))]
    assert len(env.sends) == 1
    assert {a.commit for a in adopted.values()} == {git(env.s, "rev-parse", "planned")}
    assert {a.path for a in adopted.values()} == {"changes/17.md", "changes/19.md", "changes/23.md"}
    assert work.work(PRODUCT, 7).generation == 0
    assert git(env.p, "rev-parse", "main") == env.product_head
    assert git(env.p, "ls-tree", "-r", "--name-only", "main").splitlines() == ["README.md", "outcomes.py"]
    await env.engine._reconcile_managed_families(PRODUCT)
    routing = env.engine.issue_stage_routing
    assert {row.target_number for row in routing.pending(PRODUCT, "implementation")} == {19, 23}
    slots = ImplementationSlotRepository(PRODUCT, 4, tmp_path / "slots.json")
    service = IssueImplementationService(routing, slots)
    handed = []

    def run(number):
        row = routing.get(PRODUCT, "implementation", number)
        assert row is not None

        def start(_retry):
            contract = ManagedImplementationContracts(env.github).current(PRODUCT, number)
            handed.append((number, contract.adoption.commit, contract.artifact.reference.path))
            attempt = IssueAttemptIdentity(*PRODUCT.split("/"), number, f"owned-{number}")
            return CandidateProcessingResult(type="issue", number=number, success=True, dispatch_result=DispatchResult(attempt, DispatchOutcome.LOCAL_ACCEPTED))

        ports = IssueImplementationPorts(lambda: managed_family_gate(env.github, PRODUCT, number).generation, start, lambda: False, github_client=env.github, reconcile_after_dispatch=False)
        result = service.execute(IssueImplementationRequest(PRODUCT, number, row.generation), ports)
        assert result.success, result.actions

    run(19)
    run(23)
    product = ProductGit(env, SimpleNamespace(product_pr={}, api_for=env.planning.api_for))
    contracts = ManagedImplementationContracts(env.github)
    monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("single", False))
    for line, n in enumerate((19, 23), 1):

        def verify(_role, prompt):
            source = f"OUTCOME_{n} = {n}"
            data = json.loads(prompt.split("Exact verification input:\n")[1])
            assert source in data["product_files"]["outcomes.py"]
            assert [(r["requirement_id"], r["text"]) for r in data["requirements"]] == [("REQ-001", f"Expose OUTCOME_{n} with value {n} in outcomes.py.")]
            return json.dumps({"requirements": [{"requirement_id": "REQ-001", "disposition": "verified", "observed_behavior": source, "anchors": [{"path": "outcomes.py", "start_line": line, "end_line": line}], "test_target": None}]})

        verifier = ProductVerificationService(product, contracts, env.p, reviewer=verify)
        proof = verifier.verify_no_change(contracts.current(PRODUCT, n), expected_commit=env.product_head)
        assert proof.status == "pass", proof.reason
        finalization = ProductFinalizationService(work, product, verifier)
        reserved = finalization.reserve(f"complete-{n}", proof.verification_id)
        assert finalization.reconcile(reserved.request_id, reserved.token).kind == "delivered"
        await env.engine._reconcile_managed_families(PRODUCT)
        # Delivery alone does not close the native prerequisite in this fixture.
        assert env.github.issues[n]["state"] == "open"
        assert routing.get(PRODUCT, "implementation", 17) is None
        env.github.issues[n].update(state="closed", state_reason="completed")
        await env.engine._reconcile_managed_families(PRODUCT)
        assert bool(routing.get(PRODUCT, "implementation", 17)) == (n == 23)
    run(17)
    await env.engine._reconcile_managed_families(PRODUCT)
    assert routing.pending(PRODUCT, "implementation") == ()
    assert [n for n, _, _ in handed] == [19, 23, 17]
    assert env.github.issues[7]["state"] == "open" and env.planning.creations == 1


@pytest.mark.parametrize(("children", "groups", "expected"), [((), (), ((7,),)), ((17, 19), ("17", "19"), ((17,), (19,)))])
def test_standalone_and_separate_operator_selections_restart_without_duplicate_prs(tmp_path, monkeypatch, children, groups, expected):
    env = FamilyScenario(tmp_path, monkeypatch, children, {})
    result = env.submit(*groups)
    assert tuple(tuple(g["members"]) for g in result["groups"]) == expected
    assert all(g["status"] == "submitted" for g in result["groups"]), result
    assert env.submit(*groups)["plan_id"] == result["plan_id"]
    assert len(env.planning.pulls) == len(expected)
    for pr, group in zip(env.planning.pulls.values(), expected):
        assert git(env.s, "diff", "--name-only", env.spec_base, pr["head"]["ref"]).splitlines() == [f"changes/{n}.md" for n in group]
    assert git(env.p, "rev-parse", "main") == env.product_head


def test_invalid_pair_reports_deferral_without_any_specification_publication(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    for configured in (None, PRODUCT):
        object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", configured)
        result = CliRunner().invoke(management_group, ["submit-work", "--repo", PRODUCT, "--issue", "7", "--request-id", "new-scope"])
        assert result.exit_code != 0 and "Submission deferred" in result.output
        assert env.planning.creations == 0 and not env.prompts
        assert env.workflow.plans.by_root(PRODUCT, 7) is None
        assert git(env.p, "rev-parse", "main") == env.product_head


def test_attached_child_cannot_acquire_a_legacy_review_or_implementation_lane(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {})
    submitted = env.submit()
    assert submitted["groups"][0]["status"] == "submitted"
    new = FamilyNative(PAIR, 7, (29,))
    env.github.issues[29] = new.issues[29]
    env.github.issues[29]["labels"] = [{"name": "implementation-ready"}]
    env.github.children[7] += (29,)
    env.github.parents[29] = 7
    env.github.children[29] = env.github.dependencies[29] = ()
    issue = env.github.issues[29]
    assert env.engine._preflight_explicit_issue_relationships(PRODUCT, 29) == issue
    env.engine._validate_submitted_parent_generation_for_child(PRODUCT, 29, issue)
    env.engine._route_issue_stages_authoritatively(PRODUCT, 29, issue)
    assert not env.engine.issue_stage_routing.pending(PRODUCT, "review")
    assert not env.engine.issue_stage_routing.pending(PRODUCT, "implementation")
    refused = managed_family_gate(env.github, PRODUCT, 29)
    assert refused and refused.status == "blocked"
    assert env.planning.creations == 1 and env.workflow.plans.for_issue(PRODUCT, 29) is None


def adopt_standalone(env):
    """Install a genuinely integrated standalone specification for downstream runtime tests."""
    import asyncio

    report = env.submit()
    assert report["groups"][0]["specification_pr"] == 61

    async def integrate():
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        await env.engine._advance_registered_specification_merges(PRODUCT)

    asyncio.run(integrate())
    state = WorkStateStore()
    plan = env.workflow.plans.by_root(PRODUCT, 7)
    assert managed_family_gate(env.github, PRODUCT, 7).eligible, state.specification_for_attempt(PAIR, plan.group_attempt((7,)))


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_full", [False, True], ids=["already-free", "full-then-released"])
@pytest.mark.parametrize("label_failure", [False, True, "remove"], ids=["labels-succeed", "add-fails", "remove-fails"])
async def test_producer_dispatches_the_adopted_specification_once(tmp_path, monkeypatch, initially_full, label_failure):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {19: (17,)})
    from tests.test_managed_readiness_projection import NativeLabels, dispatch_pending, inline_offload, retry

    monkeypatch.setattr(asyncio, "to_thread", inline_offload)
    native = NativeLabels(env, monkeypatch)
    native.fail_add = label_failure is True
    native.fail_remove = label_failure == "remove"
    if native.fail_remove:
        from auto_coder.util.github_request_outcome import GitHubApiOutcome
        from tests.test_github_pending_work import _error

        native.remove_error = _error(GitHubApiOutcome.SECONDARY_THROTTLED, retry_after=1)
    env.config.ISSUE_ALLOWLIST = [7001]
    engine = env.engine
    slots = ImplementationSlotRepository(PRODUCT, 1 if initially_full else 2, tmp_path / "slots.json")
    engine.implementation_slots = slots
    owner = ImplementationOwner("issue", 17)
    blocker = ImplementationOwner("issue", 99)
    if initially_full:
        assert slots.reserve_new(blocker)
    assert slots.available_normal_slots() == (0 if initially_full else 2)

    assert env.submit()["groups"][0]["specification_pr"] == 61
    work = WorkStateStore()
    assert work.work(PRODUCT, 17).adopted is None
    routing = engine.issue_stage_routing
    historical = routing.reconcile(implementation_classification(PRODUCT, 42, "before-cutover", 7, True, ()))
    attempts = []

    def accept_implementation(repo, candidate, *_args):
        number = candidate.data["number"]
        execution = slots.current_execution_id(ImplementationOwner("issue", number))
        attempt = IssueAttemptIdentity(*repo.split("/"), number, f"attempt-{len(attempts) + 1}")
        contract = ManagedImplementationContracts(env.github).resolve_attempt(repo, number, attempt.implementation_attempt_id, incarnation=execution, slots=slots)
        attempts.append((attempt, execution, contract.adoption, current_scope().execution_id))
        return CandidateProcessingResult(type="issue", number=number, success=True, dispatch_result=DispatchResult(attempt, DispatchOutcome.LOCAL_ACCEPTED))

    monkeypatch.setattr(engine, "_process_single_candidate_reserved", accept_implementation)
    monkeypatch.setattr(engine, "_check_and_handle_closed_branch", lambda _: True)
    monkeypatch.setattr(engine, "_claim_local_job_workspace_reclamation", lambda: False)
    monkeypatch.setattr("auto_coder.automation_engine.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.managed_issue_intake.ManagedIssueIntake.changed", lambda *_: ())

    # Drive the new specification lane while capacity is still in its original
    # state. Observe the real adoption before allowing the product loop to run.
    specification_done = asyncio.Event()
    advance = engine._advance_managed_specifications

    async def advance_once(repository):
        await advance(repository)
        specification_done.set()

    monkeypatch.setattr(engine, "_advance_managed_specifications", advance_once)
    specification = asyncio.create_task(engine._specification_progression_loop(PRODUCT))
    try:
        await asyncio.wait_for(specification_done.wait(), timeout=30)
        assert work.work(PRODUCT, 17).adopted is not None
        assert work.work(PRODUCT, 19).adopted is not None
        assert not attempts
        assert slots.available_normal_slots() == (0 if initially_full else 2)
    finally:
        specification.cancel()
        await asyncio.gather(specification, return_exceptions=True)

    cycles = []

    async def end_maintenance_cycle(_delay):
        await dispatch_pending(env)
        pending = engine.issue_stage_routing.pending(PRODUCT, "implementation")
        cycles.append((len(attempts), tuple(row.target_number for row in pending), work.work(PRODUCT, 17).adopted))
        if initially_full and len(cycles) == 1:
            slots.release(blocker)
        if len(cycles) == (3 if initially_full else 2):
            engine.request_graceful_shutdown("test finished")
        return False

    monkeypatch.setattr(engine, "_sleep_or_wake", end_maintenance_cycle)
    await asyncio.wait_for(engine._producer_loop(PRODUCT), timeout=60)

    adoption = cycles[0][2]
    assert adoption and adoption.commit == git(env.s, "rev-parse", "planned") and adoption.path == "changes/17.md"
    assert len(env.sends) == 1
    assert routing.get(PRODUCT, "implementation", 42) == historical
    assert 42 not in env.github.reads
    expected = [(1, (42,), adoption)] * 2
    if initially_full:
        expected.insert(0, (0, (42, 17), adoption))
    assert cycles == expected
    [(attempt, execution, bound, trace_id)] = attempts
    trace = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17)
    assert [event.origin for event in trace.events if event.execution_id == trace_id and event.kind == EventKind.EXECUTION_STARTED] == ["implementation-lane-pump"]
    assert attempt.issue_number == 17 and bound == adoption
    assert slots.active_execution_ids(owner) == (execution,)
    assert work.implementation_attempt_adoption(PRODUCT, 17, "slot-execution", execution) == adoption.adoption_id
    assert work.implementation_attempt_adoption(PRODUCT, 17, attempt.implementation_attempt_id, execution) == adoption.adoption_id
    generation = managed_family_gate(env.github, PRODUCT, 17).generation
    assert engine.issue_stage_routing.is_implementation_owned(PRODUCT, 17, generation)
    if label_failure == "remove":
        assert native.names(17) == {"review-ready", "implementation-ready", "keep-me"}
        native.fail_remove = False
        await retry(env)
        assert native.writes == [("add", 17), ("remove", 17), ("add", 7), ("remove", 7), ("remove", 17), ("remove", 7)]
    else:
        assert native.writes == ([("add", 17), ("add", 7)] if label_failure else [("add", 17), ("remove", 17), ("add", 7), ("remove", 7)])
    assert native.names(7) == ({"review-ready", "keep-me"} if label_failure is True else {"spec-adopted", "keep-me"})
    assert native.names(17) == ({"review-ready", "keep-me"} if label_failure is True else {"implementation-ready", "keep-me"})
    if label_failure is not True:
        from copy import deepcopy

        from auto_coder.webhook_server import process_github_payload

        snapshot = deepcopy(env.github.issues[17])
        await process_github_payload("issues", {"action": "labeled", "issue": snapshot, "label": {"name": "implementation-ready"}, "sender": native.events[17][1]["actor"]}, engine, PRODUCT, delivery_id="returned-controller-label", authenticated_delivery=True)
        engine._process_single_candidate_unified(PRODUCT, Candidate("issue", snapshot, 0), env.config, origin="worker")
        assert len(attempts) == 1 and env.planning.creations == 1
        assert managed_family_gate(env.github, PRODUCT, 17).generation == generation


@pytest.mark.asyncio
@pytest.mark.parametrize("held_lane", ["implementation", "specification"])
async def test_specification_and_implementation_progress_while_the_other_is_held(tmp_path, monkeypatch, held_lane):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    env.config.ISSUE_ALLOWLIST = [7001]
    engine = env.engine
    slots = ImplementationSlotRepository(PRODUCT, 1, tmp_path / "slots.json")
    engine.implementation_slots = slots
    work = WorkStateStore()
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await engine._reconcile_registered_planning_prs(PRODUCT)
    await engine._advance_registered_specification_merges(PRODUCT)
    first = work.work(PRODUCT, 7).adopted
    assert first is not None

    # Submit a second independent specification against the already adopted base.
    second = FamilyNative(PAIR, 29)
    for key in ("issues", "parents", "children", "dependencies"):
        getattr(env.github, key).update(getattr(second, key))
    report = env.workflow.submit(PRODUCT, 29, "owner-second", capture_submission=True)
    assert report.groups[0].specification_pr == 62
    assert work.work(PRODUCT, 29).adopted is None

    # Reconstruct the engine from durable state; neither lane requires an
    # in-memory handoff from the process that accepted these specifications.
    engine = AutomationEngine(env.github, env.config)
    engine.implementation_slots = slots

    dispatch_entered = threading.Event()
    review_entered = threading.Event()
    release = threading.Event()
    implementation_completed = threading.Event()
    attempts = []
    answer = env.answer

    def accept_implementation(repo, candidate, *_args):
        number = candidate.data["number"]
        assert number == 7
        owner = ImplementationOwner("issue", number)
        execution = slots.current_execution_id(owner)
        attempt = IssueAttemptIdentity(*repo.split("/"), number, "held-attempt")
        contract = ManagedImplementationContracts(env.github).resolve_attempt(repo, number, attempt.implementation_attempt_id, incarnation=execution, slots=slots)
        attempts.append(contract.adoption)
        assert slots.available_normal_slots() == 0
        dispatch_entered.set()
        if held_lane == "implementation":
            assert release.wait(30)
        implementation_completed.set()
        return CandidateProcessingResult(type="issue", number=number, success=True, dispatch_result=DispatchResult(attempt, DispatchOutcome.LOCAL_ACCEPTED))

    def hold_review(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        if data["operation"] == "review" and data["members"][0]["issue_number"] == 29:
            review_entered.set()
            if held_lane == "specification":
                assert release.wait(30)
        return answer(prompt)

    env.answer = hold_review
    monkeypatch.setattr(engine, "_process_single_candidate_reserved", accept_implementation)
    monkeypatch.setattr(engine, "_check_and_handle_closed_branch", lambda _: True)
    monkeypatch.setattr(engine, "_claim_local_job_workspace_reclamation", lambda: False)
    monkeypatch.setattr("auto_coder.automation_engine.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.managed_issue_intake.ManagedIssueIntake.changed", lambda *_: ())

    async def wait_for_adoption():
        while work.work(PRODUCT, 29).adopted is None:
            await asyncio.sleep(0.01)

    tasks = []
    try:
        if held_lane == "implementation":
            tasks.append(asyncio.create_task(engine._producer_loop(PRODUCT)))
            assert await asyncio.to_thread(dispatch_entered.wait, 10)
            assert not implementation_completed.is_set()
            tasks.append(asyncio.create_task(engine._specification_progression_loop(PRODUCT)))
            await asyncio.wait_for(wait_for_adoption(), timeout=20)
            assert not implementation_completed.is_set()
        else:
            tasks.append(asyncio.create_task(engine._specification_progression_loop(PRODUCT)))
            assert await asyncio.to_thread(review_entered.wait, 10)
            assert work.work(PRODUCT, 29).adopted is None
            tasks.append(asyncio.create_task(engine._producer_loop(PRODUCT)))
            assert await asyncio.to_thread(implementation_completed.wait, 10)
            assert work.work(PRODUCT, 29).adopted is None
            release.set()
            await asyncio.wait_for(wait_for_adoption(), timeout=20)
        assert review_entered.is_set()
        assert attempts == [first]
        assert work.work(PRODUCT, 7).adopted == first
        assert slots.available_normal_slots() == 0
        assert len(env.sends) == 2
        assert [p["members"][0]["issue_number"] for p in env.prompts if p["operation"] == "review"] == [7, 29]
    finally:
        release.set()
        engine.request_graceful_shutdown("test finished")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_management_pair_deferral_cannot_recapture_under_same_request(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (17,), {})

    def submit(request, *options):
        return CliRunner().invoke(management_group, ["submit-work", "--repo", PRODUCT, "--issue", "7", "--request-id", request, *options])

    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", None)
    first = submit("original-a")
    assert first.exit_code == 1 and "not configured" in first.output
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts
    member = env.github.issues[17]
    member["title"] = "Fresh title"
    member["body"] += "\n## Notes\nFresh notes\n"
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", SPEC)
    retry = submit("original-a")
    assert retry.exit_code == 1 and "new request ID" in retry.output
    mismatch = submit("original-a", "--group", "17")
    assert mismatch.exit_code == 1 and "different work" in mismatch.output
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts
    fresh = submit("fresh-b")
    assert fresh.exit_code == 0, fresh.output
    member["title"] = "Later edit"
    replay = submit("fresh-b")
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.output)["plan_id"] == json.loads(fresh.output)["plan_id"]
    assert len(env.prompts) == len(env.planning.pulls) == 1
    assert env.prompts[0]["original_submitted_issues"][0]["title"] == "Fresh title"


@pytest.mark.asyncio
async def test_new_ready_review_merges_after_one_native_family_pass_without_polling_other_prs(tmp_path, monkeypatch):
    members = (17, 19, 23)
    env = FamilyScenario(tmp_path, monkeypatch, members, {17: (19, 23)})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    # Register another PR after the initial poll so it is outside this turn's work list.
    other = FamilyNative(PAIR, 29)
    for key in ("issues", "parents", "children", "dependencies"):
        getattr(env.github, key).update(getattr(other, key))
    assert env.workflow.submit(PRODUCT, 29, "other", capture_submission=True).groups[0].specification_pr == 62

    reads = []
    methods = ("get_parent_issue_details_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict")

    def track(client, name):
        original = getattr(client, name)

        def read(repo, number, **kwargs):
            # Exclude pre-publication validation and post-merge adoption.
            if env.planning.reviewer.history and not env.sends:
                reads.append((name, number, kwargs.get("fresh")))
            return original(repo, number, **kwargs)

        monkeypatch.setattr(client, name, read)

    for method in methods:
        track(env.github, method)
    track(env.planning, "get_pull_request_metadata_strict")
    await env.engine._advance_registered_specification_merges(PRODUCT)

    [(repo, number, head, body)] = env.planning.reviewer.history
    assert (repo, number) == (SPEC, 61) and "Specification candidate review (ready)." in body
    assert env.sends == [head]
    integrated = git(env.s, "rev-parse", "planned")
    work = WorkStateStore()
    assert all(work.work(PRODUCT, n).adopted.commit == integrated for n in members)
    assert work.work(PRODUCT, 29).adopted is None
    assert sorted(row for row in reads if row[0] in methods) == sorted((method, n, True) for method in methods for n in (7, *members))
    assert [n for method, n, _ in reads if method == "get_pull_request_metadata_strict" and n != 61] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed-edge", "closed-member", "unreadable-member", "failed-check", "edited-finding", "new-comment", "superseded"])
async def test_new_ready_review_cannot_merge_after_change_during_route_read(tmp_path, monkeypatch, change):
    members = (17, 19, 23)
    env = FamilyScenario(tmp_path, monkeypatch, members, {17: (19, 23)})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    routes = env.planning.get_pr_merge_routes_strict
    injected = []

    def intervene(repo, number):
        result = routes(repo, number)
        if env.planning.reviewer.history:
            injected.append((repo, number, env.planning.reviewer.history[0][3]))
            if change == "removed-edge":
                # Keep every Issue and its updated_at unchanged.
                env.github.dependencies[17] = (19,)
            elif change == "closed-member":
                env.github.issues[19]["state"] = "closed"
            elif change == "unreadable-member":
                env.github.offline.add(19)
            elif change == "edited-finding":
                repository, pr, head, body = env.planning.reviewer.history[0]
                env.planning.reviewer.history[0] = (repository, pr, head, body.replace("(ready)", "(blocked)"))
            elif change == "new-comment":
                env.planning.conversation.append({"id": 37, "body": "The contract needs clarification."})
            elif change == "superseded":
                (current,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
                env.candidates(env.github, PAIR).state.invalidate(current.binding_id)
            else:
                env.planning.required_check = "failure"
        return result

    monkeypatch.setattr(env.planning, "get_pr_merge_routes_strict", intervene)
    await env.engine._advance_registered_specification_merges(PRODUCT)
    [(repo, number, published_body)] = injected
    assert (repo, number) == (SPEC, 61) and "Specification candidate review (ready)." in published_body
    assert not env.sends and git(env.s, "rev-parse", "planned") == env.spec_base
    work = WorkStateStore()
    assert all(work.work(PRODUCT, n).adopted is None for n in members)


@pytest.mark.asyncio
async def test_new_ready_decision_survives_native_merge_deferral_without_reviewing_again(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    env.planning.pulls[61]["mergeable_state"] = "blocked"
    await env.engine._advance_registered_specification_merges(PRODUCT)
    assert not env.sends
    (seen,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
    frozen = WorkStateStore().specification(seen.binding_id)
    assert frozen.state == "authorized" and frozen.ticket.identity.delivery_id == seen.delivery_id
    assert WorkStateStore().possible_spec_merge(seen.binding_id) is None

    env.planning.pulls[61]["mergeable_state"] = "clean"
    restarted = AutomationEngine(env.github, env.config)
    await restarted._reconcile_registered_planning_prs(PRODUCT)
    await restarted._advance_registered_specification_merges(PRODUCT)
    assert [p["operation"] for p in env.prompts] == ["draft", "review"]
    assert len(env.planning.reviewer.history) == 1
    assert env.sends == [seen.head_sha]
    assert WorkStateStore().work(PRODUCT, 7).adopted.commit == git(env.s, "rev-parse", "planned")


@pytest.mark.asyncio
async def test_new_ready_lost_merge_response_stays_unconfirmed_without_a_second_send(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    (seen,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
    read = env.planning.get_pull_request_metadata_strict

    def drop_response(request):
        env.merge(request)

        def unavailable(*args):
            raise OSError("Native result temporarily unavailable")

        monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", unavailable)
        raise httpx.ReadError("Lost merge response", request=request)

    with httpx.Client(transport=httpx.MockTransport(drop_response)) as client:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: client)
        await env.engine._advance_registered_specification_merges(PRODUCT)
        assert env.sends == [seen.head_sha]
        assert WorkStateStore().possible_spec_merge(seen.binding_id).head_sha == seen.head_sha
        assert WorkStateStore().work(PRODUCT, 7).adopted is None
        monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", read)
        restarted = AutomationEngine(env.github, env.config)
        await restarted._reconcile_registered_planning_prs(PRODUCT)
        await restarted._advance_registered_specification_merges(PRODUCT)
        assert env.sends == [seen.head_sha]
        assert WorkStateStore().work(PRODUCT, 7).adopted is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["closed", "stale", "wrong", "offline", "pinned", "branch", "missing", "interrupted", "race"])
async def test_closed_publication_sweep(tmp_path, monkeypatch, fault):
    from auto_coder.specification_repository import specification_pair_identity

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    workflow = env.workflow
    plan = workflow.authority.submit(PRODUCT, 7, "original", pair=PAIR, capture_submission=True)
    candidates = env.candidates(env.github, PAIR)
    attempt = plan.group_attempt((7,))
    op = candidates.register_formal_change(workflow.work, (7,), attempt, {7: workflow.work.work(PRODUCT, 7).generation})
    before = workflow.work.work(PRODUCT, 7)
    issue = env.github.issues[7]
    issue.update(state="closed", updated_at="2026-11-04T09:00:00Z")
    if fault == "pinned":
        candidates.state.bind_source(specification_pair_identity(PAIR), attempt, (7,), env.product_head)
    if fault == "interrupted":
        ledger = candidates.publisher.ledger_for(SPEC)
        retired = ledger.retire(op.binding.binding_id, prepared_binding=op.binding, require_unpublished=True)
        assert retired.binding.state == "withdrawn"
    if fault == "branch":
        git(env.s, "branch", op.binding.head_ref, env.spec_base)
    if fault == "missing":
        candidates.state.path.rename(tmp_path / "unavailable.sqlite3")
    if fault == "wrong":
        issue["id"] += 1
    if fault == "offline":
        env.github.offline.add(7)
    if fault == "stale":
        issue["updated_at"] = "2025-11-04T09:00:00Z"
    calls = []
    for name in ("get_issue_dispatch_snapshot_strict", "get_direct_sub_issues_strict", "get_parent_issue_details_strict", "get_blocked_by_strict"):
        original = getattr(env.github, name)

        def counted(*args, method=original, endpoint=name, **kwargs):
            calls.append(endpoint)
            result = method(*args, **kwargs)
            if fault == "race":
                issue.update(state="open", updated_at="2026-11-05T09:00:00Z")
            return result

        monkeypatch.setattr(env.github, name, counted)
    await asyncio.wait_for(env.engine._advance_managed_specifications(PRODUCT), 5)
    await asyncio.wait_for(AutomationEngine(env.github, env.config)._advance_managed_specifications(PRODUCT), 5)
    assert env.prompts == env.sends == [] and env.planning.pulls == {}
    assert workflow.plans.active(PRODUCT) == (plan,)
    invalid = fault in {"wrong", "stale", "offline"}
    assert calls == ["get_issue_dispatch_snapshot_strict"] * (2 if invalid else 1)
    assert bool(workflow.plans.closed_revision(plan)) == (not invalid)
    assert env.planning.creations == env.planning.cas_writes == 0
    if invalid or fault in {"pinned", "branch", "missing"}:
        assert workflow.plans.unfinished_publications(PRODUCT) == (plan,)
        assert WorkStateStore().work(PRODUCT, 7) == before
        assert workflow.work.specification(op.binding.binding_id) == op
        return
    assert workflow.plans.unfinished_publications(PRODUCT) == ()
    assert workflow.work.specification(op.binding.binding_id).state == "withdrawn"
    after = WorkStateStore().work(PRODUCT, 7)
    assert after.hold is after.terminal is after.adopted is None
    assert after.generation == before.generation + 1
    issue.update(state="open", updated_at="2026-11-05T09:00:00Z")
    assert workflow.advance(plan).groups[0].status == "withdrawn"
    assert len(calls) == 1
    args = ["submit-work", "--repo", PRODUCT, "--issue", "7", "--request-id"]
    outcome = CliRunner().invoke(management_group, [*args, "fresh", "--expected-plan", plan.plan_id])
    assert outcome.exit_code == 0, outcome.output
    fresh = json.loads(outcome.output)
    assert fresh["plan_id"] != plan.plan_id
    assert fresh["groups"][0]["specification_pr"] == 61, fresh
    assert workflow.plans.request("original") == (plan, None)
    assert len(env.prompts) == len(env.planning.pulls) == 1


@pytest.mark.asyncio
async def test_closed_root_does_not_suppress_unrelated_publication(tmp_path, monkeypatch):

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    other = FamilyNative(PAIR, 9)
    for field in ("issues", "children", "dependencies", "parents"):
        getattr(env.github, field).update(getattr(other, field))
    for number in (7, 9):
        env.workflow.authority.submit(PRODUCT, number, str(number), pair=PAIR, capture_submission=True)
    env.github.issues[7].update(state="closed", updated_at="2026-11-04T09:00:00Z")
    env.github.reads.clear()
    await env.engine._advance_managed_specifications(PRODUCT)
    await env.engine._advance_managed_specifications(PRODUCT)
    assert env.github.reads.count(7) == 1
    assert env.workflow.plans.unfinished_publications(PRODUCT) == ()
    assert len(env.prompts) == len(env.planning.pulls) == 1
    assert env.prompts[0]["members"][0]["issue_number"] == 9


@pytest.mark.asyncio
async def test_closed_sweep_recovers_sent_pr_without_second_create(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    workflow = env.workflow
    plan = workflow.authority.submit(PRODUCT, 7, "sent", pair=PAIR, capture_submission=True)
    create = env.planning.api.pulls.create

    def lose_response(*args, **kwargs):
        create(*args, **kwargs)
        raise TimeoutError("PR response lost")

    monkeypatch.setattr(env.planning.api.pulls, "create", lose_response)
    await env.engine._advance_managed_specifications(PRODUCT)
    attempt = plan.group_attempt((7,))
    op = workflow.work.specification_for_attempt(PAIR, attempt)
    assert op.state == "registered" and op.binding.pr_number is None
    assert list(env.planning.pulls) == [61]
    env.github.issues[7].update(state="closed", updated_at="2026-11-04T09:00:00Z")
    env.github.reads.clear()
    await env.engine._advance_managed_specifications(PRODUCT)
    await env.engine._advance_managed_specifications(PRODUCT)
    assert env.github.reads == [7]
    assert len(env.prompts) == env.planning.creations == 1
    assert WorkStateStore().specification(op.binding.binding_id).binding.pr_number == 61
    assert workflow.work.work(PRODUCT, 7).hold == op.binding.binding_id
    assert workflow.plans.unfinished_publications(PRODUCT) == ()


@pytest.mark.asyncio
async def test_closure_during_draft_fences_send_after_reopen(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    workflow = env.workflow
    plan = workflow.authority.submit(PRODUCT, 7, "draft", pair=PAIR, capture_submission=True)
    answer = env.answer

    def close_during_draft(prompt):
        env.github.issues[7].update(state="closed", updated_at="2026-11-04T09:00:00Z")
        return answer(prompt)

    monkeypatch.setattr(env, "answer", close_during_draft)
    await env.engine._advance_managed_specifications(PRODUCT)
    assert workflow.plans.closed_revision(plan) == "2026-11-04T09:00:00Z"
    env.github.issues[7].update(state="open", updated_at="2026-11-05T09:00:00Z")
    env.github.reads.clear()
    await env.engine._advance_managed_specifications(PRODUCT)
    assert env.github.reads == []
    assert len(env.prompts) == 1
    assert env.planning.creations == env.planning.cas_writes == 0
    assert git(env.s, "branch", "--list", "auto-coder/*") == ""
    assert workflow.work.work(PRODUCT, 7).hold


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["terminal", "published", "adopted", "open", "held"])
async def test_publication_sweep_read_budget(tmp_path, monkeypatch, stage):
    from auto_coder.specification_repository import specification_pair_identity

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    workflow = env.workflow
    plan = workflow.authority.submit(PRODUCT, 7, "budget", pair=PAIR, capture_submission=True)
    attempt = plan.group_attempt((7,))
    if stage == "terminal":
        workflow.work.cancel(PRODUCT, 7, "stop", "Explicit cancellation")
        assert workflow.work.specification_for_attempt(PAIR, attempt) is None
    elif stage in {"published", "adopted"}:
        assert workflow.advance(plan).groups[0].specification_pr == 61
        if stage == "adopted":
            await env.engine._reconcile_registered_planning_prs(PRODUCT)
            await env.engine._advance_registered_specification_merges(PRODUCT)
            assert workflow.work.work(PRODUCT, 7).adopted is not None
    elif stage == "held":
        service = env.candidates(env.github, PAIR)
        service.register_formal_change(workflow.work, (7,), attempt, {7: workflow.work.work(PRODUCT, 7).generation})
        service.state.bind_source(specification_pair_identity(PAIR), attempt, (7,), env.product_head)
        env.github.issues[7].update(state="closed", updated_at="2026-11-04T09:00:00Z")
        await env.engine._advance_managed_specifications(PRODUCT)
        assert workflow.plans.closed_revision(plan)
    assert workflow.plans.active(PRODUCT) == (plan,)
    assert workflow.plans.unfinished_publications(PRODUCT) == ((plan,) if stage in {"open", "held"} else ())
    calls = []
    for client, name in [
        (env.github, "api_for"),
        (env.github, "get_issue_dispatch_snapshot_strict"),
        (env.github, "get_direct_sub_issues_strict"),
        (env.github, "get_parent_issue_details_strict"),
        (env.github, "get_blocked_by_strict"),
        (env.planning, "find_pr_by_head_branch_strict"),
        (env.planning.api.git, "get_ref"),
    ]:
        original = getattr(client, name)

        def counted(*args, endpoint=name, method=original, **kwargs):
            calls.append(endpoint)
            return method(*args, **kwargs)

        monkeypatch.setattr(client, name, counted)
    before = len(env.prompts), env.planning.creations, env.planning.cas_writes, len(env.sends)
    await env.engine._advance_managed_specifications(PRODUCT)
    first = list(calls)
    await AutomationEngine(env.github, env.config)._advance_managed_specifications(PRODUCT)
    if stage == "open":
        assert calls == first
        for endpoint in ("get_issue_dispatch_snapshot_strict", "get_direct_sub_issues_strict", "get_parent_issue_details_strict", "get_blocked_by_strict"):
            assert calls.count(endpoint) == 8
        assert len(env.prompts) == env.planning.creations == 1
        return
    assert calls == (["find_pr_by_head_branch_strict", "get_ref"] * 2 if stage == "held" else [])
    assert (len(env.prompts), env.planning.creations, env.planning.cas_writes, len(env.sends)) == before


@pytest.mark.parametrize("scenario", ["withdraw", "lost_response", "possible", "concurrent", "permission_denied", "closed", "closure_race", "registration_race"])
def test_operator_amendment(tmp_path, monkeypatch, scenario):
    from concurrent.futures import ThreadPoolExecutor

    from auto_coder.cli import main
    from auto_coder.specification_work_state import FinalTarget, WorkConflict

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    adopt_standalone(env)
    store = WorkStateStore()
    before = store.work(PRODUCT, 7)
    revision = before.adopted
    submitted = dict(env.github.issues[7])
    document = tmp_path / "7.md"
    original = git(env.s, "show", revision.commit + ":changes/7.md")
    amended = original.replace("value 7", "value 70").replace("equals 7", "equals 70") + "\n"
    document.write_text(amended)

    def run(*extra):
        return CliRunner().invoke(main, ["management", "amend-specification", "--repo", PRODUCT, "--issue", "7", "--request-id", "approval", "--expected-commit", revision.commit, "--expected-generation", str(before.generation), "--owner-evidence", "decision-12", "--document", str(document), *extra])

    for option, value, reason in [("--issue", "9", "Expected current"), ("--expected-commit", "0" * 40, "Expected current"), ("--expected-generation", "99", "Stale work"), ("--owner-evidence", " ", "owner evidence")]:
        denied = run(option, value)
        assert denied.exit_code == 1 and reason in denied.output, (denied.output, denied.exception)
        assert store.work(PRODUCT, 7) == before
    assert "Expected current" in run("--repo", SPEC).output
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY_CONFLICT", "conflicting pair")
    assert "conflicting pair" in run().output
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY_CONFLICT", None)
    document.write_bytes(subprocess.check_output(["git", "show", revision.commit + ":changes/7.md"], cwd=env.s))
    assert "unchanged" in run().output
    document.write_bytes(b"x" * (96 * 1024 + 1))
    assert "exceeds 96 KiB" in run().output
    document.write_text(amended)
    assert store.work(PRODUCT, 7) == before
    target = FinalTarget("pr", PRODUCT, "main", env.product_head, 33, "implementation")
    if scenario == "possible":
        reservation = store.reserve_final(PRODUCT, 7, revision.adoption_id, target, "merge")
        store.mark_possible("merge", reservation.token, effect_identity="native")
        assert "unresolved product finalization" in run().output
        assert env.planning.creations == 1
        return
    if scenario in {"closed", "closure_race", "registration_race"}:
        plan = env.workflow.plans.for_issue(PRODUCT, 7)
        refs = git(env.s, "show-ref")
        if scenario == "closed":
            env.github.issues[7].update(state="closed", updated_at="2026-11-04T09:00:00Z")
            assert "closed before publication" in run().output
            assert store.work(PRODUCT, 7) == before
        elif scenario == "registration_race":
            register = WorkStateStore.register_intent

            def close_before_registration(state, *args, **kwargs):
                env.workflow.plans.fence_closed_root(plan, "2026-11-04T09:00:00Z")
                return register(state, *args, **kwargs)

            monkeypatch.setattr(WorkStateStore, "register_intent", close_before_registration)
            assert "closed submission cannot register" in run().output
            assert store.work(PRODUCT, 7) == before
        else:
            create = env.planning.create_commit

            def close_after_commit(*args, **kwargs):
                result = create(*args, **kwargs)
                env.workflow.plans.fence_closed_root(plan, "2026-11-04T09:00:00Z")
                return result

            monkeypatch.setattr(env.planning, "create_commit", close_after_commit)
            assert "current open submission" in run().output
            assert store.work(PRODUCT, 7).hold
        assert env.workflow.plans.closed_revision(plan) == "2026-11-04T09:00:00Z"
        assert git(env.s, "show-ref") == refs
        assert store.work(PRODUCT, 7).adopted == revision
        env.github.issues[7].update(state="open")
        monkeypatch.setattr(env.github, "get_repository", lambda *_: pytest.fail("closed plan read"))
        monkeypatch.setattr(env.github, "api_for", lambda *a, **kw: pytest.fail("closed plan API"))
        for request in ("approval", "another"):
            assert "current open submission" in run("--request-id", request).output
        assert env.planning.creations == 1
        return
    if scenario == "permission_denied":
        api_for = env.planning.api_for
        writes = []

        def deny_write(repository, **options):
            permissions = options.get("required_permissions", {})
            if "write" in permissions.values():
                writes.append((repository, permissions))
                raise PermissionError("specification write denied")
            return api_for(repository, **options)

        with monkeypatch.context() as denied_access:
            denied_access.setattr(env.planning, "api_for", deny_write)
            denied = run()
            assert denied.exit_code == 1 and "specification write denied" in denied.output
            assert writes == [(SPEC, {"contents": "write", "pull_requests": "write"})]
            failed = store.work(PRODUCT, 7)
            assert failed.adopted == revision and failed.hold
            assert store.specification(failed.hold).binding.pr_number is None
            assert env.planning.creations == 1 and env.github.issues[7] == submitted
            assert "different inputs" in run("--owner-evidence", "other").output
            assert len(writes) == 1
    if scenario == "lost_response":
        create = env.planning.api.pulls.create

        def lost(*args, **kwargs):
            create(*args, **kwargs)
            raise TimeoutError("lost response")

        monkeypatch.setattr(env.planning.api.pulls, "create", lost)
        assert "lost response" in run().output
        pending = store.work(PRODUCT, 7).hold
        assert pending and store.specification(pending).binding.pr_number is None
        document.write_text(amended + "Changed")
        assert "different inputs" in run().output
        document.write_text(amended)
    if scenario == "concurrent":
        with ThreadPoolExecutor() as pool:
            other = pool.submit(env.workflow.amend, PRODUCT, 7, "approval", revision.commit, before.generation, "decision-12", amended)
            result = run()
            assert other.result().specification_pr == 62
    else:
        result = run()
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["specification_pr"] == 62
    held = store.work(PRODUCT, 7)
    assert held.adopted == revision and held.hold
    assert env.github.issues[7] == submitted
    if scenario == "permission_denied":
        assert held.hold == failed.hold
    assert json.loads(result.output) == {
        "repository": PRODUCT,
        "issue": 7,
        "adopted_commit": revision.commit,
        "specification_repository": SPEC,
        "specification_pr": 62,
        "binding_id": held.hold,
        "status": "submitted",
    }
    assert store.history(PRODUCT, 7) == (revision,)
    assert git(env.s, "show", env.planning.pulls[62]["head"]["ref"] + ":changes/7.md") == amended.strip()
    assert json.loads(run().output)["specification_pr"] == 62
    assert "different inputs" in run("--owner-evidence", "other").output
    assert "conflicting specification hold" in run("--request-id", "other").output
    assert env.planning.creations == 2
    with pytest.raises(WorkConflict):
        store.cancel(PRODUCT, 7, "cancel", "stop")
    with pytest.raises(WorkConflict, match="no hold"):
        store.reserve_final(PRODUCT, 7, revision.adoption_id, target, "merge")
    assert [p["operation"] for p in env.prompts] == ["draft", "review"]
    if scenario == "lost_response":
        assert held.hold == pending
        asyncio.run(env.engine._reconcile_registered_planning_prs(PRODUCT))
        asyncio.run(env.engine._advance_registered_specification_merges(PRODUCT))
        assert [p["operation"] for p in env.prompts] == ["draft", "review", "review"]
        current = store.work(PRODUCT, 7)
        assert current.adopted.pr_number == 62 and current.hold is None
        assert store.history(PRODUCT, 7) == (revision, current.adopted)
        return
    assert store.withdraw(held.hold, "withdraw")
    assert "no longer active" in run().output
    store.cancel(PRODUCT, 7, "cancel", "stop")
    assert "Terminal work" in run().output


def test_operator_amendment_review_and_repair(tmp_path, monkeypatch):
    from tests.test_specification_candidates import Scenario

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    env.github.issues[7]["body"] += "\nTolerance is 2px. Preserve containment and non-overlap.\n"
    adopt_standalone(env)
    assert all("registered_amendment" not in prompt for prompt in env.prompts)
    store = WorkStateStore()
    before = store.work(PRODUCT, 7)
    old = before.adopted
    original = subprocess.check_output(["git", "show", old.commit + ":changes/7.md"], cwd=env.s).decode()
    exception = "Only Linux Chrome right-edge release/dwell permits 16px horizontal error. Preserve containment, non-overlap, initial mapping, vertical, Firefox and Windows limits."
    approved = original.replace("in outcomes.py.", "in outcomes.py. " + exception)
    receipt = env.workflow.amend(PRODUCT, 7, "request", old.commit, before.generation, "owner approval", approved)
    binding = store.specification(receipt.binding_id).binding
    ref = "refs/heads/" + binding.head_ref
    first = git(env.s, "rev-parse", ref)
    inputs = []

    def answer(prompt):
        assert "Only a controller-supplied top-level registered_amendment" in prompt
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        inputs.append(data)
        response = {"status": "repair", "documents": {}, "findings": ["Remove the exception"], "choices": [], "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}]}
        if data["operation"] == "repair":
            response.update(status="written", findings=[], documents={"7": CONTENT})
        elif len(inputs) > 2:
            response.update(status="ready", findings=[])
        else:
            response["amendment_scope"] = {"binding_id": binding.binding_id, "initial_commit": first, "candidate_head": first, "intent": "preserved"}
        return json.dumps(response)

    async def assess():
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        observation = next(row for row in env.engine.current_planning_pr_observations(PRODUCT, "specification") if row.binding_id == receipt.binding_id)
        service = env.candidates(env.github, PAIR)
        service.prompt_runner = answer
        return await service.assess(env.engine, observation)

    denied = asyncio.run(assess())
    assert denied.status == "blocked" and "amendment scope confirmation" in denied.detail
    assert asyncio.run(assess()).status == "blocked"
    assert len(inputs) == 2
    assert git(env.s, "rev-parse", ref) == first
    editor = SimpleNamespace(spec_root=env.s, spec_ref=ref)
    changed = Scenario.edit_spec(editor, "changes/7.md", approved.replace("16px", "60px"))
    denied = asyncio.run(assess())
    assert denied.status == "blocked" and "amendment scope confirmation" in denied.detail
    assert [data["operation"] for data in inputs] == ["review", "repair", "review"]
    assert [data["candidate_head"] for data in inputs] == [first, first, changed]
    for data in inputs:
        assert data["original_submitted_issues"] == env.prompts[0]["original_submitted_issues"]
        assert "Tolerance is 2px" in data["original_submitted_issues"][0]["body"]
        assert data["registered_amendment"] == {
            "binding_id": receipt.binding_id,
            "publication_attempt": binding.publication_attempt,
            "issue": 7,
            "adoption_id": old.adoption_id,
            "adopted_commit": old.commit,
            "adopted_document": original,
            "initial_commit": first,
            "approved_document": approved,
        }
    assert store.work(PRODUCT, 7).adopted == old
    git(env.s, "update-ref", ref, old.commit, changed)
    Scenario.edit_spec(editor, "changes/7.md", approved)
    denied = asyncio.run(assess())
    assert denied.status == "deferred" and "publication evidence" in denied.detail
    assert len(inputs) == 3
    assert store.withdraw(receipt.binding_id, "retire")
    assert asyncio.run(assess()).status == "blocked"
    assert len(inputs) == 3


def test_unregistered_operator_amendment_cannot_issue(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    adopt_standalone(env)
    store = WorkStateStore()
    before = store.work(PRODUCT, 7)
    service = env.candidates(env.github, PAIR)
    document = git(env.s, "show", before.adopted.commit + ":changes/7.md").replace("value 7", "value 70")
    refs = git(env.s, "show-ref")
    env.github.reads.clear()
    result = service.author_registered(store, "unregistered", amendment=document)
    assert (result.status, result.detail, result.binding) == ("deferred", "Unknown specification work registration", None)
    with pytest.raises(ValueError, match="Resume with the registered amendment document"):
        service.author((7,), "operator-amendment-unregistered", amendment=document)
    assert env.github.reads == []
    assert env.planning.creations == 1 and env.planning.cas_writes == 0
    assert git(env.s, "show-ref") == refs
    assert store.work(PRODUCT, 7) == before and before.hold is None


@pytest.mark.asyncio
async def test_operator_amends_one_adopted_group_member(tmp_path, monkeypatch):
    from copy import deepcopy
    from dataclasses import replace

    from auto_coder.cli import main
    from auto_coder.specification_adoption import SpecificationAdoptionService
    from auto_coder.specification_work_state import FinalTarget, WorkConflict

    children = tuple(range(17, 26))
    env = FamilyScenario(tmp_path, monkeypatch, children, {25: (17,)})
    env.submit()
    store = WorkStateStore()
    plan = env.workflow.plans.by_root(PRODUCT, 7)
    assert plan.groups == (children,)
    with pytest.raises(WorkConflict, match="group"):
        env.candidates(env.github, PAIR).register_formal_change(store, (17,), plan.group_attempt(children), {17: store.work(PRODUCT, 17).generation})
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    await env.engine._advance_registered_specification_merges(PRODUCT)
    before = store.work(PRODUCT, 17)
    old = before.adopted
    assert old and old.pr_number == 61
    target = FinalTarget("no_change", PRODUCT, "main", env.product_head)
    final = store.reserve_final(PRODUCT, 19, old.adoption_id, target, "deliver")
    assert store.complete_final("deliver", final.token, env.product_head).kind == "delivered"
    store.reserve_final(PRODUCT, 23, old.adoption_id, target, "in-progress")
    env.github.issues[19]["state"] = "closed"

    def unaffected():
        return (
            env.workflow.plans.by_root(PRODUCT, 7),
            deepcopy((env.github.issues, env.github.children, env.github.parents, env.github.dependencies)),
            store.specification(old.adoption_id),
            [(store.work(PRODUCT, n), store.history(PRODUCT, n)) for n in children if n != 17],
        )

    original = unaffected()
    document = tmp_path / "17.md"

    def run(*extra):
        return CliRunner().invoke(main, ["management", "amend-specification", "--repo", PRODUCT, "--issue", "17", "--request-id", "approval", "--expected-commit", old.commit, "--expected-generation", str(before.generation), "--owner-evidence", "decision-12", "--document", str(document), *extra])

    document.write_text(git(env.s, "show", old.commit + ":changes/18.md") + "\n")
    assert "Restore the confirmed Objective" in run().output
    amended = git(env.s, "show", old.commit + ":changes/17.md").replace("value 17", "value 170").replace("equals 17", "equals 170") + "\n"
    document.write_text(amended)
    for option, value, reason in [("--issue", "7", "Expected current"), ("--issue", "19", "Terminal work"), ("--expected-generation", "99", "Stale work"), ("--expected-commit", "0" * 40, "Expected current")]:
        denied = run(option, value)
        assert denied.exit_code == 1 and reason in denied.output, denied.output
    register = WorkStateStore.register_intent

    def retire_before_registration(state, *args, **kwargs):
        with state._transaction(write=True) as db:
            db.execute("UPDATE managed_family_roles SET active=0 WHERE root=issue AND plan=?", (plan.plan_id,))
        return register(state, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(WorkStateStore, "register_intent", retire_before_registration)
        assert "ownership changed" in run().output
    with store._transaction(write=True) as db:
        db.execute("UPDATE managed_family_roles SET active=1 WHERE root=issue AND plan=?", (plan.plan_id,))
    assert store.work(PRODUCT, 17) == before and unaffected() == original
    assert env.planning.creations == 1
    gate = managed_family_gate(env.github, PRODUCT, 17)
    assert gate.eligible
    create = env.planning.api.pulls.create

    def lost(*args, **kwargs):
        create(*args, **kwargs)
        raise TimeoutError("lost response")

    with monkeypatch.context() as patch:
        patch.setattr(env.planning.api.pulls, "create", lost)
        failed = run()
        assert "lost response" in failed.output, (failed.output, failed.exception)
    store = WorkStateStore()
    pending = store.work(PRODUCT, 17)
    assert pending.hold and pending.adopted == old and pending.generation == before.generation + 1
    assert store.specification(pending.hold).binding.pr_number is None
    assert "different inputs" in run("--issue", "18").output
    result = run()
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["binding_id"] == pending.hold
    assert json.loads(run().output)["specification_pr"] == 62
    assert env.planning.creations == 2
    head = env.planning.pulls[62]["head"]["ref"]
    assert git(env.s, "diff", "--name-only", old.commit, head) == "changes/17.md"
    assert git(env.s, "show", head + ":changes/17.md") == amended.strip()
    binding = store.specification(pending.hold).binding
    assert binding.members == (17,)
    assert managed_family_gate(env.github, PRODUCT, 17) == gate
    with pytest.raises(WorkConflict, match="no hold"):
        store.reserve_final(PRODUCT, 17, old.adoption_id, target, "blocked")
    assert env.workflow.plans.by_attempt(PRODUCT, binding.publication_attempt) == (plan, (17,))
    assert store.work(PRODUCT, 17) == pending and unaffected() == original
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    assert store.work(PRODUCT, 17).adopted == old
    await env.engine._advance_registered_specification_merges(PRODUCT)
    current = store.work(PRODUCT, 17)
    assert current.adopted.adoption_id == pending.hold and current.hold is None and current.generation == pending.generation + 1
    assert current.adopted.commit == git(env.s, "rev-parse", "planned")
    assert store.history(PRODUCT, 17) == (old, current.adopted)
    assert unaffected() == original
    assert len(env.sends) == 2
    assert env.prompts[-1]["family"]["selected"] == [17]
    assert env.prompts[-1]["family"]["groups"] == [list(children)]
    fresh = managed_family_gate(env.github, PRODUCT, 17)
    assert fresh.eligible and fresh.generation != gate.generation and fresh.adoption_id == pending.hold
    assert not managed_family_gate(env.github, PRODUCT, 25).eligible

    # A merged PR with a plausible attempt name has no operator registration.
    forged = replace(binding, binding_id="unregistered", publication_attempt="operator-amendment-" + "-".join(["a" * 64] * 3), pr_number=63)
    env.planning.pulls[63] = dict(env.planning.pulls[62], number=63)
    with pytest.raises(WorkConflict, match="Missing operator amendment registration"):
        store.register(forged, PAIR, {17: current.generation})
    with pytest.raises(WorkConflict, match="group differs"):
        store.register(replace(forged, publication_attempt="ordinary-partial"), PAIR, {17: current.generation})
    adoption = SpecificationAdoptionService(env.candidates(env.github, PAIR), store)
    assert adoption.reconcile(forged.binding_id).status == "pending"
    assert store.work(PRODUCT, 17) == current and unaffected() == original


def registered_amendment(tmp_path, monkeypatch, *, documentation=False, submission="", extra=""):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    env.github.issues[7]["body"] += submission
    if documentation:
        env.github.issues[7]["body"] += "\nDocument the outcome in README.md.\n"
    if extra == "adopted":
        answer = env.answer

        def with_ordering(prompt):
            response = json.loads(answer(prompt))
            if response["documents"]:
                response["documents"]["7"]["requirements"].append({"id": "REQ-008", "text": "Retain the original order of results."})
                response["documents"]["7"]["acceptance_scenarios"].append({"requirement_ids": ["REQ-008"], "text": "Check result order."})
            return json.dumps(response)

        env.answer = with_ordering
    adopt_standalone(env)
    store = WorkStateStore()
    before = store.work(PRODUCT, 7)
    old = before.adopted
    original = subprocess.check_output(["git", "show", old.commit + ":changes/7.md"], cwd=env.s).decode()
    approved = original.replace("value 7", "value 70").replace("equals 7", "equals 70")
    if extra == "linked":
        source = env.prompts[0]["original_submitted_issues"][0]["source_identity"]
        approved = "## Objective\n[confirmed](" + source + ")\n\n## Requirements" + approved.split("## Requirements", 1)[1]
    if extra == "suffix":
        approved = approved.replace("\n\n## Non-goals", "\nCancellation: verify no writes after cancellation for REQ-001.\n\n## Non-goals")
    if extra == "approved":
        approved = approved.replace("\n\n## Acceptance Scenarios", "\nREQ-008: Retain the original order of results.\n\n## Acceptance Scenarios").replace("\n\n## Non-goals", "\nREQ-008: Check result order.\n\n## Non-goals")
    elif extra == "adopted":
        approved = approved.replace("REQ-008: Retain the original order of results.\n", "").replace("REQ-008: Check result order.\n", "")
    receipt = env.workflow.amend(PRODUCT, 7, "revision", old.commit, before.generation, "owner approval", approved)
    binding = store.specification(receipt.binding_id).binding
    ref = "refs/heads/" + binding.head_ref
    first = git(env.s, "rev-parse", ref)
    pending = store.work(PRODUCT, 7)
    assert pending.hold == binding.binding_id and pending.adopted == old
    return env, store, pending, binding, ref, first, approved


def test_revised_amendment(tmp_path, monkeypatch):
    from auto_coder.specification_adoption import SpecificationAdoptionService
    from tests.test_specification_candidates import Scenario

    env, store, pending, binding, ref, first, approved = registered_amendment(tmp_path, monkeypatch, documentation=True)
    calls = []

    def answer(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        head = data["candidate_head"]
        calls.append((data["operation"], head))
        assert data["registered_amendment"]["initial_commit"] == first
        assert data["registered_amendment"]["approved_document"] == approved
        if data["operation"] == "scope_review":
            assert data["changes"] == {"REQ-002": "restore", "acceptance REQ-002": "verify"}
            citation = "submitted:objective:2"
            assert data["sources"][citation] == "Document the outcome in README.md."
            return json.dumps(
                {
                    "digest": data["digest"],
                    "evidence": {
                        "REQ-002": {"kind": "restore", "citation": citation, "reason": "The submitted Objective explicitly requires documenting the outcome in this file."},
                        "acceptance REQ-002": {"kind": "verify", "citation": citation, "reason": "The check names the approved outcome and the submitted destination only."},
                    },
                }
            )
        response = {"status": "repair", "documents": {}, "findings": ["Restore the submitted documentation obligation"], "choices": [], "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}]}
        if data["operation"] == "repair":
            response.update(
                status="written",
                findings=[],
                documents={
                    "7": {
                        **CONTENT,
                        "requirements": [{"id": "REQ-001", "text": "Expose OUTCOME_7 with value 70 in outcomes.py."}, {"id": "REQ-002", "text": "Document the outcome in README.md."}],
                        "acceptance_scenarios": [{"requirement_ids": ["REQ-001"], "text": "Import outcomes and check OUTCOME_7 equals 70."}, {"requirement_ids": ["REQ-002"], "text": "Verify README.md describes OUTCOME_7."}],
                    }
                },
            )
        elif head != first:
            response.update(status="ready", findings=[])
        response["amendment_scope"] = {"binding_id": binding.binding_id, "initial_commit": first, "candidate_head": head, "intent": "preserved"}
        return json.dumps(response)

    env.answer = answer

    async def assess():
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        observation = next(row for row in env.engine.current_planning_pr_observations(PRODUCT, "specification") if row.binding_id == binding.binding_id)
        return await env.candidates(env.github, PAIR).assess(env.engine, observation)

    def unavailable(*args, **kwargs):
        raise TimeoutError("Repair transport unavailable")

    with monkeypatch.context() as outage:
        outage.setattr(env.planning, "graphql_query", unavailable)
        with pytest.raises(TimeoutError, match="Repair transport unavailable"):
            asyncio.run(assess())
    assert git(env.s, "rev-parse", ref) == first
    assert store.work(PRODUCT, 7) == pending
    result = asyncio.run(assess())
    assert result.status == "repaired", result.detail
    repaired = git(env.s, "rev-parse", ref)
    assert git(env.s, "rev-parse", repaired + "^") == first
    assert store.work(PRODUCT, 7) == pending
    passed = asyncio.run(assess())
    assert passed.status == "ready"
    adoption = SpecificationAdoptionService(env.candidates(env.github, PAIR), WorkStateStore())
    assert asyncio.run(adoption.authorize(env.engine, passed.ticket)).status == "authorized"
    revised = subprocess.check_output(["git", "show", repaired + ":changes/7.md"], cwd=env.s).decode()
    assert "REQ-002" in revised
    final = revised.replace("Verify README.md", "Check that README.md")
    latest = Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", final)
    assert not asyncio.run(env.candidates(env.github, PAIR).ready_for_adoption(env.engine, passed.ticket))
    assert store.work(PRODUCT, 7) == pending
    read = env.planning.get_pull_request_metadata_strict

    def until_merge(repo, number):
        if env.planning.pulls[number]["merged"]:
            raise OSError("Native readback unavailable")
        return read(repo, number)

    with monkeypatch.context() as outage:
        outage.setattr(env.planning, "get_pull_request_metadata_strict", until_merge)
        asyncio.run(env.engine._advance_registered_specification_merges(PRODUCT))
    assert store.work(PRODUCT, 7) == pending
    assert store.possible_spec_merge(binding.binding_id).head_sha == latest
    tip = Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref="refs/heads/planned"), "changes/7.md", final + "\n")
    restarted = AutomationEngine(env.github, env.config)
    asyncio.run(restarted._reconcile_registered_planning_prs(PRODUCT))
    asyncio.run(restarted._advance_registered_specification_merges(PRODUCT))
    assert calls == [("review", first), ("repair", first), ("scope_review", first), ("review", repaired), ("review", latest)]
    assert len(env.sends) == 2 and env.sends[-1] == latest and env.planning.creations == 2
    current = WorkStateStore().work(PRODUCT, 7)
    assert current.adopted.commit == env.planning.pulls[62]["merge_commit_sha"] != tip
    assert current.adopted.adoption_id == binding.binding_id and current.hold is None
    assert subprocess.check_output(["git", "show", current.adopted.commit + ":changes/7.md"], cwd=env.s) == final.encode()
    assert store.specification(binding.binding_id).ticket.identity.head_sha == latest
    assert adoption.reconcile(binding.binding_id).status == "adopted"
    assert store.history(PRODUCT, 7) == (pending.adopted, current.adopted)


@pytest.mark.parametrize("change", ["wrong-member", "stale-scope", "draft", "race", "different-blob", "missing-attempt"])
def test_revised_amendment_requires_current_review_and_integration(tmp_path, monkeypatch, change):
    from auto_coder.specification_adoption import SpecificationAdoptionService
    from tests.test_specification_candidates import Scenario

    env, store, pending, binding, ref, first, approved = registered_amendment(tmp_path, monkeypatch)
    editor = SimpleNamespace(spec_root=env.s, spec_ref=ref)
    path = "changes/8.md" if change == "wrong-member" else "changes/7.md"
    revised = approved.replace("Import outcomes", "Import the outcomes module")
    head = Scenario.edit_spec(editor, path, revised)
    pr = env.planning.pulls[62]
    reviews = []

    def review(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        reviews.append(data["candidate_head"])
        assert data["operation"] == "review" and data["documents"] == {"7": revised}
        return json.dumps(
            {
                "status": "ready",
                "documents": {},
                "findings": [],
                "choices": [],
                "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}],
                "amendment_scope": {"binding_id": binding.binding_id, "initial_commit": first, "candidate_head": first if change == "stale-scope" else head, "intent": "preserved"},
            }
        )

    env.answer = review
    if change == "draft":
        pr["draft"] = True
    if change == "race":
        routes = env.planning.get_pr_merge_routes_strict

        def advance_head(repo, number):
            result = routes(repo, number)
            Scenario.edit_spec(editor, path, revised + "\n")
            return result

        monkeypatch.setattr(env.planning, "get_pr_merge_routes_strict", advance_head)
    if change == "different-blob":
        env.merge_tree = git(env.s, "rev-parse", first + "^{tree}")

    asyncio.run(env.engine._reconcile_registered_planning_prs(PRODUCT))
    adoption = SpecificationAdoptionService(env.candidates(env.github, PAIR), WorkStateStore())
    if change == "missing-attempt":
        (observation,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
        passed = asyncio.run(adoption.candidates.assess(env.engine, observation))
        assert passed.status == "ready"
        assert asyncio.run(adoption.authorize(env.engine, passed.ticket)).status == "authorized"
        assert adoption.reconcile(binding.binding_id).status == "pending"
        # A native report alone cannot replace the controller's attempt receipt.
        pr.update(merged=True, state="closed", merge_commit_sha=head)
    else:
        asyncio.run(env.engine._advance_registered_specification_merges(PRODUCT))
    assert reviews == ([] if change == "wrong-member" else [head])
    if change == "race":
        assert git(env.s, "rev-parse", ref) != head
    if change == "different-blob":
        assert len(env.sends) == 2 and env.sends[-1] == head
        assert "differ from the exact approved" in adoption.reconcile(binding.binding_id).reason
    else:
        assert len(env.sends) == 1
        assert adoption.reconcile(binding.binding_id).status == "pending"
    assert store.work(PRODUCT, 7) == pending
    assert store.history(PRODUCT, 7) == (pending.adopted,)


@pytest.mark.parametrize(
    "case",
    [
        "restore",
        "policy",
        "unknown",
        "scenario",
        "missing",
        "stale",
        "equivalent",
        "owner",
        "changed",
        "resumed",
        "advisory",
        "revised",
        "excluded",
        "guidance",
        "paraphrase",
        "wrong_digest",
        "wrong_source",
        "long",
        "unrelated_handle",
        "unknown_handle",
        "stale_map",
        "linked",
        "suffix",
        "large_owner",
        "repair_owner",
        "interrupted_response",
        "interrupted_message",
        "interrupted_tree",
        "interrupted_parent",
        "interrupted_stale",
        "interrupted_missing",
        "interrupted_edit",
        "interrupted_callback",
        "edited_owner",
        "replayed_owner",
        "draft_owner",
        "unverified_owner",
        "altered_source_owner",
        "decline",
        "superseded",
        "stale_owner",
        "lost_proposal",
    ],
)
def test_amendment_repair_authority(tmp_path, monkeypatch, case):
    from tests.test_specification_candidates import Scenario

    batch = "The system must resolve eligible IDs in a batch."
    example = "Verify two eligible IDs resolve in one batch."
    policy = "Attempt each batch once, enforce a configured page limit and reserve shared quota for other producers."
    submission = f"\n## Requirements\nREQ-002: {batch}\n\n## Acceptance Scenarios\nREQ-002: {example}\n"
    paraphrases = {
        "equivalent": ("In outcomes.py, export the number 70 as OUTCOME_7.", "Group eligible identifiers for resolution in one batch."),
        "paraphrase": ("OUTCOME_7 must be available from outcomes.py and equal 70.", "Resolve all qualifying IDs together as a batch."),
    }
    instruction = "Resolve eligible identifiers together in a single batch."
    handle_cases = ("long", "unrelated_handle", "unknown_handle", "stale_map")
    if case in handle_cases:
        instruction = (
            "When the input to the resolver contains multiple identifiers that are eligible for resolution, "
            "resolve those identifiers together in a single batch. This grouping applies to all qualifying "
            "identifiers supplied in the input and means that the resolver processes the eligible identifiers "
            "collectively instead of resolving each identifier separately."
        )
        paraphrases[case] = ("The outcomes.py module exposes OUTCOME_7 as 70.", "Resolve qualifying input IDs together in one batch.")
    if case in paraphrases or case in ("wrong_digest", "wrong_source"):
        submission = f"\n## Implementation Guidance\n{instruction}\n"
    if case == "excluded":
        submission += f"\n## Non-goals\nREQ-007: {policy}\n"
    if case == "missing":
        submission = ""
    env, store, pending, binding, ref, first, approved = registered_amendment(tmp_path, monkeypatch, submission=submission, extra=case if case in ("linked", "suffix") else "")
    old = pending.adopted
    adopted = subprocess.check_output(["git", "show", old.commit + ":changes/7.md"], cwd=env.s).decode()
    head = first
    if case == "revised":
        head = Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", approved.replace("value 70", "value 700"))
    initial_sends = list(env.sends)
    if case == "advisory":
        env.planning.conversation.append({"id": 70, "body": "Approved. " + policy, "user": {"login": "owner"}, "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z"})
    calls = []
    prior_reviews = []
    proposals = []
    owner_cases = (
        "interrupted_message",
        "interrupted_tree",
        "interrupted_parent",
        "interrupted_stale",
        "interrupted_missing",
        "interrupted_edit",
        "interrupted_response",
        "interrupted_callback",
        "owner",
        "changed",
        "large_owner",
        "repair_owner",
        "edited_owner",
        "replayed_owner",
        "draft_owner",
        "unverified_owner",
        "altered_source_owner",
        "decline",
        "superseded",
        "stale_owner",
        "lost_proposal",
    )

    def dispatch(*args, **kwargs):
        pytest.fail("An amendment repair must never dispatch implementation")

    monkeypatch.setattr(IssueImplementationService, "execute", dispatch)

    writes = []
    commit = env.planning.graphql_query

    def write(query, variables, **kwargs):
        writes.append(variables["input"])
        if case.startswith("interrupted"):
            with sqlite3.connect(service.state.path) as db:
                (marker,) = db.execute("SELECT request_id FROM amendment_decision_intents").fetchone()
                assert variables["input"]["message"]["body"].endswith("Amendment request: " + marker)
        response = commit(query, variables, **kwargs)
        if case.startswith("interrupted") and case != "interrupted_callback":
            raise OSError("Lost CAS response")
        return response

    monkeypatch.setattr(env.planning, "graphql_query", write)

    def answer(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        calls.append(data["operation"])
        assert data["candidate_head"] == head
        assert data["original_submitted_issues"] == env.prompts[0]["original_submitted_issues"]
        assert data["original_submitted_issues"][0]["body"] == "\n## Objective\nDeliver outcome 7.\n" + submission
        assert data["registered_amendment"] == {
            "binding_id": binding.binding_id,
            "publication_attempt": binding.publication_attempt,
            "issue": 7,
            "adoption_id": old.adoption_id,
            "adopted_commit": old.commit,
            "adopted_document": adopted,
            "initial_commit": first,
            "approved_document": approved,
        }
        if data["operation"] == "scope_review":
            proposals.append(data["proposed"])
            assert len(prompt.encode()) <= 96 * 1024
            assert data["parent"] == git(env.s, "show", head + ":changes/7.md") + "\n"
            assert "findings" not in data and "owner_selection" not in data
            if case == "suffix":
                assert data["changes"]["acceptance REQ-001"] == "verify"
                assert "Cancellation:" in data["parent"] and "Cancellation:" not in data["proposed"]
                return json.dumps({"digest": data["digest"], "evidence": {}})
            if case == "policy":
                # A complete-looking review misuses the batch obligation for a different ID.
                assert data["changed_requirement_ids"] == ["REQ-002", "REQ-007"]
                assert policy in data["proposed"]
                assert data["sources"]["submitted:REQ-002"] == batch
                assert "submitted:REQ-002" not in data["allowed_sources"]["REQ-007"]
                return json.dumps(
                    {
                        "digest": data["digest"],
                        "evidence": {
                            "REQ-002": {"kind": "restore", "citation": "submitted:REQ-002", "reason": "Restore the original batch resolution."},
                            "REQ-007": {"kind": "restore", "citation": "submitted:REQ-002", "reason": "Use limits to make batches efficient."},
                            "acceptance REQ-007": {"kind": "verify", "citation": "submitted:objective:1", "reason": "Check the proposed limits."},
                            "acceptance REQ-002": {"kind": "verify", "citation": "submitted:REQ-002", "reason": "Exercise the grouped work."},
                        },
                    }
                )
            if case not in (*paraphrases, "wrong_digest", "wrong_source"):
                # A generic verdict from a separate invocation is insufficient.
                return json.dumps({"digest": data["digest"], "intent": "preserved"})
            handle = "submitted:implementation-guidance:1"
            assert data["sources"][handle] == instruction
            assert handle in data["allowed_sources"]["REQ-002"]
            citation = handle
            if case == "wrong_source":
                citation = policy
            if case == "unrelated_handle":
                citation = "approved:REQ-001"
                assert citation in data["sources"] and citation in data["allowed_sources"]["REQ-001"]
                assert citation not in data["allowed_sources"]["REQ-002"]
            if case == "unknown_handle":
                citation = "submitted:implementation-guidance:999"
                assert citation not in data["sources"]
            evidence = {
                "REQ-002": {"kind": "restore", "citation": citation, "reason": "The submitted instruction requires resolving the eligible set together without imposing a scheduling limit."},
                "acceptance REQ-002": {"kind": "verify", "citation": "submitted:implementation-guidance:1", "reason": "The two IDs witness the submitted grouping and the import checks the same exported value."},
            }
            if case in paraphrases:
                assert all(text in data["proposed"] for text in paraphrases[case])
                assert data["sources"]["approved:section:1:1"] == CONTENT["implementation_guidance"]
                assert data["sources"]["approved:scenario:1"] == "REQ-001: Import outcomes and check OUTCOME_7 equals 70."
                evidence["acceptance REQ-001"] = {"kind": "verify", "citation": "approved:scenario:1", "reason": "Import and compare the same constant."}
                evidence["REQ-001"] = {"kind": "equivalent", "citation": "approved:REQ-001", "reason": "Both require precisely the same module, public name and numeric value."}
                evidence["initial implementation prompt"] = {"kind": "preserve", "citation": "approved:section:1:1", "reason": "The same cancellation path and retry input are inspected."}
            assert set(data["changes"]) == set(evidence)
            digest = "0" * 64 if case == "wrong_digest" else data["digest"]
            if case == "stale_map":
                assert digest != data["repair_digest"]
                if not prior_reviews:
                    prior_reviews.append(data)
                    return json.dumps({"digest": digest, "evidence": {}})
                prior = prior_reviews[0]
                assert data["proposed"] != prior["proposed"] and data["sources"] == prior["sources"]
                assert data["allowed_sources"] == prior["allowed_sources"] and digest != prior["digest"]
                digest = prior["digest"]
            response_text = json.dumps({"digest": digest, "evidence": evidence})
            if case in handle_cases:
                assert len(instruction) > 300 and instruction not in response_text
                assert all(len(item["citation"]) < 40 for item in evidence.values())
            return response_text
        response = {
            "status": "repair",
            "documents": {},
            "findings": [batch, policy] if case == "policy" else [batch],
            "choices": [],
            "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}],
            "amendment_scope": {"binding_id": binding.binding_id, "initial_commit": first, "candidate_head": head, "intent": "preserved"},
        }
        if data["operation"] == "repair":
            requirements = [{"id": "REQ-001", "text": "Expose OUTCOME_7 with value 70 in outcomes.py."}, {"id": "REQ-002", "text": batch}]
            scenarios = [{"requirement_ids": ["REQ-001"], "text": "Import outcomes and check OUTCOME_7 equals 70."}, {"requirement_ids": ["REQ-002"], "text": example}]
            if case in ("policy", *owner_cases, "advisory", "excluded"):
                requirements.append({"id": "REQ-007", "text": policy})
                scenarios.append({"requirement_ids": ["REQ-007"], "text": "Check the reserved quota."})
            if case == "unknown":
                requirements[0]["text"] += " Archive resolved identifiers nightly."
            if case == "scenario":
                scenarios[1]["text"] += " " + policy
            if case in paraphrases:
                requirements[0]["text"], requirements[1]["text"] = paraphrases[case]
                scenarios[0]["text"] = "Import OUTCOME_7 from outcomes and compare it with 70."
                scenarios[1]["text"] = "Given two qualifying identifiers, observe both resolved together."
                if case == "stale_map" and prior_reviews:
                    scenarios[1]["text"] = "Resolve two eligible identifiers and observe a single batch."
            if case == "stale":
                Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", approved + "\n")
            content = {**CONTENT, "requirements": requirements, "acceptance_scenarios": scenarios}
            if case in paraphrases:
                content["implementation_guidance"] = "In jobs.py extend cancellation handling, then inspect the input on retry."
            if case == "large_owner":
                content["implementation_guidance"] += " Example " + "\\ " * 20000
            if case == "guidance":
                content["implementation_guidance"] += " " + policy
            response.update(status="written", findings=[], documents={"7": content})
        return json.dumps(response)

    env.answer = answer

    async def assess():
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        observation = next(row for row in env.engine.current_planning_pr_observations(PRODUCT, "specification") if row.binding_id == binding.binding_id)
        return await env.candidates(env.github, PAIR).assess(env.engine, observation)

    service = env.candidates(env.github, PAIR)
    if case == "resumed":
        review = asyncio.run(service._refresh(env.engine, binding.binding_id))
        unsupported = approved.replace("in outcomes.py.", "in outcomes.py. " + policy)
        assert service.state.record_repair(review.ticket, "Legacy repair", {7: unsupported}, family=review.work.family.receipt({}))
        assert asyncio.run(assess()).status == "blocked"
        assert calls == [] and writes == [] and env.sends == initial_sends
        assert store.work(PRODUCT, 7) == pending and git(env.s, "rev-parse", ref) == first
        return

    result = asyncio.run(assess())
    expected_calls = ["review", "repair"]
    if case not in ("restore", "linked", "revised", "stale"):
        expected_calls.append("scope_review")
    assert calls == expected_calls
    assert store.work(PRODUCT, 7) == pending and env.sends == initial_sends
    assert env.planning.creations == 2 and binding.pr_number == 62
    assert not env.engine.issue_stage_routing.pending(PRODUCT, "implementation")
    if case == "stale_map":
        assert result.status == "decision_required" and writes == []
        assert asyncio.run(service.choose(env.engine, result.ticket, result.options[0], "authenticated-owner:keep"))
        assert asyncio.run(assess()).status == "blocked" and not writes
        env.planning.conversation.append({"id": 71, "body": "Revisit the scenario.", "user": {"login": "reviewer"}, "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z"})
        result = asyncio.run(assess())
        assert calls == expected_calls * 2
        assert store.work(PRODUCT, 7) == pending and env.sends == initial_sends
    if case in owner_cases:
        from auto_coder.specification_candidate_assessment import CandidateInputTooLarge

        assert result.status == "decision_required" and writes == []
        (document,) = proposals
        assert policy in document
        if case == "large_owner":
            assert 40000 < len(document.encode()) < 96 * 1024
            legacy = "Approve this exact amendment repair — " + json.dumps(document, ensure_ascii=False)
            review = asyncio.run(service._refresh(env.engine, binding.binding_id))
            with pytest.raises(CandidateInputTooLarge, match="repair prompt exceeds"):
                service._evaluate("repair", review, (batch,), legacy)
        assert max(len(item.encode()) for item in result.options) < 160
        assert hashlib.sha256(document.encode()).hexdigest() in result.options[1]
        assert document not in result.detail
        assert service.state.repair_proposal(result.ticket) == document
        assert asyncio.run(assess()).options == result.options
        assert not asyncio.run(service.choose(env.engine, result.ticket, result.options[1] + "invalid", "owner:invalid"))
        if case == "lost_proposal":
            with sqlite3.connect(service.state.path) as db:
                db.execute("DELETE FROM candidate_repairs WHERE generation = ?", (result.ticket.generation,))
            assert not asyncio.run(service.choose(env.engine, result.ticket, result.options[1], "authenticated-owner:12"))
            assert writes == [] and calls == expected_calls
            return
        if case == "stale_owner":
            Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", approved + "\n")
            assert not asyncio.run(service.choose(env.engine, result.ticket, result.options[1], "authenticated-owner:12"))
            assert writes == [] and calls == expected_calls
            return
        offer = result.ticket
        assert asyncio.run(service.choose(env.engine, result.ticket, result.options[0 if case == "decline" else 1], "authenticated-owner:12"))
        if case == "changed":
            with sqlite3.connect(service.state.path) as db:
                db.execute("UPDATE candidate_repairs SET documents = ? WHERE generation = ?", (json.dumps({7: document + "Changed"}), result.ticket.generation))
        if case == "superseded":
            selected = asyncio.run(service._refresh(env.engine, binding.binding_id))
            Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", approved + "\n")
            latest = asyncio.run(service._refresh(env.engine, binding.binding_id))
            assert latest.ticket != selected.ticket and service.state.pending_repair(selected.ticket) is None
            stale = asyncio.run(service.assess(env.engine, selected.observation))
            assert stale.status == "decision_required" and "no longer current" in stale.detail
            assert writes == [] and calls == expected_calls
            return
        if case.startswith("interrupted"):

            def stop(*args):
                raise OSError("Lost CAS callback")

            with monkeypatch.context() as outage:
                if case == "interrupted_callback":
                    outage.setattr(type(service.state), "confirm_decision_publication", stop)
                with pytest.raises(OSError, match="Lost CAS"):
                    asyncio.run(assess())
            (request,) = writes
            successor = git(env.s, "rev-parse", ref)
            actual = env.planning.get_commit(*SPEC.split("/"), successor)
            assert actual["parents"] == [{"sha": request["expectedHeadOid"]}] == [{"sha": head}]
            assert actual["message"] == request["message"]["headline"] + "\n\n" + request["message"]["body"]
            assert git(env.s, "diff", "--name-only", head, successor) == "changes/7.md"
            assert subprocess.check_output(["git", "show", successor + ":changes/7.md"], cwd=env.s) == document.encode() == base64.b64decode(request["fileChanges"]["additions"][0]["contents"])
            with sqlite3.connect(service.state.path) as db:
                assert db.execute("SELECT count(*) FROM amendment_decision_publications").fetchone() == (0,)
                tree, marker = db.execute("SELECT tree_sha, request_id FROM amendment_decision_intents").fetchone()
                assert tree == actual["tree"]["sha"] and request["message"]["body"].endswith("Amendment request: " + marker)
                if case == "interrupted_missing":
                    db.execute("DELETE FROM amendment_decision_intents")
            assert env.sends == initial_sends and store.work(PRODUCT, 7) == pending
            if case == "interrupted_response":
                from dataclasses import replace

                asyncio.run(env.engine._reconcile_registered_planning_prs(PRODUCT))
                (observed,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
                for field in ("head_repository", "base_repository", "base_branch", "head_ref"):
                    foreign = replace(observed, **{field: "other/destination"})
                    observer = SimpleNamespace(current_planning_pr_observations=lambda *_: (foreign,))
                    refused = asyncio.run(service.assess(observer, foreign))
                    assert refused.status == "decision_required" and "recorded repository and branch" in refused.detail
                with sqlite3.connect(service.state.path) as db:
                    assert db.execute("SELECT count(*) FROM amendment_decision_publications").fetchone() == (0,)
            if case not in ("interrupted_response", "interrupted_callback"):
                if case == "interrupted_stale":
                    service.state.invalidate(binding.binding_id)
                elif case != "interrupted_missing":
                    message = actual["message"]
                    parent = head
                    if case == "interrupted_message":
                        message = message.replace(marker, "another-request")
                    if case == "interrupted_parent":
                        parent = successor
                    if case in ("interrupted_tree", "interrupted_edit"):
                        git(env.s, "read-tree", successor)
                        mode = "100755" if case == "interrupted_tree" else "100644"
                        text = document if case == "interrupted_tree" else document.replace("each batch once", "each batch twice")
                        blob = git(env.s, "hash-object", "-w", "--stdin", data=text)
                        git(env.s, "update-index", "--add", "--cacheinfo", mode, blob, "changes/7.md")
                        tree = git(env.s, "write-tree")
                        assert tree != actual["tree"]["sha"]
                    replacement = git(env.s, "commit-tree", tree, "-p", parent, data=message)
                    git(env.s, "update-ref", ref, replacement, successor)
                checked = []

                def uncertain(prompt):
                    data = json.loads(prompt.split("Exact candidate input:\n")[1])
                    assert data["operation"] == "review" and "authenticated_amendment_decision" not in data
                    checked.append(data["candidate_head"])
                    return json.dumps(
                        {"status": "decision", "findings": ["Unverified quota."], "documents": {}, "choices": [{"label": "Remove", "consequence": "Restore batch."}, {"label": "Retain", "consequence": "Require approval."}], "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}]}
                    )

                env.answer = uncertain
                denied = asyncio.run(assess())
                assert denied.status == "decision_required" and checked == [git(env.s, "rev-parse", ref)]
                with sqlite3.connect(service.state.path) as db:
                    assert db.execute("SELECT count(*) FROM amendment_decision_publications").fetchone() == (0,)
                assert len(writes) == 1 and env.sends == initial_sends and store.work(PRODUCT, 7) == pending
                return
            verify_decision_successor(env, store, pending, binding, ref, offer, approved, document, case)
            assert len(writes) == 1
            return
        result = asyncio.run(assess())
        assert calls == expected_calls
        assert store.work(PRODUCT, 7) == pending and env.sends == initial_sends
        if case in ("changed", "decline"):
            assert result.status == "blocked" and writes == []
            return
        assert subprocess.check_output(["git", "show", ref + ":changes/7.md"], cwd=env.s) == document.encode()
    if case in ("restore", "linked", *owner_cases, "revised", "equivalent", "paraphrase", "long"):
        assert result.status == "repaired", result.detail
        assert len(writes) == 1
        assert writes[0]["branch"] == {"repositoryNameWithOwner": SPEC, "branchName": binding.head_ref}
        assert writes[0]["expectedHeadOid"] == head
        assert [item["path"] for item in writes[0]["fileChanges"]["additions"]] == ["changes/7.md"]
        assert git(env.s, "rev-parse", ref + "^") == head
        published = git(env.s, "show", ref + ":changes/7.md")
        assert all(text in published for text in paraphrases.get(case, ("value 70 in outcomes.py.", batch)))
        assert (policy in published) == (case in owner_cases)
        if case == "linked":
            from auto_coder.specification_candidate_assessment import CandidateIntent, _matches_objective

            source = env.prompts[0]["original_submitted_issues"][0]["source_identity"]
            literal = published.split("## Objective\n")[1].split("\n\n")[0]
            assert "[confirmed]" in approved and "[confirmed]" not in published
            assert not _matches_objective(CandidateIntent(7, literal, source), approved.replace(source, "wrong-source"))
        if case == "repair_owner":
            successor = git(env.s, "rev-parse", ref)

            def further(prompt):
                data = json.loads(prompt.split("Exact candidate input:\n")[1])
                assert data["authenticated_amendment_decision"]["candidate_head"] == successor
                if data["operation"] == "scope_review":
                    assert data["sources"]["approved:REQ-007"] == policy
                    assert data["changes"] == {"acceptance REQ-001": "verify"}
                    return json.dumps({"digest": data["digest"], "evidence": {"acceptance REQ-001": {"kind": "verify", "citation": "approved:scenario:1", "reason": "Import and check the same constant against 70."}}})
                response = {
                    "status": "repair",
                    "documents": {},
                    "findings": ["Clarify the import assertion."],
                    "choices": [],
                    "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}],
                    "amendment_scope": {"binding_id": binding.binding_id, "initial_commit": first, "candidate_head": successor, "intent": "preserved"},
                }
                if data["operation"] == "repair":
                    content = {
                        **CONTENT,
                        "requirements": [{"id": "REQ-001", "text": "Expose OUTCOME_7 with value 70 in outcomes.py."}, {"id": "REQ-002", "text": batch}, {"id": "REQ-007", "text": policy}],
                        "acceptance_scenarios": [{"requirement_ids": ["REQ-001"], "text": "Import OUTCOME_7 from outcomes and compare it with 70."}, {"requirement_ids": ["REQ-002"], "text": example}, {"requirement_ids": ["REQ-007"], "text": "Check the reserved quota."}],
                    }
                    response.update(status="written", findings=[], documents={"7": content})
                return json.dumps(response)

            env.answer = further
            repaired = asyncio.run(assess())
            assert repaired.status == "repaired", repaired.detail
            assert len(writes) == 2 and writes[-1]["expectedHeadOid"] == successor
            assert git(env.s, "show", ref + ":changes/7.md") == published.replace("Import outcomes and check OUTCOME_7 equals 70.", "Import OUTCOME_7 from outcomes and compare it with 70.")
            assert env.sends == initial_sends and store.work(PRODUCT, 7) == pending
            return
        if case in owner_cases:
            verify_decision_successor(env, store, pending, binding, ref, offer, approved, document, case)
            assert len(writes) == 1
    else:
        assert writes == []
        assert result.status == ("deferred" if case == "stale" else "decision_required")
        if case != "stale":
            assert service.state.pending_repair(result.ticket) is None
            assert git(env.s, "rev-parse", ref) == first


def verify_decision_successor(env, store, pending, binding, ref, offer, approved, document, case):
    from dataclasses import replace

    from tests.test_specification_candidates import Scenario

    service = env.candidates(env.github, PAIR)
    selected = service.state.history(binding.binding_id)[-1]
    successor = git(env.s, "rev-parse", ref)
    expected = {
        "binding_id": binding.binding_id,
        "issue": 7,
        "parent_head": offer.identity.head_sha,
        "candidate_head": successor,
        "selection_generation": selected.ticket.generation,
        "source_sha256": hashlib.sha256(b"authenticated-owner:12").hexdigest(),
        "document_sha256": hashlib.sha256(document.encode()).hexdigest(),
    }
    assert selected.status == "repair" and selected.ticket.identity == offer.identity
    assert service.state.repair_proposal(offer) == document
    assert not service.state.ready(selected.ticket)
    sends = list(env.sends)
    reviews = []

    def independent(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        assert data["operation"] == "review"
        reviews.append(data["candidate_head"])
        assert data["owner_selection"] is None and data["findings"] == []
        assert data["registered_amendment"]["approved_document"] == approved
        assert data["documents"] == {"7": current}
        response = {"documents": {}, "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}]}
        if data["candidate_head"] != successor:
            assert "authenticated_amendment_decision" not in data
            return json.dumps(dict(response, status="decision", findings=["Quota lacks current authority."], choices=[{"label": "Remove", "consequence": "Restore batch only."}, {"label": "Retain", "consequence": "Require explicit quota approval."}]))
        assert data["authenticated_amendment_decision"] == expected
        assert len(json.dumps(expected)) < 768 and len(prompt.encode()) <= 96 * 1024
        assert "Preserve its expressly approved changes" in prompt
        response.update(status="ready", findings=[], choices=[])
        if case != "unverified_owner":
            response["amendment_scope"] = {"binding_id": binding.binding_id, "initial_commit": offer.identity.head_sha, "candidate_head": successor, "intent": "preserved"}
        return json.dumps(response)

    env.answer = independent
    current = document
    if case == "draft_owner":
        env.planning.pulls[62]["draft"] = True

    async def assess():
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        (observation,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
        return await env.candidates(env.github, PAIR).assess(env.engine, observation)

    passed = asyncio.run(assess())
    assert reviews == [successor]
    assert store.work(PRODUCT, 7) == pending and env.sends == sends
    if case == "unverified_owner":
        assert passed.status == "blocked" and "scope confirmation" in passed.detail
        return
    assert passed.status == "ready", passed.detail
    if case == "owner":
        reviewed = asyncio.run(service._refresh(env.engine, binding.binding_id))
        assert reviewed.decision == expected
        for field, observed_field in (("repository", "base_repository"), ("target_branch", "base_branch"), ("head_ref", "head_ref")):
            other = service._decision_scope(replace(binding, **{field: "another/destination"}), reviewed.amendment, passed.ticket.identity)
            assert service.state.published_decision(other, successor, document) is None
            other_pr = replace(reviewed.observation, **{observed_field: "another/destination"})
            observer = SimpleNamespace(current_planning_pr_observations=lambda *_: (other_pr,))
            refused = asyncio.run(service.assess(observer, other_pr))
            assert refused.status == "decision_required" and "recorded repository and branch" in refused.detail
        assert reviews == [successor] and env.sends == sends
    if case == "altered_source_owner":
        with sqlite3.connect(service.state.path) as db:
            db.execute("UPDATE occurrences SET source = 'different-source' WHERE generation = ?", (selected.ticket.generation,))
        assert not asyncio.run(service.ready_for_adoption(env.engine, passed.ticket))
        refused = asyncio.run(assess())
        assert refused.status == "decision_required" and "no longer matches" in refused.detail
        assert reviews == [successor] and env.sends == sends and store.work(PRODUCT, 7) == pending
        return
    if case in ("edited_owner", "replayed_owner"):
        if case == "edited_owner":
            current = document.replace("each batch once", "each batch twice")
            assert current != document
        replacement = Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", current)
        assert not asyncio.run(service.ready_for_adoption(env.engine, passed.ticket))
        assert asyncio.run(assess()).status == "decision_required"
        assert reviews == [successor, replacement]
    asyncio.run(env.engine._advance_registered_specification_merges(PRODUCT))
    if case in ("edited_owner", "replayed_owner", "draft_owner"):
        assert env.sends == sends and store.work(PRODUCT, 7) == pending
        return
    assert env.sends == [*sends, successor]
    adopted = store.work(PRODUCT, 7).adopted
    assert adopted.adoption_id == binding.binding_id and adopted.commit == env.planning.pulls[62]["merge_commit_sha"]
    assert subprocess.check_output(["git", "show", adopted.commit + ":changes/7.md"], cwd=env.s) == document.encode()


@pytest.mark.parametrize("case", ["remove", "mixed", "renumber", "approved", "adopted", "original", "guidance", "owner", "incomplete", "stale", "unregistered"])
def test_amendment_drift_recovery(tmp_path, monkeypatch, case):
    from tests.test_specification_candidates import Scenario

    instruction = "Resolve eligible identifiers together in a single batch."
    batch = "Group qualifying IDs for resolution in one batch."
    submission = f"\n## Implementation Guidance\n{instruction}\n"
    extra = "Retain the original order of results."
    if case == "original":
        submission = f"\n## Requirements\nREQ-008: {extra}\n" + submission
    if case == "guidance":
        submission += extra + "\n"
    env, store, pending, binding, ref, first, approved = registered_amendment(tmp_path, monkeypatch, submission=submission, extra=case if case in ("approved", "adopted") else "")
    old = pending.adopted
    adopted = subprocess.check_output(["git", "show", old.commit + ":changes/7.md"], cwd=env.s).decode()
    batch_id = "REQ-007" if case == "mixed" else "REQ-002"
    drift = {
        "REQ-007": (instruction + " " if case in ("mixed", "renumber") else "") + "Attempt each batch once and enforce a page limit.",
        "REQ-009": "Limit calls per decision and reserve shared quota for other producers.",
        "REQ-010": "Add automated tests for the quota reservation.",
    }
    if case in ("original", "guidance", "adopted", "owner"):
        drift["REQ-008"] = extra if case == "guidance" else "Return results in input order."
    parent = approved.replace("\n\n## Acceptance Scenarios", "".join(f"\n{k}: {v}" for k, v in drift.items()) + "\n\n## Acceptance Scenarios")
    parent = parent.replace("\n\n## Non-goals", "".join(f"\n{k}: Check {v}" for k, v in drift.items()) + "\n\n## Non-goals")
    if case == "unregistered":
        git(env.s, "update-ref", ref, old.commit, first)
    head = Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", parent)
    assert git(env.s, "rev-parse", head + "^") == (old.commit if case == "unregistered" else first)
    writes = []
    calls = []
    sends = list(env.sends)
    commit = env.planning.graphql_query

    def write(query, variables, **kwargs):
        writes.append(variables["input"])
        return commit(query, variables, **kwargs)

    monkeypatch.setattr(env.planning, "graphql_query", write)
    monkeypatch.setattr(IssueImplementationService, "execute", lambda *args, **kwargs: pytest.fail("Unexpected implementation dispatch"))

    def answer(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        assert data["candidate_head"] == head and data["original_submitted_issues"] == env.prompts[0]["original_submitted_issues"]
        assert data["registered_amendment"] == {"binding_id": binding.binding_id, "publication_attempt": binding.publication_attempt, "issue": 7, "adoption_id": old.adoption_id, "adopted_commit": old.commit, "adopted_document": adopted, "initial_commit": first, "approved_document": approved}
        calls.append(data["operation"])
        if data["operation"] == "scope_review":
            assert data["parent"] == parent
            assert batch in data["proposed"]
            assert data["changed_requirement_ids"] == sorted(set(drift) | {batch_id})
            evidence = {
                batch_id: {"kind": "restore", "citation": "submitted:implementation-guidance:1", "reason": "Resolve all eligible IDs together without imposing producer policies."},
                "acceptance " + batch_id: {"kind": "verify", "citation": "submitted:implementation-guidance:1", "reason": "Two input IDs demonstrate the original grouping."},
            }
            for key in drift.keys() - {batch_id}:
                evidence[key] = {"kind": "remove_unsupported", "citation": "submitted:implementation-guidance:1", "reason": f"The submitted grouping does not require {drift[key]} Its check only enforces that extra policy."}
            assert data["changes"] == {key: item["kind"] for key, item in evidence.items()}
            if case == "incomplete":
                evidence.pop("REQ-010")
            if case == "stale":
                Scenario.edit_spec(SimpleNamespace(spec_root=env.s, spec_ref=ref), "changes/7.md", parent + "\n")
            return json.dumps({"digest": data["digest"], "evidence": evidence})
        response = {
            "status": "repair",
            "findings": ["Restore grouping and remove unsupported additions."],
            "documents": {},
            "choices": [],
            "source_evidence": [{"path": "README.md", "start_line": 1, "end_line": 1}],
            "amendment_scope": {"binding_id": binding.binding_id, "initial_commit": first, "candidate_head": head, "intent": "preserved"},
        }
        if data["operation"] == "repair":
            response.update(
                status="written",
                findings=[],
                documents={
                    "7": {
                        **CONTENT,
                        "requirements": [{"id": "REQ-001", "text": "Expose OUTCOME_7 with value 70 in outcomes.py."}, {"id": batch_id, "text": batch}],
                        "acceptance_scenarios": [{"requirement_ids": ["REQ-001"], "text": "Import outcomes and check OUTCOME_7 equals 70."}, {"requirement_ids": [batch_id], "text": "Resolve two eligible IDs together."}],
                    }
                },
            )
        return json.dumps(response)

    env.answer = answer

    async def assess():
        service = env.candidates(env.github, PAIR)
        if case == "owner":
            review = await service._refresh(env.engine, binding.binding_id)
            option = "Retain ordering — " + extra
            assert service.state.record(review.ticket, "choice", "Choose ordering", options=(option, "Permit arbitrary order"), family=review.work.family.receipt({}))
            assert await service.choose(env.engine, review.ticket, option, "authenticated-owner:ordering")
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        observation = next(row for row in env.engine.current_planning_pr_observations(PRODUCT, "specification") if row.binding_id == binding.binding_id)
        return await service.assess(env.engine, observation)

    result = asyncio.run(assess())
    assert env.planning.creations == 2 and binding.pr_number == 62
    assert env.sends == sends and store.work(PRODUCT, 7) == pending
    assert not env.engine.issue_stage_routing.pending(PRODUCT, "implementation")
    if case == "unregistered":
        assert calls == [] and writes == []
        assert result.status == "deferred" and "publication evidence" in result.detail
        assert git(env.s, "rev-parse", ref) == head
        return
    assert calls == (["review", "repair", "scope_review"] if case in ("remove", "mixed", "incomplete", "stale") else ["review", "repair"])
    if case in ("remove", "mixed"):
        assert result.status == "repaired", result.detail
        assert len(writes) == 1
        assert writes[0]["branch"] == {"repositoryNameWithOwner": SPEC, "branchName": binding.head_ref}
        assert writes[0]["expectedHeadOid"] == head and git(env.s, "rev-parse", ref + "^") == head
        assert [entry["path"] for entry in writes[0]["fileChanges"]["additions"]] == ["changes/7.md"]
        published = git(env.s, "show", ref + ":changes/7.md")
        assert f"{batch_id}: {batch}" in published and f"{batch_id}: Resolve two eligible IDs together." in published
        assert all(key not in published for key in drift.keys() - {batch_id})
        assert "page limit" not in published and "quota" not in published
    else:
        assert writes == []
        assert result.status == ("deferred" if case == "stale" else "decision_required")
        if case != "stale":
            service = env.candidates(env.github, PAIR)
            assert service.state.pending_repair(result.ticket) is None
            assert not asyncio.run(service.choose(env.engine, result.ticket, "Approve everything", "unoffered"))
            assert git(env.s, "rev-parse", ref) == head


class SpecificationDisplayBoundary:
    """Extend the real-Git family fixture with GitHub's whole-body Issue PATCH."""

    def __init__(self, env, monkeypatch):
        from auto_coder.util.gh_cache import GitHubClient

        self.env = env
        self.issue = env.github.issues[7]
        self.visibility = "public"
        self.patch_status = 200
        self.lose_response = False
        self.apply_write = True
        self.edit_during_visibility = False
        self.gets = 0
        self.writes = []
        client = GitHubClient("fixture-display-token")
        self.client = client
        for name in ("get_repository_visibility_strict", "patch_issue_body_once"):
            monkeypatch.setattr(env.github, name, getattr(client, name), raising=False)
        monkeypatch.setattr(env.github, "token", client.token, raising=False)
        monkeypatch.setattr("auto_coder.adopted_specification_mirror._object_checkout", lambda repository: env.s if repository == PAIR.specification else pytest.fail("Wrong specification checkout requested"))
        self.monkeypatch = monkeypatch

    def request(self, request):
        path = request.url.path
        if request.method == "PUT":
            return self.env.merge(request)
        assert request.headers["authorization"] == "Bearer fixture-display-token"
        assert request.headers["cache-control"] == "no-cache"
        if path in (f"/repos/{PRODUCT}", f"/repos/{SPEC}"):
            assert request.method == "GET"
            if path.endswith(SPEC):
                if self.edit_during_visibility:
                    self.issue["body"] += "\r\nOwner added text during the read."
                    self.issue["updated_at"] = "2026-11-04T09:00:00Z"
                    self.edit_during_visibility = False
                visibility = self.visibility
            else:
                visibility = "public"
            metadata = self.env.github.get_repository(path.removeprefix("/repos/"))
            return httpx.Response(200, json={**metadata, "visibility": visibility, "private": visibility != "public"})
        if request.method == "GET":
            number = int(path.removeprefix(f"/repos/{PRODUCT}/issues/"))
            self.gets += 1
            return httpx.Response(200, json=self.env.github.issues[number])
        assert request.method == "PATCH" and path == f"/repos/{PRODUCT}/issues/7"
        data = json.loads(request.content)
        assert set(data) == {"body"} and "if-match" not in request.headers
        self.writes.append(data["body"])
        if self.patch_status == 200 and self.apply_write:
            self.issue.update(body=data["body"], updated_at="2026-11-04T10:00:00Z")
        if self.lose_response:
            raise httpx.ReadError("Fixture lost the Issue PATCH response", request=request)
        return httpx.Response(self.patch_status, json=self.issue)

    async def reconcile(self):
        # The fixture installs the additional routes only during display
        # reconciliation. All other workflows keep the original family gateway.
        with ExitStack() as clients, self.monkeypatch.context() as scoped:
            scoped.setattr("auto_coder.util.gh_cache.get_caching_client", lambda **_: clients.enter_context(httpx.Client(transport=httpx.MockTransport(self.request))))
            scoped.setattr(self.env.github, "get_issue_dispatch_snapshot_strict", self.client.get_issue_dispatch_snapshot_strict)
            await self.env.engine._reconcile_adopted_specification_mirrors(PRODUCT)


def adopted_file(env, revision):
    return subprocess.check_output(["git", "show", f"{revision.commit}:{revision.path}"], cwd=env.s).decode("utf-8")


@pytest.mark.parametrize("external_initial", [False, True], ids=["controller", "external"])
def test_adopted_issue_display_amendment_and_stale_delivery(tmp_path, monkeypatch, external_initial):
    from auto_coder.adopted_specification_section import issue_author_text
    from auto_coder.objective_evidence import ObjectiveAnchorStore, extract_objective
    from auto_coder.parent_issue_reconciliation import parse_parent_declaration
    from auto_coder.requirement_contract import build_normative_issue_manifest
    from auto_coder.sibling_dependencies import parse_blocked_by_declaration
    from auto_coder.specification_adoption import SpecificationAdoptionService
    from auto_coder.specification_validation_lifecycle import specification_digest
    from auto_coder.util.gh_cache import parse_parent_issue_number

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    issue = env.github.issues[7]
    issue["body"] = issue["body"].replace("\n", "\r\n") + "\r\n\r\n## Context\r\nAuthor’s text with trailing spaces.  \r\n"
    original = issue["body"]
    draft = env.answer

    def answer_with_example_data(prompt):
        response = json.loads(draft(prompt))
        if response["documents"]:
            response["documents"]["7"]["implementation_guidance"] += "\n\nExample text only.\n\nParent-Issue: #900\nBlocked-By: #901"
        return json.dumps(response)

    env.answer = answer_with_example_data
    if external_initial:
        env.submit()

        async def integrate_externally():
            await env.engine._reconcile_registered_planning_prs(PRODUCT)
            (observation,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
            candidates = env.candidates(env.github, PAIR)
            assessed = await candidates.assess(env.engine, observation)
            assert assessed.status == "ready"
            adoption = SpecificationAdoptionService(candidates)
            assert (await adoption.authorize(env.engine, assessed.ticket)).status == "authorized"
            native = env.planning.get_pull_request_metadata_strict(SPEC, 61)
            response = env.merge(httpx.Request("PUT", f"https://api.github.com/repos/{SPEC}/pulls/61/merge", json={"sha": native["head"]["sha"], "merge_method": "squash"}))
            assert response.status_code == 200
            env.planning.pulls[61]["merged_by"] = {"login": "owner", "id": 97, "type": "User"}
            await env.engine._reconcile_registered_planning_prs(PRODUCT)
            await env.engine._advance_registered_specification_merges(PRODUCT)
            assert env.sends == [native["head"]["sha"]]

        asyncio.run(integrate_externally())
    else:
        adopt_standalone(env)
    store = WorkStateStore()
    before = store.work(PRODUCT, 7)
    first = before.adopted
    first_text = adopted_file(env, first)
    boundary = SpecificationDisplayBoundary(env, monkeypatch)
    anchor_store = ObjectiveAnchorStore(PRODUCT)
    original_anchor = anchor_store.require_confirmed_submission(7, original)

    async def run():
        await boundary.reconcile()
        displayed = issue["body"]
        assert displayed.startswith(original + "\n\n<!--")
        assert issue_author_text(displayed).encode() == original.encode()
        assert first_text in displayed
        assert f"https://github.com/{SPEC}/blob/{first.commit}/changes/7.md" in displayed
        assert f"https://github.com/{SPEC}/pull/61" in displayed
        assert specification_digest(issue["title"], original) == specification_digest(issue["title"], displayed)
        assert extract_objective(displayed) == extract_objective(original)
        original_parent = parse_parent_declaration(original)
        assert parse_parent_declaration(displayed) == original_parent
        assert parse_parent_issue_number(displayed) is None
        assert parse_blocked_by_declaration(displayed, original_parent.status, standalone=True) == parse_blocked_by_declaration(original, original_parent.status, standalone=True)
        assert not build_normative_issue_manifest(7, issue["title"], displayed).explicit_contract_present
        assert anchor_store.require_confirmed_submission(7, displayed) == original_anchor
        assert env.prompts[0]["original_submitted_issues"][0]["body"] == original
        await boundary.reconcile()
        assert boundary.writes == [displayed]
        assert store.pending_specification_mirrors(PRODUCT) == ()

        amended = first_text.replace("value 7", "value 70").replace("equals 7", "equals 70")
        receipt = env.workflow.amend(PRODUCT, 7, "display-amendment", first.commit, before.generation, "approved", amended)
        assert store.work(PRODUCT, 7).adopted == first
        await boundary.reconcile()
        assert boundary.writes == [displayed]
        answer = env.answer

        def review(prompt):
            data = json.loads(prompt.split("Exact candidate input:\n")[1])
            assert data["original_submitted_issues"][0]["body"] == original
            assert data["registered_amendment"]["binding_id"] == receipt.binding_id
            return answer(prompt)

        env.answer = review
        suffix = "\r\n\r\nOwner’s post-adoption note.  "
        issue["body"] += suffix
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        await env.engine._advance_registered_specification_merges(PRODUCT)
        newest = store.work(PRODUCT, 7).adopted
        assert newest.adoption_id == receipt.binding_id, store.specification(receipt.binding_id).reason
        intact = issue["body"]
        issue["body"] = intact.replace("## Adopted specification", "## Human edited specification")
        edited = issue["body"]
        await boundary.reconcile()
        assert issue["body"] == edited and boundary.writes == [displayed]
        assert store.pending_specification_mirrors(PRODUCT) == (7,)
        assert ManagedImplementationContracts(env.github).current(PRODUCT, 7).artifact.text == adopted_file(env, newest)
        issue["body"] = intact
        await boundary.reconcile()
        latest = issue["body"]
        assert issue_author_text(latest).encode() == (original + suffix).encode()
        assert latest.count("## Adopted specification (display only)") == 1
        assert first_text not in latest and adopted_file(env, newest) in latest
        assert f"/blob/{newest.commit}/changes/7.md" in latest
        assert ManagedImplementationContracts(env.github).current(PRODUCT, 7).artifact.text == adopted_file(env, newest)
        stale = SpecificationAdoptionService(env.candidates(env.github, PAIR), store).reconcile(first.adoption_id)
        assert stale.status == "adopted" and stale.revisions == (first,)
        await boundary.reconcile()
        assert issue["body"] == latest and boundary.writes == [displayed, latest]

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["private", "internal", "unknown", "denied", "edit", "lost", "lost_without_write", "draft", "unadopted", "rejected"])
def test_adopted_issue_display_is_independent_and_fail_closed(tmp_path, monkeypatch, failure):
    from auto_coder.specification_adoption import SpecificationAdoptionService

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    issue = env.github.issues[7]
    original = issue["body"]
    if failure in {"draft", "unadopted", "rejected"}:
        env.submit()
        store = WorkStateStore()
        plan = env.workflow.plans.by_root(PRODUCT, 7)
        operation = store.specification_for_attempt(PAIR, plan.group_attempt((7,)))
        if failure == "rejected":
            result = SpecificationAdoptionService(env.candidates(env.github, PAIR), store).withdraw(operation.binding.binding_id, "Rejected by owner", rejected=True)
            assert result.status == "rejected"
        pr = env.planning.pulls[61]
        if failure == "draft":
            pr["draft"] = True
        else:
            pr.update(state="closed", merged=True, merge_commit_sha=git(env.s, "rev-parse", pr["head"]["ref"]))
        asyncio.run(env.engine._reconcile_registered_planning_prs(PRODUCT))
        asyncio.run(env.engine._advance_registered_specification_merges(PRODUCT))
    else:
        adopt_standalone(env)
    store = WorkStateStore()
    boundary = SpecificationDisplayBoundary(env, monkeypatch)
    if failure in {"private", "internal", "unknown"}:
        boundary.visibility = failure
    boundary.patch_status = 403 if failure == "denied" else 200
    boundary.edit_during_visibility = failure == "edit"
    boundary.lose_response = failure.startswith("lost")
    boundary.apply_write = failure != "lost_without_write"

    asyncio.run(boundary.reconcile())
    assert len(boundary.writes) == int(failure in {"denied", "lost", "lost_without_write"})
    if failure in {"draft", "unadopted", "rejected"}:
        assert store.work(PRODUCT, 7).adopted is None
        assert issue["body"] == original and store.pending_specification_mirrors(PRODUCT) == ()
        assert boundary.gets == 0
        return

    adoption = store.work(PRODUCT, 7).adopted
    assert adoption is not None and store.pending_specification_mirrors(PRODUCT) == (7,)
    assert ManagedImplementationContracts(env.github).current(PRODUCT, 7).artifact.text == adopted_file(env, adoption)
    confirmed, sending = store.specification_mirror_receipts(PRODUCT, 7)
    assert confirmed is None and bool(sending) == failure.startswith("lost")
    if failure == "edit":
        assert issue["body"] == original + "\r\nOwner added text during the read."
    elif failure != "lost":
        assert issue["body"] == original

    if failure.startswith("lost"):
        asyncio.run(boundary.reconcile())
        assert len(boundary.writes) == 1
        assert store.pending_specification_mirrors(PRODUCT) == ((7,) if failure == "lost_without_write" else ())
    if failure == "denied":
        boundary.patch_status = 200
        asyncio.run(boundary.reconcile())
        assert len(boundary.writes) == 2 and issue["body"] == boundary.writes[1]
        assert store.pending_specification_mirrors(PRODUCT) == ()
