"""Real Strong acceptance -> authenticated canonical roots -> ordinary native send."""

import hashlib
import json
import multiprocessing
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from unittest.mock import MagicMock, patch

import httpx
import pytest

from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_cloud_client import _codex_followup_state_path
from auto_coder.codex_wham_client import FollowUpDeliveryOutcome, FollowUpDeliveryResult
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.pr_processor import _cloud_review_repair_state_path, _delegate_cloud_review_thread_repair
from auto_coder.pr_review_cycle import ContractSnapshot, FindingDisposition, PrReviewCycleRepository, RoundProvenance
from auto_coder.reviewer_session_registry import ReviewerSessionRegistry
from auto_coder.strong_correction_scope import FIELD, repair_obligation, review_context
from auto_coder.util.gh_cache import PullRequestRepairMetadata, ReviewThread, ReviewThreadComment
from tests.pr_automation_fakes import install_pr_history
from tests.test_accepted_finding_bridge import Env, accept_strong, finding_json, published_roots

REPO, PR, TASK = "owner/repo", 4001, "task_e_PRIVATEPROVIDERTASK3136"
HEAD, NEXT, BASE = "a" * 40, "c" * 40, "b" * 40
COVERAGE = "Reject empty executable coverage while allowing empty type-only coverage."
SHARDS = "Preserve the failing shard exit status and failure log."
CONTRACT = ContractSnapshot(("#9",), f"Issue #9 REQ-001: {COVERAGE}\nIssue #9 REQ-002: {SHARDS}")
TIMESTAMPS = "Reject malformed attempt run_started_at and per-shard started_at timestamps independently."
SHARD_DIAGNOSTICS = "Preserve shard validation failure diagnostics."


def attestation(requirement, context):
    return {
        "version": 1,
        "exhaustive": True,
        "independently_actionable": True,
        "requirements": [requirement],
        "older_operations": [{key: item[key] for key in ("operation_id", "snapshot_sha256", "native_membership")} for item in context["older_operations"]],
        "independence_evidence": "Complete coverage-oracle correction and independent failing-shard status/log correction are separately actionable under the explicit existing Requirements; neither reissues the other's correction.",
    }


def sources(slots):
    return slots._read()[ImplementationOwner("issue", 9).key][CodexWorkAccounting._FIELD][FIELD]


