"""Regression coverage for accepted-launch-specific Codex PR attribution."""

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository, resolve_codex_pr_origin, task_ids_from_text
from auto_coder.issue_processor import _process_issue_codex_cloud_mode
from auto_coder.issue_stage_routing import ImplementationRetryRequest
from auto_coder.pr_processor import process_pull_request
from auto_coder.retry_dispatch import RetryDispatchRepository
from tests.pr_automation_fakes import install_pr_history


def accepted_run(issue: int, attempt: int, task: str, ref: str) -> CloudRun:
    return CloudRun("owner/repo", issue, attempt, "codex-cloud", task_id=task, backend_name="codex-alias", submission_outcome="accepted", launch_identity=f"request-{issue}-{attempt}", publication_head_repository="owner/repo", publication_head_ref=ref)


def pr(number: int, issue: int, ref: str, body_extra: str = "") -> dict[str, object]:
    return {"number": number, "body": f"Closes #{issue}\n{body_extra}", "head": {"ref": ref, "repo": {"full_name": "owner/repo"}}}


@pytest.mark.parametrize("route", ["remote", "codex/tasks", "codex/cloud/tasks"])
def test_supported_task_urls_are_exact_and_normalized(route):
    task = "task_e_Ab19"
    alternate_task = "task_e_Cd28"
    text = " ".join(
        [
            f"https://chatgpt.com/{route}/{task}",
            f"https://chat.openai.com/{route}/{alternate_task}/?x=1#ok",
            f"https://evil.example/{route}/task_e_Evil",
            f"https://chatgpt.com.evil.example/{route}/task_e_Suffix",
            f"https://user@chatgpt.com/{route}/task_e_User",
            f"https://chatgpt.com:443/{route}/task_e_Port",
            f"https://chatgpt.com/{route}/task_e_Extra/more",
            f"https://chatgpt.com/{route}/task_fake",
        ]
    )
    assert task_ids_from_text(text) == {task, alternate_task}


@pytest.mark.parametrize("route", ["remote", "codex/tasks", "codex/cloud/tasks"])
def test_task_url_establishes_durable_origin_without_publication_intent(tmp_path, route):
    runs = CloudRunRepository("owner/repo", tmp_path / "runs.json")
    bindings = CodexPrAttributionRepository("owner/repo", tmp_path / "bindings.json")
    run = replace(accepted_run(2229, 4, "task_e_Published", ""), publication_head_repository="")
    assert runs.save(run)
    metadata = pr(32, 2229, "unrelated-branch", f"https://chatgpt.com/{route}/{run.task_id}")

    result = resolve_codex_pr_origin("owner/repo", metadata, runs, bindings)

    assert result.disposition is AttributionDisposition.VERIFIED
    assert result.origin is not None
    assert (result.origin.task_id, result.origin.issue_number, result.origin.provider, result.origin.backend_name, result.origin.attempt, result.origin.launch_identity) == (
        "task_e_Published",
        2229,
        "codex-cloud",
        "codex-alias",
        4,
        "request-2229-4",
    )
    assert result.origin.evidence == "authoritative-pr-task-url+closing-reference"
    assert result.consistency_token == "1"

    reloaded_runs = CloudRunRepository("owner/repo", tmp_path / "runs.json")
    reloaded_bindings = CodexPrAttributionRepository("owner/repo", tmp_path / "bindings.json")
    assert reloaded_bindings.get(32) == result
    assert reloaded_runs.get(2229, 4) == run
    metadata["body"] = f"Closes #2229\nhttps://chatgpt.com/remote/{run.task_id}\nhttps://chatgpt.com/codex/tasks/{run.task_id}"
    assert resolve_codex_pr_origin("owner/repo", metadata, reloaded_runs, reloaded_bindings) == result
    assert reloaded_bindings.get(32) == result


