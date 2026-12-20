"""
Pytest configuration and fixtures for Auto-Coder tests.
"""

import atexit
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest_plugins = ["tests.pytest_fault_diagnostics", "tests.ci_timing_plugin"]

# Ensure 'src' directory is on sys.path so 'auto_coder' package is importable everywhere
_repo_root = Path(__file__).resolve().parents[1]
_src_path = _repo_root / "src"
if str(_src_path) not in sys.path:
    sys.path.insert(0, str(_src_path))

from auto_coder.local_job_handoff import LocalJobKind, LocalJobStore
from auto_coder.specification_repository import (
    PairResolution,
    ResolvedRepositoryIdentity,
    ResolvedSpecificationPair,
    SpecificationPairStore,
    specification_pair_identity,
)
from src.auto_coder.automation_engine import AutomationEngine
from src.auto_coder.backend_manager import LLMBackendManager, get_llm_backend_manager
from src.auto_coder.specification_analyzer import SpecificationAnalysisResult


@pytest.fixture
def admitted_specification_repository_pair(monkeypatch, request, tmp_path):
    """Give tests of later Issue lifecycle stages an already verified pair.

    These tests are not repository-admission tests, but their production paths
    now correctly cross that prerequisite. Tests carrying the explicit marker
    exercise unavailable admission instead and therefore retain the real
    adapter.
    """
    if request.node.get_closest_marker("unconfigured_specification_repository") or request.node.get_closest_marker("real_specification_repository_admission"):
        return

    binding_db = tmp_path / "specification_repository_bindings.sqlite3"
    monkeypatch.setattr(
        "auto_coder.specification_repository.default_binding_db_path",
        lambda: binding_db,
    )

    def admit(
        _self,
        *,
        implementation_repository,
        implementation_branch,
        issue_number,
        attempt_id,
        specification_repository,
        specification_branch=None,
        configuration_conflict=None,
        configured_ownership=(),
        require_recorded_pair=False,
    ):
        del specification_repository, configuration_conflict, configured_ownership, require_recorded_pair
        pair = ResolvedSpecificationPair(
            ResolvedRepositoryIdentity(implementation_repository, 1, implementation_branch),
            ResolvedRepositoryIdentity("owner/specifications", 2, specification_branch or "main"),
            "owner/specifications",
        )
        return PairResolution(pair=SpecificationPairStore().bind(issue_number, attempt_id, pair))

    monkeypatch.setattr("auto_coder.specification_repository.SpecificationRepositoryAdmission.admit", admit)

    original_offer_issue = LocalJobStore.offer_issue

    def offer_issue_with_admitted_pair(self, offer, identity, guard):
        """Model the production offer's exact-pair handoff in lifecycle tests."""
        if offer.kind is LocalJobKind.ISSUE_IMPLEMENTATION and not offer.specification_pair_identity:
            pair = SpecificationPairStore().bind(
                offer.target_number,
                offer.upstream_attempt,
                ResolvedSpecificationPair(
                    ResolvedRepositoryIdentity(offer.repository, 1, offer.implementation_target_branch),
                    ResolvedRepositoryIdentity("owner/specifications", 2, "main"),
                    "owner/specifications",
                ),
            )
            pair_identity = specification_pair_identity(pair)
            accepted = original_offer_issue(self, offer, identity, guard)
            if accepted is None:
                return None
            with self._connect() as connection:
                connection.execute(
                    "UPDATE local_jobs SET specification_pair_identity=? WHERE job_id=?",
                    (pair_identity, accepted.job_id),
                )
            return self.get(accepted.job_id)
        return original_offer_issue(self, offer, identity, guard)

    monkeypatch.setattr(LocalJobStore, "offer_issue", offer_issue_with_admitted_pair)


def pytest_runtest_logreport(report):
    """Expose failed phases even if a later test prevents the summary."""
    if report.failed and os.environ.get("AUTO_CODER_IMMEDIATE_TEST_FAILURES") == "1":
        print(f"\nImmediate failure: {report.nodeid} ({report.when})\n{report.longreprtext}", file=sys.stderr, flush=True)


@pytest.fixture(autouse=True)
def default_semantic_specification_result(monkeypatch, tmp_path):
    """Prevent unrelated production-boundary tests from invoking an external LLM."""
    monkeypatch.setenv("AUTO_CODER_SPECIFICATION_VALIDATION_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "auto_coder.specification_validation_lifecycle.analyze_issue_specification",
        lambda _manifest, _body: SpecificationAnalysisResult("READY"),
    )
    monkeypatch.setattr(
        "src.auto_coder.specification_validation_lifecycle.analyze_issue_specification",
        lambda _manifest, _body: SpecificationAnalysisResult("READY"),
    )


from auto_coder.util.github_request_outcome import configure_github_request_boundary
from src.auto_coder.gemini_client import GeminiClient
from src.auto_coder.llm_backend_config import reset_llm_config
from src.auto_coder.util.gh_cache import GitHubClient


