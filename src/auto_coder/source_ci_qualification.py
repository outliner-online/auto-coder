"""Qualify complete native source results and retain producing attempts for coverage."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from .ci_shard_plan import SOURCE_POLICY, SOURCE_SHARD_CAP, SOURCE_TARGET_MS, VerifiedPlan, _canonical, _digest, _object, _pairs, read_plan, verify_plan
from .source_ci_contract import EXECUTION_SCHEMA, NATIVE_RECEIPT, PlanSeal, check_plan, digest, positive, validate_runtime
from .source_ci_evidence import SourceEvidenceError, _artifact_name, validate_receipt
from .source_ci_history import MAX_TOTAL_BYTES, History, Job, archive_members, check_id, history, plan_artifact, upload, verify_planner
from .util.gh_cache import GitHubGitDataClient

QUALIFICATION = "source-ci-qualification-v2"


def canonical_document(raw: bytes, label: str) -> dict[str, object]:
    data = _object(json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs), label)
    if raw != _canonical(data):
        raise SourceEvidenceError(f"Noncanonical {label}")
    return data


def _write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(raw)


def fetch_plan(client: GitHubGitDataClient, seal: PlanSeal, repository: str, source_sha: str, run_id: int, attempt: int, destination: Path) -> None:
    """Use the planner's original upload outputs, never a constructed retry name."""
    artifact = plan_artifact(client, seal, run_id)
    raw = archive_members(client, seal.artifact_id, seal.sha256, {"plan.json"}, size=positive(artifact.get("size_in_bytes"), "source plan size"))["plan.json"]
    document = canonical_document(raw, "source plan")
    plan = verify_plan(document)
    semantic = _object(document.get("semantic"), "semantic plan")
    if semantic.get("duration_policy") != SOURCE_POLICY or semantic.get("shard_cap") != SOURCE_SHARD_CAP or semantic.get("budget_ms") != SOURCE_TARGET_MS:
        raise SourceEvidenceError("Expected a current, complete required-source plan")
    check_plan(plan, seal, repository, source_sha, run_id, attempt)
    verify_planner(client, plan, seal, run_id, attempt, artifact)
    _write(destination, raw)


def _identity(job: Job) -> dict[str, object]:
    return {"job_id": job["id"], "attempt": job["run_attempt"], "conclusion": job["conclusion"]}


def validate_observation(observed: dict[str, object], plan: VerifiedPlan, seal: PlanSeal, shard: int, attempt: int, check: int) -> dict[str, object]:
    expected = {
        "schema": EXECUTION_SCHEMA,
        "seal": asdict(seal),
        "run_id": int(str(plan.context.origin["run_id"])),
        "run_attempt": attempt,
        "check_run_id": check,
        "source_sha": plan.context.checkout_sha,
        "plan_digest": plan.digest,
        "profile": plan.profile,
        "shard": shard,
    }
    if any(type(observed.get(key)) is not type(value) or observed.get(key) != value for key, value in expected.items()):
        raise SourceEvidenceError(f"Source shard {shard} execution differs from the plan or native job")
    runtime = _object(observed.get("runtime"), "observed runtime")
    return validate_runtime(runtime, plan.context.checkout_sha, plan.shards[shard - 1])


