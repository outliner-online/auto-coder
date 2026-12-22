"""External review intake retains identities without inventing Issue contracts."""

from dataclasses import replace

import pytest

from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.external_review_feedback import retain_external_review_feedback
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment


def test_external_comment_identity_survives_edit_head_and_restart(tmp_path):
    path = tmp_path / "blockers.sqlite3"
    comment = ReviewThreadComment(database_id=4191399314, body="Revert nullable boolean defaults", author_login="human")
    thread = ReviewThread(id="external-thread", comments=[comment])
    ids = retain_external_review_feedback(CanonicalPRBlockerLedger(path), "owner/repo", 5467, thread, comment, "head-1")
    assert len(ids) == 1
    assert ids[0].startswith("blk_")
    edited = replace(comment, body="Please revert the unrelated default change")
    replay = retain_external_review_feedback(CanonicalPRBlockerLedger(path), "owner/repo", 5467, replace(thread, comments=[edited]), edited, "head-2")
    assert replay == ids
    snapshot = CanonicalPRBlockerLedger(path).get_snapshot("https://api.github.com", "owner/repo", 5467)
    assert len(snapshot.blockers) == 1
    blocker = snapshot.get_blocker(ids[0])
    assert blocker.accepted_scope.description == comment.body
    assert blocker.qualified_requirements == ()
    assert blocker.original_objective_anchor is None
    assert snapshot.get_blockers_for_alias("github_root_comment", "4191399314") == (blocker,)
    assert snapshot.get_blockers_for_alias("github_thread", "external-thread") == (blocker,)


def test_identical_text_distinct_comments_and_repositories_have_distinct_ids(tmp_path):
    ledger = CanonicalPRBlockerLedger(tmp_path / "blockers.sqlite3")
    first = ReviewThreadComment(database_id=1, body="Same feedback")
    second = replace(first, database_id=2)
    thread = ReviewThread(id="thread", comments=[first, second])
    first_ids = retain_external_review_feedback(ledger, "owner/repo", 1, thread, first, "head")
    second_ids = retain_external_review_feedback(ledger, "owner/repo", 1, thread, second, "head")
    other_ids = retain_external_review_feedback(ledger, "other/repo", 1, thread, first, "head")
    assert len(set(first_ids + second_ids + other_ids)) == 3
    snapshot = ledger.get_snapshot("https://api.github.com", "owner/repo", 1)
    assert tuple(b.blocker_id for b in snapshot.get_blockers_for_alias("github_thread", "thread")) == first_ids


@pytest.mark.parametrize("resolved,truncated,body", [(True, False, "Feedback"), (False, True, "Feedback"), (False, False, ""), (False, False, "### Auto-Coder adversarial finding\nmanaged")])
def test_ineligible_comments_are_not_admitted(tmp_path, resolved, truncated, body):
    comment = ReviewThreadComment(database_id=1, body=body)
    thread = ReviewThread(id="thread", is_resolved=resolved, comments_truncated=truncated, comments=[comment])
    ledger = CanonicalPRBlockerLedger(tmp_path / "blockers.sqlite3")
    assert retain_external_review_feedback(ledger, "owner/repo", 1, thread, comment, "head") == ()


def test_parallel_intake_allocates_one_identity(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "blockers.sqlite3"
    comment = ReviewThreadComment(database_id=1, body="Preserve source-data semantics")
    thread = ReviewThread(id="thread", comments=[comment])

    def admit(_index):
        return retain_external_review_feedback(CanonicalPRBlockerLedger(path), "owner/repo", 1, thread, comment, "head")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(admit, range(8)))
    assert len(set(results)) == 1
    assert len(results[0]) == 1
    snapshot = CanonicalPRBlockerLedger(path).get_snapshot("https://api.github.com", "owner/repo", 1)
    assert len(snapshot.blockers) == 1


@pytest.mark.parametrize("available", [False, True])
def test_local_external_scope_precedes_contract_resolution(tmp_path, monkeypatch, available):
    from unittest.mock import MagicMock, call, patch

    from auto_coder import pr_processor
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.util.gh_cache import PullRequestRoutingMetadata

    repo = "owner/repo"
    client = MagicMock()
    pr = {"number": 5467, "base": {"ref": "main"}, "head": {"ref": "feature", "sha": "a" * 40}}
    evidence = PullRequestRoutingMetadata("https://api.github.com", repo, 5467, "open", "<!-- auto-coder:local-llm -->", repo, "feature", "a" * 40)
    route = pr_processor.ReviewRepairRouteDecision(pr_processor.ReviewRepairRouteDisposition.LOCAL_REQUIRED, "local", evidence)
    comment = ReviewThreadComment(database_id=4191399314, body="Revert nullable boolean defaults", author_login="human")
    thread = ReviewThread(id="external-thread", comments=[comment])
    ledger = CanonicalPRBlockerLedger(tmp_path / "blockers.sqlite3")
    monkeypatch.setattr(pr_processor, "CanonicalPRBlockerLedger", lambda: ledger)
    monkeypatch.setattr(pr_processor, "_select_review_repair_route", lambda *_args: route)
    if not available:
        monkeypatch.setattr(pr_processor, "render_bounded_repair_payload", lambda _bundle: "")
    with (
        patch("auto_coder.managed_implementation_contract.ManagedImplementationContracts") as contracts,
        patch("auto_coder.local_review_repair.admit_local_repair_allowance", return_value=(object(), "")) as allowance,
        patch("auto_coder.local_review_repair.select_local_review_repair_candidates", return_value=["codex"]),
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as offer,
    ):
        contracts.return_value.resolve_pr.return_value.render.return_value = "Adopted contract"
        contracts.return_value.resolve_pr.return_value.adoption.adoption_id = "fixture-adoption"
        result = pr_processor._delegate_cloud_review_thread_repair(repo, pr, client, (thread,), AutomationConfig())
    if not available:
        assert list(result) == ["Local review repair was not admitted for PR #5467: external feedback scope is unavailable"]
        contracts.assert_not_called()
        client.get_pull_request_metadata_strict.assert_not_called()
        allowance.assert_not_called()
        offer.assert_not_called()
        return
    assert contracts.return_value.resolve_pr.call_args_list == [call(repo, 5467), call(repo, 5467, require_managed=False)]
    offer.assert_called_once()
    prompt = offer.call_args.args[0].prompt
    (blocker,) = ledger.get_snapshot(evidence.api_origin, repo, 5467).blockers
    assert blocker.blocker_id in prompt and comment.body in prompt and "Adopted contract" in prompt
