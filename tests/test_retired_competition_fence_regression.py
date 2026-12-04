"""Historical competition fence across restart and PR boundaries."""

from pathlib import Path
from unittest.mock import Mock, patch

from auto_coder import merge_operation_adapter
from auto_coder.automation_config import AutomationConfig, PRProcessingOutcome
from auto_coder.pr_processor import process_pull_request
from auto_coder.speculative_jules_lifecycle import (
    RefreshingSpeculativeClassifier,
    SpeculativeCleanupStore,
    SpeculativeJulesLifecycle,
    configure_speculative_jules_lifecycle,
    consume_due_speculative_work,
)
from tests.pr_automation_fakes import install_pr_history


def test_restarted_persisted_generation_fences_ingress_and_final_merge_transport(tmp_path: Path) -> None:
    """REQ-006: exercise both production boundaries from durable retired state."""
    from auto_coder.jules_candidate_observation import (
        ArtifactClassification,
        CandidateObservation,
        CandidateObservationStore,
        EvidenceStatus,
        JulesCandidateObservationAdapter,
        PullRequestIdentity,
        VerifiedPullRequest,
    )
    from auto_coder.jules_competition_ledger import (
        AcceptanceRecord,
        CandidateBindingObservation,
        JulesCompetitionLedger,
        SpeculativeGenerationBundle,
    )
    from auto_coder.pr_processor import _merge_pr
    from auto_coder.speculative_jules_lifecycle import RetiredJulesReader

    repository = "owner/repo"
    issue_number = 7
    ledger_path = tmp_path / "competition.db"
    observation_path = tmp_path / "observations.db"
    ledger = JulesCompetitionLedger(ledger_path)
    created = ledger.create_generation(
        repository,
        issue_number,
        "create",
        0,
        SpeculativeGenerationBundle(
            candidate_ids=("selected", "loser"),
            issue_oracle_snapshot="requirements-v1",
            issue_oracle_fingerprint="oracle-v1",
            source_branch="main",
        ),
    )
    generation_id = created.generation_id
    assert generation_id is not None
    epoch = created.snapshot.epoch
    store = CandidateObservationStore(observation_path)
    for candidate_id, pr_number in (("selected", 41), ("loser", 42)):
        claimed = ledger.claim_candidate_submission(repository, issue_number, generation_id, candidate_id, f"claim-{candidate_id}", epoch)
        accepted = ledger.record_candidate_accepted(
            repository,
            issue_number,
            generation_id,
            candidate_id,
            f"accept-{candidate_id}",
            claimed.snapshot.epoch,
            "jules",
            f"session-{candidate_id}",
        )
        epoch = accepted.snapshot.epoch
        scope = store.scope(repository, issue_number, generation_id, candidate_id)
        read_id = store.begin_read(scope)
        artifact = VerifiedPullRequest(
            PullRequestIdentity(repository, pr_number),
            repository,
            f"candidate-{candidate_id}",
            f"head-{pr_number}",
            repository,
            "main",
            "base-sha",
        )
        assert store.publish(
            scope,
            CandidateObservation(
                repository,
                issue_number,
                generation_id,
                candidate_id,
                "jules",
                f"session-{candidate_id}",
                read_id,
                evidence_status=EvidenceStatus.KNOWN,
                artifacts=(artifact,),
            ),
        )
        bound = ledger.record_candidate_binding(
            repository,
            issue_number,
            generation_id,
            candidate_id,
            f"bind-{candidate_id}",
            epoch,
            CandidateBindingObservation(repository, pr_number, f"head-{pr_number}", "base-sha"),
        )
        epoch = bound.snapshot.epoch

    selected = ledger.select_winner(
        repository,
        issue_number,
        generation_id,
        "selected",
        "select",
        epoch,
        AcceptanceRecord(
            repository,
            generation_id,
            "selected",
            repository,
            41,
            "head-41",
            "base-sha",
            "oracle-v1",
            1,
            1,
            0,
        ),
    )
    assert selected.selected

    # Reopen both durable stores to model daemon restart. The retired reader is
    # deliberately incapable of Jules GET/list traffic.
    strict_prs = {
        41: {
            "number": 41,
            "body": "Closes #7",
            "user": {"login": "google-labs-jules[bot]", "type": "Bot"},
            "head": {"repo": {"full_name": repository}, "ref": "candidate-selected", "sha": "changed-head"},
            "base": {"repo": {"full_name": repository}, "ref": "main", "sha": "base-sha"},
        },
        42: {
            "number": 42,
            "body": "Closes #7",
            "changed_files": 1,
            "user": {"login": "google-labs-jules[bot]", "type": "Bot"},
            "head": {"repo": {"full_name": repository}, "ref": "candidate-loser", "sha": "head-42"},
            "base": {"repo": {"full_name": repository}, "ref": "main", "sha": "base-sha"},
        },
        50: {
            "number": 50,
            "state": "open",
            "body": "<!-- auto-coder:local -->",
            "changed_files": 1,
            "user": {"login": "octocat", "type": "User"},
            "head": {"repo": {"full_name": repository}, "ref": "ordinary", "sha": "head-50"},
            "base": {"repo": {"full_name": repository}, "ref": "main", "sha": "base-sha"},
        },
        51: {
            "number": 51,
            "body": "",
            "changed_files": 1,
            "user": {"login": "other-human", "type": "User"},
            "head": {"repo": {"full_name": repository}, "ref": "unknown", "sha": "head-51"},
            "base": {"repo": {"full_name": repository}, "ref": "main", "sha": "base-sha"},
        },
    }
    github = Mock(token="token")
    install_pr_history(github, lambda _repo, number: strict_prs[number]["head"]["sha"])
    github.get_pull_request_metadata_strict.side_effect = lambda _repo, number: strict_prs[number]
    restarted_ledger = JulesCompetitionLedger(ledger_path)
    retired_reader = Mock(wraps=RetiredJulesReader())
    restarted_adapter = JulesCandidateObservationAdapter(
        restarted_ledger,
        CandidateObservationStore(observation_path),
        retired_reader,
        github,
    )
    restarted = SpeculativeJulesLifecycle(
        RefreshingSpeculativeClassifier(restarted_adapter, restarted_ledger),
        SpeculativeCleanupStore(tmp_path / "cleanup.db"),
    )

    configure_speculative_jules_lifecycle(restarted)
    try:
        enqueue_issue = Mock()
        enqueue_pr = Mock()
        assert consume_due_speculative_work(repository, github, enqueue_issue, enqueue_pr) == (0, 0)
        enqueue_issue.assert_not_called()
        enqueue_pr.assert_not_called()
        github.close_pr.assert_not_called()
        green_ci = Mock(success=True, in_progress=False)
        with patch("auto_coder.pr_processor._check_github_actions_status", return_value=green_ci) as check_ci:
            loser = process_pull_request(github, AutomationConfig(), repository, strict_prs[42])
        assert loser.outcome is PRProcessingOutcome.DEFERRED
        assert "retired artifact fenced" in loser.actions_taken[0]
        # Even a green retired loser is fenced before CI can grant authority.
        check_ci.assert_not_called()
        github.close_pr.assert_not_called()

        # A durable winner whose accepted head no longer matches is fenced at
        # ingress, before CI, review, or any other ordinary PR effect.
        with patch("auto_coder.pr_processor._check_github_actions_status", return_value=green_ci) as check_ci:
            stale_selected = process_pull_request(github, AutomationConfig(), repository, strict_prs[41])
        assert stale_selected.outcome is PRProcessingOutcome.DEFERRED
        assert "stale or invalidated" in stale_selected.actions_taken[0]
        check_ci.assert_not_called()

        # A changed Issue invalidates the selected acceptance even when the
        # PR head still matches the originally accepted pair.
        strict_prs[41]["head"]["sha"] = "head-41"
        github.get_issue.return_value = {"state": "open", "body": "changed requirements"}
        with patch("auto_coder.pr_processor._check_github_actions_status", return_value=green_ci) as check_ci:
            stale_issue = process_pull_request(github, AutomationConfig(), repository, strict_prs[41])
        assert stale_issue.outcome is PRProcessingOutcome.DEFERRED
        assert "stale or invalidated" in stale_issue.actions_taken[0]
        check_ci.assert_not_called()
        strict_prs[41]["head"]["sha"] = "changed-head"

        # A local publication marker establishes the unrelated control.
        ordinary_result = process_pull_request(github, AutomationConfig(), repository, strict_prs[50])
        assert all("Speculative Jules" not in action for action in ordinary_result.actions_taken)
        assert process_pull_request(github, AutomationConfig(), repository, strict_prs[51]).outcome is PRProcessingOutcome.DEFERRED

        from auto_coder.merge_operation_state import MergeOperationStore

        metadata_api = Mock()
        metadata_api.pulls.get.side_effect = lambda _owner, _repo, number: strict_prs[number]
        outbound_api = Mock()
        outbound_api.pulls.merge.return_value = {"merged": True, "sha": "merged-sha"}
        merge_store = MergeOperationStore(db_path=tmp_path / "merge-operations.db")
        with (
            patch("auto_coder.util.gh_cache.get_ghapi_client", return_value=metadata_api),
            patch.object(merge_operation_adapter, "get_ghapi_client", return_value=outbound_api),
            patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=merge_store),
            patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("auto_coder.pr_processor._resolve_pr_issue_numbers", return_value=[issue_number]),
            patch("auto_coder.pr_processor._close_linked_issues"),
        ):
            github.get_issue.return_value = {"state": "open", "body": "requirements-v1"}
            # Both historical artifacts reach the real final entry and are
            # refused before the durable adapter can dispatch a mutation.
            assert _merge_pr(repository, 42, {}, AutomationConfig(), github_client=github) is False
            assert _merge_pr(repository, 41, {}, AutomationConfig(), github_client=github) is False
            assert _merge_pr(repository, 51, {}, AutomationConfig(), github_client=github) is False
            outbound_api.pulls.merge.assert_not_called()

            # The proven-unrelated control traverses the same final gate and
            # reaches the actual durable merge adapter transport exactly once.
            assert _merge_pr(repository, 50, {}, AutomationConfig(), github_client=github) is True

        outbound_api.pulls.merge.assert_called_once_with("owner", "repo", 50, merge_method="squash", sha="head-50")

        # A surviving ledger binding must remain authoritative even if the
        # separate observation database has been lost after restart.
        missing_observations = JulesCandidateObservationAdapter(restarted_ledger, CandidateObservationStore(tmp_path / "missing.db"), RetiredJulesReader(), github)
        configure_speculative_jules_lifecycle(
            SpeculativeJulesLifecycle(
                RefreshingSpeculativeClassifier(missing_observations, restarted_ledger),
                SpeculativeCleanupStore(tmp_path / "cleanup.db"),
            )
        )
        strict_prs[42]["user"] = {"login": "octocat", "type": "User"}
        assert process_pull_request(github, AutomationConfig(), repository, strict_prs[42]).outcome is PRProcessingOutcome.DEFERRED
        with (
            patch("auto_coder.util.gh_cache.get_ghapi_client", return_value=metadata_api),
            patch.object(merge_operation_adapter, "get_ghapi_client", return_value=outbound_api),
            patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=merge_store),
            patch("auto_coder.pr_processor._resolve_pr_issue_numbers", return_value=[issue_number]),
        ):
            assert _merge_pr(repository, 42, {}, AutomationConfig(), github_client=github) is False
        outbound_api.pulls.merge.assert_called_once()

        # Neither a strict human author nor an empty replacement ledger proves
        # that the retained candidate is unrelated. Remove its Issue hint to
        # ensure the persisted observation, rather than request metadata, is
        # what an empty replacement ledger would otherwise lose.
        strict_prs[42]["body"] = ""

        class UnavailableLedger:
            def list_issue_numbers(self, _repository: str) -> tuple[int, ...]:
                raise OSError("offline")

        assert restarted_adapter.store.has_retired_pr_association(repository, repository, 42) is True
        replacement_empty_ledger = JulesCompetitionLedger(tmp_path / "replacement-empty-ledger.db")
        assert replacement_empty_ledger.list_issue_numbers(repository) == ()
        partial_ledger = JulesCompetitionLedger(tmp_path / "partial-ledger.db")
        partial_ledger.create_generation(repository, 8, "partial", 0, SpeculativeGenerationBundle(candidate_ids=("other",), issue_oracle_snapshot="other", issue_oracle_fingerprint="other", source_branch="main"))
        partial_adapter = JulesCandidateObservationAdapter(partial_ledger, restarted_adapter.store, RetiredJulesReader(), github)
        _, partial_result = RefreshingSpeculativeClassifier(partial_adapter, partial_ledger).classify_pr(repository, repository, 42, independently_unrelated=True)
        assert partial_result.classification is ArtifactClassification.UNKNOWN
        for uncertain_ledger in (UnavailableLedger(), replacement_empty_ledger):
            configure_speculative_jules_lifecycle(
                SpeculativeJulesLifecycle(
                    RefreshingSpeculativeClassifier(restarted_adapter, uncertain_ledger),
                    SpeculativeCleanupStore(tmp_path / "cleanup.db"),
                )
            )
            assert process_pull_request(github, AutomationConfig(), repository, strict_prs[42]).outcome is PRProcessingOutcome.DEFERRED
            with (
                patch("auto_coder.util.gh_cache.get_ghapi_client", return_value=metadata_api),
                patch.object(merge_operation_adapter, "get_ghapi_client", return_value=outbound_api),
                patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=merge_store),
                patch("auto_coder.pr_processor._resolve_pr_issue_numbers", return_value=[]),
            ):
                assert _merge_pr(repository, 42, {}, AutomationConfig(), github_client=github) is False
        outbound_api.pulls.merge.assert_called_once()
    finally:
        configure_speculative_jules_lifecycle(None)

    github.close_pr.assert_not_called()
    retired_reader.get_session.assert_not_called()
