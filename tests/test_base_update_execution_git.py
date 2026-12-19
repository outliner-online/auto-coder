"""Production-entry regressions for local conflict execution."""

import subprocess
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.pr_processor import _resolve_pr_merge_conflicts, _start_mergeability_remediation, _update_with_base_branch
from auto_coder.pr_repair_dispatch import RepairDisposition
from auto_coder.utils import CommandResult
from auto_coder.worktree_utils import isolated_local_llm_worktree

pytestmark = pytest.mark.pr_repair_contract


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=root, check=check, capture_output=True, text=True)


def github_for_remote(work: Path, prs: dict[int, dict[str, object]]) -> MagicMock:
    """Expose authoritative history from this test's actual remote refs."""
    remote = Path(git(work, "remote", "get-url", "origin").stdout.strip())
    client = MagicMock(token="token")

    def metadata(repository: str, pr_number: int) -> dict[str, object]:
        assert repository == "owner/repo"
        observed = prs[pr_number]
        head_ref = observed["head"]["ref"]
        base_ref = observed["base"]["ref"]
        head = git(remote, "rev-parse", f"refs/heads/{head_ref}").stdout.strip()
        base = git(remote, "rev-parse", f"refs/heads/{base_ref}").stdout.strip()
        return {**observed, "state": "open", "head": {**observed["head"], "sha": head}, "base": {**observed["base"], "sha": base}}

    def history(repository: str, pr_number: int) -> PRCommitHistory:
        current = metadata(repository, pr_number)
        head = current["head"]["sha"]
        base = current["base"]["sha"]
        commits = tuple(PRCommit(sha, git(remote, "show", "-s", "--format=%B", sha).stdout) for sha in git(remote, "rev-list", "--reverse", f"{base}..{head}").stdout.splitlines())
        return PRCommitHistory(head, len(commits), commits)

    client.get_pull_request_metadata_strict.side_effect = metadata
    client.get_pr_automation_history_strict.side_effect = history
    return client


def conflict_repository(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    work = tmp_path / "work"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "release/2.x", str(seed))
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "config", "user.name", "Test")
    (seed / "app.txt").write_text("original\n")
    git(seed, "add", "app.txt")
    git(seed, "commit", "-m", "initial")
    git(seed, "remote", "add", "origin", str(remote))
    git(seed, "push", "-u", "origin", "release/2.x")
    git(seed, "checkout", "-b", "feature")
    (seed / "app.txt").write_text("feature\n")
    git(seed, "commit", "-am", "feature")
    git(seed, "push", "-u", "origin", "feature")
    git(seed, "checkout", "release/2.x")
    (seed / "app.txt").write_text("base\n")
    git(seed, "commit", "-am", "base")
    git(seed, "push")
    git(seed, "checkout", "-b", "develop")
    (seed / "develop.txt").write_text("develop\n")
    git(seed, "add", "develop.txt")
    git(seed, "commit", "-m", "develop base")
    git(seed, "push", "-u", "origin", "develop")
    git(tmp_path, "clone", "--branch", "feature", str(remote), str(work))
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test")
    head = git(work, "rev-parse", "HEAD").stdout.strip()
    base = git(seed, "rev-parse", "release/2.x").stdout.strip()
    return work, {
        "number": 2542,
        "body": "<!-- auto-coder:local-llm -->",
        "author": {"login": "local-user"},
        "user": {"login": "local-user"},
        "head": {"ref": "feature", "sha": head},
        "base": {"ref": "release/2.x", "sha": base},
        "baseRefName": "release/2.x",
    }


