"""Verify actual P and S Git histories, exact CI identities and durable per-requirement results."""

import base64
import json
import subprocess
from types import SimpleNamespace

import pytest
from fastcore.xtras import dict2obj

from auto_coder.adversarial_validator import AdversarialValidationContext, AdversarialValidationResult, IssueRequirement, RequirementCoverageEntry, validation_input_identity
from auto_coder.specification_product_verification import ProductVerificationService
from tests.test_managed_implementation_contract import DOCUMENT, Scenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git

pytestmark = pytest.mark.usefixtures("_use_real_commands")
PRODUCT_FILE = "def retain(value, records):\n    records.append(value)\n    return value\n"
REQUIREMENTS = DOCUMENT.replace("Record the late requirement completely.", "Record every accepted input.")


class ProductGit:
    def __init__(self, scenario, planning):
        self.s = scenario
        self.planning = planning
        self.pr = planning.product_pr
        self.conclusion = "success"
        self.empty = False
        self.wrong_ci_identity = False
        self.fail_page = False
        self.protected = False
        self.native_reads = []
        self.request_changes = False

    def __getattr__(self, name):
        return getattr(self.planning, name)

    def api_for(self, repo, **kwargs):
        if repo == SPEC:
            return self.planning.api_for(repo, **kwargs)
        assert repo == PRODUCT and kwargs["extra_headers"] == {"Cache-Control": "no-cache"}
        return SimpleNamespace(
            repos=SimpleNamespace(
                get=lambda *_: {"full_name": PRODUCT, "id": PAIR.implementation.repository_id},
                get_branch=lambda *_: {"name": "main", "protected": self.protected, "protection": {"required_status_checks": {"contexts": ["mandatory-check"]}}},
                get_branch_rules=lambda *_, **kw: [],
                get_combined_status_for_ref=lambda owner, repo, sha, **kw: {"sha": sha, "total_count": 0, "statuses": []},
            ),
            git=SimpleNamespace(get_ref=self.ref, get_blob=self.blob),
            actions=SimpleNamespace(list_workflow_runs_for_repo=self.workflow),
            checks=SimpleNamespace(list_for_ref=lambda *_args, **kw: dict2obj({"total_count": 0, "check_runs": []})),
        )

    def ref(self, owner, repo, requested):
        assert f"{owner}/{repo}" == PRODUCT and requested == "heads/main"
        return {"ref": "refs/" + requested, "object": {"type": "commit", "sha": git(self.s.p, "rev-parse", "main")}}

    def blob(self, owner, name, oid):
        assert f"{owner}/{name}" == PRODUCT
        data = subprocess.run(["git", "cat-file", "blob", oid], cwd=self.s.p, capture_output=True, check=True).stdout
        return {"sha": oid, "encoding": "base64", "content": base64.encodebytes(data).decode()}

    def workflow(self, owner, repo, *, head_sha, page, per_page):
        assert f"{owner}/{repo}" == PRODUCT and page == 1 and per_page == 100
        self.native_reads.append(head_sha)
        rows = [] if self.empty else [{"id": 100, "workflow_id": 21, "run_attempt": 1, "path": ".github/workflows/product.yml", "name": "Product tests", "head_sha": "f" * 40 if self.wrong_ci_identity else head_sha, "status": "completed", "conclusion": self.conclusion}]
        return dict2obj({"workflow_runs": rows, "total_count": len(rows) + int(self.fail_page)})

    def get_pr_changed_files_strict(self, repo, number):
        assert (repo, number) == (PRODUCT, 31)
        base, head = self.pr["base"]["sha"], self.pr["head"]["sha"]
        rows = []
        for line in git(self.s.p, "diff", "--name-status", "--no-renames", base + "..." + head).splitlines():
            change, path = line.split("\t")
            rows.append({"filename": path, "status": {"A": "added", "M": "modified", "D": "removed"}[change], "sha": git(self.s.p, "rev-parse", (base if change == "D" else head) + ":" + path)})
        return rows

    def get_pull_request_metadata_strict(self, repo, number):
        assert (repo, number) == (PRODUCT, 31)
        return self.pr

    def get_check_runs_for_ref_strict(self, repo, sha):
        assert repo == PRODUCT
        return []

    def get_pr_reviews_strict(self, repo, number, *, require_complete):
        assert (repo, number, require_complete) == (PRODUCT, 31, True)
        return [{"state": "CHANGES_REQUESTED", "user": {"login": "reviewer"}}] if self.request_changes else []

    def get_pr_review_threads_strict(self, repo, number):
        assert (repo, number) == (PRODUCT, 31)
        return []