# Real owner-lock contention needs the production retry backoff.
@pytest.mark.usefixtures("_use_real_sleep")
@pytest.mark.parametrize(
    "control",
    [
        "fresh",
        "bound_draft",
        "alternate_first",
        "legacy_old",
        "edited_root",
        "stale_head",
        "native_lost",
        "crash_before_wire",
        "crash_after_wire",
        "wrong_revision",
        "duplicate",
        "whitespace_duplicate",
        "paraphrase",
        "unrelated_requirement",
        "incomplete_old",
        "forged_old",
        "contract_changed",
        "forged_actor",
        "birth_crash",
        "wildcard_first",
        "cross_lane_duplicate",
        "missing_run",
        "pending_effect",
        "exhausted",
        "edited_publication",
        "old_attempt_mismatch",
        "late_head",
        "remote_rejected",
        "accepted_bookkeeping",
        "ambiguous_bookkeeping",
        "old_native_key",
        "old_native_repository",
        "old_native_issue",
        "old_native_owner",
        "old_native_pr",
        "old_native_sha",
        "old_native_head",
        "old_native_base",
        "old_native_status",
        "old_native_accepted_status",
        "old_native_operation",
        "old_native_extra_null",
        "old_native_extra_list",
        "old_native_extra_string",
        "old_native_extra_object",
        "old_native_extra_reconcile",
        "old_native_extra_duplicate",
        "waited_root",
        "waited_revoked",
        "waited_reconciliation",
        "bounded_fresh",
        "bounded_multi",
        "bounded_overlap",
        "bounded_missing_proof",
        "bounded_partial_scope",
        "bounded_partial_overlap",
        "bounded_paraphrase",
        "bounded_no_pair",
        "bounded_native_no_pair",
        "bounded_forged_pair",
        "bounded_proposer_pair",
        "bounded_mismatched_pair",
        "bounded_stale_binding",
        "bounded_unavailable_pair",
        "bounded_unavailable_canonical",
        "bounded_evaluator_unverified",
        "bounded_contradicted_pair",
        "bounded_no_scope",
        "bounded_extra_reference_only",
        "bounded_duplicate",
        "bounded_legacy_old",
        "bounded_legacy_proposal",
        "bounded_stale_head",
        "bounded_target_changed",
        "bounded_rewritten_proof",
        "bounded_late_overlap",
        "bounded_late_head",
        "bounded_waited_root",
        "bounded_waited_revoked",
        "bounded_waited_pair",
        "bounded_remote_rejected",
        "bounded_ambiguous_bookkeeping",
        "bounded_concurrent",
    ],
)
def test_real_strong_scope_birth_and_ordinary_mixed_dispatch(tmp_path, monkeypatch, control):
    bounded = control.startswith("bounded_")
    control = control.removeprefix("bounded_")
    contract = ContractSnapshot(("#9",), f"Issue #9 REQ-001: {TIMESTAMPS}\nIssue #9 REQ-002: {SHARD_DIAGNOSTICS}") if bounded else CONTRACT
    monkeypatch.setenv("HOME", str(tmp_path))
    slots = ImplementationSlotRepository(REPO, 1)
    owner = ImplementationOwner("issue", 9)
    assert slots.reserve(owner)
    incarnation = slots.establish_incarnation(owner)
    CodexWorkAccounting(slots).initialize_fresh(owner, incarnation)
    assert slots.record_implementation_pr(owner, PR)

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    env = Env(tmp_path, worktree, BASE, HEAD, PrReviewCycleRepository(REPO), CanonicalPRBlockerLedger(), ReviewerSessionRegistry(tmp_path / "sessions.json"))
    coverage = finding_json("coverage", gap=False, requirement="#9/REQ-001", boundary="scripts/coverage-oracle.js:verify", scenario="Reject executable emptiness and accept legitimate type-only emptiness.")
    coverage.update(
        requirement_texts=[COVERAGE],
        actual_behavior="Executable and type-only maps both pass when empty.",
        expected_behavior="Reject empty executable maps and accept legitimate empty type-only maps.",
        counterexample="An executable source has an empty map.",
        correction_scope=attestation("#9/REQ-001", {"older_operations": []}),
    )
    if bounded:
        coverage.update(
            requirement_texts=[TIMESTAMPS],
            affected_boundary="receipts.py:validate_attempt.run_started_at",
            actual_behavior="An attempt-level run_started_at accepts a malformed timestamp.",
            expected_behavior="Reject malformed attempt-level run_started_at before accepting the attempt receipt.",
            counterexample="An attempt run_started_at is not a timestamp while all shard timestamps are valid.",
            focused_regression_scenario="Reject the malformed attempt timestamp independently of shard validation.",
        )
        coverage["correction_scope"]["independence_evidence"] = "PRIVATE_OLD_SCOPE_NOTE_3136: complete initial attempt-level timestamp correction; no older operations."
    state = {"head": HEAD, "threads": []}
    github = MagicMock()
    install_pr_history(github, lambda _repo, _pr: state["head"])
    github.get_authenticated_controller_identity.return_value = ControllerIdentity("controller", account_id=20)

    def data():
        return {"number": PR, "state": "open", "body": "Fixes #9", "head": {"ref": "work-branch", "sha": state["head"], "repo": {"id": 3, "full_name": REPO}}, "base": {"ref": "main", "sha": BASE, "repo": {"id": 3, "full_name": REPO}}, "labels": [], "user": {"login": "maintainer"}}

    from tests.issue_execution_support import admitted_cloud_publication

    admitted_cloud_publication(
        monkeypatch,
        github,
        data(),
        CloudRun(REPO, 9, 1, "codex-cloud", task_id=TASK, backend_name="codex-cloud", base_branch="main", launch_identity="launch-strong", publication_head_repository=REPO, publication_head_ref="work-branch", pull_request_numbers=[PR]),
        document=f"## Objective\nDeliver outcome 9.\n\n## Requirements\nREQ-001: {TIMESTAMPS}\nREQ-002: {SHARD_DIAGNOSTICS}\n" if bounded else None,
    )
    github.get_pull_request_metadata_strict.side_effect = lambda *_args: data()
    github.get_pull_request_repair_metadata_strict.side_effect = lambda *_args: PullRequestRepairMetadata("work-branch", state["head"], "main")
    github.get_pr_review_threads_strict.side_effect = lambda *_args: state["threads"]
    github.get_pr_comments.return_value = []
    github.get_pr_comments_strict.return_value = []
    wham = MagicMock()
    wham.resolve_latest_assistant_turn.return_value = TASK + "~assttrn_1"
    wham.reconcile_follow_up.return_value = False
    wham.send_follow_up.side_effect = [FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 502), FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200)]
    captured = []
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    if bounded:
        from auto_coder.codex_wham_client import CodexWhamClient

        native_wham = CodexWhamClient(base_url="https://codex.invalid/backend-api/wham")
        monkeypatch.setattr(native_wham, "_get_headers", lambda: {"Authorization": "synthetic"})

        def capture(url, *, headers, json, timeout):
            assert url == "https://codex.invalid/backend-api/wham/tasks"
            assert headers == {"Authorization": "synthetic"}
            assert json["follow_up"]["task_id"] == TASK
            assert json["follow_up"]["turn_id"] == TASK + "~assttrn_1"
            assert len(captured) < 2, "Transport must never replay an attempted obligation"
            prompt = json["input_items"][0]["content"][0]["text"]
            # Observe the real native journal and atomic reservation before
            # the captured POST returns, rather than manufacturing a receipt.
            operations = CodexWorkAccounting(slots).snapshot(owner, incarnation).operations
            reserved = [op for op in operations if op.send_provenance and op.send_provenance.outcome == "reserved"]
            assert len(reserved) == 1
            assert reserved[0].send_provenance.fingerprint == hashlib.sha256(prompt.encode()).hexdigest()
            captured.append(json)
            status = 502 if len(captured) == 1 or control == "ambiguous_bookkeeping" else 400 if control == "remote_rejected" else 200
            return httpx.Response(status, request=httpx.Request("POST", url))

        monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", capture)
        wham.send_follow_up.side_effect = native_wham.send_follow_up
    with collector.start_execution(REPO, "pr", PR, origin="ordinary-review"), patch("tests.test_accepted_finding_bridge.CONTRACT", contract), patch("auto_coder.codex_cloud_client.CodexWhamClient", return_value=wham):
        if control == "birth_crash":
            write = env.cycle._write

            def fail_acceptance(state_doc):
                candidate = state_doc["prs"].get(str(PR), {})
                if candidate.get("findings", {}).get("coverage") and candidate.get("active_claim") is None:
                    raise OSError("Controlled accepted-result write failure after birth")
                write(state_doc)

            with patch.object(env.cycle, "_write", side_effect=fail_acceptance), pytest.raises(AssertionError, match="Controlled accepted-result write failure"):
                accept_strong(env, PR, [coverage])
            source, orphan = next(iter(sources(slots).items()))
            assert orphan["attempt"] is None and orphan["native_membership"] == []
            assert env.cycle.snapshot(PR).findings == ()
            from auto_coder.codex_cloud_client import CodexCloudClient

            assert not CodexCloudClient(repo_name=REPO).send_followup(TASK, "Forged uncommitted source request", ("forged-member",), strong_source=source, strong_revision=orphan["revision"], final_authority_check=lambda: True)
            wham.send_follow_up.assert_not_called()
            assert not _codex_followup_state_path(REPO).exists()
            return
        first_inputs = accept_strong(env, PR, [coverage])
        assert env.bridge().project(env.target(PR)).complete
        # Birth is real and durable before root publication; no native claim yet.
        first_source, first_row = next(iter(sources(slots).items()))
        assert first_row["attempt"] is None and first_row["native_membership"] == []
        env.cycle.acknowledge_publication(PR, env.cycle.snapshot(PR).accepted_strong_round.round_id)
        observation = published_roots(env, PR, monkeypatch, root_ids={"coverage": 100})
        assert env.bridge().project(env.target(PR), observation).complete
        old = ReviewThread(id="T100", comments=[ReviewThreadComment(100, observation.roots[0].body, "bot", 7, "Bot")])
        if bounded:
            old.comments[0].created_at = old.comments[0].updated_at = "2026-01-01T00:00:00Z"
        state["threads"] = [old]
        if control == "wildcard_first":
            from auto_coder.codex_cloud_client import CodexCloudClient
            from auto_coder.pr_repair import ExistingPrRepairTarget, build_existing_pr_repair_prompt

            target = ExistingPrRepairTarget(REPO, PR, "work-branch", "main", HEAD)
            assert not CodexCloudClient(repo_name=REPO).send_followup(TASK, build_existing_pr_repair_prompt(target, "Existing authorized broad correction"), ("another-existing-lane",), repair_target=target)
            claimed = sources(slots)[first_source]["attempt"]
            assert claimed is not None and claimed["scoped"] is False
            with patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=first_inputs):
                _delegate_cloud_review_thread_repair(REPO, data(), github, (old,))
            wham.send_follow_up.assert_called_once()
            assert sources(slots)[first_source]["attempt"] == claimed
            return
        with patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=first_inputs):
            actions = _delegate_cloud_review_thread_repair(REPO, data(), github, (old,))
        wham.send_follow_up.assert_called_once()
        old_native = _codex_followup_state_path(REPO).read_bytes()
        old_scope = json.loads(json.dumps(sources(slots)[first_source]))
        old_operation = json.loads(json.dumps(slots._read()[owner.key][CodexWorkAccounting._FIELD]["operations"][old_scope["attempt"]["operation_id"]]))
        assert old_scope["attempt"] is not None, actions
        if control == "old_attempt_mismatch":
            with slots._state_lock():
                records = slots._read()
                records[owner.key][CodexWorkAccounting._FIELD][FIELD][first_source]["attempt"]["operation_id"] = "another-operation"
                slots._write(records)
            assert "unavailable" in json.loads(review_context(REPO, PR))
            wham.send_follow_up.assert_called_once()
            return
        if control == "legacy_old":
            # An existing ordinary operation without exhaustive source evidence
            # is not adopted by the new attester, even though IDs are known.
            with slots._state_lock():
                records = slots._read()
                op = records[owner.key][CodexWorkAccounting._FIELD]["operations"][old_scope["attempt"]["operation_id"]]
                op["send_provenance"]["strong_source"] = None
                op["send_provenance"]["strong_revision"] = None
                slots._write(records)
            assert "unavailable" in json.loads(review_context(REPO, PR))
            return
        # Supported lifecycle progression: ordinary closure on a new head finds
        # expanded scope and schedules the next normal Strong audit. Delivery
        # uncertainty is deliberately unchanged by independent code verification.
        state["head"] = NEXT
        before = env.cycle.snapshot(PR)
        env.cycle.record_ordinary_pass(PR, RoundProvenance(NEXT, BASE), contract)
        env.cycle.certify_closure(
            PR,
            RoundProvenance(NEXT, BASE),
            contract,
            first_inputs.policy,
            before.accepted_strong_round.round_id,
            before.finding_set_revision,
            [FindingDisposition("coverage", "FIXED", "Independent coverage oracle verifies executable/type-only behavior at this head", NEXT)],
            False,
            "A failing-shard production path expanded the independently reviewed correction scope.",
        )
        assert env.cycle.snapshot(PR).phase == "STRONG_PENDING"
        context = json.loads(review_context(REPO, PR))
        assert len(context["older_operations"]) == 1
        failure = finding_json("failure", gap=False, requirement="#9/REQ-002", boundary="scripts/run-shards.sh:wait", scenario="Fail a child shard and verify nonzero status plus retained failure log.")
        failure.update(
            requirement_texts=[SHARDS], actual_behavior="The runner discards a child exit status and log.", expected_behavior="Return nonzero and preserve the child failure log.", counterexample="A child exits 3 while the runner exits 0.", correction_scope=attestation("#9/REQ-002", context)
        )
        if bounded:
            failure.update(
                requirement_ids=["#9/REQ-001"],
                requirement_texts=[TIMESTAMPS],
                affected_boundary="receipts.py:validate_shard.started_at",
                actual_behavior="A per-shard started_at accepts a malformed timestamp.",
                expected_behavior="Reject malformed per-shard started_at before accepting the shard receipt.",
                counterexample="A shard started_at is malformed while the attempt run_started_at is valid.",
                focused_regression_scenario="Reject the malformed shard timestamp independently of attempt validation.",
            )
            if control == "multi":
                failure["requirement_ids"].append("#9/REQ-002")
                failure["requirement_texts"].append(SHARD_DIAGNOSTICS)
                failure["expected_behavior"] += " Preserve shard validation failure diagnostics."
                failure["focused_regression_scenario"] += " Assert retained shard validation failure diagnostics."
            if control == "duplicate":
                failure = {**coverage, "finding_id": "another-root"}
            if control == "partial_overlap":
                # True complete overlap, bound before the proposer claims
                # disjointness, not an after-capture byte mismatch.
                failure["expected_behavior"] += " Also reject malformed attempt-level run_started_at."
                failure["focused_regression_scenario"] += " Exercise malformed attempt run_started_at as well."
            if control == "paraphrase":
                failure.update(
                    affected_boundary="receipts.py:validate_attempt",
                    actual_behavior="The attempt start accepts an invalid instant.",
                    expected_behavior="Refuse non-timestamp run_started_at values on the attempt receipt.",
                    counterexample="An attempt start is arbitrary prose but its shards have valid times.",
                    focused_regression_scenario="Prove that the attempt receipt refuses an invalid start instant.",
                )
            scope = attestation("#9/REQ-001", context)
            scope.update(
                version=2,
                requirements=failure["requirement_ids"],
                independence_evidence="PRIVATE_NEW_SCOPE_NOTE_3136: the proposer claims complete shard separation; this statement is not authority.",
                separations=[
                    {
                        "operation_id": item["operation_id"],
                        "older_obligation": repair_obligation(item["scope"]["source"]["finding"]),
                        "current_obligation": repair_obligation(failure),
                        "relation": "disjoint",
                        "evidence": (
                            "The old whole correction owns attempt.run_started_at validation only; the current whole correction owns shards[*].started_at validation and shard diagnostics only. "
                            "Neither changes the other's parser, acceptance condition, receipt state or regression oracle; the independent counterexamples keep the other timestamp valid."
                        ),
                    }
                    for item in context["older_operations"]
                ],
            )
            failure["correction_scope"] = scope
            if control in {"partial_overlap", "paraphrase"}:
                assert scope["separations"][0]["current_obligation"] == repair_obligation(failure)
                assert scope["separations"][0]["older_obligation"] == repair_obligation(context["older_operations"][0]["scope"]["source"]["finding"])
            if control in {"no_scope", "extra_reference_only"}:
                failure.pop("correction_scope")
                if control == "extra_reference_only":
                    failure["requirement_ids"].append("#9/REQ-002")
                    failure["requirement_texts"].append(SHARD_DIAGNOSTICS)
            if control in {"overlap", "missing_proof", "partial_scope"}:
                if control == "overlap":
                    scope["separations"][0]["relation"] = "overlap"
                elif control == "missing_proof":
                    scope["separations"] = []
                elif control == "partial_scope":
                    scope["separations"][0]["older_obligation"].pop("expected_behavior")
        if not bounded and control in {"duplicate", "whitespace_duplicate", "paraphrase"}:
            failure = {**coverage, "finding_id": "duplicate", "correction_scope": attestation("#9/REQ-001", context)}
            if control == "whitespace_duplicate":
                failure["actual_behavior"] = "  " + failure["actual_behavior"] + "  "
            if control == "paraphrase":
                failure["actual_behavior"] = "Both empty executable and type declaration coverage are accepted."
                failure["expected_behavior"] = "Keep declaration-only emptiness valid but fail empty executable coverage."
                failure["counterexample"] = "An executable module produces zero coverage records."
            with pytest.raises(AssertionError, match="Shared registered Requirement remains overlapping"):
                accept_strong(env, PR, [failure], head=NEXT)
            wham.send_follow_up.assert_called_once()
            return
        if control == "unrelated_requirement":
            failure["requirement_texts"] = ["Publish unrelated repository settings"]
            with pytest.raises(AssertionError, match="not in the authoritative contract"):
                accept_strong(env, PR, [failure], head=NEXT)
            wham.send_follow_up.assert_called_once()
            return
        if control in {"incomplete_old", "forged_old"}:
            if control == "incomplete_old":
                failure["correction_scope"]["older_operations"] = []
            else:
                failure["correction_scope"]["older_operations"][0]["snapshot_sha256"] = "0" * 64
            with pytest.raises(AssertionError, match="exact registered finding/older operations"):
                accept_strong(env, PR, [failure], head=NEXT)
            wham.send_follow_up.assert_called_once()
            assert sources(slots)[first_source] == old_scope
            return
        if control == "legacy_proposal":
            with slots._state_lock():
                records = slots._read()
                op = records[owner.key][CodexWorkAccounting._FIELD]["operations"][old_scope["attempt"]["operation_id"]]
                op["send_provenance"]["strong_source"] = None
                op["send_provenance"]["strong_revision"] = None
                slots._write(records)
            old_operation = json.loads(json.dumps(op))
        second_inputs = accept_strong(env, PR, [failure], head=NEXT)
        assert env.bridge().project(env.target(PR, NEXT)).complete
        env.cycle.acknowledge_publication(PR, env.cycle.snapshot(PR).accepted_strong_round.round_id)
        observation2 = published_roots(env, PR, monkeypatch, root_ids={failure["finding_id"]: 110})
        if control == "edited_publication":
            from dataclasses import replace

            edited = replace(observation2, roots=tuple(replace(root, body=root.body + "\nChanged publication") for root in observation2.roots))
            assert not env.bridge().project(env.target(PR, NEXT), edited).complete
            assert all(not row["native_membership"] for key, row in sources(slots).items() if key != first_source)
            wham.send_follow_up.assert_called_once()
            return
        assert env.bridge().project(env.target(PR, NEXT), observation2).complete
        new = ReviewThread(id="T110", comments=[ReviewThreadComment(110, observation2.roots[0].body, "bot", 7, "Bot")])
        if bounded:
            new.comments[0].created_at = new.comments[0].updated_at = "2026-01-03T00:00:00Z"
        state["threads"] = [old, new]
        new_source = next((source for source in sources(slots) if source != first_source), None)
        if control in {"no_scope", "extra_reference_only"} or bounded and new_source is None:
            for _ in range(2):
                with patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=second_inputs):
                    result = _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))
                assert not result.delivered
                assert result.diagnostic_reason == "unconfirmed_delivery_receipt"
            assert len(captured) == 1
            assert any(item.finding_id == "failure" and item.status == "OPEN" for item in env.cycle.snapshot(PR).findings)
            assert new.comments[0].body == observation2.roots[0].body
            assert sources(slots)[first_source] == old_scope
            assert _codex_followup_state_path(REPO).read_bytes() == old_native
            assert slots._read()[owner.key][CodexWorkAccounting._FIELD]["operations"][old_scope["attempt"]["operation_id"]] == old_operation
            return
        if bounded:
            from dataclasses import replace

            from auto_coder import pr_processor as processor
            from auto_coder.review_adjudication import AdjudicationLedger, Decision, RepairSeparation, parse_decision, render_decision
            from auto_coder.review_adjudication_github import AdjudicationContextStore, ReviewAdjudicationService
            from auto_coder.review_repair_separation import pair_context
            from auto_coder.strong_correction_scope import digest

            monkeypatch.setattr(processor, "get_pr_review_allowlist_from_config", lambda **_: [7])
            monkeypatch.setattr(processor, "get_review_adjudicator_allowlist_from_config", lambda **_: [7, 8])
            # First ordinary evaluation has only the proposer's exact bound
            # disjoint claim. It must publish/retain the finding and make no POST.
            with patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=second_inputs):
                held = _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))
            assert not held.delivered and len(captured) == 1
            assert sources(slots)[new_source]["attempt"] is None
            assert any(item.finding_id == failure["finding_id"] and item.status == "OPEN" for item in env.cycle.snapshot(PR).findings)

            service = ReviewAdjudicationService(github, AdjudicationContextStore(processor._adjudication_context_store_path()))
            snapshots = service.refresh(REPO, PR, data(), (9,), (7,), (7, 8))
            native = next(item for item in snapshots if item.context and item.context.root_comment_id == 110)
            pair = pair_context(REPO, PR, 110)
            assert pair is not None
            assert pair["current"]["snapshot"]["finding"]["expected_behavior"] == failure["expected_behavior"]
            projection = next(call.args[-1] for call in github.reply_to_review_thread.call_args_list if "Independent repair-pair commitment" in call.args[-1])

            def assert_public_contexts():
                for call in github.reply_to_review_thread.call_args_list:
                    public_body = call.args[-1]
                    for private in (TASK, incarnation, old_scope["attempt"]["operation_id"], "PRIVATE_OLD_SCOPE_NOTE_3136", "PRIVATE_NEW_SCOPE_NOTE_3136"):
                        assert private not in public_body
                    assert '"older_operations"' not in public_body and '"current"' not in public_body

            assert_public_contexts()
            assert "#discussion_r100" in projection and "#discussion_r110" in projection
            template = parse_decision(projection.split("Independent pair decision template:\n", 1)[1])
            assert template.context_id == native.context.context_id and template.head_sha == NEXT
            assert template.repair_separation == RepairSeparation(digest(pair), "UNVERIFIED")

            def adjudicate(relation, actor=8, scope_digest=None, supersedes=()):
                decision = replace(
                    template,
                    decision_id=str(uuid.uuid4()) if supersedes else template.decision_id,
                    supersedes=supersedes,
                    rationale="An independent adjudicator reviewed all potential corrective effects of both complete canonical scopes, their native memberships, target and counterexamples.",
                    repair_separation=RepairSeparation(scope_digest or template.repair_separation.scope_sha256, relation),
                )
                body = render_decision(decision)
                new.comments.append(ReviewThreadComment(110 + len(new.comments), body, "independent-adjudicator", actor, "User", "2026-01-04T00:00:00Z", "2026-01-04T00:00:00Z", 110))
                observed = service.refresh(REPO, PR, data(), (9,), (7,), (7, 8))
                return decision, next(item for item in observed if item.context and item.context.root_comment_id == 110)

            if control == "native_no_pair":
                from auto_coder.codex_cloud_client import CodexCloudClient
                from auto_coder.codex_work_fence import CodexWorkAuthorityRefused
                from auto_coder.pr_repair import ExistingPrRepairTarget
                from auto_coder.strong_correction_scope import instruction

                row = sources(slots)[new_source]
                with pytest.raises(CodexWorkAuthorityRefused, match="Independent pair authority refused"):
                    CodexCloudClient(repo_name=REPO).send_followup(
                        TASK, instruction(REPO, new_source, row), tuple(row["native_membership"]), repair_target=ExistingPrRepairTarget(REPO, PR, "work-branch", "main", NEXT), strong_source=new_source, strong_revision=row["sealed_revision"], final_authority_check=lambda: True, github=github
                    )
                assert len(captured) == 1 and sources(slots)[new_source]["attempt"] is None
            if control not in {"no_pair", "native_no_pair", "partial_scope", "duplicate"}:
                relation = "OVERLAP" if control in {"partial_overlap", "paraphrase"} else "UNVERIFIED" if control == "evaluator_unverified" else "DISJOINT"
                decision, accepted_pair = adjudicate(relation, actor=99 if control == "forged_pair" else 7 if control == "proposer_pair" else 8, scope_digest="0" * 64 if control == "mismatched_pair" else None)
                if control not in {"forged_pair", "proposer_pair", "mismatched_pair"}:
                    proof = AdjudicationLedger(accepted_pair.proof_context, proof_only=True)
                    assert proof.current(None, None, "proof observation").actual_actor_id == 8
                    assert proof.current(None, None, "proof observation").status.value == "APPLICABLE"
                    assert proof.context.decisions[decision.decision_id].decision.repair_separation.relation == relation
                    assert accepted_pair.result.status.value == "NONE" and not accepted_pair.context.source_unavailable
                    from auto_coder.review_adjudication_orchestrator import plan_adjudication_effects

                    assert plan_adjudication_effects((accepted_pair,), processor._get_adjudication_effect_store()).upholds == ()
                if control == "contradicted_pair":
                    adjudicate("OVERLAP", supersedes=(decision.decision_id,))
            if control == "unavailable_canonical":
                from auto_coder.canonical_pr_blocker_ledger import BlockerLedgerUnavailableError

                ordinary = Decision(str(uuid.uuid4()), native.context.context_id, NEXT, native.context.contract_digest, "UPHOLD", "FIX", (), "A legitimate ordinary verdict despite unavailable optional scope data.", "chatgpt-assisted")
                new.comments.append(ReviewThreadComment(112, render_decision(ordinary), "ordinary-adjudicator", 8, "User", "2026-01-05T00:00:00Z", "2026-01-05T00:00:00Z", 110))
                later = ReviewThread(id="T120", comments=[ReviewThreadComment(120, new.comments[0].body, "bot", 7, "Bot", "2026-01-05T00:00:00Z", "2026-01-05T00:00:00Z")])
                state["threads"].append(later)
                get_snapshot = CanonicalPRBlockerLedger.get_snapshot
                unavailable_reads = []

                def unavailable_pair_snapshot(ledger, *args, **kwargs):
                    # Lose retained state on the optional full-pair read,
                    # after the preceding current-source read succeeded.
                    if kwargs.get("require_retained_state") is True:
                        unavailable_reads.append(args)
                        raise BlockerLedgerUnavailableError("Synthetic retained canonical state unavailable")
                    return get_snapshot(ledger, *args, **kwargs)

                github.reply_to_review_thread.reset_mock()
                with patch.object(CanonicalPRBlockerLedger, "get_snapshot", unavailable_pair_snapshot):
                    refreshed = service.refresh(REPO, PR, data(), (9,), (7,), (7, 8))
                    current = next(item for item in refreshed if item.context.root_comment_id == 110)
                    assert current.result.status.value == "APPLICABLE" and current.result.decision_id == ordinary.decision_id
                    assert not current.context.source_unavailable and current.context.retired_reason is None
                    assert any(item.context.root_comment_id == 120 for item in refreshed)
                    replies = {call.args[2]: call.args[3] for call in github.reply_to_review_thread.call_args_list}
                    assert "Reader lifecycle result: `APPLICABLE`" in replies[110] and 120 in replies
                    assert all("Independent repair-pair commitment" not in body for body in replies.values())
                    assert tuple(item.decision_id for item in plan_adjudication_effects((current,), processor._get_adjudication_effect_store()).upholds) == (ordinary.decision_id,)
                    with patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=second_inputs):
                        held = _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))
                    assert not held.delivered
                assert unavailable_reads
                assert len(captured) == 1 and wham.send_follow_up.call_count == 1
                assert sources(slots)[new_source]["attempt"] is None
                assert sources(slots)[first_source] == old_scope
                assert _codex_followup_state_path(REPO).read_bytes() == old_native
                assert slots._read()[owner.key][CodexWorkAccounting._FIELD]["operations"][old_scope["attempt"]["operation_id"]] == old_operation
                assert_public_contexts()
                return
            if control == "stale_binding":
                from auto_coder.canonical_pr_blocker_ledger import BlockerDisposition

                ledger = env.ledger.get_snapshot("https://api.github.com", REPO, PR)
                env.ledger.record_transition("https://api.github.com", REPO, PR, "scope-revision-after-adjudication", ledger.ledger_revision, sources(slots)[new_source]["canonical_blocker"], BlockerDisposition.RECURRENCE, "A new current canonical revision needs a new pair verdict")
            if control == "unavailable_pair":
                github.get_pr_review_threads_strict.side_effect = OSError("Synthetic authoritative source unavailable")
        if control == "rewritten_proof":
            from auto_coder.strong_correction_scope import digest, seal_revision

            # A new well-formed registry view is not a new accepted authority.
            with slots._state_lock():
                records = slots._read()
                row = records[owner.key][CodexWorkAccounting._FIELD][FIELD][new_source]
                row["snapshot"]["attestation"]["separations"][0]["evidence"] = "A replacement assertion never accepted by the review authority."
                row["revision"] = digest(row["snapshot"])
                row["sealed_revision"] = seal_revision(row)
                slots._write(records)
        if control == "edited_root":
            new.comments[0].body += "\nEdited remote source"
        if control == "stale_head":
            state["head"] = "d" * 40
        if control == "target_changed":
            github.get_pull_request_repair_metadata_strict.side_effect = lambda *_args: PullRequestRepairMetadata("work-branch", "d" * 40, "main")
        if control == "native_lost":
            _codex_followup_state_path(REPO).write_text("{}")
        if control == "contract_changed":
            from dataclasses import replace

            second_inputs = replace(second_inputs, contract=ContractSnapshot(("#9",), "Issue #9 REQ-002: Changed requirement"))
        if control == "forged_actor":
            with env.cycle._locked():
                state_doc = env.cycle._read()
                state_doc["prs"][str(PR)]["strong_rounds"][-1]["reviewer_provenance"] = "forged/unaccepted/actor"
                env.cycle._write(state_doc)
        if control == "wrong_revision":
            with slots._state_lock():
                records = slots._read()
                records[owner.key][CodexWorkAccounting._FIELD][FIELD][new_source]["revision"] = "0" * 64
                slots._write(records)
        if control == "missing_run":
            from auto_coder.codex_cloud_client import CodexCloudClient

            path = CloudRunRepository(REPO).storage_path
            original_run = path.read_bytes()
            path.write_text("{}")
            try:
                assert not CodexCloudClient(repo_name=REPO).send_followup(TASK, "Existing broad route with missing tracking", ("untracked-fallback",), force=True)
                wham.send_follow_up.assert_called_once()
            finally:
                path.write_bytes(original_run)
        if control == "alternate_first":
            from auto_coder.codex_cloud_client import CodexCloudClient
            from auto_coder.pr_repair import ExistingPrRepairTarget, build_existing_pr_repair_prompt

            target = ExistingPrRepairTarget(REPO, PR, "work-branch", "main", NEXT)
            assert not CodexCloudClient(repo_name=REPO).continue_if_paused(TASK, prompt=build_existing_pr_repair_prompt(target, "Unbounded alternate correction"), repair_target=target, force=True)
            wham.send_follow_up.assert_called_once()
        if control.startswith("old_native_"):
            path = _codex_followup_state_path(REPO)
            native = json.loads(path.read_text())
            key = hashlib.sha256(f"{TASK}\0{old_scope['native_membership'][0]}".encode()).hexdigest()
            if control == "old_native_key":
                native["e" * 64] = native.pop(key)
            elif control.startswith("old_native_extra_"):
                native["f" * 64] = {"old_native_extra_null": None, "old_native_extra_list": [], "old_native_extra_string": "unknown identity", "old_native_extra_object": {}, "old_native_extra_reconcile": None, "old_native_extra_duplicate": None}[control]
                if control == "old_native_extra_duplicate":
                    native.pop("f" * 64)
                if control == "old_native_extra_reconcile":
                    wham.reconcile_follow_up.return_value = True
                    wham.reconcile_follow_up.reset_mock()
            elif control in {"old_native_accepted_status", "old_native_operation"}:
                with slots._state_lock():
                    records = slots._read()
                    operation = records[owner.key][CodexWorkAccounting._FIELD]["operations"][old_scope["attempt"]["operation_id"]]
                    if control == "old_native_accepted_status":
                        operation["send_provenance"]["outcome"] = "accepted"
                    else:
                        operation["source_request_id"] = "another-request"
                    slots._write(records)
            else:
                field, value = {
                    "old_native_repository": ("repair_repository", "other/repository"),
                    "old_native_issue": ("repair_issue_number", 10),
                    "old_native_owner": ("repair_owner_incarnation", "other-incarnation"),
                    "old_native_pr": ("repair_pr_number", PR + 1),
                    "old_native_sha": ("repair_head_sha", "e" * 40),
                    "old_native_head": ("repair_head_branch", "other-branch"),
                    "old_native_base": ("repair_base_branch", "other-base"),
                    "old_native_status": ("status", "not_delivered"),
                }[control]
                native[key][field] = value
            encoded = json.dumps(native)
            if control == "old_native_extra_duplicate":
                # A normal dict reader would hide the malformed duplicate
                # behind the final valid original row at the canonical key.
                encoded = encoded[:-1] + f', "{key}": null, "{key}": ' + json.dumps(native[key]) + "}"
            path.write_text(encoded)
            old_native = path.read_bytes()  # Preserve even the deficient old evidence verbatim.
        if control == "remote_rejected" and not bounded:
            wham.send_follow_up.side_effect = [FollowUpDeliveryResult(FollowUpDeliveryOutcome.NOT_DELIVERED, 429)]
        if control in {"accepted_bookkeeping", "ambiguous_bookkeeping"}:
            from auto_coder.codex_work_fence import CodexWorkFence

            if control == "ambiguous_bookkeeping" and not bounded:
                wham.send_follow_up.side_effect = [FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 502)]

            def fail_bookkeeping(*_args, **_kwargs):
                raise RuntimeError("Controlled lifecycle bookkeeping failure after native certainty")

            monkeypatch.setattr(CodexWorkFence, "record_delivery", fail_bookkeeping)
        if control == "crash_after_wire":
            wham.send_follow_up.side_effect = RuntimeError("Controlled crash after entering wire")
        if control == "late_head":
            from auto_coder.codex_work_fence import CodexWorkFence

            execute = CodexWorkFence.execute

            def change_after_outer(fence, identity, send, *args, **kwargs):
                assert kwargs.get("final_authority_check") is not None
                state["head"] = "d" * 40
                return execute(fence, identity, send, *args, **kwargs)

            monkeypatch.setattr(CodexWorkFence, "execute", change_after_outer)
        if control == "late_overlap":
            from auto_coder.codex_work_fence import CodexWorkFence, stable_codex_operation_id

            execute = CodexWorkFence.execute

            def reserve_peer_before_admission(fence, identity, send, *args, **kwargs):
                registration = fence.accounting.register(owner, incarnation, logical_operation_id=stable_codex_operation_id("repair", "late-wildcard"), kind="repair", source_request_id="late-wildcard", task_id=TASK, causal_baseline=TASK + "~assttrn_1")
                assert registration.created
                return execute(fence, identity, send, *args, **kwargs)

            monkeypatch.setattr(CodexWorkFence, "execute", reserve_peer_before_admission)
        if control == "pending_effect":
            monkeypatch.setattr("auto_coder.pr_processor._get_adjudication_effect_store", lambda: MagicMock(force_revalidation_needed=lambda *_args: True))
        if control == "exhausted":
            monkeypatch.setattr("auto_coder.pr_processor.check_pr_repair_exhaustion", lambda *_args: MagicMock(is_exhausted=True))
        from auto_coder.pr_processor import DraftPRRepairAuthority, _resolve_cloud_task_origin, draft_pr_repair_authority_scope

        authority = None
        if control == "bound_draft":
            origin = _resolve_cloud_task_origin(REPO, data(), github).origin
            assert origin is not None and origin.task_id == TASK
            authority = DraftPRRepairAuthority(REPO, PR, "work-branch", NEXT, (9,), origin.provider, origin.task_id, origin.attribution_token)
        with patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=second_inputs), draft_pr_repair_authority_scope(authority):
            if control == "crash_before_wire":
                with patch("auto_coder.codex_cloud_client._save_pending_followups", side_effect=OSError("Controlled failure after durable operation claim")):
                    result = _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))
            elif control.startswith("waited_"):

                def change_remote_authority():
                    if control == "waited_pair":
                        new.comments[-1].body += "\nEdited independently accepted pair source during the owner wait"
                        return
                    if control == "waited_root":
                        new.comments[0].body += "\nRemote edit during owner-lock wait"
                        return
                    ledger = env.ledger.get_snapshot("https://api.github.com", REPO, PR)
                    blocker = sources(slots)[new_source]["canonical_blocker"]
                    if control == "waited_revoked":
                        from auto_coder.canonical_pr_blocker_ledger import BlockerDisposition

                        env.ledger.record_transition("https://api.github.com", REPO, PR, "controlled-revocation", ledger.ledger_revision, blocker, BlockerDisposition.AUTHORIZED_INVALIDATION, "Controlled accepted invalidation during wait")
                    else:
                        env.ledger.record_requirement_manifest_change("https://api.github.com", REPO, PR, "controlled-reconciliation", ledger.ledger_revision, blocker, "new-manifest", "Scope must be reconciled")

                result = _after_owner_wait(slots, lambda: _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new)), change_remote_authority)
                assert sources(slots)[new_source]["attempt"] is None
            elif control == "concurrent":
                from auto_coder.strong_correction_scope import source_for_members

                ready = threading.Barrier(2)

                def select_contender(*args, **kwargs):
                    selected = source_for_members(*args, **kwargs)
                    assert selected is not None
                    ready.wait(timeout=10)
                    return selected

                def evaluate(_):
                    with collector.start_execution(REPO, "pr", PR, origin="ordinary-review"):
                        return _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))

                with patch("auto_coder.strong_correction_scope.source_for_members", side_effect=select_contender), ThreadPoolExecutor(max_workers=2) as executor:
                    results = list(executor.map(evaluate, range(2)))
                # A peer may reuse the now-confirmed receipt, as the native
                # sender already supports; only one actual POST is allowed.
                assert any(item.delivered for item in results), results
                result = next(item for item in results if item.delivered)
            else:
                result = _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))
            if bounded and control == "fresh":
                # Consumption invalidates optional send eligibility, not the
                # accepted proof source or the ordinary adjudication lifecycle.
                ordinary = Decision(str(uuid.uuid4()), native.context.context_id, NEXT, native.context.contract_digest, "UPHOLD", "FIX", (), "A legitimate ordinary review decision after reservation.", "chatgpt-assisted")
                new.comments.append(ReviewThreadComment(112, render_decision(ordinary), "ordinary-adjudicator", 8, "User", "2026-01-05T00:00:00Z", "2026-01-05T00:00:00Z", 110))
                restarted = ReviewAdjudicationService(github, AdjudicationContextStore(processor._adjudication_context_store_path()))
                refreshed = next(item for item in restarted.refresh(REPO, PR, data(), (9,), (7,), (7, 8)) if item.context and item.context.root_comment_id == 110)
                assert refreshed.result.decision_id == ordinary.decision_id and refreshed.result.status.value == "APPLICABLE"
                assert not refreshed.context.source_unavailable and not refreshed.context.retired_reason
                assert not refreshed.proof_context.source_unavailable and not refreshed.proof_context.retired_reason
                assert AdjudicationLedger(refreshed.proof_context, proof_only=True).current(None, None, "consumed proof source").status.value == "APPLICABLE"
                from auto_coder.review_adjudication_orchestrator import plan_adjudication_effects
                from auto_coder.review_repair_separation import require_independent_pair

                assert tuple(item.decision_id for item in plan_adjudication_effects((refreshed,), processor._get_adjudication_effect_store()).upholds) == (ordinary.decision_id,)
                with pytest.raises(ValueError, match="Comparable complete canonical repair scopes are unavailable"):
                    require_independent_pair(REPO, new_source, sources(slots)[new_source], github)
                assert len(captured) == 2
            # Fresh repository/client construction reads only persisted claims.
            env = env.reconstructed()
            slots = ImplementationSlotRepository(REPO, 1)
            _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))
            _delegate_cloud_review_thread_repair(REPO, data(), github, (old, new))
        expected = 2 if control in {"fresh", "multi", "concurrent", "bound_draft", "alternate_first", "cross_lane_duplicate", "missing_run", "crash_after_wire", "remote_rejected", "accepted_bookkeeping", "ambiguous_bookkeeping"} else 1
        assert wham.send_follow_up.call_count == expected, result
        if bounded:
            assert_public_contexts()
            assert len(captured) == expected
            events = [event for event in collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR).events if event.stage_id == "pr.repair-delegation" and event.facts.get("effect") == "accepted-scope-correction"]
            assert events[0].outcome == Outcome.DEFERRED.value
            assert events[0].facts["reason"] == "scope_native_unconfirmed"
            if control in {"fresh", "multi", "concurrent"}:
                assert sum(event.outcome == Outcome.ACCEPTED_HANDOFF.value for event in events) == (sum(item.delivered for item in results) if control == "concurrent" else 1)
                assert any(event.facts["reason"] == "scope_new_receipt_confirmed" for event in events)
                assert all(not thread.is_resolved for thread in state["threads"])
            elif control in {"target_changed", "rewritten_proof", "late_overlap", "late_head", "waited_root", "waited_revoked", "waited_pair", "remote_rejected", "ambiguous_bookkeeping"}:
                assert not any(event.outcome == Outcome.ACCEPTED_HANDOFF.value for event in events)
                reason = {
                    "target_changed": "scope_target_changed_no_wire",
                    "rewritten_proof": "scope_independent_pair_held_no_wire",
                    "late_overlap": "scope_native_unconfirmed",
                    "late_head": "scope_authority_refused_no_wire",
                    "waited_root": "scope_authority_refused_no_wire",
                    "waited_revoked": "scope_native_unconfirmed",
                    "waited_pair": "scope_authority_refused_no_wire",
                    "remote_rejected": "scope_native_rejected",
                    "ambiguous_bookkeeping": "scope_native_unconfirmed",
                }[control]
                assert any(event.facts["reason"] == reason for event in events), ([event.facts["reason"] for event in events], result)
            elif control == "stale_head":
                assert len(events) == 2  # Initial proposal hold; stale source never enters again.
            if control == "fresh":
                from tests.test_dashboard_observability import _mounted_detail

                with patch("auto_coder.dashboard.ui", MagicMock()) as ui:
                    diagram = _mounted_detail(ui, "pr", PR)
                assert "accepted scope correction" in diagram
        assert sources(slots)[first_source] == old_scope
        if bounded:
            assert slots._read()[owner.key][CodexWorkAccounting._FIELD]["operations"][old_scope["attempt"]["operation_id"]] == old_operation
        if control.startswith("old_native_extra_"):
            assert _codex_followup_state_path(REPO).read_bytes() == old_native
            assert sources(slots)[new_source]["attempt"] is None
            if control == "old_native_extra_reconcile":
                wham.reconcile_follow_up.assert_not_called()
        if control != "native_lost":
            current = json.loads(_codex_followup_state_path(REPO).read_text())
            assert all(current[key] == value for key, value in json.loads(old_native).items())
        if control in {"fresh", "multi", "concurrent", "bound_draft", "alternate_first", "cross_lane_duplicate", "missing_run"}:
            assert result.delivered
            prompt = wham.send_follow_up.call_args.kwargs["prompt"]
            if bounded:
                assert failure["expected_behavior"] in prompt
                assert failure["focused_regression_scenario"] in prompt
                assert coverage["expected_behavior"] not in prompt
                assert coverage["focused_regression_scenario"] not in prompt
                assert "another-root" not in prompt
                for qualified in failure["requirement_ids"]:
                    assert qualified in prompt
            else:
                assert SHARDS in prompt and COVERAGE not in prompt
            assert sources(slots)[new_source]["attempt"] is not None
        if control == "cross_lane_duplicate":
            from auto_coder.codex_cloud_client import CodexCloudClient
            from auto_coder.strong_correction_scope import instruction

            receipt = sources(slots)[new_source]
            assert not CodexCloudClient(repo_name=REPO).send_followup(TASK, instruction(REPO, new_source, receipt), ("different-lane-id",), strong_source=new_source, strong_revision=receipt["sealed_revision"], final_authority_check=lambda: True, force=True)
            assert wham.send_follow_up.call_count == 2
        if control in {"remote_rejected", "accepted_bookkeeping", "ambiguous_bookkeeping"}:
            attempt = sources(slots)[new_source]["attempt"]
            assert attempt is not None
            operation = slots._read()[owner.key][CodexWorkAccounting._FIELD]["operations"][attempt["operation_id"]]
            expected_outcome = {"remote_rejected": "not_delivered", "accepted_bookkeeping": "accepted", "ambiguous_bookkeeping": "unknown"}[control]
            assert operation["send_provenance"]["outcome"] == expected_outcome
        state_doc = json.loads(_cloud_review_repair_state_path(REPO).read_text())
        if control == "remote_rejected":
            assert not set(sources(slots)[new_source]["native_membership"]) & set(state_doc["pending_feedback"])
        assert set(old_scope["native_membership"]).issubset(state_doc["pending_feedback"])


