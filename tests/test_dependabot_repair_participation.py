from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from auto_coder.local_job_handoff import (
    DependabotRepairParticipation,
    LocalJobKind,
    LocalJobStore,
    LocalJobStoreUnavailable,
)
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters


def _participation(head: str) -> DependabotRepairParticipation:
    return DependabotRepairParticipation(
        repository="owner/repo",
        pr_number=42,
        head_repository="owner/repo",
        head_ref="dependabot/pip/example-2",
        admitted_head_sha=head,
        base_repository="owner/repo",
        base_ref="main",
        admitted_base_identity="base-sha",
        source_evidence_identity="check:1:99",
    )


def test_participation_is_durable_idempotent_and_preserves_first_provenance(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    store = LocalJobStore(path)

    first = store.record_dependabot_repair_participation(_participation("first-head"))
    duplicate = store.record_dependabot_repair_participation(_participation("newer-head"))

    assert first.admitted_head_sha == "first-head"
    assert duplicate == first
    assert LocalJobStore(path).get_dependabot_repair_participation_strict("owner/repo", 42) == first
    assert store.get_dependabot_repair_participation_strict("owner/repo", 99) is None


def test_competing_writers_create_one_participation_identity(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    LocalJobStore(path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        records = tuple(
            pool.map(
                lambda head: LocalJobStore(path).record_dependabot_repair_participation(_participation(head)),
                ("head-a", "head-b"),
            )
        )

    assert records[0] == records[1]
    assert records[0].admitted_head_sha in {"head-a", "head-b"}


def test_malformed_persisted_participation_is_unavailable_not_absent(tmp_path):
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO dependabot_repair_participation VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("owner/repo", 42, "", "branch", "head", "owner/repo", "main", "base", "evidence", 1.0),
        )

    with pytest.raises(LocalJobStoreUnavailable, match="unavailable"):
        store.get_dependabot_repair_participation_strict("owner/repo", 42)


def test_production_runtime_routes_participating_bot_to_ci_and_conflict_adapters(tmp_path):
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    store.record_dependabot_repair_participation(_participation("head"))
    metadata = {
        "number": 42,
        "user": {"login": "dependabot[bot]"},
        "head": {"ref": "dependabot/pip/example-2", "sha": "head"},
        "base": {"ref": "main", "sha": "base-sha"},
    }
    github = Mock()
    config = SimpleNamespace(CI_CANCELLATION_RECOVERY=(), ENABLE_MERGEABILITY_REMEDIATION=True)
    job = SimpleNamespace(repository="owner/repo", target_number=42, invocation_input="{}")

    with patch("auto_coder.pr_local_job_runtime.assess_pr_automation", return_value=SimpleNamespace(allowed=True)):
        adapters = build_pr_local_job_adapters(github, config, store, repository_path=tmp_path)
        assert adapters[LocalJobKind.PR_CI_FAILURE]._ports.local_route(job, metadata) is True
        assert adapters[LocalJobKind.PR_MERGE_CONFLICT]._route_authority(job, metadata) is True