class ProductScenario(Scenario):
    def artifact(self, contents):
        return super().artifact(REQUIREMENTS if contents == DOCUMENT else contents)

    def __init__(self, path):
        super().__init__(path)
        self.github = ProductGit(self, self.github)
        (self.p / "product.py").write_text(PRODUCT_FILE)
        git(self.p, "add", "product.py")
        git(self.p, "commit", "-qm", "Implement retention and recording")
        self.target = git(self.p, "rev-parse", "main")
        self.responses = []

    def verifier(self):
        return ProductVerificationService(self.github, self.contracts(), self.p, path=self.path / "verification.db", reviewer=self.review)

    def review(self, role, prompt):
        data = json.loads(prompt.split("Exact verification input:\n")[1])
        assert role in {"pr", "strong_pr"}
        assert data["product"]["repository"] == PRODUCT and data["specification"]["specification_repository"] == SPEC
        assert [x["requirement_id"] for x in data["requirements"]] == ["REQ-001", "REQ-002"]
        assert data["product_files"]["product.py"] == PRODUCT_FILE
        return json.dumps(self.responses.pop(0))

    def evidence(self):
        return {
            "requirements": [
                {"requirement_id": "REQ-001", "disposition": "verified", "observed_behavior": "The function returns the accepted input unchanged.", "anchors": [{"path": "product.py", "start_line": 3, "end_line": 3, "quote": "    return value"}], "test_target": None},
                {"requirement_id": "REQ-002", "disposition": "verified", "observed_behavior": "Each accepted input is appended to the record.", "anchors": [{"path": "product.py", "start_line": 2, "end_line": 2, "quote": "    records.append(value)"}], "test_target": None},
            ]
        }

    def published(self, changes=None):
        self.publish(self.reserve_product())
        prior = self.product_sha
        git(self.p, "switch", "-qc", "product-17", self.target)
        for path, data in (changes or {}).items():
            target = self.p / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(data)
            git(self.p, "add", path)
        if changes:
            git(self.p, "commit", "-qm", "Modify implementation")
        head = git(self.p, "rev-parse", "HEAD")
        self.github.pr["head"]["sha"] = head
        self.github.pr["base"]["sha"] = prior
        self.github.pr.update(state="open", merged=False, changed_files=len(self.github.get_pr_changed_files_strict(PRODUCT, 31)))
        contract = self.contracts().resolve_pr(PRODUCT, 31, require_managed=True)
        self.github.pr["body"] = "See also neighboring #55 and other/product#17 for non-normative background.\nCloses #17\n" + contract.navigation()
        return contract

    def reviewed(self, contract):
        requirements = [IssueRequirement(f"#17/{item.requirement_id}", item.text) for item in contract.artifact.manifest.requirements]
        context = AdversarialValidationContext(
            repo_name=PRODUCT,
            pr_number=31,
            adopted_specification_id=contract.adoption.adoption_id,
            product_head_sha=self.github.pr["head"]["sha"],
            product_base_sha=self.github.pr["base"]["sha"],
            issue_requirements=requirements,
            validation_snapshot="accepted-review-input",
            requirement_manifest_identity="qualified-manifest",
        )
        result = AdversarialValidationResult(result="PASS", requirement_coverage=[RequirementCoverageEntry(r.requirement_id, "VERIFIED", "Product retention evidence: " + r.text) for r in requirements], review_input_context_identity=validation_input_identity(context))
        return context, result