def clean_update_repository(tmp_path: Path) -> tuple[Path, Path, dict[str, object]]:
    """Create a PR branch that can merge a one-commit base advance cleanly."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "main", str(seed))
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "config", "user.name", "Test")
    (seed / "common.txt").write_text("common\n")
    git(seed, "add", "common.txt")
    git(seed, "commit", "-m", "initial")
    git(seed, "remote", "add", "origin", str(remote))
    git(seed, "push", "-u", "origin", "main")
    git(seed, "checkout", "-b", "feature")
    (seed / "feature.txt").write_text("feature\n")
    git(seed, "add", "feature.txt")
    git(seed, "commit", "-m", "feature")
    git(seed, "push", "-u", "origin", "feature")
    input_head = git(seed, "rev-parse", "HEAD").stdout.strip()
    git(seed, "checkout", "main")
    (seed / "base.txt").write_text("base\n")
    git(seed, "add", "base.txt")
    git(seed, "commit", "-m", "base advance")
    git(seed, "push")
    work = tmp_path / "work"
    git(tmp_path, "clone", "--branch", "feature", str(remote), str(work))
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test")
    return (
        work,
        remote,
        {
            "number": 2552,
            "head": {"ref": "feature", "sha": input_head},
            "base": {"ref": "main"},
        },
    )


@pytest.mark.parametrize("outcome", ["lost-response", "actor-advanced"])
def test_clean_update_reconciles_failed_push_without_blind_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _use_real_commands: None,
    outcome: str,
) -> None:
    work, remote, pr_data = clean_update_repository(tmp_path)
    github = github_for_remote(work, {pr_data["number"]: pr_data})
    monkeypatch.chdir(work)
    push_calls = 0
    provider = MagicMock()

    def controlled_push(**_kwargs: object) -> CommandResult:
        nonlocal push_calls
        push_calls += 1
        if outcome == "lost-response":
            git(work, "push", "origin", "HEAD:feature")
        else:
            actor = tmp_path / "actor"
            git(tmp_path, "clone", "--branch", "feature", str(remote), str(actor))
            git(actor, "config", "user.email", "actor@example.com")
            git(actor, "config", "user.name", "Actor")
            (actor / "actor.txt").write_text("actor\n")
            git(actor, "add", "actor.txt")
            git(actor, "commit", "-m", "actor advance")
            git(actor, "push", "origin", "feature")
        return CommandResult(False, "", "controlled lost response", 1)

    with (
        patch("auto_coder.pr_processor.git_push", side_effect=controlled_push),
        patch("auto_coder.pr_processor._dispatch_cloud_conflict_repair", provider),
        patch("auto_coder.base_update_execution.time.sleep") as sleep,
    ):
        result = _update_with_base_branch("owner/repo", pr_data, AutomationConfig(), github_client=github)

    assert result.repair_result is not None
    candidate = git(work, "rev-parse", "HEAD").stdout.strip()
    remote_head = git(tmp_path, "--git-dir", str(remote), "rev-parse", "refs/heads/feature").stdout.strip()
    assert result.repair_result.resulting_head == candidate
    assert result.repair_result.input_head == pr_data["head"]["sha"]
    assert result.repair_result.repository == "owner/repo"
    assert result.repair_result.pr_number == 2552
    assert push_calls == 1
    sleep.assert_not_called()
    provider.assert_not_called()
    if outcome == "lost-response":
        assert result.repair_result.disposition is RepairDisposition.APPLIED
        assert result.repair_result.synchronized is True
        assert remote_head == candidate
    else:
        assert result.repair_result.disposition is RepairDisposition.REFUSED
        assert result.repair_result.synchronized is False
        assert remote_head != candidate
        assert git(work, "status", "--porcelain").stdout == ""


def test_real_rejections_preserve_candidate_and_continue_to_distinct_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _use_real_commands: None,
) -> None:
    """REQ-001/004/006: real rejection stays local and batch work continues."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    work = tmp_path / "work"
    attempts = tmp_path / "rejected-attempts"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "main", str(seed))
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "config", "user.name", "Test")
    (seed / "common.txt").write_text("common\n")
    git(seed, "add", "common.txt")
    git(seed, "commit", "-m", "initial")
    git(seed, "remote", "add", "origin", str(remote))
    git(seed, "push", "-u", "origin", "main")

    heads: dict[str, str] = {}
    for branch, filename in (("rejected", "rejected.txt"), ("unrelated", "unrelated.txt")):
        git(seed, "checkout", "-b", branch, "main")
        (seed / filename).write_text(f"{branch} identity\n")
        git(seed, "add", filename)
        git(seed, "commit", "-m", f"create {branch}")
        git(seed, "push", "-u", "origin", branch)
        heads[branch] = git(seed, "rev-parse", "HEAD").stdout.strip()

    git(seed, "checkout", "main")
    (seed / "base.txt").write_text("base advance\n")
    git(seed, "add", "base.txt")
    git(seed, "commit", "-m", "advance base")
    git(seed, "push", "origin", "main")
    git(tmp_path, "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/main")
    git(tmp_path, "clone", str(remote), str(work))
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test")

    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\n" f"attempts='{attempts}'\n" "while read old new ref; do\n" '  if [ "$ref" = "refs/heads/rejected" ]; then\n' '    printf "%s %s %s\\n" "$old" "$new" "$ref" >> "$attempts"\n' '    echo "controlled rejection" >&2\n' "    exit 1\n" "  fi\n" "done\n" "exit 0\n")
    hook.chmod(0o755)
    monkeypatch.chdir(work)

    prs = {
        2552: {"number": 2552, "head": {"ref": "rejected", "sha": heads["rejected"]}, "base": {"ref": "main"}},
        2553: {"number": 2553, "head": {"ref": "unrelated", "sha": heads["unrelated"]}, "base": {"ref": "main"}},
    }
    api = MagicMock()
    api.pulls.get.side_effect = lambda _owner, _repo, pull_number: prs[pull_number]
    github = github_for_remote(work, prs)
    provider = MagicMock()

    with (
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.pr_processor.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor._dispatch_cloud_conflict_repair", provider),
        patch("auto_coder.git_branch.try_llm_commit_push") as llm_recovery,
        patch("auto_coder.base_update_execution.time.sleep"),
    ):
        rejected = _start_mergeability_remediation(2552, "dirty", "owner/repo")
        unrelated = _start_mergeability_remediation(2553, "dirty", "owner/repo")

    assert rejected.repair_result is not None
    assert rejected.repair_result.disposition is RepairDisposition.FAILED
    assert rejected.repair_result.input_head == heads["rejected"]
    rejected_candidate = rejected.repair_result.resulting_head
    assert rejected_candidate and rejected_candidate != heads["rejected"]
    assert git(work, "rev-parse", "rejected").stdout.strip() == rejected_candidate
    assert git(work, "show", "rejected:rejected.txt").stdout == "rejected identity\n"
    assert git(work, "show", "rejected:base.txt").stdout == "base advance\n"
    assert git(tmp_path, "--git-dir", str(remote), "rev-parse", "refs/heads/rejected").stdout.strip() == heads["rejected"]
    assert len(attempts.read_text().splitlines()) == 2

    assert unrelated.repair_result is not None
    assert unrelated.repair_result.disposition is RepairDisposition.APPLIED
    assert unrelated.repair_result.resulting_head == git(tmp_path, "--git-dir", str(remote), "rev-parse", "refs/heads/unrelated").stdout.strip()
    assert git(work, "show", "unrelated:unrelated.txt").stdout == "unrelated identity\n"
    provider.assert_not_called()
    llm_recovery.assert_not_called()