# Test stabilization: eliminate external environment variables and user HOME influence (to ensure consistent CLI behavior)
@pytest.fixture(autouse=True)
def mock_sleep_globally(monkeypatch, request):
    """Mock time.sleep and asyncio.sleep globally to speed up tests."""
    import asyncio
    import time

    if "_use_real_sleep" in request.fixturenames:
        return

    mock_sleep = Mock()
    monkeypatch.setattr(time, "sleep", mock_sleep)

    # Also mock asyncio.sleep
    original_async_sleep = asyncio.sleep

    async def async_mock_sleep(delay, *args, **kwargs):
        # Allow short sleeps to actually happen to prevent busy loops (e.g. in NiceGUI)
        await original_async_sleep(delay if delay < 1.0 else 0.01, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", async_mock_sleep)
    return mock_sleep


@pytest.fixture(autouse=True)
def _clear_sensitive_env(monkeypatch, request):
    import tempfile

    # Skip HOME mocking for tests that need real HOME directory
    if "_use_real_home" in request.fixturenames:
        # Only clear sensitive env vars, keep real HOME
        for key in ("GITHUB_TOKEN", "GEMINI_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        return

    # Clear influential environment variables
    for key in ("GITHUB_TOKEN", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    # Runtime stores must follow the isolated test home, never a live controller.
    monkeypatch.delenv("AUTO_CODER_RUNTIME_ROOT", raising=False)
    # Disable auto-update to avoid noisy stderr output that can break JSON parsing in CLI tests
    monkeypatch.setenv("AUTO_CODER_DISABLE_AUTO_UPDATE", "1")
    # Switch home directory to temporary directory, blocking effects of real files like ~/.config/gh/hosts.yml
    tmp_home = tempfile.mkdtemp(prefix="ac_test_home_")
    monkeypatch.setenv("HOME", tmp_home)


@pytest.fixture(autouse=True)
def _stub_reviewer_app_identity(monkeypatch):
    """Stub the dedicated adversarial-reviewer App identity for tests.

    Resolving the real identity requires a configured App (config.toml plus
    a private key) that does not exist in the test HOME. Tests that
    specifically exercise identity-resolution failure or authorship checks
    can still override this via a local `patch`/`monkeypatch` call.
    """
    from src.auto_coder.github_app_reviewer import ReviewerAppIdentity, ReviewerMutationCredential

    for module_name in ("auto_coder.pr_processor", "src.auto_coder.pr_processor"):
        monkeypatch.setattr(
            f"{module_name}.resolve_reviewer_app_identity",
            lambda repo_name=None: ReviewerAppIdentity(login="auto-coder-reviewer[bot]", app_id=1),
        )

    def install_mutation_credential(module_name):
        def mutation_credential(repo_name):
            import importlib

            identity = importlib.import_module(module_name).resolve_reviewer_app_identity(repo_name)
            return ReviewerMutationCredential(
                token="reviewer-installation-token",
                api_origin="https://api.github.com",
                repository=repo_name,
                app_id=getattr(identity, "app_id", 1),
                installation_id=2,
                bot_login=identity.login,
            )

        monkeypatch.setattr(f"{module_name}.resolve_reviewer_mutation_credential", mutation_credential)

    install_mutation_credential("auto_coder.pr_processor")
    install_mutation_credential("src.auto_coder.pr_processor")


@pytest.fixture(autouse=True)
def _reset_github_client_singleton():
    """Reset GitHubClient singleton between tests to ensure isolation."""
    GitHubClient.reset_singleton()
    yield
    GitHubClient.reset_singleton()


@pytest.fixture(autouse=True)
def _reset_github_request_boundary():
    """Prevent an engine-created process boundary from leaking between tests."""
    configure_github_request_boundary()
    yield
    configure_github_request_boundary()


@pytest.fixture(autouse=True)
def _reset_llm_config_singleton():
    """Reset LLM config singleton between tests to ensure isolation."""
    reset_llm_config()
    yield
    reset_llm_config()


@pytest.fixture(autouse=True)
def _reset_jules_sessions_cache():
    """Reset the cached Jules session listing between tests to ensure isolation."""
    yield


@pytest.fixture(autouse=True)
def _cleanup_loguru_handlers():
    """Clean up loguru handlers after each test to prevent queue hangs."""
    from loguru import logger as loguru_logger

    # Store all handlers before test
    handlers_before = list(loguru_logger._core.handlers.values())

    yield

    # Remove ALL handlers after each test
    loguru_logger.remove()

    # Ensure all writer threads are terminated by clearing the handlers' queues
    for handler in handlers_before:
        try:
            # Access the queue if it exists and close it
            if hasattr(handler, "_queue"):
                queue = handler._queue
                if hasattr(queue, "close"):
                    queue.close()
                if hasattr(queue, "join"):
                    try:
                        queue.join()
                    except Exception:
                        pass
        except Exception:
            pass

    # Re-add minimal console handler to avoid issues in subsequent tests
    # Use enqueue=False to prevent any background threads
    loguru_logger.add(
        sys.stderr,
        format="{time:HH:mm:ss} | {level: <8} | {name}:{line} - {message}",
        level="WARNING",
        enqueue=False,
        colorize=True,
        catch=True,
    )

    # Register final cleanup at exit
    atexit.register(lambda: loguru_logger.remove())


@pytest.fixture
def _use_real_home():
    """Marker fixture to indicate that a test needs the real HOME directory.

    Tests using this fixture will not have their HOME directory mocked.
    This is useful for integration tests that need to access real configuration files.
    """
    pass


@pytest.fixture
def _use_real_sleep():
    """Marker fixture to indicate that a test needs real time.sleep/asyncio.sleep.

    Tests using this fixture will not have sleeping mocked/sped up. This is
    required for real-browser/timer-boundary integration tests where wall-clock
    delays are the thing under test (e.g. NiceGUI's 1s refresh timer).
    """
    pass


@pytest.fixture
def _use_real_commands():
    """Marker fixture to indicate that a test needs real command execution.

    Tests using this fixture will not have git/gh/uv commands mocked.
    This is useful for integration tests that need to run actual commands.
    """
    pass


@pytest.fixture
def mock_github_token():
    """Mock GitHub token for testing."""
    return "test_github_token"


@pytest.fixture
def mock_gemini_api_key():
    """Mock Gemini API key for testing."""
    return "test_gemini_api_key"


@pytest.fixture
def mock_github_client(mock_github_token):
    """Mock GitHub client for testing."""
    client = Mock()
    client.token = mock_github_token
    client.get_pr_comments_strict.return_value = []
    # Set get_open_prs_json to return an empty list by default to prevent iteration errors
    client.get_open_prs_json.return_value = []
    # Set get_open_issues to return an empty list by default to prevent iteration errors
    client.get_open_issues.return_value = []
    # Set get_open_issues_json to return an empty list by default to prevent iteration errors
    # This method was added to batch fetch issue details via GraphQL
    client.get_open_issues_json.return_value = []
    client.get_open_issue_declarations.return_value = []
    from tests.pr_automation_fakes import install_pr_history

    def controlled_pr_head(_repository, pr_number):
        candidates = list(client.get_open_prs_json.return_value) if isinstance(client.get_open_prs_json.return_value, list) else []
        for method in ("get_pull_request_metadata_strict", "get_pr_details", "get_pull_request", "get_pr"):
            value = getattr(client, method).return_value
            if isinstance(value, dict):
                candidates.append(value)
        for candidate in candidates:
            if not isinstance(candidate, dict) or candidate.get("number", pr_number) != pr_number:
                continue
            head = candidate.get("head", {})
            sha = head.get("sha") if isinstance(head, dict) else None
            if isinstance(sha, str) and sha:
                return sha
        # Minimal PR fixtures still declare one existing controlled commit.
        return f"{pr_number:040x}"

    install_pr_history(client, controlled_pr_head)
    return client


@pytest.fixture
def mock_gemini_client(mock_gemini_api_key):
    """Mock Gemini client for testing."""
    client = Mock(spec=GeminiClient)
    client.api_key = mock_gemini_api_key
    client.model_name = "gemini-2.5-pro"
    return client


@pytest.fixture
def mock_automation_engine(mock_github_client, mock_gemini_client):
    """Mock automation engine for testing."""
    engine = Mock(spec=AutomationEngine)
    engine.github = mock_github_client
    engine.gemini = mock_gemini_client
    return engine


@pytest.fixture
def sample_issue_data():
    """Sample issue data for testing."""
    return {
        "number": 123,
        "title": "Test Issue",
        "body": "This is a test issue description",
        "state": "open",
        "labels": ["bug", "high-priority"],
        "assignees": ["testuser"],
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-01T00:00:00Z",
        "url": "https://github.com/test/repo/issues/123",
        "author": "testuser",
        "comments_count": 2,
    }


@pytest.fixture
def sample_pr_data():
    """Sample PR data for testing."""
    return {
        "number": 456,
        "title": "Test Pull Request",
        "body": "This is a test pull request description",
        "state": "open",
        "labels": ["feature"],
        "assignees": ["testuser"],
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-01T00:00:00Z",
        "url": "https://github.com/test/repo/pull/456",
        "author": "testuser",
        "head_branch": "feature-branch",
        "base_branch": "main",
        "mergeable": True,
        "draft": False,
        "comments_count": 1,
        "review_comments_count": 0,
        "commits_count": 3,
        "additions": 50,
        "deletions": 10,
        "changed_files": 2,
    }


@pytest.fixture
def sample_analysis_result():
    """Sample analysis result for testing."""
    return {
        "category": "bug",
        "priority": "high",
        "complexity": "moderate",
        "estimated_effort": "days",
        "tags": ["backend", "api"],
        "recommendations": [
            {
                "action": "Fix the API endpoint",
                "rationale": "The endpoint is returning incorrect data",
            }
        ],
        "related_components": ["api", "database"],
        "summary": "API endpoint returning incorrect data",
    }


@pytest.fixture
def sample_feature_suggestion():
    """Sample feature suggestion for testing."""
    return {
        "title": "Add user authentication",
        "description": "Implement user authentication system with JWT tokens",
        "rationale": "Users need to be able to securely access their data",
        "priority": "high",
        "complexity": "complex",
        "estimated_effort": "weeks",
        "labels": ["enhancement", "security"],
        "acceptance_criteria": [
            "Users can register with email and password",
            "Users can login and receive JWT token",
            "Protected routes require valid JWT token",
        ],
    }


@pytest.fixture
def test_repo_name():
    """Test repository name."""
    return "test-owner/test-repo"


@pytest.fixture
def temp_reports_dir(tmp_path):
    """Temporary directory for test reports."""
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    return str(reports_dir)


@pytest.fixture
def _use_custom_subprocess_mock():
    """Marker fixture to indicate test uses custom subprocess mocking.

    Tests that use this fixture will bypass the stub_git_and_gh_commands fixture
    to allow for custom subprocess.run mocking.
    """
    pass


@pytest.fixture
def _use_real_streaming_logic():
    """Marker fixture to indicate test should use real streaming logic.

    Tests that use this fixture will use the original _should_stream_output
    implementation instead of the stubbed version. This is useful for tests
    that specifically validate debugger detection and streaming logic.
    """
    pass


# Stub to prevent actual git/gh commands from being executed during testing
@pytest.fixture(autouse=True)
def stub_git_and_gh_commands(monkeypatch, request):
    import subprocess
    import types

    # Use real streaming logic for tests that need it
    use_real_streaming = "_use_real_streaming_logic" in request.fixturenames

    # Skip command stubbing for tests that need real commands
    skip_stub = False
    if "_use_real_commands" in request.fixturenames:
        print("DEBUG: Skipping stub - _use_real_commands fixture found", file=__import__("sys").stderr)
        skip_stub = True

    # Skip command stubbing for tests that use custom subprocess mocking
    if "_use_custom_subprocess_mock" in request.fixturenames:
        print("DEBUG: Skipping stub - _use_custom_subprocess_mock fixture found", file=__import__("sys").stderr)
        skip_stub = True

    # Disable streaming for git commands to avoid queue timeout issues
    from src.auto_coder.utils import CommandExecutor

    orig_should_stream = CommandExecutor._should_stream_output

    def patched_should_stream(stream_output):
        # For tests that need to validate the actual streaming logic (e.g., debugger detection),
        # use the original implementation
        if use_real_streaming:
            return orig_should_stream(stream_output)

        # If streaming is requested for a git command, disable it in tests
        if stream_output is None:
            # Check if we're in a context where git commands are being called
            # For tests, always disable streaming to avoid queue issues
            return False
        return orig_should_stream(stream_output)

    if not skip_stub:
        CommandExecutor._should_stream_output = staticmethod(patched_should_stream)
        # Stub git_pull globally to return success and avoid network/hanging issues in tests
        import src.auto_coder.automation_engine as automation_engine_mod
        import src.auto_coder.git_branch as git_branch_mod
        import src.auto_coder.git_utils as git_utils_mod
        from src.auto_coder.utils import CommandResult

        mock_git_pull = Mock(return_value=CommandResult(success=True, stdout="", stderr="", returncode=0))
        monkeypatch.setattr(git_branch_mod, "git_pull", mock_git_pull)
        monkeypatch.setattr(automation_engine_mod, "git_pull", mock_git_pull)
        monkeypatch.setattr(git_utils_mod, "git_pull", mock_git_pull)

    orig_run = subprocess.run
    orig_popen = subprocess.Popen

    print(
        f"DEBUG: stub_git_and_gh_commands initialized, orig_run = {orig_run}",
        file=__import__("sys").stderr,
    )

    import shutil

    orig_which = shutil.which

    def fake_which(cmd, mode=os.F_OK | os.X_OK, path=None):
        # Allow specific tools to be "found"
        if cmd in ("antigravity", "codex", "uv", "node", "qwen", "auggie", "claude", "aider", "github-sub-issue"):
            return f"/mock/path/to/{cmd}"
        return orig_which(cmd, mode=mode, path=path)

    if not skip_stub:
        monkeypatch.setattr(shutil, "which", fake_which)

    def _as_text_or_bytes(text_output: str, text: bool):
        if text:
            return text_output, ""
        # bytes output
        return text_output.encode("utf-8"), b""

    def fake_run(
        cmd,
        capture_output=False,
        text=False,
        timeout=None,
        cwd=None,
        check=False,
        input=None,
        env=None,
        stdout=None,
        stderr=None,
        **kwargs,
    ):
        try:
            program = None
            if isinstance(cmd, (list, tuple)) and cmd:
                program = cmd[0]
            elif isinstance(cmd, str):
                program = cmd.split()[0]

            # Commands that should pass through to real subprocess with modified env
            # This ensures PYTHONPATH is set correctly for source-based imports
            pass_through_programs = ("python", "python3", "/usr/bin/python3")
            if program in pass_through_programs:
                # Debug output
                print(
                    f"DEBUG: Intercepted python command: {program}",
                    file=__import__("sys").stderr,
                )

                # Ensure PYTHONPATH includes user site-packages and current directory
                import os
                import site

                # Get user site-packages path
                user_site = site.getusersitepackages()
                print(f"DEBUG: user_site = {user_site!r}", file=__import__("sys").stderr)
                print(f"DEBUG: cwd = {os.getcwd()!r}", file=__import__("sys").stderr)

                # Build environment with proper PYTHONPATH
                if env is None:
                    env = os.environ.copy()
                else:
                    env = env.copy()

                # Add user site-packages and current directory to PYTHONPATH
                pythonpath = env.get("PYTHONPATH", "")
                print(
                    f"DEBUG: initial pythonpath = {pythonpath!r}",
                    file=__import__("sys").stderr,
                )
                paths_to_add = [
                    user_site,
                    os.getcwd(),
                    os.path.join(os.getcwd(), "src"),
                ]
                print(
                    f"DEBUG: paths_to_add = {paths_to_add!r}",
                    file=__import__("sys").stderr,
                )
                for path in paths_to_add:
                    print(
                        f"DEBUG: checking path={path!r}, truthy={bool(path)}, in_pythonpath={path in pythonpath.split(os.pathsep)}",
                        file=__import__("sys").stderr,
                    )
                    if path and path not in pythonpath.split(os.pathsep):
                        env["PYTHONPATH"] = f"{path}:{pythonpath}" if pythonpath else path
                        pythonpath = env["PYTHONPATH"]
                        print(
                            f"DEBUG: updated pythonpath to {pythonpath!r}",
                            file=__import__("sys").stderr,
                        )

                print(
                    f"DEBUG: final PYTHONPATH = {env.get('PYTHONPATH')!r}",
                    file=__import__("sys").stderr,
                )
                print(
                    f"DEBUG: calling orig_run with env['PYTHONPATH']={env.get('PYTHONPATH')!r}",
                    file=__import__("sys").stderr,
                )

                result = orig_run(
                    cmd,
                    capture_output=capture_output,
                    text=text,
                    timeout=timeout,
                    cwd=cwd,
                    check=check,
                    input=input,
                    env=env,
                )

                print(
                    f"DEBUG: orig_run returned with returncode={result.returncode}",
                    file=__import__("sys").stderr,
                )
                return result

            # Stubbed commands
            # Checkout leases need the real local Git-directory identity;
            # a branch-name placeholder cannot stand in for a directory.
            checkout_identity_query = program == "git" and isinstance(cmd, (list, tuple)) and "--absolute-git-dir" in cmd
            if checkout_identity_query or program not in ("git", "gh", "antigravity", "codex", "uv", "node", "uname", "sleep"):
                return orig_run(
                    cmd,
                    capture_output=capture_output,
                    text=text,
                    timeout=timeout,
                    cwd=cwd,
                    check=check,
                    input=input,
                    env=env,
                    stdout=stdout,
                    stderr=stderr,
                    **kwargs,
                )

            # Default success response
            out_text = ""

            if program == "git":
                # Minimal normal output for representative calls
                if isinstance(cmd, (list, tuple)) and "status" in cmd and "--porcelain" in cmd:
                    out_text = ""  # No changes
                elif isinstance(cmd, (list, tuple)) and "rev-parse" in cmd:
                    out_text = "main"
                elif isinstance(cmd, (list, tuple)) and "merge-base" in cmd:
                    out_text = "abc123"
                else:
                    out_text = ""
            elif program == "gh":
                if isinstance(cmd, (list, tuple)) and len(cmd) >= 3 and cmd[1] == "auth" and cmd[2] == "status":
                    # Simulate no authentication (to pass tests without token)
                    return types.SimpleNamespace(stdout="", stderr="not logged in", returncode=1)
                if isinstance(cmd, (list, tuple)) and len(cmd) >= 3 and cmd[1] == "pr" and cmd[2] == "checks":
                    # Example of tab-separated format (PASS)
                    out_text = "CI / build\tPASS\t1m\thttps://example/check\n"
                elif isinstance(cmd, (list, tuple)) and len(cmd) >= 3 and cmd[1] == "run" and cmd[2] == "list":
                    out_text = "[]"
                elif isinstance(cmd, (list, tuple)) and len(cmd) >= 3 and cmd[1] == "run" and cmd[2] == "view" and "--json" in cmd:
                    out_text = '{"jobs":[]}'
                elif isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[1] == "api":
                    # Get zip logs, etc. Also supports text=False calls
                    pass  # Output will be generated below based on text flag
                else:
                    out_text = ""
            elif program == "node":
                # Simulate Node.js CLI behavior for graph-builder commands
                try:
                    import json as _json
                    from pathlib import Path as _Path
                except Exception:
                    pass

                # Version check
                if (isinstance(cmd, (list, tuple)) and "--version" in cmd) or (isinstance(cmd, str) and "--version" in cmd):
                    out_text = "v20.0.0\n"
                else:
                    # Help check or actual scan
                    argv = cmd if isinstance(cmd, (list, tuple)) else cmd.split()
                    if "scan" in argv and "--help" in argv:
                        out_text = "--languages, --project, --out\n"
                    elif "scan" in argv:
                        # On scan, create out/graph-data.json with minimal content
                        try:
                            if "--out" in argv:
                                out_idx = argv.index("--out") + 1
                                if out_idx < len(argv):
                                    out_dir = _Path(argv[out_idx])
                                    out_dir.mkdir(parents=True, exist_ok=True)
                                    (_Path(out_dir) / "graph-data.json").write_text(_json.dumps({"nodes": [], "edges": []}))
                        except Exception:
                            pass
                        out_text = ""
                # For node we return here
                if text:
                    stdout, stderr = _as_text_or_bytes(out_text, True)
                else:
                    stdout, stderr = _as_text_or_bytes(out_text, False)
                return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=0)
            elif program == "uname":
                out_text = "x86_64\n"
            else:  # gemini/codex/uv
                # Dummy success for --version check and exec
                out_text = ""

            if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == "gh" and cmd[1] == "api":
                # API calls are OK with binary or text empty output
                if text:
                    stdout, stderr = _as_text_or_bytes("", True)
                else:
                    stdout, stderr = _as_text_or_bytes("", False)
            else:
                if text:
                    stdout, stderr = _as_text_or_bytes(out_text, True)
                else:
                    stdout, stderr = _as_text_or_bytes(out_text, False)

            return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=0)
        except Exception:
            # Unexpected cases fall back to original run
            return orig_run(
                cmd,
                capture_output=capture_output,
                text=text,
                timeout=timeout,
                cwd=cwd,
                check=check,
                input=input,
                env=env,
                stdout=stdout,
                stderr=stderr,
                **kwargs,
            )

    def fake_popen(
        cmd,
        stdin=None,
        stdout=None,
        stderr=None,
        text=False,
        bufsize=1,
        universal_newlines=None,
        cwd=None,
        env=None,
        **kwargs,
    ):
        # Generic command tests have no authenticated app-server. Transport tests
        # supply their own stdio peer; never contact a real account from this stub.
        if isinstance(cmd, (list, tuple)) and list(cmd[:2]) == ["codex", "app-server"]:
            raise FileNotFoundError("Codex app-server is unavailable in the generic command stub")
        try:
            program = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else None
            checkout_identity_query = program == "git" and isinstance(cmd, (list, tuple)) and "--absolute-git-dir" in cmd
            if not checkout_identity_query and program in ("git", "gh", "antigravity", "codex", "uv", "node"):

                class MockStream:
                    def __init__(self, content):
                        import io

                        if isinstance(content, bytes):
                            self._stream = io.BytesIO(content)
                            self._is_bytes = True
                        else:
                            self._stream = io.StringIO(content)
                            self._is_bytes = False
                        self._closed = False

                    def readline(self, *args, **kwargs):
                        if self._closed:
                            return b"" if self._is_bytes else ""
                        return self._stream.readline(*args, **kwargs)

                    def __iter__(self):
                        return self

                    def __next__(self):
                        if self._closed:
                            raise StopIteration
                        line = self.readline()
                        if not line:
                            raise StopIteration
                        return line

                    def read(self, *args):
                        if self._closed:
                            return b"" if self._is_bytes else ""
                        return self._stream.read(*args)

                    def close(self):
                        self._closed = True

                    def __enter__(self):
                        return self

                    def __exit__(self, exc_type, exc_val, exc_tb):
                        self.close()
                        return False

                class DummyPopen:
                    def __init__(self):
                        # Create streams that have readline() method like real file objects
                        self.stdout = MockStream("")
                        self.stderr = MockStream("")
                        self.pid = 0
                        # Stubbed commands complete immediately. CommandExecutor polls
                        # returncode and only calls wait() during cleanup, so leaving this
                        # as None makes every stub run until its production timeout.
                        self.returncode = 0

                    def wait(self, timeout=None):
                        if self.returncode is None:
                            self.returncode = 0
                        return self.returncode

                    def poll(self):
                        return self.returncode

                    def __enter__(self):
                        return self

                    def __exit__(self, exc_type, exc_val, exc_tb):
                        if hasattr(self.stdout, "close"):
                            self.stdout.close()
                        if hasattr(self.stderr, "close"):
                            self.stderr.close()
                        return False

                return DummyPopen()
            # universal_newlines is synonymous with text in Python3.12. Avoid conflicts with both specified
            if universal_newlines is not None and text is None:
                text = bool(universal_newlines)
            return orig_popen(
                cmd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                text=text,
                bufsize=bufsize,
                cwd=cwd,
                env=env,
                **kwargs,
            )
        except Exception:
            return orig_popen(
                cmd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                text=text,
                bufsize=bufsize,
                cwd=cwd,
                env=env,
                **kwargs,
            )

    if not skip_stub:
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)

    # Cleanup: restore original function after test
    yield

    # Restore the original _should_stream_output method if we modified it
    if not skip_stub:
        CommandExecutor._should_stream_output = orig_should_stream


