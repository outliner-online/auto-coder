# Auto-Coder Agent Guidelines

## Project Overview

This project is a Python application that automates application development using an AI CLI backend (default: `codex`, switchable to `gemini` or `qwen` via `--backend`).
It retrieves issues and error-related PRs from GitHub to build and fix the application, and automatically creates feature-addition issues when necessary.

## Development Guidelines

### Code Quality

* Create corresponding tests for all implemented features.
* Define strict expectations for test assertions.
* When a test fails, first verify that the expected values align with the specifications.
* Do not skip tests.
* Run only tests relevant to the changed behavior, directly affected boundaries,
  and implemented regression; use explicit cases/files or another justified bounded
  selection whose runner honors the selection. CI runs the complete repository suite.
* Do not copy implementation code into test files for testing.
* Do not use mocks in end-to-end (e2e) tests.
* Run e2e tests in headless mode.
* Do not use Dict[str, Any]. Use dataclass with initial values instead.
* Write comments and messages in English.
* Remove backwards compatibility code and unused code and dependencies.

### Project Structure

* Maintain a standard Python project structure.
* Document all features as soon as possible by adding or updating a standalone
  Markdown fragment under `docs/client-features/`; see
  `docs/client-features/README.md` for discovery and ownership rules.
* Before changing behavior, search `docs/client-features/` for the fragment(s)
  describing it and read them to comply with specifications and not to degrade
  documented behavior.
* Do not create duplicate functions in multiple locations.
* Put disposable investigation scripts, debugging scripts, one-shot rewrite scripts,
  and their outputs under `.agent-tmp/`; these files must remain untracked and must
  not be committed. Do not place a tracked placeholder in `.agent-tmp/`.
* Put maintained scripts under `scripts/` and formal regression tests under `tests/`.
  Do not create Python files in the repository root.
* Do not bypass repository hygiene with `git add -f`, hook bypass options, disabling
  the checker, or allowlisting disposable artifacts. A legitimate new non-Python
  root file requires an explicit, reviewed change to
  `scripts/repository_hygiene_allowlist.json`.

### GitHub Operations

* For GitHub operations performed by application code or scripts committed to this repository, use `gh_cache.py`. Do not invoke the `gh` CLI from implementation code.
* This restriction does not apply to development or agent operations. The `gh` CLI may be used interactively during coding, investigation, testing, issue/PR management, review, or other repository maintenance tasks.
* In other words, do not replace normal developer/agent use of gh with gh_cache.py.
* Use the GitHub API properly to retrieve issues and PRs.
* Use the REST API in preference to graphql because it provides better caching.
* Don't use graphql for queries.
* Use mutation with graphql is possible because mutation can not be cached.

### Dependency Management

* Use `uv` for dependency management.

### Logging Configuration

* Use the `loguru` library for logging.
* Include the filename, function name, and line number in log entries.
* Display colored logs for console output for readability.
* Save logs to files with rotation enabled.

### CI/PR Checks

* Make PR checks via GitHub Actions mandatory.
* Workflow files:
  * `.github/workflows/test-source-for-runtime.yml` (name: `Test Source for Runtime`)
  * `.github/workflows/browser-tests.yml` (name: `Browser Tests`)
  * `.github/workflows/opencode-live-tests.yml` (name: `OpenCode Live Tests`)
  * `.github/workflows/publish-tested-source.yml` (name: `Publish Tested Source`)
* Required jobs in `Test Source for Runtime`:
  * **Source identity and quality** (repository hygiene, black / isort / flake8 / mypy, CLI smoke)
  * **Complete source tests with Chromium** (all planned source shards, native receipts and combined coverage reports)
  * Target Python version: 3.12
* The `Source identity and quality` job installs the checked-out project's own quality tools on
  a fresh runner with `uv sync --locked --dev --extra test` (locked development
  and test dependencies: black, isort, flake8, mypy, and their typing dependencies) rather than relying
  on preinstalled tools or a developer's local environment. It never installs commit
  hooks, and it does not rewrite or commit source files.
