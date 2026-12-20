"""Explicit Decisions evaluation. Corpus programs are never imported or executed."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from auto_coder import probe_safety_classifier as classifier
from auto_coder.build_identity import resolve_build_identity
from auto_coder.probe_evaluation import CATEGORIES, case_evidence, cohorts, digest, evaluation_identity, evaluation_row, measure, meets_limits
from auto_coder.probe_safety_classifier import DecisionPolicy, classify_probe, parse_policy

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "prompt-evals/targets/probe-safety/v1.json"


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
    identity = evaluation_identity(CORPUS, document, split, cases, revision=build.source_revision, state=build.state, policy=policy, profile=profile, limits=limits)
    implementation = Path(classifier.__file__)
    rows = []
    for case in cases:
        evidence = case_evidence(case, identity["labels"], profile)
        result = classify_probe(evidence, policy, api_key=api_key, transport=transport)
        rows.append(evaluation_row(case, result))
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
            report = _evaluate(args.split, parse_policy(config["policy"]), config["profile"], config.get("limits"), api_key=key)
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