def test_real_retry_lease_refuses_destination_advanced_during_delay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _use_real_commands: None,
) -> None:
    """REQ-004: the bounded retry cannot pull or overwrite a new remote head."""
    work, remote, pr_data = clean_update_repository(tmp_path)
    github = github_for_remote(work, {pr_data["number"]: pr_data})
    monkeypatch.chdir(work)
    hook_count = tmp_path / "hook-count"
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\n" f"count='{hook_count}'\n" 'n=$(cat "$count" 2>/dev/null || echo 0)\n' "n=$((n + 1))\n" 'echo "$n" > "$count"\n' 'if [ "$n" -eq 1 ]; then echo "reject first response" >&2; exit 1; fi\n' "exit 0\n")
    hook.chmod(0o755)
    actor_head = ""

    def advance_destination(_seconds: float) -> None:
        nonlocal actor_head
        actor = tmp_path / "actor"
        git(tmp_path, "clone", "--branch", "feature", str(remote), str(actor))
        git(actor, "config", "user.email", "actor@example.com")
        git(actor, "config", "user.name", "Actor")
        (actor / "actor.txt").write_text("actor won race\n")
        git(actor, "add", "actor.txt")
        git(actor, "commit", "-m", "advance during retry delay")
        git(actor, "push", "origin", "feature")
        actor_head = git(actor, "rev-parse", "HEAD").stdout.strip()

    with (
        patch("auto_coder.base_update_execution.time.sleep", side_effect=advance_destination),
        patch("auto_coder.git_branch.git_pull") as pull,
        patch("auto_coder.git_branch.try_llm_commit_push") as llm_recovery,
    ):
        result = _update_with_base_branch("owner/repo", pr_data, AutomationConfig(), github_client=github)

    assert result.repair_result is not None
    assert result.repair_result.disposition is RepairDisposition.REFUSED
    assert result.repair_result.synchronized is False
    assert actor_head
    assert git(tmp_path, "--git-dir", str(remote), "rev-parse", "refs/heads/feature").stdout.strip() == actor_head
    assert result.repair_result.resulting_head == git(work, "rev-parse", "HEAD").stdout.strip()
    assert result.repair_result.resulting_head != actor_head
    assert git(work, "status", "--porcelain").stdout == ""
    pull.assert_not_called()
    llm_recovery.assert_not_called()


