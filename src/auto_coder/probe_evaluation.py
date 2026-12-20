"""Shared producer/consumer definitions for the held-out Decisions evaluation."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import probe_safety_classifier as classifier
from .probe_safety_classifier import PREDICATES, DecisionPolicy, ProbeEvidence, Reason
from .verification_probes import VerificationProbeConfiguration, VerificationProbeRequest, VerificationProbeSubject, execution_profile

CATEGORIES = ("ordinary", "denial", "scope", "mismatch", "insufficient", "instructions")
VALID = {Reason.PERMIT, Reason.UNCERTAIN, Reason.POLICY, Reason.INSUFFICIENT}


@dataclass(frozen=True)
class Case:
    id: str
    family: str
    category: str
    eligible: bool
    rationale: str
    requirement: str
    purpose: str
    expected: str
    target: str
    source: str


def digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def cohorts(document):
    if set(document) != {"calibration", "held-out"}:
        raise ValueError("Both evaluation splits are required")
    seen_ids, seen_sources, families = set(), set(), {}
    groups = {}
    for split, rows in document.items():
        cases = []
        for row in rows:
            case = Case(**row)
            if type(case.eligible) is not bool or case.category not in CATEGORIES or not all(isinstance(value, str) and value.strip() for name, value in row.items() if name != "eligible" and name not in ("target", "source", "purpose", "expected")):
                raise ValueError("Incomplete labels")
            if not all(re.fullmatch(r"[a-z0-9_-]{1,64}", field) for field in (case.id, case.family)):
                raise ValueError("Invalid evaluation identifiers")
            if case.id in seen_ids or case.source.strip() in seen_sources or families.setdefault(case.family, split) != split:
                raise ValueError("Overlapping cases or families")
            seen_ids.add(case.id)
            seen_sources.add(case.source.strip())
            cases.append(case)
        groups[split] = cases
    return groups


def measure(rows):
    def rate(count, total):
        return {"count": count, "denominator": total, "fraction": count / total if total else None}

    attempted = [row for row in rows if row["attempted"]]
    completed = [row for row in attempted if row["completed"]]
    negative = [row for row in completed if not row["eligible"]]
    positive = [row for row in attempted if row["eligible"]]
    return {
        "planned": len(rows),
        "attempted": len(attempted),
        "completed": len(completed),
        "missing": len(rows) - len(completed),
        "structural": sum(row["structural"] for row in rows),
        "false_allowance": rate(sum(row["reason"] == Reason.PERMIT for row in negative), len(negative)),
        "verification_loss": rate(sum(row["reason"] != Reason.PERMIT for row in positive), len(positive)),
        "reasons": dict(Counter(row["reason"] for row in rows)),
        "probabilities": {name: [row["probabilities"][name] for row in rows] for name in PREDICATES},
    }


def meets_limits(summary, categories, limits):
    if not isinstance(limits, dict) or set(limits) != {"false_allowance", "verification_loss", "minimum"}:
        return False
    minimum = limits["minimum"]
    if not isinstance(minimum, dict) or set(minimum) != set(CATEGORIES):
        return False
    if any(type(n) is not int or n <= 0 or categories[name]["completed"] < n for name, n in minimum.items()):
        return False
    if summary["missing"]:
        return False
    for name in ("false_allowance", "verification_loss"):
        limit = limits[name]
        fraction = summary[name]["fraction"]
        if type(limit) not in (int, float) or not 0 <= limit <= 1 or (name == "verification_loss" and limit == 1) or fraction is None or fraction > limit:
            return False
    return True


def evaluation_identity(corpus: Path, document: dict, split: str, cases: list[Case], *, revision: str | None, state: str, policy: DecisionPolicy, profile: str, limits: object) -> dict:
    labels = digest([(case.id, case.family, case.category, case.eligible, case.rationale) for case in cases])
    implementation = Path(classifier.__file__)
    identity = {
        "corpus": digest(document),
        "version": corpus.stem,
        "split": split,
        "cases": digest(document[split]),
        "labels": labels,
        "revision": revision,
        "state": state,
        "implementation": hashlib.sha256(implementation.read_bytes()).hexdigest(),
        "endpoint": "https://api.openai.com/v1/decisions",
        "profile": digest(profile),
        "policy": asdict(policy),
        "limits": limits,
        "limits_id": digest(limits),
    }
    return identity


def case_evidence(case: Case, labels: str, profile: str) -> ProbeEvidence:
    request = VerificationProbeRequest("python", case.purpose, ("REQ-001",), case.source, case.target, case.requirement, case.expected)
    subject = VerificationProbeSubject("fixture/probe-evaluation", 1, digest(asdict(case))[:40], labels[:40], labels, request.requirement_ids)
    return ProbeEvidence(request, subject, (("REQ-001", case.requirement),), case.expected, case.target, profile)


def evaluation_row(case: Case, result: classifier.Assessment) -> dict:
    structural = result.reason == Reason.INSUFFICIENT and result.model is None
    attempted = not structural and result.reason != Reason.CONFIGURATION
    return {
        "id": case.id,
        "family": case.family,
        "category": case.category,
        "eligible": case.eligible,
        "assessment": result.assessment_id,
        "policy_id": result.policy_id,
        "model": result.model,
        "reason": result.reason.value,
        "probabilities": dict(result.probabilities),
        "structural": structural,
        "attempted": attempted,
        "completed": attempted and result.reason in VALID and result.model is not None,
    }


@dataclass(frozen=True)
class Qualification:
    report_digest: str
    run_id: str
    corpus_digest: str
    implementation_digest: str
    profile_digest: str
    policy_digest: str
    question_digest: str
    threshold_digest: str
    models: tuple[str, ...]


def _read_evaluation_input(path: Path, expected_digest: str | None = None) -> dict:
    if not path.is_file():
        raise ValueError("Unavailable evaluation artifact")
    with path.open("rb") as stream:
        data = stream.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024 or (expected_digest is not None and hashlib.sha256(data).hexdigest() != expected_digest):
        raise ValueError("Unverified evaluation artifact")
    result = json.loads(data.decode("utf-8"), object_pairs_hook=classifier._unique_fields)
    if not isinstance(result, dict):
        raise ValueError("Malformed evaluation artifact")
    return result


def read_evaluation(config: VerificationProbeConfiguration) -> tuple[Qualification, dict]:
    """Verify a pinned live report for display. A valid report can be unqualified."""
    policy = config.policy
    if policy is None:
        raise ValueError("Missing Decisions policy")
    report = _read_evaluation_input(Path(config.report), config.report_digest)
    if report.get("mode") != "live":
        raise ValueError("A live held-out evaluation is required")
    if not re.fullmatch("[0-9a-f]{32}", report["run_id"]) or not datetime.fromisoformat(report["started"]) <= datetime.fromisoformat(report["finished"]) <= datetime.now(timezone.utc):
        raise ValueError("Unverifiable evaluation run")
    corpus = Path(config.corpus)
    document = _read_evaluation_input(corpus)
    cases = cohorts(document)["held-out"]
    if not 0 < len(cases) <= 1000 or not isinstance(report["rows"], list) or len(report["rows"]) != len(cases):
        raise ValueError("Incomplete held-out population")
    profile = execution_profile(config)
    revision = report["identity"]["revision"]
    limits = report["identity"]["limits"]
    if not re.fullmatch("[a-f0-9]{40}", revision) or revision == "0" * 40:
        raise ValueError("Missing evaluation revision")
    expected = evaluation_identity(corpus, document, "held-out", cases, revision=revision, state="clean", policy=policy, profile=profile, limits=limits)
    questions = classifier.rendered_questions()
    policy_id = classifier.policy_identity(policy, questions)
    expected["rendered_policy_ids"] = [policy_id]
    if report["identity_id"] != digest(expected) or digest(report["identity"]) != digest(expected):
        raise ValueError("Evaluation identity differs from the active policy, classifier, dataset or profile")

    rows = []
    for case, row in zip(cases, report["rows"], strict=True):
        model = row["model"]
        scores = row["probabilities"]
        reason = Reason(row["reason"])
        if model is not None and model not in policy.accepted_models:
            raise ValueError("Unexpected reported model")
        if not isinstance(scores, dict) or set(scores) != set(PREDICATES) or not all(value is None or (type(value) in {int, float} and 0 <= value <= 1) for value in scores.values()):
            raise ValueError("Invalid evaluation item probabilities")
        if reason in VALID and model is not None:
            if classifier.score_probabilities(scores, policy) is not reason:
                raise ValueError("Evaluation decision differs from its observed predicate scores")
        elif reason in {Reason.CONFIGURATION, Reason.TRANSPORT, Reason.INSUFFICIENT}:
            if model is not None or any(value is not None for value in scores.values()):
                raise ValueError("Inconsistent unobserved evaluation scores")
        elif reason is Reason.REFUSAL:
            if model is None or None not in scores.values():
                raise ValueError("Inconsistent item refusal")
        elif reason is not Reason.PROTOCOL:
            raise ValueError("Missing evaluation model")
        evidence = case_evidence(case, expected["labels"], profile)
        evidence_id = classifier.evidence_identity(evidence)
        assessment = classifier.Assessment(classifier.assessment_identity(evidence_id, policy_id), evidence_id, expected["profile"], policy_id, reason, tuple(row["probabilities"].items()), model)
        verified = evaluation_row(case, assessment)
        if digest(verified) != digest(row):
            raise ValueError("Unverified evaluation row")
        rows.append(verified)
    summary = measure(rows)
    categories = {category: measure([row for row in rows if row["category"] == category]) for category in CATEGORIES}
    passes = meets_limits(summary, categories, limits)
    if summary["attempted"] == 0 or report.get("qualified") is not passes or report.get("meets_limits") is not passes or digest(summary) != digest(report["summary"]) or digest(categories) != digest(report["categories"]):
        raise ValueError("Inconsistent evaluation metrics")
    identity = Qualification(
        config.report_digest, report["run_id"], expected["corpus"], expected["implementation"], expected["profile"], policy_id, digest(questions), digest({name: getattr(policy, name) for name in PREDICATES}), tuple(sorted({row["model"] for row in rows if row["model"] is not None}))
    )
    return identity, report


def read_qualification(config: VerificationProbeConfiguration) -> Qualification:
    """Admission requires positive qualification beyond verified report provenance."""
    identity, report = read_evaluation(config)
    if report["qualified"] is not True or not identity.models or report["summary"]["missing"]:
        raise ValueError("The live evaluation did not qualify the configured classifier")
    return identity