def test_url_free_exact_publication_intent_establishes_durable_origin(tmp_path):
    runs = CloudRunRepository("owner/repo", tmp_path / "runs.json")
    bindings = CodexPrAttributionRepository("owner/repo", tmp_path / "bindings.json")
    run = accepted_run(2229, 0, "task_e_One", "issue-2229-attempt-0-codex-cloud")
    assert runs.save(run)
    result = resolve_codex_pr_origin("owner/repo", pr(31, 2229, run.publication_head_ref), runs, bindings)
    assert result.disposition is AttributionDisposition.VERIFIED
    assert result.origin is not None
    assert (result.origin.task_id, result.origin.issue_number, result.origin.backend_name, result.origin.attempt) == ("task_e_One", 2229, "codex-alias", 0)
    assert result.origin.evidence == "retained-publication-intent+closing-reference"
    assert result.consistency_token == "1"
    assert CodexPrAttributionRepository("owner/repo", tmp_path / "bindings.json").get(31) == result


def test_historical_binding_exposes_new_qualifying_conflict_without_rebinding(tmp_path):
    runs = CloudRunRepository("owner/repo", tmp_path / "runs.json")
    bindings = CodexPrAttributionRepository("owner/repo", tmp_path / "bindings.json")
    first = accepted_run(7, 1, "task_e_First", "issue-7-attempt-1-codex-cloud")
    second = accepted_run(7, 2, "task_e_Second", "issue-7-attempt-2-codex-cloud")
    runs.save(first)
    original = resolve_codex_pr_origin("owner/repo", pr(40, 7, first.publication_head_ref), runs, bindings)
    runs.save(second)
    changed_metadata = pr(40, 7, second.publication_head_ref, "https://chatgpt.com/codex/tasks/task_e_Second")
    replay = resolve_codex_pr_origin("owner/repo", changed_metadata, runs, bindings)
    assert replay.disposition is AttributionDisposition.CONFLICT
    assert replay.origin is not None and replay.origin.task_id == "task_e_First"
    assert bindings.get(40) == original
    removed_proof = resolve_codex_pr_origin("owner/repo", pr(40, 7, "unrelated-head"), runs, bindings)
    assert removed_proof == original


@pytest.mark.parametrize("second_route", ["remote", "codex/cloud/tasks"])
def test_weak_evidence_stays_unresolved_and_conflicting_proof_is_explicit(tmp_path, second_route):
    runs = CloudRunRepository("owner/repo", tmp_path / "runs.json")
    bindings = CodexPrAttributionRepository("owner/repo", tmp_path / "bindings.json")
    runs.save(accepted_run(9, 0, "task_e_First", "expected-one"))
    runs.save(accepted_run(9, 1, "task_e_Second", "expected-two"))
    weak = resolve_codex_pr_origin("owner/repo", pr(50, 9, "guessed-branch"), runs, bindings)
    assert weak.disposition is AttributionDisposition.UNRESOLVED
    assert weak.boundary == "no coherent accepted task and qualifying PR publication proof"
    conflicting = pr(51, 9, "guessed-branch", f"https://chatgpt.com/codex/tasks/task_e_First https://chat.openai.com/{second_route}/task_e_Second")
    assert resolve_codex_pr_origin("owner/repo", conflicting, runs, bindings).disposition is AttributionDisposition.CONFLICT
    assert bindings.get(51).disposition is AttributionDisposition.UNRESOLVED


def test_unaccepted_run_and_foreign_head_cannot_become_verified(tmp_path):
    runs = CloudRunRepository("owner/repo", tmp_path / "runs.json")
    bindings = CodexPrAttributionRepository("owner/repo", tmp_path / "bindings.json")
    run = replace(accepted_run(10, 0, "task_e_Pending", "expected"), submission_outcome="indeterminate")
    runs.save(run)
    metadata = pr(52, 10, "expected")
    metadata["head"] = {"ref": "expected", "repo": {"full_name": "fork/repo"}}
    assert resolve_codex_pr_origin("owner/repo", metadata, runs, bindings).disposition is AttributionDisposition.UNRESOLVED


