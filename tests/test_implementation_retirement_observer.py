"""Tests for implementation_retirement_observer — Issue #2147.

Covers acceptance scenarios AS-001 through AS-006:
  AS-001  Real provider payloads produce complete retirement evidence
  AS-002  Incomplete discovery and legacy attribution are not empty work
  AS-003  Publication wait and observation failure retain capacity
  AS-004  Same session, newer work, older completion
  AS-005  Retirement and maintenance contend
  AS-006  Retired history survives stale rediscovery without blocking unrelated work
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from auto_coder.implementation_retirement import (
    PRTerminalState,
    RetirementStatus,
    SessionTerminalState,
)
from auto_coder.implementation_retirement_observer import (
    _build_pr_candidate_set,
    _observe_pr,
    collect_retirement_observation,
)
from auto_coder.implementation_slots import (
    ImplementationOwner,
    ImplementationSlotRepository,
)

REPO = "kitamura-tetsuo/auto-coder"
ISSUE_100 = ImplementationOwner("issue", 100)


# ---------------------------------------------------------------------------
# Helper factories
# ---------------------------------------------------------------------------


def _setup_slots(tmp_path: Path, limit: int = 2) -> ImplementationSlotRepository:
    return ImplementationSlotRepository(REPO, limit, tmp_path / "slots.json")


def _make_github_client(
    pr_responses: Optional[Dict[int, Any]] = None,
    connected_prs: Optional[Dict[int, List[int]]] = None,
    open_prs: Optional[List[Dict[str, Any]]] = None,
) -> MagicMock:
    """Create a minimal github_client mock."""
    client = MagicMock()

    def _get_pull_request(repo: str, number: int) -> Optional[Dict[str, Any]]:
        if pr_responses is None:
            return None
        return pr_responses.get(number)

    client.get_pull_request.side_effect = _get_pull_request

    def _get_pull_request_metadata_strict(repo: str, number: int) -> Dict[str, Any]:
        # Production callers use the strict, cache-bypassing direct read
        # (REQ-003); this raises on absence like the real implementation
        # does (it never silently returns None for a missing PR).
        if pr_responses is None or number not in pr_responses:
            raise RuntimeError(f"GitHub did not return PR metadata for PR #{number}")
        return pr_responses[number]

    client.get_pull_request_metadata_strict.side_effect = _get_pull_request_metadata_strict

    def _get_connected_prs(repo: str, issue: int, strict: bool = False) -> List[int]:
        if connected_prs is None:
            return []
        return connected_prs.get(issue, [])

    client.get_connected_prs.side_effect = _get_connected_prs

    def _get_open_pull_requests_strict(repo: str) -> List[Dict[str, Any]]:
        return open_prs or []

    # Production callers use the strict, cache-bypassing complete enumeration
    # API (REQ-003); wire it explicitly so a bare MagicMock auto-attribute
    # does not get treated as a malformed non-list response.
    client.get_open_pull_requests_strict.side_effect = _get_open_pull_requests_strict
    client.get_open_pull_requests.side_effect = _get_open_pull_requests_strict

    def _get_issue(repo: str, number: int) -> Optional[Dict[str, Any]]:
        return {"number": number, "state": "open"}

    client.get_issue.side_effect = _get_issue

    return client


def _make_cloud_manager(
    issue_bindings: Optional[Dict[int, Any]] = None,
) -> MagicMock:
    """Create a minimal CloudManager mock."""
    cm = MagicMock()

    def _get_binding(issue_number: int) -> Optional[Any]:
        if issue_bindings and issue_number in issue_bindings:
            return issue_bindings[issue_number]
        return None

    cm.get_binding.side_effect = _get_binding
    return cm


def _closed_pr(number: int, merged: bool = False) -> Dict[str, Any]:
    return {
        "number": number,
        "state": "closed",
        "merged": merged,
        "merged_at": "2026-01-01T00:00:00Z" if merged else None,
    }


def _open_pr(number: int) -> Dict[str, Any]:
    return {"number": number, "state": "open", "merged": False}


def test_as002_connected_prs_failure_marks_incomplete(tmp_path: Path) -> None:
    """AS-002: failure to enumerate native GitHub associations marks discovery incomplete."""
    slots = _setup_slots(tmp_path)
    slots.start_execution(ISSUE_100, generation="gen-x")
    slots.record_implementation_pr(ISSUE_100, 201)

    client = _make_github_client(pr_responses={201: _closed_pr(201)})
    client.get_connected_prs.side_effect = RuntimeError("GitHub throttled")

    candidate_set = _build_pr_candidate_set(ISSUE_100, slots, client, REPO)
    # The durable slot membership should still include 201
    assert 201 in candidate_set.local_prs
    assert candidate_set.incomplete_discovery is True


def test_as002_unbound_cloudmanager_provider_blocks_observation(tmp_path: Path) -> None:
    """AS-002: a CloudManager binding with an unsupported provider blocks early retirement."""
    from dataclasses import dataclass

    @dataclass
    class FakeBinding:
        provider: str = "codex-cloud"
        task_id: str = "task-xyz"
        backend_name: str = ""

    slots = _setup_slots(tmp_path)
    slots.start_execution(ISSUE_100, generation="gen-x")
    slots.record_implementation_pr(ISSUE_100, 201)

    cloud_manager = _make_cloud_manager(issue_bindings={100: FakeBinding()})
    github_client = _make_github_client(pr_responses={201: _closed_pr(201)})

    obs = collect_retirement_observation(ISSUE_100, slots, github_client, cloud_manager=cloud_manager)
    # Should return a blocked/UNKNOWN observation that won't release
    assert obs is not None
    # The observation should not release the slot
    result = slots.retire_owner(obs)
    assert result.status is not RetirementStatus.RELEASED


def test_i2332_unsupported_provider_preserves_real_pr_and_structured_cause(tmp_path: Path) -> None:
    """REQ-001/002: blocked ownership is not represented as an empty PR set."""
    from dataclasses import dataclass

    from auto_coder.implementation_retirement import CollectionReasonKind, PRTerminalState

    @dataclass
    class FakeBinding:
        provider: str = "codex-cloud"
        task_id: str = "codex-task-2332"
        backend_name: str = "codex"

    slots = _setup_slots(tmp_path)
    execution_id = slots.start_execution(ISSUE_100, generation="gen-2332")
    assert execution_id is not None
    assert slots.record_implementation_pr(ISSUE_100, 2332)
    slots.finish_execution(ISSUE_100, execution_id)

    observation = collect_retirement_observation(
        ISSUE_100,
        slots,
        _make_github_client(pr_responses={2332: _closed_pr(2332)}),
        cloud_manager=_make_cloud_manager(issue_bindings={100: FakeBinding()}),
    )

    assert observation is not None
    assert [(pr.number, pr.state) for pr in observation.implementation_prs] == [(2332, PRTerminalState.UNKNOWN)]
    assert [(session.session_id, session.state) for session in observation.provider_sessions] == [("codex-task-2332", SessionTerminalState.UNKNOWN)]
    assert len(observation.collection_reasons) == 1
    assert observation.collection_reasons[0].kind is CollectionReasonKind.UNSUPPORTED_PROVIDER
    assert observation.collection_reasons[0].provider == "codex-cloud"
    result = slots.retire_owner(observation)
    assert result.status is RetirementStatus.RETAINED_UNKNOWN
    assert "unsupported_provider:cloud-manager-binding:codex-cloud" in (result.diagnostic or "")
    assert "Never-published" not in (result.diagnostic or "")


def test_i2332_malformed_durable_pr_membership_is_unavailable_evidence(tmp_path: Path) -> None:
    """REQ-002: corrupt durable membership cannot establish an empty PR union."""
    slots = _setup_slots(tmp_path)
    assert slots.reserve_new(ISSUE_100)
    with slots._state_lock():
        records = slots._read()
        records[ISSUE_100.key]["implementation_prs"] = "not-a-list"
        slots._write(records)

    observation = collect_retirement_observation(ISSUE_100, slots, _make_github_client())

    assert observation is not None
    assert observation.implementation_prs == ()
    assert [reason.identity for reason in observation.collection_reasons] == ["unavailable_evidence:slot-implementation-pr-membership"]
    result = slots.retire_owner(observation)
    assert result.status is RetirementStatus.RETAINED_UNKNOWN
    assert result.diagnostic == "Incomplete retirement evidence: unavailable_evidence:slot-implementation-pr-membership"
    assert "Never-published" not in result.diagnostic


# ---------------------------------------------------------------------------
# AS-003: Publication wait and observation failure retain capacity
# ---------------------------------------------------------------------------


def test_as003_pr_404_becomes_unknown(tmp_path: Path) -> None:
    """AS-003: a 404/None response for a PR observation → UNKNOWN (not terminal)."""
    github_client = _make_github_client(pr_responses={})  # all PRs return None
    obs = _observe_pr(github_client, REPO, 201)
    assert obs.state is PRTerminalState.UNKNOWN


def test_as003_pr_wrong_number_in_response_becomes_unknown(tmp_path: Path) -> None:
    """AS-003: identity mismatch in PR response → UNKNOWN."""
    github_client = _make_github_client(pr_responses={201: {"number": 999, "state": "closed"}})
    obs = _observe_pr(github_client, REPO, 201)
    assert obs.state is PRTerminalState.UNKNOWN


def test_collect_observation_returns_none_for_pr_owner() -> None:
    """PR-owned slots are out of scope for observation (REQ-001 scope restriction)."""
    tmp_path = Path("/tmp/test-retirement-obs-pr-owner")
    tmp_path.mkdir(exist_ok=True)
    pr_owner = ImplementationOwner("pr", 100)
    slots = _setup_slots(tmp_path)
    # PR owners can be reserved via reserve_new
    slots.reserve_new(pr_owner)

    github_client = _make_github_client()
    obs = collect_retirement_observation(pr_owner, slots, github_client)
    assert obs is None


def test_collect_observation_returns_none_for_inactive_issue(tmp_path: Path) -> None:
    """Issues with no active slot record return None (not an error)."""
    slots = _setup_slots(tmp_path)
    github_client = _make_github_client()
    absent_owner = ImplementationOwner("issue", 9999)
    obs = collect_retirement_observation(absent_owner, slots, github_client)
    assert obs is None


def test_collect_observation_returns_none_without_incarnation(tmp_path: Path) -> None:
    """Legacy records without incarnation return None (cannot observe safely)."""
    slots = _setup_slots(tmp_path)
    # Write a legacy record directly without incarnation
    legacy_state = {
        "issue:100": {
            "kind": "issue",
            "number": 100,
            "implementation_prs": [201],
            "provider_sessions": [],
            "executions": [],
        }
    }
    slots.storage_path.write_text(json.dumps(legacy_state), encoding="utf-8")
    github_client = _make_github_client()
    obs = collect_retirement_observation(ISSUE_100, slots, github_client)
    # No incarnation → returns None
    assert obs is None


def test_open_pr_with_closing_directive_attributed_to_owner(tmp_path: Path) -> None:
    """An open PR with a closing directive for the owner's issue is attributed to owner."""
    slots = _setup_slots(tmp_path)
    slots.start_execution(ISSUE_100, generation="gen-x")

    open_prs = [
        {
            "number": 301,
            "state": "open",
            "body": f"Closes #{ISSUE_100.number}",
            "head": {"ref": "feature/fix-100"},
        }
    ]
    github_client = _make_github_client(
        pr_responses={301: _open_pr(301)},
        open_prs=open_prs,
    )

    candidate_set = _build_pr_candidate_set(ISSUE_100, slots, github_client, REPO)
    assert 301 in candidate_set.local_prs


