"""Real Issue admission, private Git workspaces and publisher with controlled provider and GitHub transports."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from auto_coder.automation_config import AutomationConfig, Candidate
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli_commands_main import process_issues
from auto_coder.execution_trace import get_trace_collector
from auto_coder.git_commit import git_push
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.issue_dispatch import DispatchOutcome, IssueDispatchGuard
from auto_coder.issue_job_finalizer import publication_attempt_marker
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobState, LocalJobStore
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.utils import CommandExecutor
from tests.test_dashboard_observability import _mounted_detail
from tests.test_implementation_ownership import REPO, _ready_engine, _standalone_snapshot
from tests.test_issue_job_workspace import git, repository

pytestmark = pytest.mark.usefixtures("_use_real_commands")
TARGET = "release/R"


@pytest.fixture(autouse=True)
def isolated_issue_traces():
    get_trace_collector().clear()
    yield
    get_trace_collector().clear()


class LocalRoute:
    def __init__(self, tmp_path, monkeypatch, *, issue_numbers=(1, 2)):
        self.monkeypatch = monkeypatch
        self.source, self.main = repository(tmp_path)
        self.remote = tmp_path / "origin.git"
        self.writer = tmp_path / "writer"
        git(tmp_path, "clone", "--branch", "main", str(self.remote), str(self.writer))
        monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
        monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
        monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
        monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
        self.advance("release")
        git(self.source, "branch", TARGET, self.main)
        git(self.remote, "update-ref", "refs/tags/" + TARGET, self.main)
        monkeypatch.chdir(self.source)
        config_root = Path.home() / ".auto-coder"
        config_root.mkdir(exist_ok=True)
        (config_root / "config.toml").write_text(f'[repository."{REPO}".specification]\nrepository = "owner/specifications"\n')
        config = AutomationConfig(repo_name=REPO)
        config.MAX_CONCURRENT_IMPLEMENTATIONS = 3
        config.issue_specification_validation = True
        config.issue_decomposition_validation = False
        self.snapshots = {n: _standalone_snapshot(n, (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()) for n in issue_numbers}
        self.engine, self.github = _ready_engine(tmp_path, monkeypatch, self.snapshots, config)
        self.engine.implementation_slots = ImplementationSlotRepository(REPO, 3, self.engine.implementation_slots.storage_path)
        self.slots = self.engine.implementation_slots
        self.engine.local_job_store = self.jobs = LocalJobStore()
        if 1 in self.snapshots:
            self.snapshots[1]["body"] += "\n## Context\nTarget-Branch: release/R\n"
        self.github.get_repository.side_effect = lambda name: {"id": 1 if name == REPO else 2, "full_name": name, "default_branch": "main"}
        self.github.get_repository_branch.side_effect = lambda repo, branch: {"name": branch, "commit": {"sha": git(self.remote, "rev-parse", "refs/heads/" + branch)}}
        self.github.mock_add_spec(GitHubClient)
        self.github.get_issue_hierarchy_generation_strict.side_effect = lambda _repo, n: self.snapshots[n]["updated_at"]
        self.github.get_parent_issue_number_strict.return_value = None
        self.github.configured_controller_app_id.return_value = None
        self.github.get_issue_comments_strict.return_value = []
        self.github.get_issue_comments.return_value = []
        self.github.get_pr_closing_issues.side_effect = lambda repo, n: [n - 100]
        monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_weekly_usage", lambda **_: None)
        monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_account_type", lambda: "apiKey")
        monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(lambda: self.github))
        self.github.get_item_type_strict.return_value = "issue"
        self.github.get_issue.side_effect = lambda _repo, number: dict(self.snapshots[number])
        self.prompts = []
        self.pushes = []
        self.messages = []
        self.publication = 1
        self.published_base = TARGET

        def push(**kwargs):
            self.pushes.append(kwargs["branch"])
            return git_push(**kwargs)

        monkeypatch.setattr("auto_coder.issue_job_finalizer.git_push", push)
        self.creates = []
        self.published = {}
        self.observed = []
        self.github.find_pr_by_head_branch_strict.side_effect = self.lookup
        self.github.find_pr_by_head_branch.side_effect = self.lookup
        self.github.get_pull_request_metadata_strict.side_effect = self.read
        self.provider = SimpleNamespace(_run_llm_cli=self.implement)
        self.api = SimpleNamespace(pulls=SimpleNamespace(create=self.create))
        self.llm_config = LLMBackendConfiguration.load_from_dict({"backend": {"order": ["controlled-local"]}, "backends": {"controlled-local": {"backend_type": "codex", "model": "test"}}})
        monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_kwargs: self.llm_config)
        monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", lambda **_kwargs: self.provider)
        monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", self.messages.append)
        native_api = self.github.api_for.side_effect

        def api_for(repo, **kwargs):
            if kwargs.get("required_permissions") == {"pull_requests": "write", "issues": "write"}:
                assert repo == REPO
                return self.api
            return native_api(repo, **kwargs)

        self.github.api_for.side_effect = api_for
        monkeypatch.setattr("auto_coder.automation_engine.resolve_authoritative_item_type", lambda *_args: "issue")
        monkeypatch.setattr(self.engine, "_check_and_handle_closed_branch", lambda _repo: True)
        monkeypatch.setattr("auto_coder.util.github_action.check_and_handle_closed_state", lambda *_: None)

    def advance(self, text):
        (self.writer / "value.txt").write_text(text + "\n")
        git(self.writer, "commit", "-am", text)
        git(self.writer, "push", "origin", "HEAD:refs/heads/" + TARGET)
        self.release = git(self.writer, "rev-parse", "HEAD")

    def admit(self, number=1):
        result = self.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(self.snapshots[number]), 0), self.engine.config, origin="worker")
        assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, (result.error, result.target_reason, result.actions)
        job = self.jobs.get(result.dispatch_result.provider_reference)
        assert job.state is LocalJobState.PENDING
        return job.job_id

    def runtime(self):
        return self.engine._get_issue_job_runtime(REPO, self.slots)

    def run(self, job_id):
        runner = self.runtime().new_runner(capacity=1, job_ids=frozenset({job_id}))
        try:
            assert runner.poll() == 1
        finally:
            runner.close(wait=True)
        job = self.jobs.get(job_id)
        assert job.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING, job
        return job

    def implement(self, prompt):
        workspace = Path(CommandExecutor.run_command(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
        branch = git(workspace, "branch", "--show-current")
        self.prompts.append((prompt, branch, git(workspace, "rev-parse", "HEAD"), (workspace / "value.txt").read_text()))
        (workspace / "job.txt").write_text("implemented " + branch + "\n")
        return "ACTION_SUMMARY: Implemented the change"

    def create(self, owner, repo, **payload):
        self.creates.append((owner, repo, payload))
        # The endpoint has its own view of the expected work head and base.
        number = self.publication
        (job,) = [ev.job for ev in self.jobs.issue_job_evidence(REPO, number) if ev.job.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING]
        head = f"issue-{number}-attempt-{job.upstream_attempt}"
        branch = self.published_base if number == 1 else "main"
        self.published[head] = {
            "number": 100 + number,
            "html_url": f"https://github.com/{REPO}/pull/{100+number}",
            "state": "open",
            "merged": False,
            "head": {"ref": head, "repo": {"full_name": REPO}, "sha": git(self.remote, "rev-parse", "refs/heads/" + head)},
            "base": {"ref": branch, "repo": {"full_name": REPO}, "sha": git(self.remote, "rev-parse", "refs/heads/" + branch)},
            "body": payload["body"],
        }
        return deepcopy(self.published[head])

    def lookup(self, repo, head):
        assert repo == REPO
        return deepcopy(self.published.get(head))

    def read(self, repo, number):
        self.observed.append((repo, number))
        return deepcopy(next(pr for pr in self.published.values() if pr["number"] == number))

    def finalize(self, job_id):
        self.publication = self.jobs.get(job_id).target_number
        (result,) = self.runtime().finalize(job_id=job_id, origin="worker")
        return result

    def reopen(self):
        self.engine = AutomationEngine(self.github, self.engine.config)
        self.engine.implementation_slots = self.slots = ImplementationSlotRepository(REPO, 3, self.slots.storage_path)
        self.engine.local_job_store = self.jobs = LocalJobStore(self.jobs.path)
        self.monkeypatch.setattr(self.engine, "_is_issue_author_allowed", lambda _snapshot: True)
        self.monkeypatch.setattr(self.engine, "_check_and_handle_closed_branch", lambda _repo: True)

    def check(self, job, branch, source_sha, source_text):
        head = f"issue-{job.target_number}-attempt-{job.upstream_attempt}"
        assert job.implementation_target_branch == branch
        assert job.source_ref == "refs/remotes/origin/" + branch
        assert job.source_commit == source_sha
        assert job.work_branch == head
        assert self.jobs.get(job.job_id).state is LocalJobState.SETTLED
        assert IssueDispatchGuard().issue_destination(REPO, job.target_number).branch == branch
        prompts = [entry for entry in self.prompts if entry[1] == head]
        assert len(prompts) == 1
        prompt, _, sha, contents = prompts[0]
        assert sha == source_sha and contents == source_text + "\n"
        assert f"against the product target branch {branch}." in prompt
        if job.explicit_destination:
            assert f"refs/remotes/origin/{branch} at commit {source_sha}" in prompt
            assert f"The work branch {head} starts at that commit." in prompt
            assert "origin/main" not in prompt
            assert (REPO, 100 + job.target_number) in self.observed
        (create,) = [entry for entry in self.creates if entry[2]["head"] == head]
        assert create[:2] == tuple(REPO.split("/"))
        assert create[2]["base"] == branch and f"Closes #{job.target_number}" in create[2]["body"]
        assert any(f"Auto-Coder: Address issue #{job.target_number}" in message for message in self.messages)
        assert self.pushes.count(head) == 1
        assert git(self.remote, "rev-parse", head + "^") == source_sha
        assert git(self.remote, "show", head + ":job.txt") == "implemented " + head
        assert git(self.remote, "rev-parse", "refs/heads/" + TARGET) == self.release
        assert git(self.remote, "rev-parse", "refs/heads/main") == self.main
        assert git(self.source, "rev-parse", "refs/heads/" + TARGET) == self.main
        assert git(self.source, "rev-parse", "HEAD") == self.main
        assert git(self.remote, "rev-parse", "refs/tags/" + TARGET) == self.main
        assert self.engine.config.MAIN_BRANCH == "main"


@pytest.mark.parametrize("case", ["local", "hosted", "restart", "missing", "unknown", "mismatch"])
def test_publication_marker_follows_admitted_provider(tmp_path, monkeypatch, case):
    route = LocalRoute(tmp_path, monkeypatch)
    backend = route.llm_config.backends["controlled-local"]
    local = case == "local"
    if not local:
        backend.backend_type = "codex-exec-cloud"
        backend.environment_id = "synthetic"
        backend.environment_repository = REPO
    job = route.run(route.admit(2))
    assert job.backend_name == "controlled-local"
    if case == "restart":
        route.reopen()
        backend.backend_type = "codex"

    if case in {"missing", "unknown", "mismatch"}:
        # Fault only the first post-execution lookup. Leave admission and send gates intact.
        inspect = IssueDispatchGuard.inspect_local_job_authority
        observed = []

        def transient(guard, identity):
            dispatch = inspect(guard, identity)
            if observed:
                return dispatch
            observed.append(dispatch)
            if case == "missing":
                return None
            if case == "unknown":
                return replace(dispatch, provider="unrecognized")
            return replace(dispatch, provider="codex", claim_incarnation="different")

        monkeypatch.setattr(IssueDispatchGuard, "inspect_local_job_authority", transient)

    marker = "<!-- auto-coder:local-llm -->"
    legacy = "<!-- auto-coder:local -->"
    prose = "Discuss codex-exec-cloud and local-llm. <!-- auto-coder:local-note -->"
    generated = prose + (marker + legacy + marker if case in {"hosted", "unknown", "mismatch"} else "") + " Fixes #1"
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", lambda _: json.dumps({"body": generated}))
    result = route.finalize(job.job_id)
    if case in {"missing", "unknown", "mismatch"}:
        (original,) = observed
        assert (original.provider, original.backend_name, original.claim_incarnation) == ("codex-exec-cloud", job.backend_name, job.upstream_incarnation)
    assert result.disposition == "published", result
    assert route.jobs.get(job.job_id).state is LocalJobState.SETTLED
    ((owner, repo, payload),) = route.creates
    assert (f"{owner}/{repo}", payload["head"], payload["base"]) == (REPO, job.work_branch, "main")
    body = payload["body"]
    prefix = publication_attempt_marker(job.job_id) + "\n\n"
    if local:
        prefix += marker + "\n\n"
    assert body.startswith(prefix + "Closes #2\n\n" + prose + " Refs #1\n\nSpecification: ")
    assert "Specification PR: " in body
    assert body.count(marker) == int(local)
    assert legacy not in body


def test_queued_local_issue_defers_until_its_alias_returns_from_opensandbox(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from auto_coder import cli_helpers
    from auto_coder.backend_manager import BackendManager
    from auto_coder.llm_backend_config import OPENSANDBOX_PROVIDER, get_llm_config
    from auto_coder.opensandbox_issue import _Broker, retained_issue_handoff

    build_backend_manager = cli_helpers.build_backend_manager
    route = LocalRoute(tmp_path, monkeypatch)
    backend_file = tmp_path / "llm_config.toml"
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(backend_file))
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", get_llm_config)
    config = '[backend]\norder = ["isolated"]\n[backends.isolated]\nbackend_type = "{}"\n'
    backend_file.write_text(config.format("codex"))
    job_id = route.admit()
    queued = route.jobs.get(job_id)
    assert queued.backend_name == "isolated"
    assert retained_issue_handoff(queued).provider == "codex"

    backend_file.write_text(config.format(OPENSANDBOX_PROVIDER))
    invoke = Mock(return_value="CANNOT_FIX")
    factory = Mock(return_value=object())
    monkeypatch.setattr(cli_helpers, "build_backend_manager", build_backend_manager)
    monkeypatch.setattr(cli_helpers._ClientFactories, "codex", factory)
    monkeypatch.setattr(BackendManager, "_run_llm_cli", invoke)
    monkeypatch.setattr(_Broker, "execute", Mock(side_effect=AssertionError("Queued local work must keep its provider")))

    def poll():
        runner = route.runtime().new_runner(capacity=1, job_ids=frozenset({job_id}))
        try:
            assert runner.poll() == 1
        finally:
            runner.close(wait=True)

    poll()
    pending = route.jobs.get(job_id)
    assert (pending.state, pending.provider_entered, pending.invocation_outcome) == (LocalJobState.PENDING, False, None)
    assert (pending.backend_name, pending.upstream_incarnation, pending.implementation_execution_id) == (queued.backend_name, queued.upstream_incarnation, queued.implementation_execution_id)
    factory.assert_not_called()
    invoke.assert_not_called()

    backend_file.write_text(config.format("codex"))
    poll()
    completed = route.jobs.get(job_id)
    assert completed.provider_entered and completed.invocation_outcome is InvocationOutcome.CANNOT_FIX
    factory.assert_called_once_with("isolated")
    invoke.assert_called_once()
    _Broker.execute.assert_not_called()


def test_daemon_jobs_keep_distinct_sources_and_pr_bases_in_reverse_order(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    maintenance = route.admit()
    default = route.admit(2)
    assert not route.prompts
    for number, branch in ((1, TARGET), (2, "main")):
        trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=number)
        (selection,) = [event for event in trace.events if event.stage_id == "issue.dispatch.selection"]
        assert selection.facts["implementation_branch"] == branch and selection.facts["candidate_pool"] == "local"
        with patch("auto_coder.dashboard.ui") as ui:
            diagram = _mounted_detail(ui, "issue", number, REPO)
        assert "local implementation handoff" in diagram, diagram
    ordinary = route.run(default)
    targeted = route.run(maintenance)
    for job in (ordinary, targeted):
        result = route.finalize(job.job_id)
        assert result.disposition == "published", result
    route.check(targeted, TARGET, route.release, "release")
    route.check(ordinary, "main", route.main, "original")
    assert len(route.creates) == len(route.prompts) == 2


@pytest.mark.usefixtures("_use_real_sleep")
def test_cli_only_uses_the_issue_body_through_publication(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    manager = SimpleNamespace(_default_backend="controlled-local", _clients={"controlled-local": route.provider}, _all_backends=["controlled-local"], _factories={})
    monkeypatch.setattr("auto_coder.cli_commands_main.get_llm_config", lambda **_: route.llm_config)
    monkeypatch.setattr("auto_coder.cli_commands_main.is_cloud_mode_enabled", lambda **_: False)
    monkeypatch.setattr("auto_coder.cli_commands_main.create_controller_client", lambda *a, **kw: route.github)
    monkeypatch.setattr("auto_coder.cli_commands_main.AutomationEngine", lambda *a, **kw: route.engine)
    monkeypatch.setattr("auto_coder.cli_commands_main.build_backend_manager_from_config", lambda **_: manager)
    monkeypatch.setattr("auto_coder.cli_commands_main.build_message_backend_manager", lambda **_: manager)
    monkeypatch.setattr("auto_coder.backend_manager.LLMBackendManager.get_llm_instance", lambda **_: route.provider)
    for name in ("check_backend_prerequisites", "ensure_test_script_or_fail", "setup_progress_footer_logging", "start_health_monitoring"):
        monkeypatch.setattr("auto_coder.cli_commands_main." + name, lambda *a, **kw: None)
    invocation = CliRunner().invoke(process_issues, ["--repo", REPO, "--github-token", "test", "--only", f"https://github.com/{REPO}/issues/1"], catch_exceptions=False)
    assert invocation.exit_code == 0, invocation.output
    evidence = route.jobs.issue_job_evidence(REPO, 1)
    assert len(evidence) == 1, invocation.output
    route.check(evidence[0].job, TARGET, route.release, "release")


@pytest.mark.parametrize("branch", [TARGET, "main"])
def test_reopen_after_lost_create_reconciles_observed_base_and_original_receipt(tmp_path, monkeypatch, branch):
    route = LocalRoute(tmp_path, monkeypatch)
    job = route.run(route.admit())
    route.published_base = branch

    def lose_response(*args, **kwargs):
        route.create(*args, **kwargs)
        raise SystemExit("response lost")

    route.api.pulls.create = lose_response
    with pytest.raises(SystemExit, match="response lost"):
        route.finalize(job.job_id)
    route.snapshots[1]["body"] = route.snapshots[1]["body"].replace(TARGET, "main")
    route.reopen()
    result = route.finalize(job.job_id)
    assert len(route.pushes) == len(route.creates) == len(route.prompts) == 1
    if branch == TARGET:
        assert result.disposition == "published" and result.pr_number == 101, result
        route.check(job, TARGET, route.release, "release")
        assert route.finalize(job.job_id) == result
    else:
        assert result.disposition == "pending" and "base" in result.diagnostic, result
        assert not route.slots.snapshot().owners[0].implementation_prs
        assert route.jobs.get(job.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert len(route.pushes) == len(route.creates) == len(route.prompts) == 1


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("missing", "destination"),
        ("source_ref", "provenance"),
        ("wrong_marker", "provenance"),
        ("wrong_pin", "provenance"),
        ("work_conflict", "different exact head"),
        ("lost_binding", "destination"),
    ],
)
def test_recovery_holds_before_pushing_or_creating_on_unverified_evidence(tmp_path, monkeypatch, fault, reason):
    route = LocalRoute(tmp_path, monkeypatch)
    job = route.run(route.admit())
    route.snapshots[1]["body"] = route.snapshots[1]["body"].replace(TARGET, "main")
    if fault == "missing":
        git(route.remote, "update-ref", "-d", "refs/heads/" + TARGET)
    elif fault == "source_ref":
        with route.jobs._operation_connection() as db:
            db.execute("UPDATE local_jobs SET source_ref='refs/remotes/origin/main' WHERE job_id=?", (job.job_id,))
    elif fault == "wrong_marker":
        with route.jobs._operation_connection() as db:
            db.execute("UPDATE local_jobs SET explicit_destination=0 WHERE job_id=?", (job.job_id,))
    elif fault == "wrong_pin":
        git(Path(job.workspace_path), "update-ref", job.source_ref, route.main)
    elif fault == "work_conflict":
        git(route.remote, "update-ref", "refs/heads/" + job.work_branch, route.main)
    elif fault == "lost_binding":
        with IssueDispatchGuard()._connect() as db:
            db.execute("DELETE FROM issue_destinations WHERE issue_number=1")
    original = git(route.remote, "show-ref")
    route.reopen()
    result = route.finalize(job.job_id)
    assert result.disposition == "pending" and reason in result.diagnostic, result
    assert len(route.prompts) == 1 and not route.pushes and not route.creates
    assert route.jobs.get(job.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert git(route.remote, "show-ref") == original
    assert not route.slots.snapshot().owners[0].implementation_prs


def test_missing_branch_at_create_keeps_work_head_and_resumes_only_unsent_effect(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    job = route.run(route.admit())

    def remove_destination(prompt):
        route.messages.append(prompt)
        git(route.remote, "update-ref", "-d", "refs/heads/" + TARGET)

    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", remove_destination)
    pending = route.finalize(job.job_id)
    assert pending.disposition == "pending" and "unsent" in pending.diagnostic and "destination" in pending.diagnostic, pending
    original = git(route.remote, "rev-parse", job.work_branch)
    assert len(route.pushes) == 1 and not route.creates
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", route.messages.append)
    git(route.remote, "update-ref", "refs/heads/" + TARGET, route.release)
    route.reopen()
    done = route.finalize(job.job_id)
    assert done.disposition == "published", done
    assert git(route.remote, "rev-parse", job.work_branch) == original
    route.check(job, TARGET, route.release, "release")


def test_deleted_work_ref_after_successful_push_is_not_recreated_on_restart(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    job = route.run(route.admit())

    def interrupt(*args, **kwargs):
        raise SystemExit("interrupted after push")

    route.api.pulls.create = interrupt
    with pytest.raises(SystemExit, match="interrupted after push"):
        route.finalize(job.job_id)
    git(route.remote, "update-ref", "-d", "refs/heads/" + job.work_branch)
    original = git(route.remote, "show-ref")
    route.reopen()
    result = route.finalize(job.job_id)
    assert result.disposition == "pending" and "missing work branch" in result.diagnostic, result
    assert len(route.pushes) == 1 and not route.creates
    assert git(route.remote, "show-ref") == original


def test_work_branch_appearing_between_inspection_and_push_is_never_extended(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    job = route.run(route.admit())

    def race(**kwargs):
        git(route.remote, "update-ref", "refs/heads/" + job.work_branch, route.main)
        return git_push(**kwargs)

    monkeypatch.setattr("auto_coder.issue_job_finalizer.git_push", race)
    result = route.finalize(job.job_id)
    assert result.disposition == "pending" and "different exact head" in result.diagnostic, result
    assert git(route.remote, "rev-parse", job.work_branch) == route.main
    assert git(route.remote, "rev-parse", "refs/heads/" + TARGET) == route.release
    assert not route.creates


def test_unrelated_wrong_base_pr_does_not_receive_a_recreated_work_branch(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    job = route.run(route.admit())
    route.published[job.work_branch] = {"number": 101, "head": {"ref": job.work_branch, "repo": {"full_name": REPO}}, "base": {"ref": "main", "repo": {"full_name": REPO}}, "body": "Closes #1"}
    original = git(route.remote, "show-ref")
    route.reopen()
    result = route.finalize(job.job_id)
    assert result.disposition == "pending" and "base" in result.diagnostic, result
    assert not route.pushes and not route.creates
    assert git(route.remote, "show-ref") == original
    assert not route.slots.snapshot().owners[0].implementation_prs


def test_reclaimed_prepared_job_reuses_retained_source_after_remote_advance(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    job_id = route.admit()
    old_source = route.release
    snapshot = route.github.get_issue_dispatch_snapshot_strict.side_effect

    def unavailable_after_preparation(*args, **kwargs):
        if route.jobs.get(job_id).workspace_path:
            raise TimeoutError
        return snapshot(*args, **kwargs)

    route.github.get_issue_dispatch_snapshot_strict.side_effect = unavailable_after_preparation
    runner = route.runtime().new_runner(capacity=1)
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    first = route.jobs.get(job_id)
    assert first.state is LocalJobState.PENDING and first.source_commit == old_source and not first.provider_entered, first
    assert not route.prompts and not route.pushes and not route.creates
    route.github.get_issue_dispatch_snapshot_strict.side_effect = snapshot
    route.advance("advance")
    route.reopen()
    job = route.run(job_id)
    assert job.source_commit == old_source != route.release
    result = route.finalize(job.job_id)
    assert result.disposition == "published", result
    route.check(job, TARGET, old_source, "release")


def test_explicit_retry_refetches_same_bound_name_after_an_issue_edit(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    route.provider._run_llm_cli = lambda _prompt: "CANNOT_FIX"
    first = route.run(route.admit())
    assert route.finalize(first.job_id).disposition == "cannot_fix"
    route.advance("newer")
    route.snapshots[1]["body"] = route.snapshots[1]["body"].replace(TARGET, "main")
    route.reopen()
    route.provider._run_llm_cli = route.implement
    result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, explicit_only=True, force=True, retry=True, retry_request_id="explicit-retry", origin="explicit-single-target")
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, result
    retried = route.run(result.dispatch_result.provider_reference)
    assert retried.upstream_attempt != first.upstream_attempt and retried.source_commit != first.source_commit
    publication = route.finalize(retried.job_id)
    assert publication.disposition == "published", publication
    route.check(retried, TARGET, route.release, "newer")


def test_explicit_target_missing_before_fetch_can_retry_without_provider_entry(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    job_id = route.admit()
    git(route.remote, "update-ref", "-d", "refs/heads/" + TARGET)
    runner = route.runtime().new_runner(capacity=1)
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    job = route.jobs.get(job_id)
    assert job.state is LocalJobState.PENDING and "destination" in job.diagnostic, job
    assert not job.provider_entered and not job.source_commit
    assert not route.prompts and not route.pushes and not route.creates
    route.advance("restored")
    route.reopen()
    finished = route.run(job_id)
    result = route.finalize(job_id)
    assert result.disposition == "published", result
    route.check(finished, TARGET, route.release, "restored")


def test_mandatory_target_cannot_fall_through_a_difficult_issue_to_synchronous_local(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    route.snapshots[1]["labels"].append({"name": "difficult"})
    result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, origin="worker")
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.DEFERRED, result
    assert "Target-Branch" in result.dispatch_result.diagnostic
    assert not route.jobs.issue_job_evidence(REPO, 1)
    assert not route.prompts and not route.pushes and not route.creates


def test_lost_binding_on_retry_still_recognizes_previously_explicit_default(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    route.snapshots[1]["body"] = route.snapshots[1]["body"].replace(TARGET, "main")
    route.provider._run_llm_cli = lambda _prompt: "CANNOT_FIX"
    first = route.run(route.admit())
    assert first.explicit_destination and first.implementation_target_branch == "main"
    assert route.finalize(first.job_id).disposition == "cannot_fix"
    route.snapshots[1]["body"] = route.snapshots[1]["body"].replace("Target-Branch: main", "")
    with IssueDispatchGuard()._connect() as db:
        db.execute("DELETE FROM issue_destinations WHERE issue_number=1")
    route.reopen()
    result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, explicit_only=True, force=True, retry=True, retry_request_id="explicit-retry", origin="explicit-single-target")
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.DEFERRED, result
    assert "retained local job" in result.dispatch_result.diagnostic
    assert len(route.jobs.issue_job_evidence(REPO, 1)) == 1 and IssueDispatchGuard().issue_destination(REPO, 1) is None


def test_pr_origin_stays_on_its_existing_work_head(tmp_path, monkeypatch):
    from auto_coder.issue_processor import _apply_issue_actions_directly
    from tests.issue_execution_support import invoke_adopted

    route = LocalRoute(tmp_path, monkeypatch)
    route.admit()
    ref = "feature/existing"
    git(route.source, "switch", "-c", ref)
    (route.source / "unique.txt").write_text("pr head")
    git(route.source, "add", "unique.txt")
    git(route.source, "commit", "-m", "existing pr")
    head = git(route.source, "rev-parse", "HEAD")
    git(route.source, "push", "-u", "origin", ref)
    git(route.source, "switch", "main")
    evidence = []

    def observe(_):
        evidence.append((git(route.source, "branch", "--show-current"), git(route.source, "rev-parse", "HEAD")))
        return ""

    backend = SimpleNamespace(_run_llm_cli=observe)
    result = invoke_adopted(_apply_issue_actions_directly, REPO, {"number": 3, "title": "PR", "body": "Target-Branch: release/R", "head_branch": ref}, route.engine.config, route.github, backend_manager=backend)
    assert evidence == [(ref, head)], result
    assert git(route.remote, "rev-parse", ref) == head
    assert git(route.remote, "rev-parse", "refs/heads/" + TARGET) == route.release
    assert route.engine.config.MAIN_BRANCH == "main" and not route.creates


def test_temporarily_unavailable_target_does_not_make_current_slot_legacy_work(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    git(route.remote, "update-ref", "-d", "refs/heads/" + TARGET)
    unavailable = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, origin="worker")
    assert unavailable.dispatch_result and unavailable.dispatch_result.outcome is DispatchOutcome.DEFERRED, unavailable
    assert "Cannot verify remote" in unavailable.dispatch_result.diagnostic
    assert not route.jobs.issue_job_evidence(REPO, 1)
    assert IssueDispatchGuard().issue_destination(REPO, 1) is None
    route.advance("restored")
    job_id = route.admit()
    assert route.jobs.get(job_id).implementation_target_branch == TARGET
    assert not route.prompts and not route.creates