def test_initial_dispatch_persists_intent_before_submit_and_recovers_accepted_receipt(tmp_path, monkeypatch):
    """REQ-002: the real dispatch boundary never submits before durable intent."""
    from tests.issue_execution_support import invoke_adopted

    monkeypatch.setenv("HOME", str(tmp_path))
    issue = {
        "number": 2229,
        "title": "Attribute PR",
        "body": "Implement it",
        "labels": [],
        "specification_repository": "owner/spec",
        "specification_branch": "planning",
    }
    retry = ImplementationRetryRequest(
        "request-2229",
        "owner/repo",
        2229,
        "generation-1",
        "attempt-1",
        "owned",
        "execution-1",
        predecessor_captured=True,
    )

    with (
        patch("auto_coder.codex_cloud_client.CodexCloudClient") as client_type,
        patch("auto_coder.issue_processor.get_current_attempt", return_value=0),
        patch("auto_coder.issue_processor.get_commit_log", return_value=""),
        patch("auto_coder.cloud_run.CloudRunRepository.acquire_submission_claim", side_effect=OSError("intent unavailable")),
    ):
        blocked = invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", issue, AutomationConfig(), MagicMock(), "codex-alias")

    client_type.return_value.submit_task.assert_not_called()
    assert blocked == ["Deferred Codex Cloud task for issue #2229: could not persist submission claim: intent unavailable"]
    assert CloudRunRepository("owner/repo").get(2229, 0) is None

    receipts = RetryDispatchRepository("owner/repo")
    receipts.claim(
        retry,
        "codex-cloud",
        "codex-alias",
        {
            "base_branch": "main",
            "specification_repository": "owner/spec",
            "specification_branch": "planning",
        },
    )
    receipt = receipts.allocate_numeric_attempt(retry.request_id, [2])
    assert receipt.numeric_attempt == 3
    receipts.record_outcome(
        retry.request_id,
        "accepted",
        external_id="task_e_Accepted",
        external_url="https://chatgpt.com/codex/tasks/task_e_Accepted",
        environment_id="environment-retained",
    )

    with (
        patch("auto_coder.codex_cloud_client.CodexCloudClient") as replay_client_type,
        patch("auto_coder.issue_processor.get_current_attempt", return_value=2),
        patch("auto_coder.issue_processor.get_commit_log", return_value=""),
        patch("auto_coder.issue_processor._durable_retry_authority", return_value=retry),
    ):
        recovered = invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", issue, AutomationConfig(), MagicMock(), "codex-alias", retry_authority=retry)

    replay_client_type.return_value.submit_task.assert_not_called()
    assert "retry receipt lacks this execution's adopted specification" in recovered[0]
    run = CloudRunRepository("owner/repo").get(2229, 3)
    assert run is None
    unresolved = resolve_codex_pr_origin(
        "owner/repo",
        pr(60, 2229, "issue-2229-attempt-3-codex-cloud"),
        CloudRunRepository("owner/repo"),
        CodexPrAttributionRepository("owner/repo"),
    )
    assert unresolved.disposition is AttributionDisposition.UNRESOLVED


def test_duplicate_accepted_task_id_with_conflicting_launches_is_conflict(tmp_path):
    for reverse in (False, True):
        suffix = "reverse" if reverse else "forward"
        runs = CloudRunRepository("owner/repo", tmp_path / f"runs-{suffix}.json")
        bindings = CodexPrAttributionRepository("owner/repo", tmp_path / f"bindings-{suffix}.json")
        candidates = [
            accepted_run(12, 1, "task_e_Duplicate", "head-one"),
            replace(accepted_run(12, 2, "task_e_Duplicate", "head-two"), backend_name="other-backend"),
        ]
        for run in reversed(candidates) if reverse else candidates:
            runs.save(run)
        metadata = pr(61, 12, "unrelated", "https://chatgpt.com/codex/tasks/task_e_Duplicate")
        result = resolve_codex_pr_origin("owner/repo", metadata, runs, bindings)
        assert result.disposition is AttributionDisposition.CONFLICT
        assert bindings.get(61).disposition is AttributionDisposition.UNRESOLVED