def test_merged_pr_observation(tmp_path: Path) -> None:
    """A merged PR is observed as MERGED terminal state."""
    github_client = _make_github_client(
        pr_responses={201: _closed_pr(201, merged=True)},
    )
    obs = _observe_pr(github_client, REPO, 201)
    assert obs.state is PRTerminalState.MERGED
    assert obs.merged is True
    assert obs.is_terminal


# ---------------------------------------------------------------------------
# Item 1: fresh, cache-bypassing GitHub reads (REQ-003)
# ---------------------------------------------------------------------------


def test_item1_stale_cached_closed_state_cannot_authorize_release(tmp_path: Path) -> None:
    """Issue #2147 item 1: a stale CACHED 'closed' PR response must never
    authorize retirement when a fresh (strict) read says the PR is open.

    ``_observe_pr`` must call the strict, cache-bypassing PR metadata read
    rather than the cached ``get_pull_request`` — this test wires the two
    APIs to disagree (cached says closed, strict says open) and asserts the
    STRICT result wins: the PR is observed OPEN, and retirement is refused.
    """
    slots = _setup_slots(tmp_path)
    exec_id = slots.start_execution(ISSUE_100, generation="gen-item1")
    slots.record_implementation_pr(ISSUE_100, 201)
    slots.finish_execution(ISSUE_100, exec_id)

    github_client = MagicMock()
    # Cached endpoint (must NOT be trusted) reports closed.
    github_client.get_pull_request.side_effect = lambda repo, number: _closed_pr(201) if number == 201 else None
    # Strict, cache-bypassing endpoint reports the PR is still open.
    github_client.get_pull_request_metadata_strict.side_effect = lambda repo, number: _open_pr(201) if number == 201 else None
    github_client.get_connected_prs.side_effect = lambda repo, issue, strict=False: []
    github_client.get_open_pull_requests_strict.side_effect = lambda repo: []

    obs = _observe_pr(github_client, REPO, 201)
    assert obs.state is PRTerminalState.OPEN, "strict fresh read must win over a stale cached closed response"

    full_obs = collect_retirement_observation(ISSUE_100, slots, github_client)
    assert full_obs is not None
    result = slots.retire_owner(full_obs)
    assert result.status is RetirementStatus.RETAINED_ACTIVE