# Backend Manager Test Fixtures


@pytest.fixture
def mock_backend_manager():
    """Mock LLM backend manager for testing.

    Note: Only applied to tests that explicitly request this fixture.
    E2E tests that don't use LLM backends should not request this fixture.
    """
    from unittest.mock import Mock

    # Reset singleton before setting up mock
    LLMBackendManager.reset_singleton()

    # Create a mock gemini client
    mock_gemini_client = Mock()
    mock_gemini_client.model_name = "gemini-2.5-pro"

    # Create mock backend manager
    mock_manager = Mock()
    mock_manager.get_last_backend_and_model.return_value = ("antigravity", "gemini-2.5-pro")
    mock_manager._run_llm_cli.return_value = "Test response"

    # Initialize the singleton with our mock
    get_llm_backend_manager(
        default_backend="antigravity",
        default_client=mock_gemini_client,
        factories={"antigravity": lambda: mock_gemini_client},
    )

    return mock_manager


_MIGRATED_CONTAINER_SCENARIOS = {
    "test_ac001_container_executes_opencode_task_against_controlled_provider",
    "test_ac002_effective_home_and_runtime_authentication",
    "test_ac003_retained_and_isolated_native_state_between_channels",
    "test_ac004_no_baked_credentials_or_unsolicited_provider_calls",
    "test_ac005_documentation_matches_production_compose_and_route",
}
_opencode_live_test_reports: dict[str, dict[str, str]] = {}
_opencode_live_xdist_collections: dict[str, list[str]] = {}
_opencode_live_xdist_worker_summaries: list[dict[str, object]] = []
_opencode_live_xdist_worker_errors: list[str] = []