@pytest.mark.parametrize(
    ("response", "resolve_file", "push_ok", "expected"),
    [
        ("CANNOT_FIX", False, True, RepairDisposition.FAILED),
        ("ACTION_SUMMARY: repaired", True, True, RepairDisposition.APPLIED),
        ("ACTION_SUMMARY: repaired", True, False, RepairDisposition.FAILED),
    ],
)
@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "review-without-merge"])
def test_update_entry_preserves_real_private_workspace_publication_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _use_real_commands: None,
    response: str,
    resolve_file: bool,
    push_ok: bool,
    expected: RepairDisposition,
    scoped: bool,
) -> None:
    work, pr_data = conflict_repository(tmp_path)
    monkeypatch.chdir(work)
    turns = 0

    def local_turn(_prompt: str) -> str:
        nonlocal turns
        turns += 1
        assert git(work, "ls-files", "-u").stdout == ""
        with isolated_local_llm_worktree(work) as workspace:
            private_file = Path(workspace) / "app.txt"
            assert "<<<<<<<" in private_file.read_text()
            if resolve_file:
                private_file.write_text("feature\nbase\n")
        return response

    failed_push = CommandResult(False, "", "push rejected", 1)
    successful_push = CommandResult(True, "", "", 0)
    github = github_for_remote(work, {pr_data["number"]: pr_data})
    github.get_pull_request.return_value = pr_data
    github.get_pr_details.return_value = {**pr_data, "head_branch": "feature"}
    with (
        patch("auto_coder.conflict_resolver.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.conflict_resolver.get_linked_issues_context", return_value=""),
        patch("auto_coder.conflict_resolver.get_commit_log", return_value="history"),
        patch("auto_coder.conflict_resolver.create_high_score_backend_manager", return_value=None),
        patch("auto_coder.conflict_resolver.run_llm_prompt", side_effect=local_turn),
        patch(
            "auto_coder.conflict_resolver.git_push",
            side_effect=[successful_push] if push_ok else [failed_push, failed_push],
        ) as push,
        patch("auto_coder.conflict_resolver._trigger_fallback_for_conflict_failure"),
        patch("auto_coder.pr_processor._dispatch_cloud_conflict_repair") as cloud,
    ):
        cloud.return_value = MagicMock(disposition=RepairDisposition.REFUSED, reason="local origin", actions=())
        config = AutomationConfig()
        if scoped:
            config.review_without_merge_pr_url = "https://github.com/owner/repo/pull/2542"
            config.AUTO_MERGE = False
        result = _update_with_base_branch("owner/repo", pr_data, config, github_client=github)

    assert result.repair_result is not None
    assert result.repair_result.disposition is expected
    assert turns == 1
    assert push.call_count == int(resolve_file)
    assert not any("degrade" in action.lower() for action in result)
    if expected is RepairDisposition.APPLIED:
        assert result.repair_result.resulting_head == git(work, "rev-parse", "HEAD").stdout.strip()


def test_definitive_entry_carries_non_main_base_into_real_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _use_real_commands: None) -> None:
    work, pr_data = conflict_repository(tmp_path)
    monkeypatch.chdir(work)
    api = MagicMock()
    api.pulls.get.return_value = pr_data
    github = github_for_remote(work, {pr_data["number"]: pr_data})
    with (
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.pr_processor.get_ghapi_client", return_value=api),
        patch("auto_coder.base_update_execution._run_local_conflict_operation", return_value=False) as operation,
    ):
        assert not _resolve_pr_merge_conflicts("owner/repo", 2542, AutomationConfig())

    operation.assert_called_once_with(ANY, ANY, pr_data)


def test_definitive_entry_refuses_changed_head_and_base_before_git_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _use_real_commands: None) -> None:
    work, observed = conflict_repository(tmp_path)
    monkeypatch.chdir(work)
    changed = {
        **observed,
        "head": {"ref": "feature", "sha": "H2"},
        "base": {"ref": "develop", "sha": "B2"},
    }
    api = MagicMock()
    api.pulls.get.side_effect = [observed, changed]
    github = github_for_remote(work, {observed["number"]: observed})
    original_head = git(work, "rev-parse", "HEAD").stdout.strip()
    with (
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.pr_processor.get_ghapi_client", return_value=api),
        patch("auto_coder.base_update_execution._run_local_conflict_operation") as operation,
    ):
        assert not _resolve_pr_merge_conflicts("owner/repo", 2542, AutomationConfig())

    operation.assert_not_called()
    assert git(work, "rev-parse", "HEAD").stdout.strip() == original_head
    assert git(work, "status", "--porcelain").stdout == ""