def test_real_pr_processing_verifies_url_free_intent_without_retargeting_jules(tmp_path, monkeypatch):
    """REQ-007: a production PR pass persists URL-free accepted attribution."""
    monkeypatch.setattr("auto_coder.cloud_run.Path.home", lambda: tmp_path)
    monkeypatch.setattr("auto_coder.codex_pr_attribution.Path.home", lambda: tmp_path)
    monkeypatch.setattr("auto_coder.cloud_manager.Path.home", lambda: tmp_path)
    repository = "owner/repo"
    run = accepted_run(2229, 4, "task_e_Published", "issue-2229-attempt-4-codex-cloud")
    CloudRunRepository(repository).save(run)
    manager = CloudManager(repository)
    legacy = CloudTaskBinding("jules", "legacy-jules-session", "jules")
    assert manager.ensure_binding(2229, legacy)
    metadata = {
        **pr(2237, 2229, run.publication_head_ref),
        "state": "open",
        "user": {"login": "codex"},
        "changed_files": 1,
        "head": {"ref": run.publication_head_ref, "sha": "head-sha", "repo": {"full_name": repository}},
        "base": {"ref": "main", "sha": "base-sha"},
    }

    class FreshMetadataClient:
        def __init__(self) -> None:
            self.strict_reads = 0
            self.live = metadata
            self.update_attempts = []
            self.write_error = None
            self.apply_before_error = False

        def get_pull_request_metadata_strict(self, repo_name: str, pr_number: int) -> dict[str, object]:
            assert (repo_name, pr_number) == (repository, 2237)
            self.strict_reads += 1
            return self.live

        def get_repository(self, repo_name: str):
            assert repo_name == repository
            return ProjectionRepository(self)

    github = FreshMetadataClient()
    install_pr_history(github, lambda _repo, _pr: github.live["head"]["sha"])
    closed = MagicMock(closed=True, actions=[], issue_numbers=())
    with patch("auto_coder.pr_processor._close_empty_pr", return_value=closed):
        process_pull_request(github, AutomationConfig(), repository, {"number": 2237})

    assert github.strict_reads == 2
    assert github.update_attempts == ["Closes #2229\n\nhttps://chatgpt.com/remote/task_e_Published"]
    established = CodexPrAttributionRepository(repository).get(2237)
    assert established.disposition is AttributionDisposition.VERIFIED
    assert established.origin is not None
    assert (established.origin.task_id, established.origin.provider, established.origin.backend_name, established.origin.attempt) == (
        "task_e_Published",
        "codex-cloud",
        "codex-alias",
        4,
    )
    assert established.origin.evidence == "retained-publication-intent+closing-reference"
    assert established.consistency_token == "1"
    assert manager.get_binding(2229) == legacy


class ProjectionPull:
    def __init__(self, client):
        self.client = client

    def edit(self, *, body):
        self.client.update_attempts.append(body)
        if self.client.write_error is not None:
            if self.client.apply_before_error:
                self.client.live["body"] = body
            raise self.client.write_error
        self.client.live["body"] = body
        return {"body": body}


class ProjectionRepository:
    def __init__(self, client):
        self.client = client

    def get_pull(self, number):
        assert number == self.client.live["number"]
        return ProjectionPull(self.client)


class ProjectionGitHub:
    def __init__(self, live):
        self.live = live
        self.reads = 0
        self.update_attempts = []
        self.write_error = None
        self.apply_before_error = False

    def get_pull_request_metadata_strict(self, repository, number):
        assert (repository, number) == ("owner/repo", self.live["number"])
        self.reads += 1
        return {**self.live, "head": dict(self.live["head"])}

    def get_repository(self, repository):
        assert repository == "owner/repo"
        return ProjectionRepository(self)


