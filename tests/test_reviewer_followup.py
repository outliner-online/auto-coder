"""Production validation entry with retained reviewer and synthetic transport."""

import json
import sqlite3
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from auto_coder import adversarial_validator as validator
from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.automation_config import AutomationConfig
from auto_coder.reviewer_followup import FollowupRefused, ReviewerFollowup, ReviewTarget
from auto_coder.reviewer_session_registry import ReviewerSessionRegistry
from tests.test_adversarial_test_oracle_gaps import context, gap_payload, parsed_result, prior_session, validation_response


@pytest.fixture
def review(tmp_path, monkeypatch):
    repository = "owner/repo"
    attempts = AdversarialValidationAttemptRepository(repository, tmp_path / "attempts.json")
    attempt = attempts.start(1, "sha-a")
    target = ReviewTarget(repository, 1, "sha-a", attempt.attempt_id)
    controller = ReviewerFollowup(attempts, attempt.attempt_id, lambda user, scope: user == "operator")
    snapshot = context()
    snapshot.repo_name = repository
    snapshot.pr_number = 1
    snapshot.validation_snapshot = "snapshot"
    snapshot.issue_context = "Linked issue"
    snapshot.adopted_specification_id = "adopted"
    monkeypatch.setattr(validator, "build_adversarial_validation_context", lambda *a, **kw: snapshot)
    registry = ReviewerSessionRegistry(tmp_path / "sessions.json")
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "muse", "strong")
    manager._last_session_id = "retained"
    manager.provider_manager.get_current_provider_name.return_value = "primary"
    manager.provider_manager.get_last_used_provider_name.return_value = "primary"
    manager.get_last_session_id.return_value = "retained"
    manager._get_or_create_client.return_value.supports_retained_local_continuation = True
    manager.has_retained_local_session.return_value = True
    github = MagicMock()
    pr = {"number": 1, "head": {"sha": "sha-a"}, "state": "open"}
    github.get_pull_request_metadata_strict.return_value = pr
    fresh = MagicMock()
    monkeypatch.setattr(validator, "run_llm_prompt", fresh)

    def run(original, reply, handle=controller):
        fresh.return_value = original
        manager.continue_session.return_value = reply
        return validator.run_adversarial_validation(repository, pr, AutomationConfig(), github_client=github, backend_manager=manager, session_registry=registry, defer_session_persistence=True, followup=handle)

    return run, controller, target, manager, github, fresh, registry


def new_gap():
    gap = gap_payload()
    del gap["gap_id"]
    return gap


def test_operator_entry(review):
    run, controller, target, manager, github, fresh, registry = review
    original = run("invalid", validation_response(new_gap()))
    before = controller.attempts.get(target.attempt_id)
    with pytest.raises(PermissionError):
        controller.follow_up("guest", target, "clarify")
    for wrong in [replace(target, repository="other/repo"), replace(target, pr_number=2), replace(target, head_sha="other"), replace(target, attempt_id="missing")]:
        with pytest.raises(FollowupRefused):
            controller.follow_up("operator", wrong, "clarify")
    manager.continue_session.assert_not_called()
    github.get_pull_request_metadata_strict.assert_not_called()
    result = controller.follow_up("operator", target, "clarify")
    assert result.result == "NEEDS_TESTS"
    assert original.result == "ERROR"
    assert controller.attempts.get(target.attempt_id) == before
    assert registry.sessions_for_pr(target.repository, 1) == []
    with pytest.raises(FollowupRefused, match="already"):
        controller.follow_up("operator", target, "clarify")
    manager.continue_session.assert_called_once_with("retained", "clarify", is_noedit=True, single_delivery=True)
    assert fresh.call_count == 1


@pytest.mark.parametrize("cause", ["missing", "unsupported", "released", "changed", "provider", "uncertain"])
def test_operator_refusals(review, cause):
    run, controller, target, manager, github, fresh, registry = review
    if cause == "missing":
        manager._last_session_id = ""
    elif cause == "unsupported":
        manager._get_or_create_client.return_value.supports_retained_local_continuation = False
    elif cause == "released":
        manager.has_retained_local_session.return_value = False
    elif cause == "provider":
        manager.provider_manager.get_current_provider_name.return_value = "other"
    elif cause == "changed":
        github.get_pull_request_metadata_strict.return_value = {"number": 1, "state": "open", "head": {"sha": "different"}}
    else:
        manager.continue_session.side_effect = TimeoutError()
    run("invalid", "invalid")
    with pytest.raises(TimeoutError if cause == "uncertain" else FollowupRefused):
        controller.follow_up("operator", target, "clarify")
    restarted = ReviewerFollowup(controller.attempts, target.attempt_id, lambda user, scope: True)
    with pytest.raises(FollowupRefused, match="No live"):
        restarted.follow_up("operator", target, "clarify")
    if cause == "uncertain":
        with pytest.raises(FollowupRefused, match="already"):
            controller.follow_up("operator", target, "clarify")
    assert manager.continue_session.call_count == int(cause == "uncertain")
    assert fresh.call_count == 1


