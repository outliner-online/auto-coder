"""Produce durable implementation verification for one adopted specification and one product revision."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path

from .adversarial_validator import AdversarialValidationContext, AdversarialValidationResult, validation_input_identity
from .automation_config import AutomationConfig
from .hosted_issue_gate import HostedJob, obligation, require_current, select_job
from .managed_implementation_contract import ManagedImplementationContract, ManagedImplementationContracts
from .security_utils import redact_string
from .specification_finalization import ProductVerification
from .specification_product_evidence import ProductRevision, ProductShapeError, check_product_ci, check_product_diff, check_product_navigation, check_product_pr_gates, product_branch, product_pr
from .specification_product_review import RequirementEvidence, model_review, product_snapshot, review_no_change, reviewer_policy
from .specification_work_state import FinalTarget
from .util.gh_cache import GitHubClient


@dataclass(frozen=True)
class VerificationOutcome:
    status: str
    reason: str = ""
    requirements: tuple[RequirementEvidence, ...] = ()
    verification_id: str = ""


def _unverified(contract: ManagedImplementationContract, reason: str) -> tuple[RequirementEvidence, ...]:
    return tuple(RequirementEvidence(r.requirement_id, r.text, "pending", reason, "") for r in contract.artifact.manifest.requirements)


def _status(rows: tuple[RequirementEvidence, ...]) -> VerificationOutcome:
    if not rows:
        return VerificationOutcome("pending", "Every adopted requirement needs concrete product evidence")
    for disposition, status in (("conflict", "conflict"), ("failed", "failed"), ("pending", "pending")):
        problems = [r.requirement_id + ": " + r.observed_behavior for r in rows if r.disposition == disposition]
        if problems:
            return VerificationOutcome(status, "\n".join(problems), rows)
    if any(r.disposition not in {"verified", "irrelevant"} or not r.observed_behavior or not r.evidence for r in rows):
        return VerificationOutcome("pending", "Unverified product requirement evidence", rows)
    return VerificationOutcome("pass", requirements=rows)


def _check_review_inputs(contract: ManagedImplementationContract, target: ProductRevision, context: AdversarialValidationContext, result: AdversarialValidationResult) -> None:
    qualified = {f"#{target.issue_number}/{item.requirement_id}": item for item in contract.artifact.manifest.requirements}
    if (context.adopted_specification_id, context.repo_name, context.pr_number, context.product_head_sha, context.product_base_sha) != (contract.adoption.adoption_id, target.repository, target.pr_number, target.sha, target.base_sha):
        raise ValueError("Ordinary review is not scoped to the current product and adopted revision")
    if not context.validation_snapshot or not context.requirement_manifest_identity or result.review_input_context_identity != validation_input_identity(context):
        raise ValueError("Ordinary result does not belong to the supplied managed review inputs")
    if [(r.requirement_id, r.text) for r in context.issue_requirements] != [(rid, item.text) for rid, item in qualified.items()]:
        raise ValueError("Ordinary reviewer did not receive the complete adopted normative manifest")


def _ordinary(contract: ManagedImplementationContract, target: ProductRevision, context: AdversarialValidationContext, result: AdversarialValidationResult) -> VerificationOutcome:
    qualified = {f"#{target.issue_number}/{item.requirement_id}": item for item in contract.artifact.manifest.requirements}
    rows: list[RequirementEvidence] = []
    coverage = {row.requirement_id: row for row in result.requirement_coverage}
    if len(coverage) != len(result.requirement_coverage) or set(coverage) - set(qualified):
        raise ValueError("Ordinary verification contains duplicate or unbound requirements")
    for rid, item in qualified.items():
        covered = coverage.get(rid)
        evidence = covered.evidence.strip() if covered else ""
        disposition = {"VERIFIED": "verified", "IRRELEVANT": "irrelevant", "VIOLATED": "failed"}.get(covered.status if covered and evidence else "", "pending")
        observations = [x for x in result.requirement_observations if x.requirement_id == rid and x.evidence and x.observed_head_sha == target.sha and x.observed_base_sha == target.base_sha and x.requirement_manifest_identity == context.requirement_manifest_identity]
        behavior = "\n".join(x.scope_description or x.scope for x in observations if x.scope_description or x.scope) or evidence or "No observed behavior was supplied"
        sources = "\n".join([evidence, *(f"{x.evidence_source}: {x.evidence}" for x in observations)]).strip()
        rows.append(RequirementEvidence(item.requirement_id, item.text, disposition, behavior, sources))
    retained = tuple(rows)
    if result.diagnostic_category == "specification_conflict" or result.specification_gaps:
        reason = "\n".join(" ".join((gap.question, gap.observed_case, gap.why_existing_issue_is_insufficient)).strip() for gap in result.specification_gaps)
        return VerificationOutcome("conflict", reason or result.summary or "Unresolved specification conflict", retained)
    if not result.is_pass:
        return VerificationOutcome("failed" if result.result in {"NEEDS_FIX", "NEEDS_TESTS"} else "pending", result.summary or result.result, retained)
    if context.evidence_retrieval_error or context.unresolvable_file_count:
        return VerificationOutcome("pending", "Ordinary product evidence is incomplete", retained)
    return _status(retained)


class ProductVerificationService:
    def __init__(self, github: GitHubClient, contracts: ManagedImplementationContracts, product_checkout: Path | None = None, *, path: Path | None = None, reviewer: Callable[[str, str], str] = model_review, config: AutomationConfig | None = None) -> None:
        self.github = github
        self.contracts = contracts
        self.product_checkout = product_checkout
        self.path = path or Path.home() / ".auto-coder" / "product_verification.sqlite3"
        self.reviewer = reviewer
        self.config = config or AutomationConfig()

    def _db(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS product_verifications (
            seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, repo TEXT NOT NULL, issue INTEGER NOT NULL,
            subject TEXT NOT NULL, adoption TEXT NOT NULL, artifact TEXT NOT NULL, target TEXT NOT NULL,
            policy TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL, evidence TEXT NOT NULL)""")
        db.execute("CREATE TABLE IF NOT EXISTS product_review_verdicts(verification_id TEXT PRIMARY KEY, verdict TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS product_verification_subject ON product_verifications(repo,issue,subject,seq)")
        db.execute("CREATE TABLE IF NOT EXISTS hosted_product_jobs(verification TEXT PRIMARY KEY, scope TEXT NOT NULL, proof TEXT NOT NULL)")
        return db

    @staticmethod
    def _subject(target: ProductRevision) -> str:
        return "no_change" if target.pr_number is None else f"pr:{target.pr_number}"

    def _begin(self, contract: ManagedImplementationContract, target: ProductRevision, policy: str) -> str:
        identity = uuid.uuid4().hex
        with closing(self._db()) as db, db:
            db.execute(
                "INSERT INTO product_verifications(id,repo,issue,subject,adoption,artifact,target,policy,status,reason,evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (identity, target.repository, target.issue_number, self._subject(target), contract.adoption.adoption_id, json.dumps(asdict(contract.artifact.reference), sort_keys=True), json.dumps(asdict(target), sort_keys=True), policy, "pending", "Awaiting complete verification", "[]"),
            )
        return identity

    def _save(self, identity: str, outcome: VerificationOutcome, *, verdict: str | None = None) -> VerificationOutcome:
        with closing(self._db()) as db, db:
            db.execute("UPDATE product_verifications SET status=?,reason=?,evidence=? WHERE id=?", (outcome.status, outcome.reason, json.dumps([asdict(r) for r in outcome.requirements]), identity))
            if verdict is not None:
                db.execute("INSERT INTO product_review_verdicts VALUES(?,?)", (identity, verdict))
        return VerificationOutcome(outcome.status, outcome.reason, outcome.requirements, identity)

    def _latest(self, target: ProductRevision) -> sqlite3.Row | None:
        with closing(self._db()) as db:
            return db.execute("SELECT * FROM product_verifications WHERE repo=? AND issue=? AND subject=? ORDER BY seq DESC LIMIT 1", (target.repository, target.issue_number, self._subject(target))).fetchone()

    @staticmethod
    def _same(a: ManagedImplementationContract, b: ManagedImplementationContract | None) -> bool:
        return b is not None and a.adoption == b.adoption and a.artifact == b.artifact and (a.binding.binding_id if a.binding else None) == (b.binding.binding_id if b.binding else None)

    def _hosted(self, identity: str, contract: ManagedImplementationContract, target: ProductRevision) -> HostedJob | None:
        scope = obligation(contract, target)
        if not scope:
            return None
        with closing(self._db()) as db:
            proof = db.execute("SELECT proof FROM hosted_product_jobs WHERE verification=? AND scope=?", (identity, json.dumps(scope))).fetchone()
        if not proof:
            raise ValueError("Missing exact hosted product proof")
        return select_job((HostedJob(**json.loads(proof[0])),), target, scope[-1])

    def _retained_job(self, target: ProductRevision, pr: dict, selector: str) -> HostedJob:
        from .ci_review_evidence import collect_ci_review_evidence
        from .github_ci_observer import ci_read_phase, has_ci_read_phase, is_current_ci_observation
        from .util.github_action import _check_github_actions_status

        assert target.pr_number is not None
        with nullcontext() if has_ci_read_phase() else ci_read_phase("retained-hosted-verification"):
            status = _check_github_actions_status(target.repository, pr, self.config, self.github)
            snapshot = status.observation
            if not status.success or snapshot is None:
                raise ValueError(f"Hosted verification pending for {selector}")
            jobs: list[HostedJob] = []
            evidence = collect_ci_review_evidence(self.github, snapshot, target.repository, target.pr_number, target.sha, hosted_jobs=jobs, hosted_selector=selector, hosted_only=True, merge_sha=pr.get("merge_commit_sha"))
            if not jobs and any(item.log_source == "over_budget" for run in evidence.runs for item in run.jobs if f"{run.workflow_path}::{item.name}" == selector):
                raise ValueError(f"Hosted verification pending for {selector}: archive or complete job log exceeds resource limit")
            job = select_job(tuple(jobs), target, selector)
            require_current(job, list(snapshot.facts), self.github.get_check_runs_for_ref_strict(target.repository, target.sha))
            if not is_current_ci_observation(snapshot):
                raise ValueError("Hosted verification observation superseded")
            return job

    def record_pr(self, contract: ManagedImplementationContract, pr_number: int, context: AdversarialValidationContext, result: AdversarialValidationResult, *, resuming_deferred: bool = False) -> VerificationOutcome:
        identity = ""
        verdict = None
        outcome = VerificationOutcome("pending")
        try:
            repo = contract.adoption.pair.implementation.canonical_name
            if not self._same(contract, self.contracts.resolve_pr(repo, pr_number, require_managed=True)):
                raise ValueError("Adopted specification or registered product PR changed before review retention")
            target, pr = product_pr(self.github, contract, pr_number)
            # A late result for H1 cannot invalidate the records for H2.
            _check_review_inputs(contract, target, context, result)
            identity = self._begin(contract, target, reviewer_policy()[0])
            outcome = _ordinary(contract, target, context, result)
            check_product_navigation(contract, pr)
            check_product_diff(self.github, contract, target, pr)
            if outcome.status == "pass" and (scope := obligation(contract, target)):
                selector = scope[-1]
                if resuming_deferred and result.result == "PASS" and not any(f"{j.path}::{j.name}" == selector for j in result.hosted_jobs):
                    job = self._retained_job(target, dict(pr), selector)
                    if obligation(contract, target) != scope:
                        raise ValueError("Hosted publication changed during verification")
                else:
                    job = select_job(result.hosted_jobs, target, selector)
                with closing(self._db()) as db, db:
                    db.execute("INSERT INTO hosted_product_jobs VALUES(?,?,?)", (identity, json.dumps(scope), json.dumps(asdict(job))))
            if product_pr(self.github, contract, pr_number)[0] != target or not self._same(contract, self.contracts.resolve_pr(repo, pr_number, require_managed=True)):
                raise ValueError("Adoption or product revision moved while reading the implementation diff")
            if result.result in {"NEEDS_FIX", "NEEDS_TESTS", "BLOCKED", "INCONCLUSIVE"}:
                verdict = result.result
        except Exception as exc:
            reason = redact_string(str(exc))
            outcome = VerificationOutcome("failed" if isinstance(exc, ProductShapeError) else "pending", reason, outcome.requirements or _unverified(contract, reason))
        return self._save(identity, outcome, verdict=verdict) if identity else outcome

    def _current_review(self, contract: ManagedImplementationContract, pr_number: int, head_sha: str, base_sha: str) -> sqlite3.Row | None:
        try:
            current = self.contracts.resolve_pr(contract.adoption.pair.implementation.canonical_name, pr_number, require_managed=True)
            if not self._same(contract, current):
                return None
            target, pr = product_pr(self.github, contract, pr_number)
            check_product_navigation(contract, pr)
            if (target.sha, target.base_sha) != (head_sha, base_sha):
                return None
            row = self._latest(target)
            if not row or not self._matches_inputs(row, contract, target):
                return None
            if row["status"] == "pass":
                # A ref reset can match the cached review after a newer publication.
                self._hosted(row["id"], contract, target)
            return row
        except Exception:
            return None

    def ordinary_verification_id(self, contract: ManagedImplementationContract, pr_number: int, head_sha: str, base_sha: str) -> str | None:
        row = self._current_review(contract, pr_number, head_sha, base_sha)
        return str(row["id"]) if row and row["status"] == "pass" else None

    def ordinary_verdict(self, contract: ManagedImplementationContract, pr_number: int, head_sha: str, base_sha: str) -> str | None:
        row = self._current_review(contract, pr_number, head_sha, base_sha)
        if not row:
            return None
        if row["status"] == "pass":
            return "PASS"
        with closing(self._db()) as db:
            result = db.execute("SELECT verdict FROM product_review_verdicts WHERE verification_id=?", (row["id"],)).fetchone()
        return str(result["verdict"]) if result else None

    def verify_no_change(self, contract: ManagedImplementationContract, *, expected_commit: str | None = None) -> VerificationOutcome:
        identity = ""
        outcome = VerificationOutcome("pending")
        try:
            repo, n = contract.adoption.pair.implementation.canonical_name, contract.adoption.issue_number
            current = self.contracts.current(repo, n, expected_adoption_id=contract.adoption.adoption_id)
            if current.adoption != contract.adoption or current.artifact != contract.artifact:
                raise ValueError("No-change verification requires the current complete adopted specification")
            target = product_branch(self.github, contract)
            if expected_commit is not None and target.sha != expected_commit:
                raise ValueError("The product target does not match the implementation attempt's verified source commit")
            policy, strong = reviewer_policy()
            identity = self._begin(contract, target, policy)
            check_product_ci(self.github, target)
            with product_snapshot(self.product_checkout, target) as checkout:
                ordinary = review_no_change(contract, target, checkout, "pr", self.reviewer, self.config)
                outcome = _status(ordinary)
                if strong and outcome.status == "pass":
                    additional = review_no_change(contract, target, checkout, "strong_pr", self.reviewer, self.config)
                    outcome = _status(tuple(RequirementEvidence(a.requirement_id, a.requirement_text, b.disposition, a.observed_behavior + "\nStrong review: " + b.observed_behavior, a.evidence + "\nStrong review: " + b.evidence) for a, b in zip(ordinary, additional, strict=True)))
            if outcome.status == "pass":
                check_product_ci(self.github, target)
                latest = self.contracts.current(repo, n, expected_adoption_id=contract.adoption.adoption_id)
                if latest.adoption != contract.adoption or latest.artifact != contract.artifact or product_branch(self.github, contract) != target or reviewer_policy()[0] != policy:
                    raise ValueError("No-change target, contract or configured reviewer changed during verification")
        except Exception as exc:
            reason = redact_string(str(exc))
            outcome = VerificationOutcome("pending", reason, outcome.requirements or _unverified(contract, reason))
        return self._save(identity, outcome) if identity else outcome

    @staticmethod
    def _matches_inputs(row: sqlite3.Row, contract: ManagedImplementationContract, target: ProductRevision) -> bool:
        return row["adoption"] == contract.adoption.adoption_id and json.loads(row["artifact"]) == asdict(contract.artifact.reference) and json.loads(row["target"]) == asdict(target) and row["policy"] == reviewer_policy()[0]

    @classmethod
    def _matches(cls, row: sqlite3.Row, contract: ManagedImplementationContract, target: ProductRevision) -> bool:
        return row["status"] == "pass" and cls._matches_inputs(row, contract, target)

    def verification(self, verification_id: str) -> VerificationOutcome | None:
        """Read the retained disposition and evidence, including historical failures and superseded passes."""
        with closing(self._db()) as db:
            row = db.execute("SELECT status,reason,evidence FROM product_verifications WHERE id=?", (verification_id,)).fetchone()
        if row is None:
            return None
        return VerificationOutcome(row["status"], row["reason"], tuple(RequirementEvidence(**item) for item in json.loads(row["evidence"])), verification_id)

    def historical_no_change(self, verification_id: str, repository: str, issue: int, adoption: str, source: str) -> bool:
        """Authenticate the old local job's evidence before resuming its missing ordered handoff."""
        with closing(self._db()) as db:
            row = db.execute("SELECT * FROM product_verifications WHERE id=? AND status='pass' AND subject='no_change'", (verification_id,)).fetchone()
        if not row or (row["repo"].casefold(), row["issue"], row["adoption"]) != (repository.casefold(), issue, adoption):
            return False
        target = ProductRevision(**json.loads(row["target"]))
        return (target.repository.casefold(), target.issue_number, target.sha, target.base_sha, target.pr_number) == (repository.casefold(), issue, source, source, None)

    @staticmethod
    def _gate_digest(evidence: list[object]) -> str:
        return hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()

    def retained_pr_gates(self, verification_id: str, contract: ManagedImplementationContract, target: ProductRevision, pr: dict) -> str:
        """Reconcile the last actual pass and its gates on an independently proven merged H/B."""
        latest = self._latest(target)
        if not latest or latest["id"] != verification_id or not self._matches(latest, contract, target):
            raise ValueError("The exact retained approval is missing or was superseded")
        check_product_navigation(contract, pr)
        evidence: list[object] = []
        check_product_pr_gates(self.github, target, pr, evidence=evidence)
        check_product_ci(self.github, target, evidence=evidence, hosted=self._hosted(verification_id, contract, target))
        return self._gate_digest(evidence)

    def current_pass(self, verification_id: str) -> ProductVerification | None:
        """Resolve the verifier-issued ID again; independently enforced completion gates stay current."""
        try:
            with closing(self._db()) as db:
                row = db.execute("SELECT * FROM product_verifications WHERE id=?", (verification_id,)).fetchone()
            if not row or row["status"] != "pass":
                return None
            target = ProductRevision(**json.loads(row["target"]))
            evidence: list[object] = []
            if target.pr_number is None:
                contract = self.contracts.current(target.repository, target.issue_number, expected_adoption_id=row["adoption"])
                if product_branch(self.github, contract) != target:
                    return None
            else:
                resolved = self.contracts.resolve_pr(target.repository, target.pr_number, require_managed=True)
                if not resolved:
                    return None
                contract = resolved
                live, pr = product_pr(self.github, contract, target.pr_number)
                if live != target:
                    return None
                check_product_navigation(contract, pr)
                check_product_pr_gates(self.github, target, pr, evidence=evidence)
            if not self._matches(row, contract, target):
                return None
            rows = tuple(RequirementEvidence(**item) for item in json.loads(row["evidence"]))
            if [(r.requirement_id, r.requirement_text) for r in rows] != [(r.requirement_id, r.text) for r in contract.artifact.manifest.requirements] or _status(rows).status != "pass":
                return None
            check_product_ci(self.github, target, evidence=evidence, hosted=self._hosted(verification_id, contract, target))
            refreshed: ManagedImplementationContract | None
            if target.pr_number is None:
                if product_branch(self.github, contract) != target:
                    return None
                refreshed = self.contracts.current(target.repository, target.issue_number, expected_adoption_id=row["adoption"])
            else:
                refreshed = self.contracts.resolve_pr(target.repository, target.pr_number, require_managed=True)
                if not refreshed or product_pr(self.github, refreshed, target.pr_number)[0] != target:
                    return None
            latest = self._latest(target)
            if not self._same(contract, refreshed) or not latest or latest["id"] != verification_id:
                return None
            kind = "no_change" if target.pr_number is None else "pr"
            final = FinalTarget(kind, target.repository, target.branch, target.sha, target.pr_number, target.binding_id, verification_id)
            return ProductVerification(target.issue_number, contract.adoption.adoption_id, contract.artifact.reference, final, target.base_sha, self._gate_digest(evidence))
        except Exception:
            return None


def product_verifier(github: GitHubClient, product_checkout: Path | None = None, specification_checkout: Path | None = None, *, config: AutomationConfig | None = None) -> ProductVerificationService:
    """Compose the live verifier; the default source reads exact S objects through the installation."""
    from .specification_artifact import read_specification_artifact

    contracts = ManagedImplementationContracts(github)
    if specification_checkout is not None:

        def local_artifact(adopted):
            from .specification_artifact import SpecificationArtifactReference

            return read_specification_artifact(specification_checkout, adopted.specification_repository, SpecificationArtifactReference(adopted.repository, adopted.specification_repository, adopted.issue_number, adopted.commit, adopted.path))

        contracts = ManagedImplementationContracts(github, artifact_reader=local_artifact)
    return ProductVerificationService(github, contracts, product_checkout, config=config)