def test_no_change_current_pass_uses_real_p_tree_check_and_immutable_s_artifact_after_restart(tmp_path, monkeypatch):
    env = ProductScenario(tmp_path)
    contract = env.contracts().current(PRODUCT, 17)
    original_spec = git(env.s, "rev-parse", "planned")
    env.responses = [env.evidence(), env.evidence()]
    monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("two-reviewers", True))
    outcome = env.verifier().verify_no_change(contract, expected_commit=env.target)
    assert outcome.status == "pass", outcome.reason
    assert [r.requirement_id for r in outcome.requirements] == ["REQ-001", "REQ-002"]
    assert all("Strong review:" in r.evidence and "product.py:" in r.evidence for r in outcome.requirements)
    assert not env.responses and set(env.github.native_reads) == {env.target}
    proof = env.verifier().current_pass(outcome.verification_id)
    assert proof.specification.commit == original_spec and proof.target.sha == env.target and proof.target.pr_number is None and proof.target.kind == "no_change"
    assert git(env.p, "rev-parse", "main") == env.target and git(env.s, "rev-parse", "planned") == original_spec
    env.github.conclusion = "failure"
    assert env.verifier().current_pass(outcome.verification_id) is None
    env.github.conclusion = "success"
    git(env.p, "commit", "--allow-empty", "-qm", "Independent product change")
    assert env.verifier().current_pass(outcome.verification_id) is None
    stale = env.verifier().verify_no_change(contract, expected_commit=env.target)
    assert stale.status == "pending" and "source commit" in stale.reason


@pytest.mark.parametrize("fault", ["missing", "untracked", "wrong-quote", "unavailable-ci", "missing-required", "partial-ci", "failed-check", "wrong-ci-head", "conflict", "failed"])
def test_no_change_cannot_pass_unverified_requirements_guarantee_conflicts_or_incomplete_ci(tmp_path, fault, monkeypatch):
    env = ProductScenario(tmp_path)
    monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("ordinary", False))
    response = env.evidence()
    first = response["requirements"][0]
    if fault == "missing":
        response["requirements"].pop()
    elif fault == "untracked":
        first["anchors"][0]["path"] = "changes/17.md"
    elif fault == "wrong-quote":
        first["anchors"][0]["quote"] = "    return a different input"
    elif fault == "unavailable-ci":
        env.github.empty = True
    elif fault == "partial-ci":
        env.github.fail_page = True
    elif fault == "failed-check":
        env.github.conclusion = "failure"
    elif fault == "wrong-ci-head":
        env.github.wrong_ci_identity = True
    elif fault == "missing-required":
        env.github.protected = True
    else:
        first.update(disposition=fault, observed_behavior="Existing product guarantee returns the accepted value and no replacement was approved.")
    env.responses = [response]
    outcome = env.verifier().verify_no_change(env.contracts().current(PRODUCT, 17))
    assert outcome.status == (fault if fault in {"conflict", "failed"} else "pending"), outcome
    assert env.verifier().current_pass(outcome.verification_id) is None
    assert env.verifier().verification(outcome.verification_id) == outcome
    assert [r.requirement_id for r in outcome.requirements] == ["REQ-001", "REQ-002"]
    if fault == "conflict":
        assert "REQ-001" in outcome.reason and "product.py" in outcome.requirements[0].evidence


def test_registered_pr_pass_is_bound_to_real_diff_and_current_ordinary_and_independent_gates(tmp_path, monkeypatch):
    env = ProductScenario(tmp_path)
    contract = env.published({"README.md": "Lasting product documentation.\n"})
    ctx, result = env.reviewed(contract)
    accepted = env.verifier().record_pr(contract, 31, ctx, result)
    assert accepted.status == "pass", accepted.reason
    assert env.verifier().ordinary_verdict(contract, 31, ctx.product_head_sha, ctx.product_base_sha) == "PASS"
    assert env.verifier().ordinary_verification_id(contract, 31, ctx.product_head_sha, ctx.product_base_sha) == accepted.verification_id
    monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", lambda *_: None)
    proof = env.verifier().current_pass(accepted.verification_id)
    assert proof.target.binding_id == contract.binding.binding_id and proof.target.sha == ctx.product_head_sha
    env.github.request_changes = True
    assert env.verifier().current_pass(accepted.verification_id) is None
    env.github.request_changes = False
    monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", lambda *_: SimpleNamespace(head_sha=ctx.product_head_sha, base_sha=ctx.product_base_sha, contract=None, policy=None, gate=SimpleNamespace(authorize_merge=lambda *_, **kw: False)))
    assert env.verifier().current_pass(accepted.verification_id) is None
    env.github.pr["head"]["sha"] = env.target
    assert env.verifier().ordinary_verdict(contract, 31, ctx.product_head_sha, ctx.product_base_sha) is None
    assert env.verifier().record_pr(contract, 31, ctx, result).status == "pending"
    env.github.pr["head"]["sha"] = ctx.product_head_sha
    result.requirement_coverage.pop()
    incomplete = env.verifier().record_pr(contract, 31, ctx, result)
    assert incomplete.status == "pending" and incomplete.requirements[-1].disposition == "pending"
    assert env.verifier().current_pass(accepted.verification_id) is None