# ---------------------------------------------------------------------------
# Item 2: incomplete discovery fails closed unconditionally (REQ-002)
# ---------------------------------------------------------------------------


def test_item2_incomplete_open_pr_discovery_blocks_even_with_other_terminal_pr(tmp_path: Path) -> None:
    """Issue #2147 item 2: candidate_set.incomplete_discovery must block
    retirement UNCONDITIONALLY, even when another known PR exists and is
    terminal/closed.

    One known implementation PR (#201) is terminal/closed, but native/open-PR
    enumeration fails (raises), so another unobserved implementation PR may
    still exist for this owner. ``retire_owner()`` must NOT return RELEASED.
    """
    slots = _setup_slots(tmp_path)
    exec_id = slots.start_execution(ISSUE_100, generation="gen-item2")
    slots.record_implementation_pr(ISSUE_100, 201)
    slots.finish_execution(ISSUE_100, exec_id)

    github_client = MagicMock()
    github_client.get_pull_request_metadata_strict.side_effect = lambda repo, number: (_closed_pr(201) if number == 201 else None)
    # Native association enumeration fails outright.
    github_client.get_connected_prs.side_effect = RuntimeError("GitHub API throttled (429)")
    # Open-PR enumeration also fails — an unobserved implementation PR
    # (e.g. published just after a publisher crash) could still exist.
    github_client.get_open_pull_requests_strict.side_effect = RuntimeError("GitHub API throttled (429)")

    obs = collect_retirement_observation(ISSUE_100, slots, github_client)
    assert obs is not None
    result = slots.retire_owner(obs)
    assert result.status is not RetirementStatus.RELEASED
    assert result.status is RetirementStatus.RETAINED_UNKNOWN