* The canonical mypy invocation, used identically by the `Source identity and quality` job and
  by the `mypy` pre-commit hook, is:
  `mypy --config-file pyproject.toml -p auto_coder`
  Root `pyproject.toml`'s `[tool.mypy]` section (Python 3.12, `mypy_path = "src"`,
  namespace packages, explicit package bases, non-strict checking) is the sole
  authoritative mypy configuration; there is no competing root `mypy.ini`. The
  `--config-file` flag is passed explicitly so mypy cannot silently prefer a
  different configuration file if one is ever reintroduced. This checks the whole
  `auto_coder` package recursively (including newly added, otherwise-unimported
  submodules), not just files changed in a PR or files already imported elsewhere.
  A detected type error fails the gate even when the offending line is unrelated to
  the PR's diff; there is no baseline/error-count allowance.
* All unified source jobs check out `github.sha`: the synthetic merge commit on
  pull requests, the committed main revision on push, and the selected revision
  on manual runs. There is no additional PR-head suite.
* To recover the required source check in the original run, choose **Re-run
  failed jobs**. The matrix retains the original sealed assignment and runs
  the whole failed shards. The required aggregate rechecks quality, planning,
  native job history, execution conditions, receipts and coverage. Its summary
  lists actual producing attempts separately from the evaluating attempt.
  Use **Re-run all jobs** for a fresh generation when evidence is unavailable,
  changed or unsupported, including when rolling back selective recovery.
* New tested-source publication still requires a successful main push with
  quality, planning, all actual source shards and the aggregate in one attempt.
  A mixed-attempt green check cannot publish. For details see
  [tested source references](docs/client-features/tested-source-references.md).
* `Test Source for Runtime` excludes only tests marked `opencode_live`
  (`-m "not opencode_live"`), installs and preflights real Chromium, and prepares
  the Python-only management fixture. `Browser Tests` is a separate, independently
  triggered workflow that installs Playwright Chromium and runs exactly the tests
  marked `@pytest.mark.browser` (real headless-browser regressions such as
  `tests/test_dashboard_detail_scroll_stability.py`). Classify any new pytest test
  whose correctness oracle requires launching and driving a real browser with
  `@pytest.mark.browser` (or module-level `pytestmark = pytest.mark.browser`) so it
  is picked up automatically by both `Browser Tests` and the complete source selection.
  `OpenCode Live Tests` installs the pinned `opencode` CLI, explicitly prepares the
  production runtime image for the checked-out commit (`scripts/prepare_opencode_image.py`),
  and runs all tests marked `@pytest.mark.opencode_live` (both real-CLI host regressions such
  as `tests/test_opencode_noedit_live.py` and container runtime verification scenarios in
  `tests/test_opencode_container_runtime.py`). Ordinary static tests (e.g., Dockerfile/Compose
  syntax and documentation tests) remain unmarked and execute within complete source shards;
  those static assertions do not themselves build images or start live containers.
  For local work without the full CI prerequisites, run the relevant bounded tests.
  To execute the live suite locally, run `python scripts/prepare_opencode_image.py` and
  `pytest -m opencode_live`.
* The legacy `Publish Beta` workflow is manually dispatched on `main` for
  bootstrap images. It requires immutable tested-source evidence and successful
  required jobs from the recorded main-push attempt for the exact dispatch SHA.
  It does not rerun the source suite. The image still has to pass installed
  version and source provenance checks before publishing; the workflow is not
  evidence of a passing independent OpenCode Live Tests run.
* Branch protection should include the following required status checks:
  * `Test Source for Runtime / Source identity and quality`
  * `Test Source for Runtime / Complete source tests with Chromium`
  * `Browser Tests / Browser Tests`
* A failing `Source identity and quality` (or any other) status check is a red CI result only.
  Whether that red result actually blocks merging or direct pushes to a branch is a
  separate, server-side GitHub setting (branch protection rules / repository
  rulesets required-status-checks configuration), not something this workflow file
  controls. Workflow unification does not enable, modify, or
  otherwise touch branch protection or ruleset configuration.