def _opencode_live_function_name(nodeid: str) -> str:
    """Return the unparameterized function name from a pytest node id."""
    function = nodeid.rsplit("::", 1)[-1]
    return function.split("[", 1)[0]


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Start the three long container scenarios on separate live workers."""
    if os.environ.get("AUTO_CODER_REQUIRE_OPENCODE_LIVE") != "1":
        return
    # LoadScheduling gives each worker two consecutive items initially,
    # even with --maxschedchunk 1. Leave the other items in collection order.
    for index, name in (
        (0, "test_ac002_effective_home_and_runtime_authentication"),
        (2, "test_ac001_container_executes_opencode_task_against_controlled_provider"),
        (4, "test_codex_private_repository_checkpoint_uses_production_worker_boundary"),
    ):
        for position, item in enumerate(items):
            if item.name == name and item.get_closest_marker("opencode_live") is not None:
                items.insert(index, items.pop(position))
                break


def _opencode_live_failure_reasons(
    selected_tests: list[str],
    test_reports: dict[str, dict[str, str]],
) -> list[str]:
    """Validate the dedicated live selection and its required container outcomes."""
    failure_reasons: list[str] = []

    if not selected_tests:
        failure_reasons.append("Empty live test selection (zero tests collected)")

    collected_function_names = {_opencode_live_function_name(nodeid) for nodeid in selected_tests}
    missing_scenarios = _MIGRATED_CONTAINER_SCENARIOS - collected_function_names
    if missing_scenarios:
        failure_reasons.append(f"Missing required container scenarios from collection: {sorted(missing_scenarios)}")

    for scenario in sorted(_MIGRATED_CONTAINER_SCENARIOS):
        matching_nodeids = [nodeid for nodeid in selected_tests if _opencode_live_function_name(nodeid) == scenario]
        for nodeid in matching_nodeids:
            reports = test_reports.get(nodeid, {})
            call_outcome = reports.get("call")
            status = reports.get("status")
            if status != "passed" or call_outcome != "passed":
                failure_reasons.append(f"Migrated scenario '{scenario}' did not execute to passing result: " f"status={status}, setup={reports.get('setup')}, " f"call={call_outcome}, teardown={reports.get('teardown')}")

    return failure_reasons


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(node, ids):
    """Record each worker's complete marker selection for controller-side validation."""
    if os.environ.get("AUTO_CODER_REQUIRE_OPENCODE_LIVE") != "1":
        return
    gateway = getattr(getattr(node, "gateway", None), "id", None) or repr(node)
    _opencode_live_xdist_collections[str(gateway)] = list(ids)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """Collect worker-side test reports without racing on one shared diagnostics file."""
    if os.environ.get("AUTO_CODER_REQUIRE_OPENCODE_LIVE") != "1":
        return
    if error:
        _opencode_live_xdist_worker_errors.append(str(error))
    workeroutput = getattr(node, "workeroutput", {}) or {}
    summary = workeroutput.get("opencode_live_summary")
    if isinstance(summary, dict):
        _opencode_live_xdist_worker_summaries.append(summary)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if os.environ.get("AUTO_CODER_REQUIRE_OPENCODE_LIVE") == "1":
        reports = _opencode_live_test_reports.setdefault(item.nodeid, {})
        reports[rep.when] = rep.outcome
        if rep.failed:
            reports["status"] = "failed"
        elif rep.skipped and reports.get("status") != "failed":
            reports["status"] = "skipped"
        elif rep.when == "call" and rep.passed and "status" not in reports:
            reports["status"] = "passed"