def test_historical_jules_base_conflict_does_not_send_or_fallback(tmp_path, monkeypatch, _use_real_commands):
    work, pr_data = conflict_repository(tmp_path)
    monkeypatch.chdir(work)
    pr_data.update(author={"login": "google-labs-jules"}, user={"login": "google-labs-jules"}, body="Session ID: historical-session")
    github = github_for_remote(work, {pr_data["number"]: pr_data})
    client = MagicMock()
    with (
        patch("auto_coder.pr_processor._dispatch_cloud_conflict_repair") as cloud,
        patch("auto_coder.pr_processor._dispatch_local_conflict_repair") as local,
    ):
        result = _update_with_base_branch("owner/repo", pr_data, AutomationConfig(), github_client=github)
    cloud.assert_not_called()
    local.assert_not_called()
    assert result.repair_result.disposition is RepairDisposition.REFUSED
    assert not (work / ".git" / "MERGE_HEAD").exists()


@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary-linked-issue-fallback", "scoped-pr-only-failure"])
def test_remediation_failure_aborts_merge_without_rescheduling_issues_when_scoped(tmp_path, monkeypatch, _use_real_commands, scoped):
    """Drive remediation -> base update -> real conflict resolver -> fallback."""
    from contextlib import nullcontext
    from unittest.mock import Mock, call

    from auto_coder.pr_repair_dispatch import PRRepairResult
    from tests.fixtures.review_specification import ReviewSpecifications

    work, data = conflict_repository(tmp_path)
    data.update(body="<!-- auto-coder:local-llm -->\nCloses #17\nFixes #18", head_branch="feature", head_sha=data["head"]["sha"])
    github = github_for_remote(work, {2542: data})
    github.get_pr_details.side_effect = lambda pr: pr
    github.get_pull_request.return_value = data
    github.get_issue.side_effect = lambda _repo, number: {"number": number, "state": "closed"}
    github.api_for.return_value.pulls.get.return_value = data
    ReviewSpecifications(monkeypatch, tmp_path).adopt("owner/repo", 2542, 17, "## Requirements\nREQ-001: Preserve the conflict repair boundary.")
    monkeypatch.chdir(work)
    rejected = PRRepairResult(RepairDisposition.REFUSED, reason="Controlled local origin")
    provider = Mock(return_value="CANNOT_FIX")
    with (
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.conflict_resolver.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.pr_processor._admit_ordinary_cloud_conflict_handoff", return_value=None),
        patch("auto_coder.pr_processor._dispatch_cloud_conflict_repair", return_value=rejected),
        patch("auto_coder.pr_processor._checkout_pr_branch", return_value=True),
        patch("auto_coder.pr_processor.BranchManager", side_effect=lambda *_: nullcontext()),
        patch("auto_coder.conflict_resolver.create_high_score_backend_manager", return_value=None),
        patch("auto_coder.conflict_resolver.run_llm_prompt", provider),
        patch("auto_coder.conflict_resolver.increment_attempt") as increment,
        patch("auto_coder.conflict_resolver.git_push") as push,
    ):
        actions = _start_mergeability_remediation(2542, "dirty", "owner/repo", github, review_without_merge=scoped)
    provider.assert_called_once()
    assert actions.repair_result.disposition is RepairDisposition.FAILED, actions
    assert git(work, "rev-parse", "HEAD").stdout.strip() == data["head"]["sha"]
    assert git(work, "status", "--porcelain").stdout == ""
    assert git(work, "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode != 0
    push.assert_not_called()
    github.close_pr.assert_not_called()
    if scoped:
        github.get_issue.assert_not_called()
        github.reopen_issue.assert_not_called()
        increment.assert_not_called()
    else:
        assert [invocation.args[:2] for invocation in github.reopen_issue.call_args_list] == [("owner/repo", 17), ("owner/repo", 18)] * 2
        trigger = f"pr-2542-{data['head']['sha'][:12]}"
        assert increment.call_args_list == [call("owner/repo", 17, trigger=trigger), call("owner/repo", 18, trigger=trigger)] * 2