### LLM Execution Policy (Important)

## Specification Notes (Operational Key Points)

### Backend Configuration System Update

* **Client Initialization Changes:** LLM clients (CodexClient, ClaudeClient, GeminiClient, QwenClient, AuggieClient) now accept `backend_name` parameter during initialization instead of direct `model_name` parameter.
* **Configuration-Based Model Selection:** The client classes now retrieve model names and other configuration values from the backend configuration system rather than accepting them directly.
* **Backward Compatibility:** The system continues to support default configurations while allowing for more flexible backend-specific configurations.
* **Test Adaptations:** Unit tests have been updated to reflect the new initialization pattern, using mocked configurations to test different backend scenarios.

### Backend State Persistence and Auto-Reset

* **Backend State Persistence:** The system persists the current backend selection across application restarts by saving state to `~/.auto-coder/backend_state.json`.
* **Auto-Reset Behavior:** After 2 hours (7200 seconds) of being on a non-default backend, the system automatically resets to the default backend to prevent getting stuck on a specific backend for extended periods.
* **State Schema:** The state file contains:
  - `current_backend`: The name of the currently active backend
  - `last_switch_timestamp`: Unix timestamp of when the backend was last switched
* **Thread Safety:** Backend state operations are thread-safe using locks.
* **Automatic Sync:** On startup, the system checks the saved state and either:
  - Resets to default backend if > 2 hours have passed and current backend ≠ default
  - Syncs to the saved backend if < 2 hours have passed
  - Starts with default backend if no state file exists

* **PR Handling:** If PR checks fail, the default behavior skips merging from the base branch and proceeds directly to fixing (`--skip-main-update`).
  To revert to the old behavior, specify `--no-skip-main-update`.
* **Analysis Phase Prohibited:** Do not call LLMs solely for analysis (e.g., `analyze_issue`).
* **Single Execution Rule:** Each issue/PR must invoke the LLM only once, covering detection, implementation, testing, and PR update in a single run.
* **No Split Execution:** Do not divide a single task into multiple LLM calls (this does not improve accuracy).
* **Exceptions:** Non-LLM operations (Git/GitHub API, build, test, static analysis, etc.) are allowed as needed. Automatic backend switching is permitted only within the same LLM run.
* **Implementation Note:** Do not add or use methods like `analyze_issue` in clients such as `CodexClient`. If such calls exist in the code, remove them and unify under the single-execution flow.
* **PR Output Policy:**
  LLMs must not post comments on PRs. During implementation, local LLM backends may
  inspect and edit the working tree and run tests, but must not change branches/HEAD,
  stage, commit, push, merge, rebase, or mutate GitHub lifecycle state. Auto-Coder owns
  those operations through its centralized helpers. Controller-designated ordinary
  PR adversarial reviews and Strong Audit may create verification code and
  temporarily edit source or tests in their private review workspace. Use
  focused checks and record reproducible evidence against the admitted commit.
  Label results obtained against experimental edits separately. A passing local
  experiment cannot close a finding or satisfy a missing committed test.
  Return the structured review response. The controller discards experimental
  edits and routes actionable findings to the implementation owner.
  Issue/specification review and explicitly no-edit verification remain read-only.
  Implementation success outputs only a single line beginning with `ACTION_SUMMARY:`;
  if the issue cannot be fixed, output `CANNOT_FIX`.
* **TEST_SCRIPT_PATH (`scripts/test.sh`) Policy:**
  * The `scripts/test.sh` used during execution is the one in the *target repository*. Optimizing the one in this repository has no effect.
  * Automated routines (`run_local_tests`, `run_pr_tests`, etc.) must never call `pytest` directly—they must always invoke `$TEST_SCRIPT_PATH`.
    Even for single-test reruns, call `bash $TEST_SCRIPT_PATH <file>`.
  * Check for the existence of `TEST_SCRIPT_PATH` only *once at startup*.
    If missing, immediately terminate with an error.
    No fallback checks should occur afterward.
  * The `scripts/test.sh` script now supports:
    - Preferred uv runner for consistent, reproducible environments
    - Fallback to system Python's pytest when uv is not available
    - Optional local virtualenv activation via AC_USE_LOCAL_VENV=1
    - Always enables auto-syncing dependencies with uv