def _after_owner_wait(slots, dispatch, change):
    """Change only remote/canonical authority after the real native lock competes."""
    import auto_coder.runtime_locks as locks
    from auto_coder.codex_work_fence import CodexWorkFence
    from tests.test_scoped_final_authority import _hold_owner

    at_boundary, waiting = threading.Event(), threading.Event()
    context = multiprocessing.get_context("spawn")
    acquired, release = context.Event(), context.Event()
    holder = context.Process(target=_hold_owner, args=(str(slots.storage_path), acquired, release))
    execute, flock = CodexWorkFence.execute, locks.fcntl.flock

    def gate(fence, identity, send, *args, **kwargs):
        assert kwargs.get("final_authority_check") is not None
        at_boundary.set()
        assert acquired.wait(10)
        return execute(fence, identity, send, *args, **kwargs)

    def observe(fd, operation):
        try:
            return flock(fd, operation)
        except BlockingIOError:
            if acquired.is_set():
                waiting.set()
            raise

    with patch.object(CodexWorkFence, "execute", gate), patch.object(locks.fcntl, "flock", observe), ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(copy_context().run, dispatch)
        try:
            assert at_boundary.wait(10)
            holder.start()
            assert acquired.wait(10)
            assert waiting.wait(10), "Actual owner-lock contention was not observed"
            change()
            release.set()
            return future.result(timeout=10)
        finally:
            release.set()
            if holder.pid is not None:
                holder.join(10)
                assert holder.exitcode == 0