@pytest.mark.parametrize("verdict", ["NEEDS_FIX", "NEEDS_TESTS", "BLOCKED", "INCONCLUSIVE"])
def test_managed_nonpass_review_resumes_only_for_its_verified_revision(tmp_path, verdict):
    env = ProductScenario(tmp_path)
    contract = env.published({"README.md": "Lasting product documentation.\n"})
    context, result = env.reviewed(contract)
    result.result = verdict
    env.verifier().record_pr(contract, 31, context, result)
    restarted = env.verifier()
    assert restarted.ordinary_verdict(contract, 31, context.product_head_sha, context.product_base_sha) == verdict
    assert restarted.ordinary_verification_id(contract, 31, context.product_head_sha, context.product_base_sha) is None
    env.github.pr["base"]["sha"] = "f" * 40
    assert restarted.ordinary_verdict(contract, 31, context.product_head_sha, "f" * 40) is None


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        pytest.param(REQUIREMENTS.replace("\n", "\r\n"), "failed", id="crlf-copy"),
        pytest.param("Archived change:\r" + REQUIREMENTS.replace("\n", "\r") + "End of archive.\r", "failed", id="wrapped-cr-copy"),
        pytest.param("# Product behavior\r\n\r\nRecord every accepted input.\r\n", "pass", id="lasting-crlf-documentation"),
    ],
)
def test_product_documentation_distinguishes_full_specification_across_line_endings(tmp_path, contents, expected):
    env = ProductScenario(tmp_path)
    git(env.p, "config", "core.autocrlf", "false")
    path = "docs/change-notes.md"
    contract = env.published({path: contents})
    product_blob = git(env.p, "rev-parse", "HEAD:" + path)
    assert product_blob != git(env.s, "rev-parse", env.commit + ":" + contract.adoption.path)
    assert base64.b64decode(env.github.blob(*PRODUCT.split("/"), product_blob)["content"]) == contents.encode()
    ctx, result = env.reviewed(contract)
    outcome = env.verifier().record_pr(contract, 31, ctx, result)
    assert outcome.status == expected, outcome.reason
    if expected == "failed":
        assert "embeds the temporary specification in " + path in outcome.reason
        assert env.verifier().current_pass(outcome.verification_id) is None


@pytest.mark.parametrize("fault", ["wrong-navigation", "closes-neighbor", "closes-foreign", "product-contract", "contract-copy", "embedded-contract", "partial-diff", "unbound-result", "changed-adoption"])
def test_wrong_product_integration_shape_missing_or_stale_evidence_cannot_pass(tmp_path, fault):
    env = ProductScenario(tmp_path)
    changes = {}
    if fault in {"product-contract", "contract-copy", "embedded-contract"}:
        path = {"product-contract": "changes/17.md", "contract-copy": "copied.dat", "embedded-contract": "src/export.py"}[fault]
        changes[path] = REQUIREMENTS if fault != "embedded-contract" else "Copied from planning:\n" + REQUIREMENTS + "\n"
    contract = env.published(changes)
    ctx, result = env.reviewed(contract)
    if fault == "wrong-navigation":
        env.github.pr["body"] = f"https://github.com/{SPEC}/blob/{env.commit}/changes/18.md"
    elif fault in {"closes-neighbor", "closes-foreign"}:
        env.github.pr["body"] += "\nFixes " + ("#19" if fault == "closes-neighbor" else "other/product#17")
    elif fault == "partial-diff":
        env.github.pr["changed_files"] += 1
    elif fault == "unbound-result":
        result.review_input_context_identity = "old-review"
    elif fault == "changed-adoption":
        env.artifact(REQUIREMENTS.replace("Record every accepted input.", "Verify each accepted input."))
        env.adopt("next", 71)
    outcome = env.verifier().record_pr(contract, 31, ctx, result)
    assert outcome.status in {"pending", "failed"} and outcome.reason
    assert env.verifier().current_pass(outcome.verification_id) is None