### Git Commit/Push Policy (English)
* Centralize all `git commit` and `git push` operations through dedicated helper routines.
* Do not directly invoke `git commit` or `git push` across the codebase.
* **Rationale:** Scattered commit/push logic leads to duplicate behavior, inconsistent error handling, and subtle bugs (e.g., missing unified handling for formatter hooks like `dprint`).
* **Implementation:**
  * `git_utils.git_commit_with_retry(commit_message, cwd=None, max_retries=1)`
    → Centralized commit helper that automatically detects `dprint` formatting errors, runs `npx dprint fmt`, stages changes, and retries once.
  * `git_utils.git_push(cwd=None, remote='origin', branch=None, commit_message=None)`
    → Centralized push helper with consistent error handling. Detects `dprint` formatting errors in push hooks, runs `npx dprint fmt`, stages all changes, re-commits, and retries push.
  * All commit/push operations must use these helpers.
  * Direct invocations of `git commit` or `git push` via `CommandExecutor` are strictly prohibited outside these helpers.

### Startup Memory Policy (Important)

* GraphRAG/RAG functionality has been removed. Do not reintroduce `sentence-transformers`, `torch`, `neo4j`, or `qdrant-client` as dependencies.
* Never import an optional or heavy dependency at module import time merely to probe availability. Use `importlib.util.find_spec()`, which checks without executing the module.
* Backend LLM clients (`CodexClient`, `GeminiClient`, `ClaudeClient`, `QwenClient`, `AuggieClient`, `AiderClient`, `CodexMCPClient`) must be imported lazily inside their factory functions in `cli_helpers.py`. A single run only ever instantiates one backend, and eager imports pull in `aider` and `google.generativeai` for every invocation.
* Because these clients are imported lazily, tests must patch them at their defining module (e.g. `src.auto_coder.codex_client.CodexClient`), not at `src.auto_coder.cli_helpers.CodexClient`.

### MCP-PDB Setup Support

* Add CLI group `auto-coder mcp-pdb` with:
  * `print-config --target [windsurf|claude]`: outputs configuration snippets.
  * `status`: checks for prerequisite commands (e.g., `uv`) and displays setup hints.
* Does not perform actual installation—only assists with configuration for the user’s local environment (Windsurf/Claude).

## Main Features