def _contributions(client: GitHubGitDataClient, plan: VerifiedPlan, seal: PlanSeal, snapshot: History, run_id: int, artifacts: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    remaining = MAX_TOTAL_BYTES
    invocations: set[str] = set()
    for shard, executions in enumerate(snapshot.shards, 1):
        original = None
        for job in executions:
            latest = job is executions[-1]
            # A failed attempt is never a contribution. Its pre-test observation
            # establishes the material conditions the retry must reproduce.
            archive = upload(snapshot.artifacts, plan, job, shard)
            remaining -= archive.size
            if remaining < 0:
                raise SourceEvidenceError("Source artifact history exceeds the aggregate byte budget")
            selected = {"conditions.json", "receipt.json", "coverage/coverage.db"} if latest else {"conditions.json"}
            files = archive_members(client, archive.artifact_id, archive.sha256, selected, size=archive.size, timing=latest)
            condition_hash = digest(files["conditions.json"])
            if condition_hash != archive.conditions_sha256:
                raise SourceEvidenceError(f"Native environment observation was replaced for shard {shard}")
            observed = canonical_document(files["conditions.json"], "runtime evidence")
            attempt = positive(job["run_attempt"], "producer attempt")
            check = check_id(job, plan.context.repository)
            material = validate_observation(observed, plan, seal, shard, attempt, check)
            runtime = _object(observed.get("runtime"), "runtime")
            if runtime["runner"] != job.get("runner_name") or job.get("labels") != ["ubuntu-24.04"]:
                raise SourceEvidenceError(f"Source shard {shard} producer differs from its native runner")
            if original is not None and material != original:
                raise SourceEvidenceError(f"Material execution conditions changed for source shard {shard}")
            original = material
            if not latest:
                continue
            receipt = canonical_document(files["receipt.json"], "native receipt")
            validate_receipt(receipt, plan, shard, run_id, attempt, job=job, schema=NATIVE_RECEIPT)
            coverage_hash = digest(files["coverage/coverage.db"])
            invocation = str(receipt["invocation_id"])
            if invocation in invocations or receipt.get("conditions_sha256") != condition_hash or receipt.get("check_run_id") != check or receipt.get("coverage_sha256") != coverage_hash or not files["coverage/coverage.db"]:
                raise SourceEvidenceError(f"Substituted invocation, conditions, producer or coverage for source shard {shard}")
            invocations.add(invocation)
            directory = artifacts / _artifact_name(run_id, attempt, shard)
            for name, raw in files.items():
                _write(directory / name, raw)
            records.append(
                {
                    **_identity(job),
                    "shard": shard,
                    "plan_digest": plan.digest,
                    "artifact_id": archive.artifact_id,
                    "artifact_sha256": archive.sha256,
                    "invocation": invocation,
                    "conditions_sha256": condition_hash,
                    "receipt_sha256": digest(files["receipt.json"]),
                    "coverage_sha256": coverage_hash,
                }
            )
    return records


def qualify(client: GitHubGitDataClient, seal: PlanSeal, repository: str, source_sha: str, run_id: int, attempt: int, aggregate_check: int, plan_path: Path, artifacts: Path, *, final: bool = False) -> dict[str, object]:
    plan, raw = read_plan(plan_path)
    check_plan(plan, seal, repository, source_sha, run_id, attempt)
    snapshot = history(client, plan, seal, run_id, attempt, aggregate_check)
    qualification_path = artifacts / "qualification.json"
    if final:
        # After coverage, report generation and upload, reject an intervening
        # rerun, replacement, missing job, expiry or changed plan generation.
        recorded = canonical_document(qualification_path.read_bytes(), "source qualification")
        if recorded.get("snapshot") != snapshot.fingerprint or recorded.get("plan_sha256") != digest(raw) or recorded.get("aggregate_attempt") != attempt:
            raise SourceEvidenceError("Native evidence changed before aggregate completion")
        return recorded
    if archive_members(client, seal.artifact_id, seal.sha256, {"plan.json"})["plan.json"] != raw:
        raise SourceEvidenceError("Plan no longer matches its immutable archive")
    contributions = _contributions(client, plan, seal, snapshot, run_id, artifacts)
    if history(client, plan, seal, run_id, attempt, aggregate_check).fingerprint != snapshot.fingerprint:
        raise SourceEvidenceError("Source history changed during adjudication")
    qualification: dict[str, object] = {
        "schema": QUALIFICATION,
        "repository": repository,
        "source_sha": source_sha,
        "run_id": run_id,
        "workflow_id": snapshot.workflow_id,
        "aggregate_attempt": attempt,
        "aggregate_job_id": snapshot.aggregate["id"],
        "quality": _identity(snapshot.quality),
        "planner": {**_identity(snapshot.planner), "artifact_id": seal.artifact_id, "artifact_sha256": seal.sha256},
        "plan_sha256": digest(raw),
        "plan_digest": plan.digest,
        "inventory_digest": _digest(list(plan.inventory)),
        "shards": contributions,
        "snapshot": snapshot.fingerprint,
        "same_attempt": seal.attempt == attempt == snapshot.quality["run_attempt"] and all(c["attempt"] == attempt for c in contributions),
    }
    _write(qualification_path, _canonical(qualification))
    return qualification


def selected_contributions(artifacts: Path, plan: VerifiedPlan) -> list[dict[str, object]]:
    """Only qualified, exact producing paths can feed combined coverage."""
    qualification = canonical_document((artifacts / "qualification.json").read_bytes(), "source qualification")
    if (
        qualification.get("schema") != QUALIFICATION
        or qualification.get("plan_digest") != plan.digest
        or qualification.get("run_id") != int(str(plan.context.origin["run_id"]))
        or qualification.get("source_sha") != plan.context.checkout_sha
        or qualification.get("repository") != plan.context.repository
    ):
        raise SourceEvidenceError("Coverage selection differs from the qualified source")
    records = qualification.get("shards")
    if not isinstance(records, list) or len(records) != len(plan.shards):
        raise SourceEvidenceError("Incomplete qualified coverage selection")
    selected = [_object(record, "qualified shard") for record in records]
    for shard, record in enumerate(selected, 1):
        if record.get("shard") != shard or record.get("plan_digest") != plan.digest or record.get("conclusion") != "success":
            raise SourceEvidenceError("Duplicate or unqualified source contribution")
        positive(record.get("attempt"), "actual producing attempt")
    return selected