def test_hosted_followup_requires_current_native_job(tmp_path, monkeypatch):
    from dataclasses import replace

    from auto_coder.hosted_issue_gate import HostedJob
    from auto_coder.local_job_handoff import LocalJobKind, LocalJobOffer, LocalJobStore
    from auto_coder.specification_product_merge import ProductMergePolicy
    from auto_coder.specification_work_state import WorkConflict

    monkeypatch.setattr("auto_coder.local_job_handoff.default_local_job_db_path", lambda: tmp_path / "jobs.db")
    monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", lambda *_: None)
    env = ProductScenario(tmp_path)
    path = ".github/workflows/product.yml"
    name = "Hosted native tests"
    offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, PRODUCT, 17, "retry", "hosted", "implement", cloud_predecessor="f" * 64, cloud_hosted_check=path + "::" + name)
    original = env.ledger.reserve

    def reserve(**kwargs):
        kwargs["publication_attempt"] = offer.job_id
        return original(**kwargs)

    monkeypatch.setattr(env.ledger, "reserve", reserve)
    contract = env.published({"README.md": "Lasting product documentation.\n"})
    ctx, result = env.reviewed(contract)
    head = ctx.product_head_sha
    store = LocalJobStore()
    with store._operation_connection() as db:
        store._insert(db, offer, "original")
        db.execute("UPDATE local_jobs SET state='settled',execution_incarnation='exec',work_branch='product-17',adopted_specification_id=?", (contract.adoption.adoption_id,))
        for key, value in (("commit", head), ("push", head), ("association", "31")):
            db.execute("INSERT INTO local_job_effects VALUES(?,?,?,?,?,?)", (offer.job_id, "exec", key, "completed", value, 1))
    from auto_coder.hosted_issue_gate import review_selector

    assert review_selector(contract, PRODUCT, 31, head) == path + "::" + name
    assert review_selector(contract, PRODUCT, 32, head) == ""
    assert review_selector(contract, PRODUCT, 31, "a" * 40) == ""
    job = HostedJob(PRODUCT, 31, head, "21", path, "100", 1, 42, name, head, 22)
    from auto_coder.util.gh_cache import PullRequestMergeRoutes

    env.github.get_pr_merge_routes_strict = lambda *_: PullRequestMergeRoutes(PRODUCT, 31, head, ((PRODUCT, 17),), False, False)
    env.github.pr.update(title="Deliver product work", commits=1)
    env.github.get_pr_commit_messages_strict = lambda *_: ("Implement retention",)
    env.github.protected = True
    required = {"name": "mandatory-check", "head_sha": head, "status": "completed", "conclusion": "success"}
    env.github.get_check_runs_for_ref_strict = lambda *_: [required]
    policy = ProductMergePolicy(env.verifier())
    for jobs in ((), (replace(job, name="unrelated"),), (replace(job, checkout="a" * 40),), (replace(job, pr=32),), (replace(job, head="a" * 40),)):
        result.hosted_jobs = jobs
        pending = env.verifier().record_pr(contract, 31, ctx, result)
        assert pending.status == "pending" and "Hosted verification pending" in pending.reason, pending
        with pytest.raises(WorkConflict, match="No complete current"):
            policy.capture_approval(PRODUCT, 31, head)
    result.hosted_jobs = (job,)
    accepted = env.verifier().record_pr(contract, 31, ctx, result)
    assert accepted.status == "pass", accepted.reason
    check = {"id": 22, "head_sha": head, "status": "completed", "conclusion": "success", "app": {"id": 15368}, "name": name, "details_url": f"https://github.com/{PRODUCT}/actions/runs/100/job/42"}
    for rows in ([], [dict(check, id=77)], [dict(check, conclusion="failure")], [dict(check, details_url=check["details_url"] + "1")], [dict(check, app={"id": 123})]):
        env.github.get_check_runs_for_ref_strict = lambda *_: [required, *rows]
        assert env.verifier().current_pass(accepted.verification_id) is None
        with pytest.raises(WorkConflict, match="No complete current"):
            policy.capture_approval(PRODUCT, 31, head)
    env.github.get_check_runs_for_ref_strict = lambda *_: [required, check]
    assert env.verifier().current_pass(accepted.verification_id).target.sha == head
    assert policy.capture_approval(PRODUCT, 31, head) == "implementation:" + contract.binding.binding_id
    for stale in (replace(job, run="99"), replace(job, attempt=2)):
        result.hosted_jobs = (stale,)
        late = env.verifier().record_pr(contract, 31, ctx, result)
        assert env.verifier().current_pass(late.verification_id) is None