def pytest_sessionfinish(session, exitstatus):
    """
    Called after the entire test session finishes.
    Collects log if running via simple pytest command (not via local_test_log_collector.py).
    """
    if os.environ.get("AUTO_CODER_REQUIRE_OPENCODE_LIVE") == "1":
        config = session.config
        workerinput = getattr(config, "workerinput", None)

        if workerinput is not None:
            # xdist workers must not independently enforce whole-suite completeness
            # or write the shared diagnostics file. The controller joins all worker
            # reports against the complete collected selection.
            config.workeroutput["opencode_live_summary"] = {
                "test_reports": _opencode_live_test_reports,
            }
        else:
            failure_reasons: list[str] = []
            selected_tests: list[str]
            test_reports: dict[str, dict[str, str]]

            if _opencode_live_xdist_collections:
                collections = list(_opencode_live_xdist_collections.values())
                selected_tests = collections[0]
                canonical = set(selected_tests)
                if any(set(collection) != canonical for collection in collections[1:]):
                    failure_reasons.append("OpenCode live xdist workers collected different test selections")

                test_reports = {}
                for summary in _opencode_live_xdist_worker_summaries:
                    worker_reports = summary.get("test_reports")
                    if not isinstance(worker_reports, dict):
                        failure_reasons.append("OpenCode live xdist worker returned malformed test reports")
                        continue
                    for nodeid, reports in worker_reports.items():
                        if not isinstance(nodeid, str) or not isinstance(reports, dict):
                            failure_reasons.append("OpenCode live xdist worker returned malformed test report entries")
                            continue
                        existing = test_reports.get(nodeid)
                        normalized = {str(key): str(value) for key, value in reports.items()}
                        if existing is not None and existing != normalized:
                            failure_reasons.append(f"Conflicting OpenCode live xdist reports for {nodeid}")
                            continue
                        test_reports[nodeid] = normalized

                if len(_opencode_live_xdist_worker_summaries) != len(_opencode_live_xdist_collections):
                    failure_reasons.append("OpenCode live xdist worker report count did not match the collected worker count")
                failure_reasons.extend(f"OpenCode live xdist worker failed: {error}" for error in _opencode_live_xdist_worker_errors)
            else:
                selected_tests = [item.nodeid for item in session.items]
                test_reports = _opencode_live_test_reports

            failure_reasons.extend(_opencode_live_failure_reasons(selected_tests, test_reports))

            if failure_reasons:
                session.exitstatus = 1
                print("\n[opencode-live-tests] FAIL-CLOSED VALIDATION FAILED:", file=sys.stderr)
                for reason in failure_reasons:
                    print(f"  - {reason}", file=sys.stderr)

            try:
                log_dir = Path("opencode-live-logs")
                log_dir.mkdir(parents=True, exist_ok=True)
                results_file = log_dir / "test-results.json"
                summary = {
                    "exit_status": session.exitstatus,
                    "total_collected": len(selected_tests),
                    "selected_tests": selected_tests,
                    "test_reports": test_reports,
                    "failure_reasons": failure_reasons,
                }
                results_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            except Exception as exc:
                print(f"[opencode-live-tests] Could not write test-results.json: {exc}", file=sys.stderr)
    # Check if we are running via local_test_log_collector.py by checking an env var or arg
    # Ideally, local_test_log_collector.py could set an env var, but we didn't add that.
    # However, if we blindly save a log here, we might duplicate it if the runner also saves it.
    # But better duplicate than missing.
    # Or we can check if we are in a subprocess of the runner?
    # Let's check environment variable that we can set in runner, OR just always save
    # and maybe overwrite or have two files.
    # Given the user issue "log collection not functioning", redundancy is safer.
    # But duplication is annoying.
    # Let's try to detect if we should run.
    # Actually, the runner SAVES the stdout/stderr. Inside pytest, we can't easily access full stdout/stderr
    # of the session itself including what happened before this hook.
    # But we CAN save what pytest knows: the test results.
    # However, the requirement seems to be about the "test log" JSON format.
    # If the user runs `pytest`, they expect the JSON log to be created.

    # We need to reconstruct the LogEntry.
    try:
        import platform
        from datetime import datetime

        from src.auto_coder.git_info import get_current_repo_name
        from src.auto_coder.log_utils import LogEntry, get_test_log_dir

        repo_name = get_current_repo_name()
        if not repo_name:
            return

        timestamp = datetime.now()
        # We don't have full stdout/stderr here easily unless we used capsys globally and somehow kept it.
        # But we can save a "minimal" log entry indicating completion and exit code.
        # This at least provides a record.

        # To avoid duplication with local_test_log_collector.py, we can check if an env var is set.
        # We will modify local_test_log_collector.py to set AUTO_CODER_LOG_COLLECTOR_ACTIVE=1 later if needed.
        # For now, let's assume we want to cover the case where it's NOT set.
        if os.environ.get("AUTO_CODER_LOG_COLLECTOR_ACTIVE") == "1":
            return

        log_dir = get_test_log_dir(repo_name)
        log_filename = f"{timestamp.strftime('%Y%m%d_%H%M%S')}_pytest_direct.json"

        # Try to gather some summary info
        # We can't easily get the full stdout of the process *running* us.
        # But we can log that it happened.
        log_entry = LogEntry(
            ts=timestamp.isoformat(),
            source="pytest_hook",
            repo=repo_name,
            command=" ".join(sys.argv),
            exit_code=exitstatus,
            stdout="(Captured via pytest hook - full output unavailable)",
            stderr="",
            file=None,
            meta={
                "os": platform.system(),
                "python_version": platform.python_version(),
            },
        )
        log_entry.save(log_dir, log_filename)
        # We print to stderr so it doesn't interfere with json output if any
        # print(f"Test log saved to: {log_dir / log_filename}", file=sys.stderr)

    except Exception:
        # Don't fail the test run just because logging failed
        pass


@pytest.fixture
def repair_controller_identity(monkeypatch):
    from auto_coder.controller_git_identity import ControllerGitIdentity

    def resolve(repository: str) -> ControllerGitIdentity:
        return ControllerGitIdentity(repository, "repair-controller[bot]", 4321, 987)

    monkeypatch.setattr("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", resolve)
