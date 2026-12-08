"""Drive a submitted product family through real Git specification PRs and implementation ownership."""

import base64
import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from auto_coder.automation_config import AutomationConfig, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli_commands_management import management_group
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity
from auto_coder.issue_implementation_service import IssueImplementationPorts, IssueImplementationRequest, IssueImplementationService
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
from tests.test_specification_candidates import DOCUMENT, OBJECTIVE, Planning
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
        return ControllerCredential("test-specification-controller", "personal", repository=SPEC)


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
        answer = {"status": "written", "documents": {}, "findings": [], "choices": [], "source_evidence": [{"path": "README.md", "excerpt": "Original contents"}]}
        if data["operation"] == "draft":
            answer["documents"] = {
                str(m["issue_number"]): DOCUMENT.replace(OBJECTIVE, m["objective"])
                .replace("Retry a cancelled job and preserve its original input.", f"Expose OUTCOME_{m['issue_number']} with value {m['issue_number']} in outcomes.py.")
                .replace("Cancel an admitted job and verify that its retry receives the initial input.", f"Import outcomes and check OUTCOME_{m['issue_number']} equals {m['issue_number']}.")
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

    def merge(self, request):
        assert request.method == "PUT" and request.url.path == f"/repos/{SPEC}/pulls/61/merge"
        pr = self.planning.get_pull_request_metadata_strict(SPEC, 61)
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        assert json.loads(request.content) == {"sha": head, "merge_method": "squash"}
        self.sends.append(head)
        result = git(self.s, "commit-tree", git(self.s, "rev-parse", head + "^{tree}"), "-p", base, data="Integrate reviewed family")
        git(self.s, "update-ref", "refs/heads/planned", result, base)
        self.planning.pulls[61].update(merged=True, state="closed", merge_commit_sha=result)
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
            return json.dumps({"requirements": [{"requirement_id": "REQ-001", "disposition": "verified", "observed_behavior": source, "anchors": [{"path": "outcomes.py", "start_line": line, "end_line": line, "quote": source}], "test_target": None}]})

        verifier = ProductVerificationService(product, contracts, env.p, reviewer=verify)
        proof = verifier.verify_no_change(contracts.current(PRODUCT, n), expected_commit=env.product_head)
        assert proof.status == "pass", proof.reason
        finalization = ProductFinalizationService(work, product, verifier)
        reserved = finalization.reserve(f"complete-{n}", proof.verification_id)
        assert finalization.reconcile(reserved.request_id, reserved.token).kind == "delivered"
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