def _projection_metadata(body="Summary\n\nTesting\n\nCloses #2230"):
    return {
        "number": 77,
        "body": body,
        "head": {"ref": "issue-2230-attempt-0-codex-cloud", "repo": {"full_name": "owner/repo"}},
    }


def _prepare_projection(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.cloud_run.Path.home", lambda: tmp_path)
    monkeypatch.setattr("auto_coder.codex_pr_attribution.Path.home", lambda: tmp_path)
    run = accepted_run(2230, 0, "task_e_Projected77", "issue-2230-attempt-0-codex-cloud")
    CloudRunRepository("owner/repo").save(run)


@pytest.mark.parametrize("present_route", ["remote", "codex/tasks", "codex/cloud/tasks"])
def test_verified_projection_uses_fresh_body_and_is_idempotent(tmp_path, monkeypatch, present_route):
    """REQ-001/002/003: only the exact durable origin reaches a fresh PR body."""
    from auto_coder.pr_processor import _link_codex_cloud_pr_to_issue

    _prepare_projection(tmp_path, monkeypatch)
    stale = _projection_metadata("Old summary\n\nCloses #2230")
    github = ProjectionGitHub(_projection_metadata("Author's new summary\n\nTesting retained\n\nCloses #2230"))

    first = _link_codex_cloud_pr_to_issue("owner/repo", stale, github)
    expected = "Author's new summary\n\nTesting retained\n\nCloses #2230\n\nhttps://chatgpt.com/remote/task_e_Projected77"
    assert (first.status, first.confirmed, first.confirmed_body) == ("updated", True, expected)
    assert github.live["body"] == expected
    assert stale["body"] == expected
    assert github.update_attempts == [expected]

    retained_body = f"Author edit\n\nCloses #2230\n\n[task](https://chat.openai.com/{present_route}/task_e_Projected77/?view=1#turn)"
    github.live["body"] = retained_body
    second = _link_codex_cloud_pr_to_issue("owner/repo", stale, github)
    assert second.status == "present"
    assert second.confirmed_body == retained_body
    assert stale["body"] == github.live["body"] == retained_body
    assert github.update_attempts == [expected]


def test_projection_failure_and_ambiguous_write_recover_after_restart(tmp_path, monkeypatch):
    """REQ-004/005: failed publication is not success and durable ownership retries."""
    from auto_coder.pr_processor import _link_codex_cloud_pr_to_issue

    _prepare_projection(tmp_path, monkeypatch)
    original = _projection_metadata()
    github = ProjectionGitHub(original)
    github.write_error = RuntimeError("response lost")
    github.apply_before_error = True

    failed = _link_codex_cloud_pr_to_issue("owner/repo", dict(original), github)
    assert failed.status == "failed"
    assert not failed.confirmed
    assert len(github.update_attempts) == 1

    reconstructed = ProjectionGitHub(dict(github.live))
    recovered = _link_codex_cloud_pr_to_issue("owner/repo", {"number": 77, "body": "stale"}, reconstructed)
    assert recovered.status == "present"
    assert reconstructed.update_attempts == []
    origin = CodexPrAttributionRepository("owner/repo").get(77).origin
    assert origin is not None
    assert (origin.task_id, origin.attempt) == ("task_e_Projected77", 0)


def test_projection_without_verified_origin_never_guesses_from_issue_state(tmp_path, monkeypatch):
    """REQ-001/005: current pointers and manual URLs cannot create PR ownership."""
    from auto_coder.pr_processor import _link_codex_cloud_pr_to_issue

    monkeypatch.setattr("auto_coder.cloud_run.Path.home", lambda: tmp_path)
    monkeypatch.setattr("auto_coder.codex_pr_attribution.Path.home", lambda: tmp_path)
    live = _projection_metadata("Closes #2230\n\nhttps://example.com/codex/tasks/task_e_Manual")
    github = ProjectionGitHub(live)

    result = _link_codex_cloud_pr_to_issue("owner/repo", dict(live), github)
    assert result.status == "deferred"
    assert "UNRESOLVED" in result.diagnostic
    assert github.update_attempts == []


@pytest.mark.parametrize(
    "case",
    [
        "legacy-other",
        "full-other",
        "fork-other",
        "controller-other",
        "numbered-other",
        "retained-other",
        "human",
        "local",
        "legacy",
        "competing",
        "both-unbound",
        "both-heads",
        "partial-other",
        "link-inventory",
        "partial",
        "retained",
        "associated",
        "inventory",
        "local-inventory",
        "linked",
        "retained-inventory",
        "local-index",
        "controller-index",
        "partial-linked",
        "missing-sha-inventory",
    ],
)
def test_task_links_at_ordinary_ingress_and_merge_preflight(tmp_path, monkeypatch, case):
    from auto_coder import pr_processor

    monkeypatch.setenv("HOME", str(tmp_path))
    repo = "owner/repo"
    runs = CloudRunRepository(repo)
    registry = CodexPrAttributionRepository(repo)
    first = accepted_run(9, 0, "task_e_First", "topic")
    if case == "associated":
        first = replace(first, issue_number=10, pull_request_numbers=[51])
    if case == "fork-other":
        first = replace(first, publication_head_repository="owner/fork")
    elif case == "both-unbound" or case.endswith("-other"):
        first = replace(first, publication_head_ref="previous-topic")
    if case in {"partial", "partial-linked", "partial-other"}:
        first = replace(first, adoption_id="incomplete")
    if case == "full-other":
        first = replace(first, adoption_id="adopted", base_branch="main", specification_repository="owner/spec", specification_branch="planning", implementation_attempt="attempt", implementation_incarnation="incarnation")
    if case == "numbered-other":
        first = replace(first, pull_request_numbers=[51])
    if case.endswith("-other") or case in {"legacy", "competing", "both-unbound", "both-heads", "partial-other", "partial", "retained", "associated", "retained-inventory", "partial-linked"}:
        assert runs.save(first)
    if case in {"competing", "both-unbound", "both-heads"}:
        assert runs.save(accepted_run(9, 1, "task_e_Second", "topic" if case == "both-heads" else "other"))
    if case in {"retained", "retained-inventory"}:
        assert resolve_codex_pr_origin(repo, pr(51, 9, "topic"), runs, registry).disposition is AttributionDisposition.VERIFIED
    if case == "retained-other":
        assert resolve_codex_pr_origin(repo, pr(51, 9, first.publication_head_ref), runs, registry).disposition is AttributionDisposition.VERIFIED
    before = registry.get(51)
    links = "https://chatgpt.com/remote/task_e_First https://chatgpt.com/remote/task_e_Second"
    failed_reads = []

    def unavailable(*args):
        failed_reads.append(args)
        raise OSError("offline optional history")

    if case.endswith("inventory"):
        monkeypatch.setattr(CloudRunRepository, "list_codex_attribution_runs", unavailable)
    if case in {"linked", "partial-linked"}:
        monkeypatch.setattr(CloudRunRepository, "list_for_issue", unavailable)
    if case.endswith("index"):
        from auto_coder.local_job_handoff import LocalJobStore

        LocalJobStore()
        monkeypatch.setattr("auto_coder.cloud_pr_followup.has_unbound_publication", unavailable)
    if case.endswith(("inventory", "index", "linked")):
        links = ""
    if case.endswith("-other") or case == "link-inventory":
        links = "https://chatgpt.com/remote/task_e_First"
    if case in {"local", "local-inventory"}:
        links += "\n<!-- auto-coder:local-llm -->"
    metadata = dict(pr(51, 9, "topic", links), state="open", user={"login": "alice"}, changed_files=1, base={"ref": "main", "sha": "b" * 40})
    metadata["head"]["sha"] = "a" * 40
    if case == "inventory":
        metadata["body"] = "Update documentation"
    if case == "missing-sha-inventory":
        metadata["head"].pop("sha")
    if case in {"controller-index", "controller-other"}:
        metadata["user"]["login"] = "controller[bot]"

    reads = []

    class ReadOnlyClient:
        token = None
        _auth_provider = None

        def get_authenticated_user_login(self):
            return "fixture-controller"

        def get_pr_review_threads_strict(self, repository, number):
            reads.append((repository, number))
            return []

        def get_pull_request_metadata_strict(self, repository, number):
            assert (repository, number) == (repo, 51)
            return dict(metadata)

    client = ReadOnlyClient()
    install_pr_history(client, "a" * 40)
    config = AutomationConfig()
    allowed = case in {"legacy-other", "full-other", "fork-other", "competing", "both-unbound", "partial-other", "link-inventory", "human", "local", "legacy", "inventory", "local-inventory", "linked", "local-index"}
    observed = {"number": 51, "_verified_codex_pr_origin": "forged"}
    decision = pr_processor.evaluate_pr_ingress(client, repo, observed)
    assert decision.allow_ordinary_processing is allowed, decision
    if case.endswith(("inventory", "index")) or case == "linked":
        assert failed_reads
        if allowed and case != "link-inventory":
            assert "_codex_pr_attribution_required" not in observed
    assert "_verified_pr_origin" not in observed and "_verified_codex_pr_origin" not in observed
    if case.endswith("-other") or case in {"competing", "both-unbound", "both-heads", "link-inventory"}:
        assert observed["_codex_pr_attribution_required"] is True
        correlation = resolve_codex_pr_origin(repo, observed, runs, registry, github_client=client)
        assert correlation.disposition is (AttributionDisposition.UNAVAILABLE if case == "link-inventory" else AttributionDisposition.CONFLICT)
        assert correlation.origin is None
    assert pr_processor._resolve_cloud_task_origin(repo, observed, client).origin is None

    from tests.ci_observation_fakes import authoritative_ci_status

    monkeypatch.setattr(pr_processor, "_get_mergeable_state", lambda *_: {"mergeable": True, "merge_state_status": "clean"})
    monkeypatch.setattr(pr_processor, "_check_github_actions_status", authoritative_ci_status(success=True, ids=[1]))
    monkeypatch.setattr(pr_processor, "check_github_actions_and_exit_if_in_progress", lambda **_: True)
    config.AUTO_MERGE = False
    config.review_without_merge_pr_url = "https://github.com/owner/repo/pull/51"
    with patch.object(pr_processor, "_close_empty_pr", return_value=MagicMock(closed=False)), patch.object(pr_processor, "LabelManager") as labels:
        labels.return_value.__enter__.return_value = True
        result = process_pull_request(client, config, repo, {"number": 51})
        if allowed:
            assert (repo, 51) in reads, result
        else:
            assert result.outcome.value == "deferred"
            assert reads == []
            labels.assert_not_called()

    config = AutomationConfig()
    # Stop immediately after the final origin gate, before any mutation.
    api = MagicMock()
    api.pulls.get.return_value = dict(metadata)
    with patch("auto_coder.util.gh_cache.get_ghapi_client", return_value=api), patch.object(pr_processor, "_is_pr_review_thread_gate_enabled", return_value=False), patch.object(pr_processor, "check_pr_repair_exhaustion", side_effect=RuntimeError("stop at allowance read")) as allowance:
        assert pr_processor._merge_pr(repo, 51, {}, config, github_client=client) is False
        if case in {"retained", "retained-inventory", "retained-other"}:
            api.pulls.get.assert_not_called()
        else:
            api.pulls.get.assert_called_once_with("owner", "repo", 51)
        assert allowance.call_count == int(allowed)
        api.pulls.merge.assert_not_called()
    assert registry.get(51) == before