* Retrieve issues and PRs via the GitHub API (sorted by oldest first).
* **Issue and PR automation:** single-run automation uses `codex` or the supported backend selected via `--backend`; analysis-only calls are prohibited.
* **Automatic Model Switching:** automatically switches to `gemini-2.5-flash` for fast conflict resolution during PR merges.
* **Special Handling for Package-Lock Conflicts:** automatically deletes and regenerates lockfiles (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`) to resolve conflicts.
* **Automatic Resolution of Dependency-Only `package.json` Conflicts:** if only dependency sections differ, automatically merges preferring newer or larger dependency sets.
* **Gemini Prompt Escaping:** automatically escapes `@` as `\@` in prompts to safely pass to the Antigravity CLI.
* Automatic detection of missing features and issue creation.
* Automated code fixes and builds.
* PR prioritization (merge if GitHub Actions pass and PR is mergeable; otherwise, fix).
* Introduce LLM skip flag: when automatic conflict resolution or push completes (e.g., `package-lock.json` merge), skip subsequent LLM analysis explicitly.
* **Codex-MCP Mode:**
  During single PR processing or local error fixing, maintain a persistent `codex mcp` session.
  Minimal JSON-RPC (`initialize` / `echo` tool calls) implemented; advanced operations handled via `codex exec`.

## Test Strategy

* **Unit Tests:** test each module’s individual functionality.
* **Integration Tests:** test API and CLI integrations.
* **End-to-End Tests:** test full automation flows.

## Rule for Python Dependency Issues
When encountering Python dependency-related errors (`ImportError`, `ModuleNotFoundError`, `AttributeError`, etc.) or suspecting a library version conflict:

1. **DO NOT attempt any code modifications or fixes immediately.**
2. **First, perform a web search for the following two items:**
   - The library's latest documentation and release notes (to check for breaking changes or deprecated APIs).
   - Similar reports on GitHub Issues and Stack Overflow.
3. **Analyze the search results** to determine if the issue is environmental or version-specific before suggesting any changes.
---

## Prompts and Language Rule
* Write all AI prompts in English.
* Do not hardcode prompts in Python source files. Instead, add them to `src/auto_coder/prompts.yaml` and load them using `render_prompt` from `prompt_loader.py`.

## Issue Objective and Contract Boundary

Issue/specification authors and reviewers, and ordinary adversarial PR reviewers,
must use the [decision-scoped external-read policy](docs/prompts/auto-coder-issue-decomposition-preflight-prompt.revised.md#5c-bound-external-reads-by-the-decision).
Check actual calls/pages, early exits, stale/unavailable evidence and independent
work; preserve final authority checks and existing review classifications.

Use the [repository preflight](docs/prompts/auto-coder-issue-decomposition-preflight-prompt.revised.md). Give each product Issue one fixed Objective in one or two short sentences. Establish the original intent from owner evidence. Preserve the Objective verbatim during review. Clarify an ambiguous purpose with the owner. The product Issue holds context and tracking metadata. Preserve historical Issues, comments and audit records.

Place stable, single-line REQ-NNN entries, concrete acceptance scenarios and repository-grounded first-attempt guidance in `changes/<Issue number>.md` on the registered PR in the configured distinct specification repository. Only the adopted artifact supplies the implementation and review contract. An Objective-only gap belongs on the specification PR. A demonstrated defect against an explicit requirement remains actionable. Resolve conflicting alternatives with the owner. Avoid automated editing of the product Issue body.

Implementation PR review must never add requirements or narrow compliant choices. Cite the adopted requirement or applicable pre-existing binding contract and demonstrate a concrete violation or false success for each blocker. Optional suggestions cannot affect verdicts or merge. Implementers must explicitly refuse review-only additions, report the demand and governing reference, and continue valid corrections. When change is necessary, present a separate [specification-change proposal](docs/client-features/bounded-correction-contracts.md#necessary-specification-changes) for formal owner-authorized adoption or amendment. If safe continuation is impossible, report the existing constraint and pending decision using the supported review format. The proposal itself has no authority. Preserve existing security, CI and test obligations.

## Parent/Child Issue Contract Boundary

Give each direct child its own Objective and specification file. A grouped specification PR can contain several child files. Assign shared outcomes to explicit child obligations. The tracking parent coordinates membership and dependencies and has no implementation requirements or product PR. Establish native sub-Issue and blocked-by edges. For generated children, include a matching `Parent-Issue:` and exactly one `Blocked-By:` declaration using real direct sibling numbers, empty for a root. Form the entire graph before submitting the tracking parent. Implementation needs each child's adoption and its predecessors' verified product results.

An independently admitted external or dependency-bot PR uses its own controls. A mention of an Issue supplies no implementation authority. See the [operator runbook](docs/client-features/specification-workflow-cutover.md) for the one-writer transition, product delivery and specification cleanup.

## Dashboard observability change checklist

Changes to processing origins, admission gates, outcomes, provider routing, durable
resumption paths, or structured event schemas must assess and update the production
trace emissions, the affected entries and runnable tests in
`docs/dashboard-observability.md`, and the dashboard documentation in the same
change. If no update is required, record a concrete observability-neutral reason in
the change description; co-modifying files, accepting a generated diagram, or an
LLM approval is not evidence that the production-to-view contract still works.