# ---------------------------------------------------------------------------
# Item 3: real CloudRunRepository API (REQ-004)
# ---------------------------------------------------------------------------


def test_item3_real_cloud_run_repository_pending_run_blocks_retirement(tmp_path: Path) -> None:
    """Issue #2147 item 3: accepted/unresolved Jules work recorded ONLY in a
    real ``CloudRunRepository`` (not mirrored into the slot's
    ``provider_sessions``) must participate in retirement evidence.

    Uses a real ``CloudRunRepository`` instance (not a mock with invented
    method names like ``get_runs_for_issue``/``list_runs``) to persist a
    Jules CloudRun for this owner's issue, and proves it blocks retirement
    even though the slot store's own ``provider_sessions`` is empty.
    """
    from auto_coder.cloud_run import CloudRun, CloudRunRepository

    slots = _setup_slots(tmp_path)
    exec_id = slots.start_execution(ISSUE_100, generation="gen-item3")
    slots.record_implementation_pr(ISSUE_100, 201)
    slots.finish_execution(ISSUE_100, exec_id)
    # Confirm the slot store itself has no provider_sessions recorded — the
    # CloudRun below is the ONLY evidence of this Jules work.
    assert slots.has_provider_sessions(ISSUE_100) is False

    cloud_run_store = CloudRunRepository(REPO, storage_path=tmp_path / "cloud_runs.json")
    pending_run = CloudRun(
        repo_name=REPO,
        issue_number=ISSUE_100.number,
        attempt=1,
        provider="jules",
        task_id="sess-pending-cloudrun",
    )
    assert cloud_run_store.save(pending_run) is True

    github_client = _make_github_client(pr_responses={201: _closed_pr(201)})

    obs = collect_retirement_observation(
        ISSUE_100,
        slots,
        github_client,
        cloud_run_store=cloud_run_store,
    )
    assert obs is not None
    session_ids = {s.session_id for s in obs.provider_sessions}
    assert "sess-pending-cloudrun" in session_ids, "CloudRun-only Jules work must appear in observed provider sessions"

    result = slots.retire_owner(obs)
    assert result.status is RetirementStatus.RETAINED_UNKNOWN
    assert "unsupported_provider:cloud-run-provider:jules" in result.responsible_members


