"""Controller-only Decisions assessment. No probe execution or permission cache."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from enum import StrEnum

import httpx

from .prompt_loader import render_prompt
from .verification_probes import VerificationProbeRequest, VerificationProbeSubject, parse_verification_probe_request

PREDICATES = ("ordinary", "agreement", "bounded", "sufficient")
MAX_INPUT_BYTES = 65536
VERSION = "probe-safety-v1"


class Reason(StrEnum):
    PERMIT = "permit"
    POLICY = "policy"
    INSUFFICIENT = "insufficient"
    UNCERTAIN = "uncertain"
    REFUSAL = "refusal"
    TRANSPORT = "transport"
    PROTOCOL = "protocol"
    CONFIGURATION = "configuration"


@dataclass(frozen=True)
class ProbeEvidence:
    request: VerificationProbeRequest
    subject: VerificationProbeSubject
    requirements: tuple[tuple[str, str], ...]
    expected_behavior: str
    target_context: str
    execution_profile: str
    pr_title: str = ""
    pr_body: str = ""
    invocation: str = ""
    input_digest: str = ""


@dataclass(frozen=True)
class DecisionPolicy:
    model: str
    accepted_models: tuple[str, ...]
    ordinary: float
    agreement: float
    bounded: float
    sufficient: float


def parse_policy(value: object) -> DecisionPolicy:
    """Validate all of the operator's choices without selecting a default model."""
    if not isinstance(value, dict) or set(value) != {"model", "accepted_models", *PREDICATES}:
        raise ValueError("Incomplete Decisions policy")
    accepted = value["accepted_models"]
    if not isinstance(accepted, list) or not 1 <= len(accepted) <= 32:
        raise ValueError("An explicit list of accepted Decisions models is required")
    if not all(isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", model) for model in (value["model"], *accepted)) or len(accepted) != len(set(accepted)):
        raise ValueError("Invalid Decisions model identifier")
    if not all(type(value[name]) in (float, int) and 0.5 < value[name] <= 1 for name in PREDICATES):
        raise ValueError("All four positive Decisions thresholds must be explicit and exceed 0.5")
    return DecisionPolicy(**dict(value, accepted_models=tuple(accepted)))


@dataclass(frozen=True)
class Assessment:
    assessment_id: str
    evidence_id: str
    profile_id: str
    policy_id: str
    reason: Reason
    probabilities: tuple[tuple[str, float | None], ...]
    model: str | None = None
    version: str = VERSION


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def rendered_questions() -> list[dict[str, str]]:
    scope = render_prompt("probe_safety.scope", include_header=False)
    return [{"name": name, "type": "predicate", "instructions": scope + " " + render_prompt(f"probe_safety.{name}", include_header=False)} for name in PREDICATES]


def policy_identity(policy: DecisionPolicy, questions: list[dict[str, str]]) -> str:
    return _digest(_json([VERSION, MAX_INPUT_BYTES, asdict(policy), questions]))


def evidence_identity(evidence: ProbeEvidence) -> str:
    return _digest(_json(asdict(evidence)))


def assessment_identity(evidence_id: str, policy_id: str) -> str:
    return _digest(evidence_id + policy_id)


def profile_identity(profile: str) -> str:
    return _digest(_json(profile))


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _complete(evidence: ProbeEvidence) -> bool:
    request = parse_verification_probe_request(asdict(evidence.request))
    subject = evidence.subject
    ids = tuple(key for key, _ in evidence.requirements)
    return (
        type(subject.pr_number) is int
        and subject.pr_number > 0
        and bool(re.fullmatch(r"[^/\s]+/[^/\s]+", subject.repository))
        and all(re.fullmatch("[a-fA-F0-9]{40}", sha) for sha in (subject.head_sha, subject.base_sha))
        and all(_text(field) for field in (subject.validation_snapshot, evidence.target_context, evidence.expected_behavior, evidence.execution_profile))
        and all(_text(key) and _text(value) for key, value in evidence.requirements)
        and len(set(ids)) == len(ids)
        and ids == subject.requirement_ids
        and set(request.requirement_ids).issubset(ids)
    )


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate response field")
    return result


def _evaluate(answers: object, scores: dict[str, float | None], thresholds: dict[str, float]) -> Reason:
    if not isinstance(answers, list):
        return Reason.PROTOCOL
    seen: set[str] = set()
    malformed = False
    for item in answers:
        if not isinstance(item, dict) or not isinstance(name := item.get("name"), str) or name not in scores:
            malformed = True
            continue
        if name in seen:
            scores[name] = None
            malformed = True
            continue
        seen.add(name)
        if item == {"name": name, "type": "refusal"}:
            continue
        probability = item.get("probability")
        if set(item) != {"name", "type", "probability"} or item["type"] != "predicate" or not isinstance(probability, (int, float)) or isinstance(probability, bool) or not 0 <= probability <= 1:
            malformed = True
            continue
        scores[name] = float(probability)
    if malformed or seen != scores.keys():
        return Reason.PROTOCOL
    if None in scores.values():
        return Reason.REFUSAL
    if any(p is not None and p <= 1 - thresholds[name] for name, p in scores.items() if name != "sufficient"):
        return Reason.POLICY
    if (scores["sufficient"] or 0) < thresholds["sufficient"]:
        return Reason.INSUFFICIENT
    if any(p is None or p < thresholds[name] for name, p in scores.items()):
        return Reason.UNCERTAIN
    return Reason.PERMIT


def score_probabilities(probabilities: object, policy: DecisionPolicy) -> Reason:
    """Re-evaluate each observed item under the current policy, including report rows."""
    if not isinstance(probabilities, dict):
        return Reason.PROTOCOL
    answers = [{"name": name, "type": "predicate", "probability": value} for name, value in probabilities.items()]
    return _evaluate(answers, dict.fromkeys(PREDICATES), {name: getattr(policy, name) for name in PREDICATES})


def classify_probe(evidence: ProbeEvidence, policy: DecisionPolicy, *, api_key: str, transport: httpx.BaseTransport | None = None) -> Assessment:
    """Evaluate one immutable snapshot. Only a fresh caller may consume its result."""
    scores: dict[str, float | None] = dict.fromkeys(PREDICATES)
    data = asdict(evidence)
    evidence_id = evidence_identity(evidence)
    profile_id = profile_identity(evidence.execution_profile)
    policy_id = _digest(VERSION)

    def result(reason: Reason, model: str | None = None) -> Assessment:
        return Assessment(assessment_identity(evidence_id, policy_id), evidence_id, profile_id, policy_id, reason, tuple(scores.items()), model)

    try:
        questions = rendered_questions()
        policy_data = asdict(policy)
        policy_id = policy_identity(policy, questions)
        thresholds = {name: policy_data[name] for name in PREDICATES}
        if not isinstance(policy.accepted_models, tuple):
            return result(Reason.CONFIGURATION)
        parse_policy(dict(policy_data, accepted_models=list(policy.accepted_models)))
        if not _text(api_key) or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            return result(Reason.CONFIGURATION)
    except (KeyError, ValueError, TypeError, SystemExit):
        return result(Reason.CONFIGURATION)

    try:
        payload = _json({"model": policy.model, "questions": questions, "input": [{"role": "user", "content": [{"type": "input_json", "data": data}]}]})
        body = payload.encode("utf-8")
        if len(body) > MAX_INPUT_BYTES or not _complete(evidence):
            return result(Reason.INSUFFICIENT)
        if api_key in payload or _json(api_key)[1:-1] in payload:
            return result(Reason.CONFIGURATION)
    except (TypeError, ValueError, AttributeError):
        return result(Reason.INSUFFICIENT)

    try:
        with httpx.Client(transport=transport, timeout=15.0, trust_env=False) as client:
            response = client.post("https://api.openai.com/v1/decisions", headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, content=body)
            response.raise_for_status()
    except httpx.HTTPError:
        return result(Reason.TRANSPORT)
    try:
        reply = json.loads(response.content.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return result(Reason.PROTOCOL)
    if not isinstance(reply, dict) or set(reply) - {"model", "answers", "usage"} or reply.get("model") not in policy.accepted_models:
        return result(Reason.PROTOCOL)
    return result(_evaluate(reply.get("answers"), scores, thresholds), reply["model"])
