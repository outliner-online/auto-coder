"""Negative dependency observations, durable wakeup, and worker admission."""

from unittest.mock import MagicMock

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.dependency_observation_cache import DependencyObservationCache
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity


def issue(number=2019, state="open", body="Parent-Issue: #2016\nBlocked-By: #2018", updated="2026-09-12T10:00:00Z"):
    return {"number": number, "title": "Example", "body": body, "state": state, "updated_at": updated}


def test_trust_is_per_issue_and_restart_discards_it():
    cache = DependencyObservationCache()
    assert cache.get("owner/repo", 2019) is None
    assert cache.observe("owner/repo", issue(), version=0)
    assert cache.observe("owner/repo", issue(2018))
    assert cache.waiting_on("owner/repo", 2019) == (2018,)
    cache.observe("owner/repo", issue(2020))
    assert cache.waiting_on("owner/repo", 2019) == (2018,)
    assert cache.waiting_on("another/repo", 2019) == ()
    assert DependencyObservationCache().waiting_on("owner/repo", 2019) == ()


def test_close_edit_and_reopen_change_negative_evidence():
    cache = DependencyObservationCache()
    cache.observe("r", issue())
    cache.observe("r", issue(2018))
    cache.observe("r", issue(2018, state="closed", updated="2026-09-12T10:01:00Z"))
    assert cache.waiting_on("r", 2019) == ()
    cache.observe("r", issue(2018, updated="2026-09-12T10:02:00Z"))
    assert cache.waiting_on("r", 2019) == (2018,)
    cache.observe("r", issue(body="Parent-Issue: #2016\nBlocked-By:", updated="2026-09-12T10:03:00Z"))
    assert cache.waiting_on("r", 2019) == ()


def test_old_and_equal_timestamp_conflicts_require_refetch():
    cache = DependencyObservationCache()
    cache.observe("r", issue())
    cache.observe("r", issue(state="closed"))
    assert cache.get("r", 2019) is None
    cache.observe("r", issue())
    assert cache.get("r", 2019) is None
    cache.observe("r", issue(), version=cache.version("r", 2019))
    assert cache.get("r", 2019).state == "open"
    cache.observe("r", issue(updated="2026-09-12T09:00:00Z"))
    assert cache.get("r", 2019) is None


def test_webhook_fences_rest_read_in_flight():
    cache = DependencyObservationCache()
    version = cache.version("r", 2019)
    cache.observe("r", issue(state="closed"))
    assert not cache.observe("r", issue(), version=version)
    assert cache.get("r", 2019).state == "closed"


def test_expiry_and_replay_cannot_extend_trust(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("auto_coder.dependency_observation_cache.time.monotonic", lambda: clock[0])
    # The dataclass factory is bound at definition; explicitly control stored time.
    cache = DependencyObservationCache()
    cache.observe("r", issue())
    observed = cache.get("r", 2019)
    clock[0] = observed.observed_at + 301
    cache.observe("r", issue())
    assert cache.get("r", 2019) is None


@pytest.mark.parametrize("body", ["Blocked-By: #2018", "Parent-Issue: #2016\nBlocked-By: nonsense", "Parent-Issue: #2016\nBlocked-By: #2019"])
def test_invalid_or_self_dependency_never_refuses(body):
    cache = DependencyObservationCache()
    cache.observe("r", issue(body=body))
    cache.observe("r", issue(2018))
    assert cache.waiting_on("r", 2019) == ()


def engine_with_claim(tmp_path):
    engine = AutomationEngine(MagicMock(), AutomationConfig(repo_name="owner/repo"))
    engine._route_issue_stages_authoritatively = MagicMock()
    engine.invalidations = DurableInvalidationQueue(tmp_path / "invalidations.sqlite3")
    identity = EntityIdentity("owner/repo", "issue", 2019)
    engine.invalidations.invalidate(identity)
    claim = engine.invalidations.claim("owner/repo")
    assert engine.invalidations.begin_processing(claim)
    return engine, identity, claim


@pytest.mark.parametrize("observation", ["cold", "open", "closed", "other-repository", "conflict", "expired"])
def test_only_current_native_closure_can_release_waiting_implementation(tmp_path, monkeypatch, _use_real_commands, observation):
    from auto_coder.automation_config import Candidate, CandidateProcessingResult
    from tests.test_managed_family_admission import PRODUCT, Scenario

    family = Scenario(tmp_path, monkeypatch)
    family.adopt((13,))
    family.adopt((11, 12))
    engine = AutomationEngine(family.github, AutomationConfig(repo_name=PRODUCT))
    engine._is_issue_author_allowed = lambda _: True
    family.github.get_item_type_strict = lambda *_: "issue"
    dispatch = MagicMock(return_value=CandidateProcessingResult("issue", 13, success=True))
    engine._process_single_candidate_reserved = dispatch
    cache = engine.dependency_observations
    if observation != "cold":
        repository = "other/repo" if observation == "other-repository" else PRODUCT
        for number in (11, 12):
            evidence = dict(family.github.issues[number], state="closed" if observation == "closed" else "open")
            cache.observe(repository, evidence)
            if observation == "conflict":
                cache.observe(repository, dict(evidence, state="closed"))
            elif observation == "expired":
                object.__setattr__(cache.get(repository, number), "observed_at", -1000.0)

    def process():
        return engine._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(family.github.issues[13]), 0), engine.config)

    assert not process().success
    family.github.issues[11]["state"] = "closed"
    assert not process().success
    dispatch.assert_not_called()
    family.github.issues[12]["state"] = "closed"
    assert process().success
    dispatch.assert_called_once()


def test_dependency_wakeup_preserves_rate_limit_guard(tmp_path):
    engine, identity, claim = engine_with_claim(tmp_path)
    engine.invalidations.defer(claim, "rate_limit_cooldown", 9999999999)
    engine.invalidations.wake_dependency_waiters("owner/repo")
    assert engine.invalidations.get_deferred(identity).retry_not_before == 9999999999
    assert engine.invalidations.claim("owner/repo") is None


def test_closed_dependency_requires_normal_admission(tmp_path):
    engine, identity, claim = engine_with_claim(tmp_path)
    engine.dependency_observations.observe("owner/repo", issue())
    engine.dependency_observations.observe("owner/repo", issue(2018, state="closed"))
    assert engine._defer_observed_dependency_wait("owner/repo", 2019, claim) is False
    assert engine.invalidations.get_deferred(identity) is None
    assert engine.github.mock_calls == []


def test_malformed_webhook_invalidates_only_affected_issue():
    cache = DependencyObservationCache()
    cache.observe("r", issue())
    cache.observe("r", issue(2018))
    assert cache.observe("r", {"number": 2018, "state": "closed"}) is False
    assert cache.get("r", 2018) is None
    assert cache.get("r", 2019) is not None
    assert cache.waiting_on("r", 2019) == ()


@pytest.mark.parametrize("number", [2019, 2018])
def test_missing_issue_falls_through_to_authoritative_classification(tmp_path, number):
    engine, identity, claim = engine_with_claim(tmp_path)
    if number == 2018:
        engine.dependency_observations.observe("owner/repo", issue())
    response = httpx.Response(404, request=httpx.Request("GET", f"https://api.github.com/repos/owner/repo/issues/{number}"))
    engine.github.get_issue_dispatch_snapshot_strict.side_effect = httpx.HTTPStatusError("Not found", request=response.request, response=response)
    assert engine._defer_observed_dependency_wait("owner/repo", 2019, claim) is False
    assert engine.invalidations.get_deferred(identity) is None