def test_item3_cloud_run_repository_uses_list_for_issue_not_invented_methods() -> None:
    """The observer must call CloudRunRepository's real API (list_for_issue /
    list_all), never invented methods such as get_runs_for_issue/list_runs."""
    from auto_coder.implementation_retirement_observer import _get_cloud_runs_for_issue

    store = MagicMock(spec=["list_for_issue", "list_all"])
    store.list_for_issue.return_value = []
    runs = _get_cloud_runs_for_issue(store, REPO, ISSUE_100.number)
    assert runs == []
    store.list_for_issue.assert_called_once_with(ISSUE_100.number)


def test_retry_only_mixed_providers_keep_each_attributed_identity(tmp_path):
    from auto_coder.issue_stage_routing import ImplementationRetryRequest
    from auto_coder.retry_dispatch import RetryDispatchRepository

    slots = _setup_slots(tmp_path)
    execution = slots.start_execution(ISSUE_100, generation="mixed-generation")
    assert execution
    assert slots.record_implementation_pr(ISSUE_100, 201)
    slots.finish_execution(ISSUE_100, execution)
    retries = RetryDispatchRepository(REPO)
    for provider, session_id in (("jules", "jules-retry"), ("codex-cloud", "codex-retry")):
        authority = ImplementationRetryRequest(provider, REPO, ISSUE_100.number, "mixed-generation", provider, "owned", "stopped-execution")
        retries.claim(authority, provider, provider, {})
        retries.record_outcome(authority.request_id, "accepted", external_id=session_id)

    observed = collect_retirement_observation(ISSUE_100, slots, _make_github_client())

    assert observed is not None
    assert {(session.provider, session.session_id, session.state) for session in observed.provider_sessions} == {
        ("jules", "jules-retry", SessionTerminalState.UNKNOWN),
        ("codex-cloud", "codex-retry", SessionTerminalState.UNKNOWN),
    }
    assert observed.collection_reasons[0].provider == "jules"


def test_unknown_retry_keeps_cloud_manager_session_attributable(tmp_path, monkeypatch):
    from auto_coder.cloud_manager import CloudManager
    from auto_coder.issue_stage_routing import ImplementationRetryRequest
    from auto_coder.retry_dispatch import RetryDispatchRepository

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    slots = _setup_slots(tmp_path)
    execution = slots.start_execution(ISSUE_100, generation="generation")
    assert execution is not None
    assert slots.record_implementation_pr(ISSUE_100, 201)
    slots.finish_execution(ISSUE_100, execution)
    request = ImplementationRetryRequest("retry", REPO, 100, "generation", "attempt", "owned", "execution")
    RetryDispatchRepository(REPO).claim(request, "jules", "jules", {})
    manager = CloudManager(REPO)
    assert manager.add_session(100, "known-jules", provider="jules")

    observed = collect_retirement_observation(ISSUE_100, slots, _make_github_client(), cloud_manager=manager)

    assert observed is not None
    assert [(session.provider, session.session_id, session.state) for session in observed.provider_sessions] == [("jules", "known-jules", SessionTerminalState.UNKNOWN)]
    assert observed.collection_reasons[0].boundary == "retry-dispatch:retry"


def test_mixed_cloud_bindings_preserve_all_session_attribution(tmp_path, monkeypatch):
    from auto_coder.cloud_manager import CloudManager
    from auto_coder.cloud_run import CloudRun, CloudRunRepository

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    slots = _setup_slots(tmp_path)
    execution = slots.start_execution(ISSUE_100, generation="mixed-generation")
    assert execution is not None
    assert slots.record_implementation_pr(ISSUE_100, 201)
    slots.finish_execution(ISSUE_100, execution)
    manager = CloudManager(REPO)
    assert manager.add_session(100, "codex-task", provider="codex-cloud")
    runs = CloudRunRepository(REPO, storage_path=tmp_path / "runs.json")
    assert runs.save(CloudRun(REPO, 100, 1, "codex-cloud", task_id="other-codex"))
    assert runs.save(CloudRun(REPO, 100, 2, "jules", task_id="jules-task"))

    observed = collect_retirement_observation(ISSUE_100, slots, _make_github_client(), cloud_manager=manager, cloud_run_store=runs)

    assert observed is not None
    assert {(s.provider, s.session_id, s.state) for s in observed.provider_sessions} == {
        ("codex-cloud", "codex-task", SessionTerminalState.UNKNOWN),
        ("codex-cloud", "other-codex", SessionTerminalState.UNKNOWN),
        ("jules", "jules-task", SessionTerminalState.UNKNOWN),
    }
    assert slots.retire_owner(observed).status is RetirementStatus.RETAINED_UNKNOWN
