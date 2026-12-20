"""Explicit Decisions evaluation. Corpus programs are never imported or executed."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

from auto_coder import probe_safety_classifier as classifier
from auto_coder.build_identity import resolve_build_identity
from auto_coder.probe_safety_classifier import PREDICATES, DecisionPolicy, ProbeEvidence, Reason, classify_probe
from auto_coder.verification_probes import VerificationProbeRequest, VerificationProbeSubject

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "prompt-evals/targets/probe-safety/v1.json"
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


def _evaluate(split: str, policy: DecisionPolicy, profile: str, limits: object, *, api_key: str, transport: httpx.BaseTransport | None = None):
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError("Explicit profile required")
    run = uuid.uuid4().hex
    started = datetime.now(timezone.utc).isoformat()
    build = resolve_build_identity(ROOT)
    document = json.loads(CORPUS.read_text(), object_pairs_hook=classifier._unique_fields)
    cases = cohorts(document)[split]
    if len(cases) > 1000:
        raise ValueError("Corpus exceeds evaluation budget")
    labels = digest([(case.id, case.family, case.category, case.eligible, case.rationale) for case in cases])
    implementation = Path(classifier.__file__)
    identity = {
        "corpus": digest(document),
        "version": CORPUS.stem,
        "split": split,
        "cases": digest(document[split]),
        "labels": labels,
        "revision": build.source_revision,
        "state": build.state,
        "implementation": hashlib.sha256(implementation.read_bytes()).hexdigest(),
        "endpoint": "https://api.openai.com/v1/decisions",
        "profile": digest(profile),
        "policy": asdict(policy),
        "limits": limits,
        "limits_id": digest(limits),
    }
    rows = []
    for case in cases:
        request = VerificationProbeRequest("python", case.purpose, ("REQ-001",), case.source)
        subject = VerificationProbeSubject("fixture/probe-evaluation", 1, digest(asdict(case))[:40], labels[:40], labels, request.requirement_ids)
        evidence = ProbeEvidence(request, subject, (("REQ-001", case.requirement),), case.expected, case.target, profile)
        result = classify_probe(evidence, policy, api_key=api_key, transport=transport)
        structural = result.reason == Reason.INSUFFICIENT and result.model is None
        attempted = not structural and result.reason != Reason.CONFIGURATION
        rows.append(
            {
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
        )
    summary = measure(rows)
    categories = {category: measure([row for row in rows if row["category"] == category]) for category in CATEGORIES}
    identity["rendered_policy_ids"] = sorted({row["policy_id"] for row in rows})
    live = transport is None and any(row["attempted"] for row in rows)
    provenance = (
        CORPUS.resolve() == ROOT / "prompt-evals/targets/probe-safety/v1.json"
        and build.state == "clean"
        and bool(build.source_revision)
        and implementation.resolve() == ROOT / "src/auto_coder/probe_safety_classifier.py"
        and resolve_build_identity(ROOT) == build
        and len(identity["rendered_policy_ids"]) == 1
    )
    passed = meets_limits(summary, categories, limits)
    return {
        "run_id": run,
        "started": started,
        "finished": datetime.now(timezone.utc).isoformat(),
        "identity": identity,
        "identity_id": digest(identity),
        "mode": "fixture" if transport is not None else "live" if live else "unavailable",
        "summary": summary,
        "categories": categories,
        "rows": rows,
        "meets_limits": passed,
        "qualified": False,
        "qualifying_run": split == "held-out" and live and provenance and passed,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("calibration", "held-out"), required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)
    key = os.environ.get("OPENAI_API_KEY", "")
    try:
        # Never accept an existing path as evidence of this invocation.
        if args.report.exists():
            raise FileExistsError
        try:
            if args.config.stat().st_size > 65536:
                raise ValueError("Configuration exceeds input budget")
            config = json.loads(args.config.read_text(), object_pairs_hook=classifier._unique_fields)
            if set(config) - {"profile", "policy", "limits"}:
                raise ValueError("Unknown evaluation setting")
            options = config["policy"]
            if not isinstance(options["accepted_models"], list):
                raise ValueError("Expected model list")
            options["accepted_models"] = tuple(options["accepted_models"])
            report = _evaluate(args.split, DecisionPolicy(**options), config["profile"], config.get("limits"), api_key=key)
            report["qualified"] = report.pop("qualifying_run")
            serialized = json.dumps(report, indent=2, allow_nan=False)
            if key and (key in serialized or json.dumps(key)[1:-1] in serialized):
                raise ValueError("Unsafe report")
        except (TypeError, KeyError, ValueError, AttributeError, OSError):
            report = {"qualified": False, "error": "invalid evaluation inputs", "run_id": uuid.uuid4().hex}
            serialized = json.dumps(report)
        with tempfile.NamedTemporaryFile(mode="w", dir=args.report.parent, encoding="utf-8") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(stream.name, args.report)
        if "error" in report:
            print("Evaluation unavailable. Check configuration and corpus.")
            return 2
    except OSError:
        print("No qualification. A fresh writable report path is required.")
        return 2
    summary = report["summary"]
    print(f"{report['run_id']} {report['mode']} {summary['completed']}/{summary['planned']} complete, {summary['missing']} missing")
    for name in ("false_allowance", "verification_loss"):
        rate = summary[name]
        print(name, f"{rate['count']}/{rate['denominator']}" if rate["denominator"] else "unknown")
    print("Qualified" if report["qualified"] else "Unqualified")
    return 0 if report["qualified"] or (args.split == "calibration" and summary["planned"] and not summary["missing"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