def test_one_format_correction_after_restart(review):
    run, controller, target, manager, github, fresh, registry = review
    original = validation_response(dict(new_gap(), gap_id=None))
    reply = validation_response(new_gap())
    result = run(original, reply)
    assert result.result == "NEEDS_TESTS"
    assert result.test_oracle_gaps[0].gap_id == gap_payload()["gap_id"]
    restarted = ReviewerFollowup(AdversarialValidationAttemptRepository(target.repository, controller.attempts.storage_path), target.attempt_id)
    assert run(original, reply, restarted).result == "ERROR"
    manager.continue_session.assert_called_once_with("retained", "For new gaps, omit `gap_id`. For existing gaps, return the exact recorded ID as a string. Do not change the findings, evidence, verdict, or other fields.", is_noedit=True, single_delivery=True)
    fresh.assert_called_once()
    with sqlite3.connect(controller.database) as db:
        assert db.execute("SELECT attempt, original, category, reason, reply, outcome FROM turns").fetchall() == [(target.attempt_id, original, "schema_error", "gap_id must be a string", reply, "NEEDS_TESTS")]


@pytest.mark.parametrize("change", ["valid", "incomplete", "wrong", "invented", "omitted", "second_invalid", "evidence", "verdict", "head", "spec", "released"])
def test_recorded_gap_format_only(review, change):
    run, controller, target, manager, github, fresh, registry = review
    gap = gap_payload()
    second = gap_payload(boundary="another")
    saved = prior_session(parsed_result(gap).test_oracle_gaps[0])
    if change in {"wrong", "incomplete"}:
        saved.test_oracle_gaps.append(parsed_result(second).test_oracle_gaps[0])
    saved.backend_type = "muse"
    saved.adopted_specification_id = "adopted"
    registry.save(saved)
    manager.has_retained_local_session.side_effect = lambda sid: sid == "retained" and change != "released"
    original = validation_response(dict(gap, gap_id=123))
    body = json.loads(validation_response(gap))
    if change in {"wrong", "invented", "second_invalid"}:
        body["test_oracle_gaps"][0]["gap_id"] = {"wrong": second["gap_id"], "invented": "TOG-bad", "second_invalid": False}[change]
    elif change == "omitted":
        del body["test_oracle_gaps"][0]["gap_id"]
    elif change == "evidence":
        body["requirement_coverage"][0]["evidence"] = "different"
    elif change == "verdict":
        body["result"] = "NEEDS_TESTS"
    elif change == "head":
        github.get_pull_request_metadata_strict.side_effect = [github.get_pull_request_metadata_strict.return_value, {"number": 1, "state": "open", "head": {"sha": "changed"}}]
    elif change == "spec":
        with pytest.MonkeyPatch.context() as patch:
            previous = validator.build_adversarial_validation_context
            patch.setattr(validator, "build_adversarial_validation_context", lambda *a, **kw: replace(previous(), adopted_specification_id="other") if kw.get("bypass_cache") else previous())
            assert run(original, json.dumps(body)).result == "ERROR"
            manager.continue_session.assert_not_called()
        return
    result = run(original, json.dumps(body))
    if change == "valid":
        assert result.result == "NEEDS_TESTS", (result.summary, result.diagnostic_reason)
        assert result.test_oracle_gaps[0].gap_id == gap["gap_id"]
    elif change == "incomplete":
        assert result.result == "BLOCKED"
        assert second["gap_id"] in result.diagnostic_reason
    else:
        assert (result.result, result.diagnostic_reason) == ("ERROR", "gap_id must be a string")
    assert manager.continue_session.call_count == int(change != "released")
    fresh.assert_called_once()


@pytest.mark.parametrize("response", ["gap_id must be a string", validation_response(dict(new_gap(), status=False)), validation_response(new_gap())])
def test_unrelated_diagnostics_do_not_send(review, response):
    run, controller, target, manager, github, fresh, registry = review
    run(response, "")
    manager.continue_session.assert_not_called()
    github.get_pull_request_metadata_strict.assert_not_called()
