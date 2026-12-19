import glob
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest
import yaml

RUNNER = Path(__file__).parents[1] / "prompt-evals/run_prompt_evals.py"
REPOSITORY_ROOT = Path(__file__).parents[1]
pytestmark = pytest.mark.usefixtures("_use_real_commands")


def commit(repo: Path, message: str) -> str:
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def setup_repo(tmp_path: Path, targets: list[dict[str, object]]) -> tuple[Path, str]:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "prompt-evals").mkdir()
    (tmp_path / "prompt-evals/registry.json").write_text(json.dumps({"schema_version": 1, "targets": targets}))
    (tmp_path / "src").mkdir()
    (tmp_path / "src/prompts.yaml").write_text("a: {prompt: original}\nb: {prompt: original}\nshared: original\nshared.safety: original\n")
    return tmp_path, commit(tmp_path, "base")


def invoke(repo: Path, base: str, fake_npx: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    return subprocess.run(["python", str(RUNNER), "--repo", str(repo), "--base", base, "--head", head, "--npx", str(fake_npx), "--npm", str(fake_npx.with_name("npm")), *extra_args], text=True, capture_output=True)


def target(name: str, keys: list[str]) -> dict[str, object]:
    root = f"prompt-evals/targets/{name}"
    return {"id": name, "prompt_dependencies": [{"path": "src/prompts.yaml", "keys": keys}], "config": f"{root}/promptfooconfig.yaml", "cases": [f"{root}/cases/*.yaml"]}


def completed_row(case_id: str = "semantic-case", passed: bool = True) -> dict[str, object]:
    # This is the provider/evaluator JSON boundary, not a copy of runner logic.
    assertion = {"type": "javascript", "value": "JSON.parse(output).ok === true"}
    reason = "Assertion passed" if passed else "Custom function returned false"
    row = {
        "success": passed,
        "failureReason": 0 if passed else 1,
        "testCase": {"vars": {"id": case_id}, "assert": [{"type": "is-json"}, assertion]},
        "response": {"output": '{"ok":true}' if passed else '{"ok":false}', "raw": {"object": "response", "status": "completed", "incomplete_details": None}},
        "gradingResult": {
            "pass": passed,
            "reason": reason,
            "componentResults": [{"pass": True, "reason": "Assertion passed", "assertion": {"type": "is-json"}}, {"pass": passed, "reason": reason, "assertion": assertion}],
        },
    }
    if not passed:
        # Promptfoo also puts ordinary assertion failures in the top-level error.
        row["error"] = reason
    return row


def provider_error_row() -> dict[str, object]:
    message = "401 Unauthorized: API credential rejected"
    return {
        "success": False,
        "failureReason": 2,
        "error": message,
        "testCase": {"vars": {"id": "provider-error"}},
        "response": {"error": message},
        "gradingResult": None,
    }


def fake_npx(tmp_path: Path, document: object = None, exit_code: int | None = None, *, emit_output: bool = True) -> Path:
    script = tmp_path / "npx"
    if document is None:
        document = result_document([completed_row()])
    script.write_text(
        "#!/usr/bin/env python\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if os.environ.get('NPX_LOG'):\n"
        "    with open(os.environ['NPX_LOG'], 'a') as log: log.write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"if {emit_output!r}:\n"
        f"    Path(sys.argv[sys.argv.index('--output') + 1]).write_text({json.dumps(document)!r})\n"
        f"raise SystemExit({exit_code!r} if {exit_code!r} is not None else int(os.environ.get('NPX_EXIT', '0')))\n"
    )
    script.chmod(0o755)
    npm = tmp_path / "npm"
    npm.write_text("#!/usr/bin/env python\n" "import os, sys\n" "if os.environ.get('NPX_LOG'):\n" "    with open(os.environ['NPX_LOG'], 'a') as log: log.write('npm ' + ' '.join(sys.argv[1:]) + '\\n')\n" "print('\\\"0.126.0\\\"')\n")
    npm.chmod(0o755)
    return script


def test_empty_registry_and_unrelated_change_do_not_invoke_provider(tmp_path: Path) -> None:
    repo, base = setup_repo(tmp_path, [])
    (repo / "unrelated.py").write_text("value = 1\n")
    commit(repo, "unrelated")
    result = invoke(repo, base, repo / "missing-npx")
    assert result.returncode == 0
    assert "No prompt-evaluation targets affected" in result.stdout


def test_prompt_regression_workflow_is_active_and_advisory() -> None:
    assert not (REPOSITORY_ROOT / ".github/workflows/prompt-regression.yml.disabled").exists()
    workflow = yaml.safe_load((REPOSITORY_ROOT / ".github/workflows/prompt-regression.yml").read_text())
    assert workflow["permissions"] == {"actions": "read", "contents": "read"}
    job = workflow["jobs"]["selective-prompt-evals"]
    assert "if" not in job
    assert workflow["on"]["pull_request"]["types"] == ["opened", "synchronize", "reopened"]
    steps = job["steps"]
    evaluation_step = next(step for step in steps if step.get("name") == "Run selective advisory evaluation")
    assert evaluation_step["env"]["OPENAI_API_KEY"] == "${{ secrets.OPENAI_API_KEY }}"
    assert evaluation_step["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert "CODEX_AUTH_JSON" not in evaluation_step["env"]
    assert "--require-credentials" in evaluation_step["run"]
    assert "--untrusted" in evaluation_step["run"]

    reporting = yaml.safe_load((REPOSITORY_ROOT / ".github/workflows/prompt-regression-report.yml").read_text())
    assert reporting["permissions"]["pull-requests"] == "write"
    script = reporting["jobs"]["publish"]["steps"][-1]["with"]["script"]
    assert "github-actions[bot]" in script
    assert "<!-- auto-coder:prompt-regression-advisory:v1 -->" in script
    assert "observed.pull_requests.length !== 1" in script

    registry = json.loads((REPOSITORY_ROOT / "prompt-evals/registry.json").read_text())
    for registered in registry["targets"]:
        config = yaml.safe_load((REPOSITORY_ROOT / registered["config"]).read_text())
        assert config["providers"] == [
            {
                "id": "openai:responses:gpt-6.1-terra",
                "config": {"reasoning": {"effort": "high"}, "max_output_tokens": 8192, "store": False},
            }
        ], registered["id"]


def test_incremental_rereview_semantic_cases_use_production_prompt_and_record_execution() -> None:
    from auto_coder.prompt_loader import get_prompt_template

    target = REPOSITORY_ROOT / "prompt-evals/targets/incremental-pr-rereview"
    registry = json.loads((REPOSITORY_ROOT / "prompt-evals/registry.json").read_text())
    registered = next(item for item in registry["targets"] if item["id"] == "incremental-pr-rereview")
    assert registered["config"] == "prompt-evals/targets/incremental-pr-rereview/promptfooconfig.yaml"
    assert registered["cases"] == ["prompt-evals/targets/incremental-pr-rereview/cases/*.yaml"]
    assert registered["prompt_dependencies"] == [
        {
            "path": "src/auto_coder/prompts.yaml",
            "keys": [
                "pr.adversarial_validation",
                "pr.adversarial_validation_rereview",
                "pr.editable_review_permissions",
                "policies.implementation_review_scope",
                "policies.objective_requirements_boundary",
                "policies.parent_child_contract_boundary",
                "policies.pr_validation_contract_boundary",
                "policies.bounded_correction_contract",
                "policies.task_scoped_test_execution",
            ],
        }
    ]
    config = yaml.safe_load((target / "promptfooconfig.yaml").read_text())
    assert config["tests"] == ["file://cases.py:generate_tests"]
    spec = importlib.util.spec_from_file_location("incremental_pr_rereview_prompt", target / "prompt.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    prompts = yaml.safe_load((REPOSITORY_ROOT / "src/auto_coder/prompts.yaml").read_text())
    assert module._production_template(prompts, prompts["pr"]["adversarial_validation"]) == get_prompt_template("pr.adversarial_validation")
    assert module._production_template(prompts, prompts["pr"]["adversarial_validation_rereview"]) == get_prompt_template("pr.adversarial_validation_rereview")

    case_document = yaml.safe_load((target / "cases/policy.yaml").read_text())
    cases = case_document["tests"]
    assert len(cases) == 4
    case_spec = importlib.util.spec_from_file_location("incremental_pr_rereview_cases", target / "cases.py")
    assert case_spec is not None and case_spec.loader is not None
    case_module = importlib.util.module_from_spec(case_spec)
    case_spec.loader.exec_module(case_module)
    assert case_module.generate_tests() == cases
    assert [case["vars"]["id"] for case in cases] == [
        "fixed-original-oracle-converges",
        "unrelated-variant-and-parent-demand-are-not-blockers",
        "correction-induced-material-defect-blocks",
        "local-required-regression-fix-retains-input-head-finding",
    ]
    rendered = module.render({"vars": cases[0]["vars"]})
    assert "Previous reviewed head: accepted-head" in rendered
    assert "Current head: current-head" in rendered
    assert "TOG-original-oracle" in rendered
    assert "Stable requirement manifest for the admitted work:\nManifest mode: explicit\n- REQ-001:" in rendered
    assert "Do not rely on access to a previous provider conversation" in " ".join(rendered.split())
    for case in cases:
        case_prompt = module.render({"vars": case["vars"]})
        assert "CONTROLLER CORRECTION REFERENCES:\nnull\n" in case_prompt
        assert "$correction_references" not in case_prompt
        assert "$runner_capabilities" not in case_prompt
        assert '"profiles": []' in case_prompt
        assert "This semantic corpus supplies no local runner execution." in case_prompt

    record = json.loads((target / "execution-record.json").read_text())
    assert record["local_real_model_executed"] is False
    assert record["local_outcome"] == "NOT_RUN"
    assert "did not execute a real semantic model" in record["local_reason"]
    assert record["observed_ci_execution"]["real_model_executed"] is True
    # The immutable historical run predates the correction-eligibility case.
    assert record["observed_ci_execution"]["executed_cases"] == 3
    assert set(record["observed_ci_execution"]["observations"]) == {
        "fixed-original-oracle-converges",
        "unrelated-variant-and-parent-demand-are-not-blockers",
        "correction-induced-material-defect-blocks",
    }
    assert "local-required-regression-fix-retains-input-head-finding" not in record["observed_ci_execution"]["observations"]


def test_prompt_key_and_shared_dependencies_select_only_affected_targets(tmp_path: Path) -> None:
    targets = [target("a", ["a.prompt", "shared"]), target("b", ["b.prompt", "shared"]), target("c", ["b.prompt"])]
    repo, base = setup_repo(tmp_path, targets)
    for name in ("a", "b", "c"):
        directory = repo / f"prompt-evals/targets/{name}"
        (directory / "cases").mkdir(parents=True)
        (directory / "promptfooconfig.yaml").write_text("description: test\n")
        (directory / "cases/case.yaml").write_text("tests: [{vars: {id: smoke}}]\n")
    commit(repo, "register fixtures")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "src/prompts.yaml").write_text("a: {prompt: changed}\nb: {prompt: original}\nshared: original\n")
    commit(repo, "change a")
    log = repo / "npx.log"
    os.environ["NPX_LOG"] = str(log)
    result = invoke(repo, base, fake_npx(repo))
    assert result.returncode == 0
    assert "target: a" in result.stdout
    assert "target: b" not in result.stdout
    assert "target: c" not in result.stdout
    assert log.read_text().count("promptfoo@0.126.0") == 1

    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "src/prompts.yaml").write_text("a: {prompt: changed}\nb: {prompt: original}\nshared: changed\n")
    commit(repo, "change shared")
    log.unlink()
    result = invoke(repo, base, fake_npx(repo))
    assert result.returncode == 0
    assert "target: a" in result.stdout and "target: b" in result.stdout
    assert "target: c" not in result.stdout
    assert log.read_text().count("promptfoo@0.126.0") == 2


def test_flat_dotted_shared_dependency_selects_only_consumers(tmp_path: Path) -> None:
    targets = [target("a", ["shared.safety"]), target("b", ["shared.safety"]), target("independent", ["a.prompt"])]
    repo, base = setup_repo(tmp_path, targets)
    for name in ("a", "b", "independent"):
        directory = repo / f"prompt-evals/targets/{name}"
        (directory / "cases").mkdir(parents=True)
        (directory / "promptfooconfig.yaml").write_text("description: test\n")
        (directory / "cases/case.yaml").write_text("tests: [{vars: {id: smoke}}]\n")
    commit(repo, "evaluation fixtures")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "src/prompts.yaml").write_text("a: {prompt: original}\nb: {prompt: original}\nshared: original\nshared.safety: changed\n")
    commit(repo, "change flat shared prompt")
    log = repo / "npx.log"
    os.environ["NPX_LOG"] = str(log)
    result = invoke(repo, base, fake_npx(repo))
    assert result.returncode == 0
    assert "target: a" in result.stdout and "target: b" in result.stdout
    assert "target: independent" not in result.stdout
    assert log.read_text().count("promptfoo@0.126.0") == 2


def test_renamed_dependency_is_not_silently_ignored(tmp_path: Path) -> None:
    repo, base = setup_repo(tmp_path, [target("a", ["a.prompt"])])
    directory = repo / "prompt-evals/targets/a"
    (directory / "cases").mkdir(parents=True)
    (directory / "promptfooconfig.yaml").write_text("description: test\n")
    (directory / "cases/case.yaml").write_text("tests: [{vars: {id: smoke}}]\n")
    commit(repo, "evaluation fixtures")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "src/prompts.yaml").rename(repo / "src/renamed.yaml")
    commit(repo, "rename prompt dependency")
    log = repo / "npx.log"
    os.environ["NPX_LOG"] = str(log)
    result = invoke(repo, base, fake_npx(repo))
    assert result.returncode == 0
    assert "target: a" in result.stdout
    assert log.read_text().count("promptfoo@0.126.0") == 1


def test_recursive_corpus_change_selects_owning_target(tmp_path: Path) -> None:
    recursive = target("a", ["a.prompt"])
    recursive["cases"] = ["prompt-evals/targets/a/cases/**/*.yaml"]
    repo, base = setup_repo(tmp_path, [recursive, target("b", ["b.prompt"])])
    for name in ("a", "b"):
        directory = repo / f"prompt-evals/targets/{name}"
        (directory / "cases/deep/nested").mkdir(parents=True)
        (directory / "promptfooconfig.yaml").write_text("description: test\n")
        (directory / "cases/deep/nested/case.yaml").write_text("tests: [{vars: {id: smoke}}]\n")
    commit(repo, "evaluation fixtures")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "prompt-evals/targets/a/cases/deep/nested/case.yaml").write_text("tests: [{vars: {changed: true}}]\n")
    commit(repo, "change nested case")
    log = repo / "npx.log"
    os.environ["NPX_LOG"] = str(log)
    result = invoke(repo, base, fake_npx(repo))
    assert result.returncode == 0
    assert "target: a" in result.stdout
    assert "target: b" not in result.stdout
    assert log.read_text().count("promptfoo@0.126.0") == 1


@pytest.mark.parametrize(
    ("pattern", "hidden_path"),
    [
        ("prompt-evals/targets/a/cases/*.yaml", ".notes.yaml"),
        ("prompt-evals/targets/a/cases/**/*.yaml", ".draft/note.yaml"),
    ],
)
def test_hidden_files_excluded_by_corpus_glob_do_not_select_target(tmp_path: Path, pattern: str, hidden_path: str) -> None:
    registered = target("a", ["a.prompt"])
    registered["cases"] = [pattern]
    repo, base = setup_repo(tmp_path, [registered])
    directory = repo / "prompt-evals/targets/a"
    (directory / "cases").mkdir(parents=True)
    (directory / "promptfooconfig.yaml").write_text("tests: cases/case.yaml\n")
    (directory / "cases/case.yaml").write_text("tests: [{vars: {id: smoke}}]\n")
    hidden = directory / "cases" / hidden_path
    hidden.parent.mkdir(parents=True, exist_ok=True)
    hidden.write_text("draft: original\n")
    commit(repo, "evaluation fixtures")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    hidden.write_text("draft: changed\n")
    commit(repo, "change excluded draft")
    result = invoke(repo, base, repo / "missing-npx")
    assert result.returncode == 0
    assert "No prompt-evaluation targets affected" in result.stdout
    assert "Evaluating affected target" not in result.stdout


def test_corpus_change_runs_promptfoo_and_propagates_failure(tmp_path: Path) -> None:
    repo, base = setup_repo(tmp_path, [target("a", ["a.prompt"])])
    directory = repo / "prompt-evals/targets/a"
    (directory / "cases").mkdir(parents=True)
    (directory / "promptfooconfig.yaml").write_text("description: test\n")
    commit(repo, "config")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (directory / "cases/new.yaml").write_text("tests: [{vars: {id: smoke}}]\n")
    commit(repo, "case")
    os.environ["NPX_LOG"] = str(repo / "npx.log")
    os.environ["NPX_EXIT"] = "7"
    result = invoke(repo, base, fake_npx(repo))
    os.environ.pop("NPX_EXIT")
    assert result.returncode == 7
    assert "target: a" in result.stdout


def test_selected_empty_executable_set_is_not_run_without_credentials(tmp_path: Path) -> None:
    repo, base = setup_repo(tmp_path, [target("a", ["a.prompt"])])
    directory = repo / "prompt-evals/targets/a"
    (directory / "cases").mkdir(parents=True)
    (directory / "promptfooconfig.yaml").write_text("description: test\n")
    commit(repo, "config")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (directory / "cases/empty.yaml").write_text("tests: []\n")
    commit(repo, "empty corpus")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    report = repo / "report.json"

    result = subprocess.run(
        [
            "python",
            str(RUNNER),
            "--repo",
            str(repo),
            "--base",
            base,
            "--head",
            head,
            "--npx",
            str(repo / "missing-npx"),
            "--report",
            str(report),
            "--require-credentials",
        ],
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0
    record = json.loads(report.read_text())
    assert record["base_sha"] == base
    assert record["head_sha"] == head
    assert record["selected_targets"] == ["a"]
    assert record["targets"] == [
        {
            "executed_cases": 0,
            "expected_cases": 0,
            "failures": [],
            "errors": [],
            "promptfoo_version": "",
            "input_fingerprint": "",
            "source": {},
            "id": "a",
            "outcome": "NOT_RUN",
            "reason": "Selected corpus has no executable cases; no provider was invoked.",
        }
    ]


def test_malformed_affected_dependency_fails_closed(tmp_path: Path) -> None:
    broken = target("a", ["a.prompt"])
    broken["prompt_dependencies"] = [{"path": "src/prompts.yaml", "keys": "a.prompt"}]
    repo, base = setup_repo(tmp_path, [broken])
    (repo / "src/prompts.yaml").write_text("a: {prompt: changed}\n")
    commit(repo, "prompt")
    result = invoke(repo, base, repo / "missing-npx")
    assert result.returncode == 2
    assert "failed closed" in result.stderr


def selected_repo(tmp_path: Path, cases: int = 1) -> tuple[Path, str]:
    repo, _ = setup_repo(tmp_path, [target("a", ["a.prompt"])])
    directory = repo / "prompt-evals/targets/a"
    (directory / "cases").mkdir(parents=True)
    (directory / "promptfooconfig.yaml").write_text("description: fixture\n")
    (directory / "cases/case.yaml").write_text(yaml.safe_dump({"tests": [{"vars": {"id": f"case-{index}"}} for index in range(cases)]}))
    base = commit(repo, "register evaluation cases")
    (repo / "src/prompts.yaml").write_text("a: {prompt: changed}\n")
    commit(repo, "change selected prompt")
    return repo, base


def result_document(rows: list[dict[str, object]]) -> dict[str, object]:
    # Some real error rows are absent from Promptfoo's aggregate error count.
    return {"metadata": {"promptfooVersion": "0.126.0"}, "results": {"results": rows, "stats": {"errors": 0}}}


def malformed_grading_row(component_results: object) -> dict[str, object]:
    row = completed_row(passed=False)
    row["gradingResult"] = {"pass": False, "componentResults": component_results}
    return row


def incomplete_response_row(passed: bool, status: str = "incomplete") -> dict[str, object]:
    row = completed_row(passed=passed)
    row["response"]["raw"] = {"object": "response", "status": status, "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None}
    return row


def assertion_execution_error_row() -> dict[str, object]:
    row = completed_row()
    row["success"] = False
    row["failureReason"] = 1
    reason = "Custom function threw error: fixture failure\nStack Trace: fixture"
    row["error"] = reason
    row["gradingResult"]["pass"] = False
    row["gradingResult"]["reason"] = reason
    row["gradingResult"]["componentResults"][-1].update({"pass": False, "reason": reason})
    return row


@pytest.mark.parametrize(
    ("rows", "expected_cases", "evaluator_exit", "outcome", "failure_ids"),
    [
        pytest.param([completed_row()], 1, 0, "PASS", [], id="complete-pass"),
        pytest.param([completed_row(passed=False)], 1, 100, "MISMATCH", ["semantic-case"], id="semantic-error-field-is-mismatch"),
        pytest.param([provider_error_row()], 1, 100, "ERROR", [], id="authentication-error-is-not-mismatch"),
        pytest.param([completed_row(passed=False), provider_error_row()], 2, 100, "ERROR", ["semantic-case"], id="mixed-error-retains-mismatch"),
        pytest.param([completed_row(passed=False)], 2, 100, "ERROR", ["semantic-case"], id="partial-run-retains-mismatch"),
        pytest.param([incomplete_response_row(True)], 1, 0, "ERROR", [], id="incomplete-response-cannot-pass"),
        pytest.param([incomplete_response_row(True, "cancelled")], 1, 0, "ERROR", [], id="cancelled-response-cannot-pass"),
        pytest.param([incomplete_response_row(False)], 1, 100, "ERROR", ["semantic-case"], id="incomplete-response-retains-evidence"),
        pytest.param([assertion_execution_error_row()], 1, 100, "ERROR", [], id="javascript-exception-is-error"),
        pytest.param([malformed_grading_row([])], 1, 100, "ERROR", [], id="empty-grading-is-error"),
        pytest.param([malformed_grading_row(None)], 1, 100, "ERROR", [], id="null-grading-is-error"),
        pytest.param([completed_row(passed=False)], 1, 7, "ERROR", ["semantic-case"], id="abnormal-exit-outranks-mismatch"),
        pytest.param([completed_row()], 1, 100, "ERROR", [], id="failed-process-cannot-pass"),
        pytest.param([{"success": False, "failureReason": 0, "error": "No output", "response": {"output": ""}, "gradingResult": None}], 1, 100, "ERROR", [], id="empty-provider-output-is-error"),
    ],
)
def test_advisory_outcomes_distinguish_execution_errors_from_semantic_mismatches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]], expected_cases: int, evaluator_exit: int, outcome: str, failure_ids: list[str]) -> None:
    repo, base = selected_repo(tmp_path, expected_cases)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    report = repo / "advisory/report.json"

    result = invoke(repo, base, fake_npx(repo, result_document(rows), evaluator_exit), "--report", str(report))

    assert (result.returncode == 0) == (outcome == "PASS"), result.stderr
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == outcome
    assert record["executed_cases"] == len(rows)
    assert record["expected_cases"] == expected_cases
    assert record["promptfoo_version"] == "0.126.0"
    assert [failure["case_id"] for failure in record["failures"]] == failure_ids
    assert bool(record["errors"]) == (outcome == "ERROR")
    if failure_ids:
        failure = record["failures"][0]
        assert failure["assertion_id"] == "javascript"
        assert failure["expected"] == "JSON.parse(output).ok === true"
        assert failure["actual"] == '{"ok":false}'
    invocation = log.read_text()
    assert "promptfoo@0.126.0" in invocation
    assert "--no-cache" in invocation
    assert "--max-concurrency 2" in invocation


@pytest.mark.parametrize("document", [{"results": None}, {"results": {"results": None}}, {"results": {"results": [None]}}, {"results": {"results": [{"success": True}]}}])
def test_malformed_evaluator_results_are_recorded_as_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: object) -> None:
    repo, base = selected_repo(tmp_path)
    monkeypatch.delenv("NPX_LOG", raising=False)
    report = repo / "advisory/report.json"

    result = invoke(repo, base, fake_npx(repo, document, 0), "--report", str(report))

    assert result.returncode != 0
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "ERROR"
    assert record["errors"]
    assert record["failures"] == []
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("api_key", "untrusted", "cases", "outcome", "invoked"),
    [
        pytest.param("fixture-api-key", False, 1, "PASS", True, id="api-key-is-accepted"),
        pytest.param("", False, 1, "ERROR", False, id="codex-auth-is-not-api-credential"),
        pytest.param("   ", False, 1, "ERROR", False, id="blank-api-key-is-missing"),
        pytest.param("", True, 1, "NOT_RUN", False, id="fork-never-needs-credentials"),
        pytest.param("", False, 0, "NOT_RUN", False, id="empty-corpus-never-needs-credentials"),
    ],
)
def test_api_credentials_and_noop_paths_never_touch_local_codex_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_key: str, untrusted: bool, cases: int, outcome: str, invoked: bool) -> None:
    repo, base = selected_repo(tmp_path, cases)
    local_home = tmp_path / "operator-home"
    auth = local_home / ".codex/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text('{"local_session":"operator-owned"}\n')
    auth.chmod(0o600)
    before = auth.stat()
    monkeypatch.setenv("HOME", str(local_home))
    monkeypatch.setenv("OPENAI_API_KEY", api_key)
    monkeypatch.setenv("CODEX_AUTH_JSON", '{"legacy_session":"must-not-be-used"}')
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    report = repo / "advisory/report.json"
    args = ["--require-credentials", "--report", str(report)]
    if untrusted:
        args.append("--untrusted")

    result = invoke(repo, base, fake_npx(repo, exit_code=0), *args)

    assert (result.returncode == 0) == (outcome != "ERROR"), result.stderr
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == outcome
    evaluator_invoked = log.exists() and any(" eval " in command for command in log.read_text().splitlines())
    assert evaluator_invoked == invoked
    assert auth.read_text() == '{"local_session":"operator-owned"}\n'
    assert auth.stat().st_mtime_ns == before.st_mtime_ns
    assert auth.stat().st_mode == before.st_mode


def test_api_evaluation_does_not_create_codex_auth_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = selected_repo(tmp_path)
    local_home = tmp_path / "operator-home"
    local_home.mkdir()
    monkeypatch.setenv("HOME", str(local_home))
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-api-key")
    monkeypatch.setenv("CODEX_AUTH_JSON", '{"legacy_session":"unused"}')
    monkeypatch.delenv("NPX_LOG", raising=False)

    result = invoke(repo, base, fake_npx(repo, exit_code=0), "--require-credentials")

    assert result.returncode == 0, result.stderr
    assert not (local_home / ".codex").exists()


def test_unselected_run_preserves_auth_without_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = setup_repo(tmp_path, [])
    local_home = tmp_path / "operator-home"
    auth = local_home / ".codex/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text('{"local_session":"keep"}\n')
    monkeypatch.setenv("HOME", str(local_home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CODEX_AUTH_JSON", '{"legacy_session":"unused"}')
    report = repo / "report.json"

    result = invoke(repo, base, repo / "missing-npx", "--require-credentials", "--report", str(report))

    assert result.returncode == 0, result.stderr
    record = json.loads(report.read_text())
    assert record["selected_targets"] == []
    assert record["targets"] == []
    assert "error" not in record
    assert auth.read_text() == '{"local_session":"keep"}\n'


def test_failed_evaluator_cannot_reuse_stale_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = selected_repo(tmp_path)
    monkeypatch.delenv("NPX_LOG", raising=False)
    report = repo / "advisory/report.json"
    report.parent.mkdir()
    old_result = report.parent / "promptfoo-a.json"
    old_result.write_text(json.dumps(result_document([completed_row(passed=False)])))

    result = invoke(repo, base, fake_npx(repo, exit_code=100, emit_output=False), "--report", str(report))

    assert result.returncode != 0
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "ERROR"
    assert record["executed_cases"] == 0
    assert record["failures"] == []
    assert record["errors"]
    assert not old_result.exists()


def test_missing_evaluator_is_reported_without_traceback(tmp_path: Path) -> None:
    repo, base = selected_repo(tmp_path)
    report = repo / "advisory/report.json"

    result = invoke(repo, base, repo / "missing-npx", "--report", str(report))

    assert result.returncode != 0
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "ERROR"
    assert record["executed_cases"] == 0
    assert record["errors"]
    assert "Traceback" not in result.stderr


def test_preparation_failure_does_not_erase_or_skip_other_target_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = setup_repo(tmp_path, [target("broken", ["shared"]), target("healthy", ["shared"])])
    for name in ("broken", "healthy"):
        directory = repo / f"prompt-evals/targets/{name}"
        (directory / "cases").mkdir(parents=True)
        (directory / "cases/case.yaml").write_text("tests: [{vars: {id: semantic-case}}]\n")
    (repo / "prompt-evals/targets/healthy/promptfooconfig.yaml").write_text("description: fixture\n")
    base = commit(repo, "register targets with missing config")
    (repo / "src/prompts.yaml").write_text("shared: changed\n")
    commit(repo, "change shared prompt")
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    report = repo / "advisory/report.json"

    result = invoke(repo, base, fake_npx(repo, exit_code=0), "--report", str(report))

    assert result.returncode != 0
    records = json.loads(report.read_text())["targets"]
    assert [(record["id"], record["outcome"]) for record in records] == [("broken", "ERROR"), ("healthy", "PASS")]
    assert records[0]["errors"]
    assert records[1]["executed_cases"] == 1
    assert log.read_text().count("promptfoo@0.126.0") == 1


@pytest.fixture
def prompt_eval_runner(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("prompt_eval_runner_test", RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_evaluator_timeout_produces_error_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt_eval_runner: ModuleType) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    module = prompt_eval_runner
    original_run = subprocess.run
    evaluator = str(repo / "timeout-npx")
    fake_npx(repo)

    def expire_evaluator(command: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[0] == evaluator:
            if "--version" in command:
                return subprocess.CompletedProcess(command, 0, "0.126.0\n", "")
            assert kwargs["timeout"] == 600
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", expire_evaluator)
    report = repo / "advisory/report.json"

    result = module.run(repo, base, head, evaluator, report, npm=str(repo / "npm"))

    assert result != 0
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "ERROR"
    assert record["errors"]
    assert record["executed_cases"] == 0


def test_identical_success_is_reused_but_latest_failure_blocks_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt_eval_runner: ModuleType) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    evaluator = fake_npx(repo)
    first_path = repo / "first/report.json"
    first_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 100, "run_attempt": 1}

    assert prompt_eval_runner.run(repo, base, head, str(evaluator), first_path, identity=first_identity, history=[], npm=str(repo / "npm")) == 0
    first = json.loads(first_path.read_text())
    first["_github_run_conclusion"] = "success"
    first_commands = log.read_text().splitlines()
    assert first_commands == [
        "npm view promptfoo@latest version --json",
        next(command for command in first_commands if "--yes promptfoo@0.126.0 eval" in command),
    ]
    second_path = repo / "second/report.json"
    second_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 101, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), second_path, identity=second_identity, history=[first], npm=str(repo / "npm")) == 0
    reused = json.loads(second_path.read_text())["targets"][0]
    assert reused["outcome"] == "REUSED"
    assert reused["source"]["run_id"] == 100
    assert reused["source"]["workflow_path"] == ".github/workflows/prompt-regression.yml"
    reuse_commands = log.read_text().splitlines()[len(first_commands) :]
    assert reuse_commands == ["npm view promptfoo@latest version --json"]
    assert not any("promptfoo@" in command and "npm view" not in command for command in reuse_commands)
    assert log.read_text().count(" eval ") == 1

    failed = json.loads(json.dumps(first))
    failed["identity"].update(run_id=102, run_attempt=1)
    failed["targets"][0].update(outcome="ERROR", errors=["interrupted"], source={})
    third_path = repo / "third/report.json"
    third_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 103, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), third_path, identity=third_identity, history=[first, failed], npm=str(repo / "npm")) == 0
    assert json.loads(third_path.read_text())["targets"][0]["outcome"] == "PASS"
    assert log.read_text().count(" eval ") == 2


def _install_github_history(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    reports: list[tuple[dict[str, object], str]],
) -> None:
    runs = []
    archives: dict[tuple[int, int], bytes] = {}
    for report, conclusion in reports:
        identity = report["identity"]
        run_id = report.get("_test_official_run_id", identity["run_id"])
        runs.append(
            {
                "id": run_id,
                "run_attempt": identity["run_attempt"],
                "head_sha": report["head_sha"],
                "status": report.get("_test_status", "completed"),
                "conclusion": conclusion,
                "path": ".github/workflows/prompt-regression.yml",
                "repository": {"full_name": "owner/repo"},
                "pull_requests": [{"number": report.get("_test_pr", 42)}],
                "test_missing_artifact": report.get("_test_missing_artifact", False),
                "test_corrupt_artifact": report.get("_test_corrupt_artifact", False),
                "test_attempt_only": report.get("_test_attempt_only", False),
            }
        )
        archive_key = (run_id, identity["run_attempt"])
        if report.get("_test_corrupt_artifact"):
            archives[archive_key] = b"not a zip archive"
        else:
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, "w") as archive:
                archive.writestr("report.json", json.dumps(report))
            archives[archive_key] = payload.getvalue()

    def github_json(url: str, token: str) -> object:
        assert token == "token"
        if url.endswith("/pulls/42"):
            return {"head": {"repo": {"full_name": "owner/repo"}}}
        if "/actions/workflows/" in url:
            return {"workflow_runs": [run for run in runs if not run.get("test_attempt_only")]}
        if "/attempts/" in url:
            run_id = int(url.split("/actions/runs/")[1].split("/")[0])
            attempt = int(url.rsplit("/", 1)[1])
            found = next((run for run in runs if run["id"] == run_id and run["run_attempt"] == attempt), None)
            if found is None:
                raise OSError("attempt is unavailable")
            return found
        run_id = int(url.split("/actions/runs/")[1].split("/")[0])
        available = [run for run in runs if run["id"] == run_id and not run["test_missing_artifact"]]
        return {
            "artifacts": [
                {
                    "name": f"prompt-regression-report-{run['run_attempt']}",
                    "expired": False,
                    "archive_download_url": f"https://artifacts/{run_id}-{run['run_attempt']}",
                }
                for run in available
            ]
        }

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setattr(module, "_github_json", github_json)
    monkeypatch.setattr(
        module.urllib.request,
        "urlopen",
        lambda request, timeout=30: Response(archives[tuple(int(part) for part in request.full_url.rsplit("/", 1)[1].split("-"))]),
    )


@pytest.mark.parametrize("counterexample", ["newer-identity-mismatch", "failed-run", "missing-original"])
def test_github_history_counterexamples_force_fresh_evaluation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
    counterexample: str,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    first_path = repo / "first/report.json"
    first_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 100, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), first_path, identity=first_identity, history=[], npm=str(repo / "npm")) == 0
    original = json.loads(first_path.read_text())
    histories: list[tuple[dict[str, object], str]]
    if counterexample == "newer-identity-mismatch":
        newer = json.loads(json.dumps(original))
        newer["identity"].update(run_id=999)
        newer["_test_official_run_id"] = 101
        histories = [(newer, "success"), (original, "success")]
        _install_github_history(monkeypatch, prompt_eval_runner, histories)
    elif counterexample == "failed-run":
        histories = [(original, "failure")]
        _install_github_history(monkeypatch, prompt_eval_runner, histories)
    else:
        reused = json.loads(json.dumps(original))
        reused["identity"].update(run_id=101)
        reused["targets"][0]["outcome"] = "REUSED"
        histories = [(reused, "success")]
        _install_github_history(monkeypatch, prompt_eval_runner, histories)

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 200, "run_attempt": 1}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    assert json.loads(final_path.read_text())["targets"][0]["outcome"] == "PASS"
    assert log.read_text().count(" eval ") == 2


@pytest.mark.parametrize(
    ("same_pr", "expected_outcome", "expected_evals"),
    [(True, "PASS", 2), (False, "REUSED", 1)],
)
def test_nonterminal_history_blocks_only_the_associated_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
    same_pr: bool,
    expected_outcome: str,
    expected_evals: int,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    first_path = repo / "first/report.json"
    first_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 100, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), first_path, identity=first_identity, history=[], npm=str(repo / "npm")) == 0
    original = json.loads(first_path.read_text())
    pending = json.loads(json.dumps(original))
    pending["identity"].update(run_id=101)
    pending.update(_test_status="in_progress", _test_pr=42 if same_pr else 99)
    _install_github_history(monkeypatch, prompt_eval_runner, [(pending, ""), (original, "success")])

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 200, "run_attempt": 1}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    assert json.loads(final_path.read_text())["targets"][0]["outcome"] == expected_outcome
    assert log.read_text().count(" eval ") == expected_evals


def test_previous_attempt_of_current_run_is_not_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    report_path = repo / "prior/report.json"
    prior_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 200, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), report_path, identity=prior_identity, history=[], npm=str(repo / "npm")) == 0
    prior = json.loads(report_path.read_text())
    _install_github_history(monkeypatch, prompt_eval_runner, [(prior, "failure")])

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 200, "run_attempt": 2}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    assert json.loads(final_path.read_text())["targets"][0]["outcome"] == "PASS"
    assert log.read_text().count(" eval ") == 2


@pytest.mark.parametrize(
    ("previous_conclusion", "expected_outcome", "expected_evals"),
    [("failure", "PASS", 3), ("success", "REUSED", 2)],
)
def test_native_current_attempt_list_authenticates_previous_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
    previous_conclusion: str,
    expected_outcome: str,
    expected_evals: int,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    old_path = repo / "old/report.json"
    old_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 101, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), old_path, identity=old_identity, history=[], npm=str(repo / "npm")) == 0
    old = json.loads(old_path.read_text())
    previous_path = repo / "previous/report.json"
    previous_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 102, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), previous_path, identity=previous_identity, history=[], npm=str(repo / "npm")) == 0
    previous = json.loads(previous_path.read_text())
    previous["_test_attempt_only"] = True
    current_metadata = json.loads(json.dumps(previous))
    current_metadata["identity"].update(run_attempt=2)
    current_metadata.update(_test_status="in_progress", targets=[])
    _install_github_history(
        monkeypatch,
        prompt_eval_runner,
        [(current_metadata, ""), (previous, previous_conclusion), (old, "success")],
    )

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 102, "run_attempt": 2}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    final = json.loads(final_path.read_text())["targets"][0]
    assert final["outcome"] == expected_outcome
    if expected_outcome == "REUSED":
        assert (final["source"]["run_id"], final["source"]["run_attempt"]) == (102, 1)
    assert log.read_text().count(" eval ") == expected_evals


def test_historical_reuse_loads_its_original_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    original_path = repo / "original/report.json"
    original_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 100, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), original_path, identity=original_identity, history=[], npm=str(repo / "npm")) == 0
    original = json.loads(original_path.read_text())
    original["_github_run_conclusion"] = "success"
    original["_test_attempt_only"] = True
    reused_path = repo / "reused/report.json"
    reused_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 100, "run_attempt": 2}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), reused_path, identity=reused_identity, history=[original], npm=str(repo / "npm")) == 0
    reused = json.loads(reused_path.read_text())
    assert reused["targets"][0]["outcome"] == "REUSED"
    _install_github_history(monkeypatch, prompt_eval_runner, [(reused, "success"), (original, "success")])

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 101, "run_attempt": 1}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    final = json.loads(final_path.read_text())["targets"][0]
    assert final["outcome"] == "REUSED"
    assert (final["source"]["run_id"], final["source"]["run_attempt"]) == (100, 1)
    assert log.read_text().count(" eval ") == 1


def test_newer_pipeline_failure_without_target_records_blocks_older_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    first_path = repo / "first/report.json"
    first_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 101, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), first_path, identity=first_identity, history=[], npm=str(repo / "npm")) == 0
    original = json.loads(first_path.read_text())
    failed = json.loads(json.dumps(original))
    failed["identity"].update(run_id=102)
    failed.update(error="revision validation failed", selected_targets=[], targets=[])
    _install_github_history(monkeypatch, prompt_eval_runner, [(failed, "failure"), (original, "success")])

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 103, "run_attempt": 1}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    assert json.loads(final_path.read_text())["targets"][0]["outcome"] == "PASS"
    assert log.read_text().count(" eval ") == 2


@pytest.mark.parametrize(
    ("missing_is_newer", "expected_outcome", "expected_evals"),
    [(True, "PASS", 2), (False, "REUSED", 1)],
)
def test_missing_artifact_blocks_only_newer_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
    missing_is_newer: bool,
    expected_outcome: str,
    expected_evals: int,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    success_run = 101 if missing_is_newer else 102
    first_path = repo / "first/report.json"
    first_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": success_run, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), first_path, identity=first_identity, history=[], npm=str(repo / "npm")) == 0
    success = json.loads(first_path.read_text())
    missing = json.loads(json.dumps(success))
    missing["identity"].update(run_id=102 if missing_is_newer else 101)
    missing["_test_missing_artifact"] = True
    _install_github_history(monkeypatch, prompt_eval_runner, [(missing, "cancelled"), (success, "success")])

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 103, "run_attempt": 1}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    assert json.loads(final_path.read_text())["targets"][0]["outcome"] == expected_outcome
    assert log.read_text().count(" eval ") == expected_evals


@pytest.mark.parametrize(
    ("intermediate_conclusion", "expected_outcome", "expected_evals"),
    [("failure", "PASS", 2), ("success", "REUSED", 1)],
)
def test_intermediate_reuse_requires_successful_source_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
    intermediate_conclusion: str,
    expected_outcome: str,
    expected_evals: int,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    original_path = repo / "original/report.json"
    original_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 100, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), original_path, identity=original_identity, history=[], npm=str(repo / "npm")) == 0
    original = json.loads(original_path.read_text())
    original["_github_run_conclusion"] = "success"
    intermediate_path = repo / "intermediate/report.json"
    intermediate_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 101, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), intermediate_path, identity=intermediate_identity, history=[original], npm=str(repo / "npm")) == 0
    intermediate = json.loads(intermediate_path.read_text())
    _install_github_history(monkeypatch, prompt_eval_runner, [(intermediate, intermediate_conclusion), (original, "success")])

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 102, "run_attempt": 1}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    assert json.loads(final_path.read_text())["targets"][0]["outcome"] == expected_outcome
    assert log.read_text().count(" eval ") == expected_evals


@pytest.mark.parametrize(
    ("corrupt_is_newer", "expected_outcome", "expected_evals"),
    [(True, "PASS", 2), (False, "REUSED", 1)],
)
def test_unreadable_artifact_blocks_only_newer_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
    corrupt_is_newer: bool,
    expected_outcome: str,
    expected_evals: int,
) -> None:
    repo, base = selected_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    evaluator = fake_npx(repo)
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    success_run = 101 if corrupt_is_newer else 102
    first_path = repo / "first/report.json"
    first_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": success_run, "run_attempt": 1}
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), first_path, identity=first_identity, history=[], npm=str(repo / "npm")) == 0
    success = json.loads(first_path.read_text())
    corrupt = json.loads(json.dumps(success))
    corrupt["identity"].update(run_id=102 if corrupt_is_newer else 101)
    corrupt["_test_corrupt_artifact"] = True
    _install_github_history(monkeypatch, prompt_eval_runner, [(corrupt, "failure"), (success, "success")])

    current = {"repository": "owner/repo", "pr_number": 42, "run_id": 103, "run_attempt": 1}
    final_path = repo / "final/report.json"
    assert prompt_eval_runner.run(repo, base, head, str(evaluator), final_path, identity=current, npm=str(repo / "npm")) == 0
    assert json.loads(final_path.read_text())["targets"][0]["outcome"] == expected_outcome
    assert log.read_text().count(" eval ") == expected_evals


def test_external_production_prompt_change_invalidates_real_renderer_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_eval_runner: ModuleType,
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    source_target = REPOSITORY_ROOT / "prompt-evals/targets/task-scoped-test-execution"
    target_root = tmp_path / "prompt-evals/targets/task-scoped-test-execution"
    shutil.copytree(source_target, target_root)
    (tmp_path / "prompt-evals/registry.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": [
                    {
                        "id": "task-scoped-test-execution",
                        "prompt_dependencies": [{"path": "src/auto_coder/prompts.yaml", "keys": ["policies.task_scoped_test_execution"]}],
                        "config": "prompt-evals/targets/task-scoped-test-execution/promptfooconfig.yaml",
                        "cases": ["prompt-evals/targets/task-scoped-test-execution/cases/*.yaml"],
                    }
                ],
            }
        )
    )
    production_prompts = tmp_path / "src/auto_coder/prompts.yaml"
    production_prompts.parent.mkdir(parents=True)
    shutil.copy(REPOSITORY_ROOT / "src/auto_coder/prompts.yaml", production_prompts)
    base = commit(tmp_path, "real renderer base")
    prompts = yaml.safe_load(production_prompts.read_text())
    prompts["policies"]["task_scoped_test_execution"] += "\nFirst rendered revision."
    production_prompts.write_text(yaml.safe_dump(prompts, sort_keys=False))
    first_head = commit(tmp_path, "first production prompt")
    rows = [completed_row(f"case-{index}") for index in range(3)]
    evaluator = fake_npx(tmp_path, result_document(rows))
    log = tmp_path / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    first_path = tmp_path / "first/report.json"
    first_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 100, "run_attempt": 1}
    assert prompt_eval_runner.run(tmp_path, base, first_head, str(evaluator), first_path, identity=first_identity, history=[], npm=str(tmp_path / "npm")) == 0
    first = json.loads(first_path.read_text())
    first["_github_run_conclusion"] = "success"

    prompts["policies"]["task_scoped_test_execution"] += "\nSecond rendered revision."
    production_prompts.write_text(yaml.safe_dump(prompts, sort_keys=False))
    second_head = commit(tmp_path, "second production prompt")
    second_path = tmp_path / "second/report.json"
    second_identity = {"repository": "owner/repo", "pr_number": 42, "run_id": 101, "run_attempt": 1}
    assert prompt_eval_runner.run(tmp_path, base, second_head, str(evaluator), second_path, identity=second_identity, history=[first], npm=str(tmp_path / "npm")) == 0
    assert json.loads(second_path.read_text())["targets"][0]["outcome"] == "PASS"
    assert log.read_text().count(" eval ") == 2


def test_missing_executed_version_cannot_claim_semantic_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = selected_repo(tmp_path)
    monkeypatch.delenv("NPX_LOG", raising=False)
    document = {"results": {"results": [completed_row()]}}
    report = repo / "advisory/report.json"

    result = invoke(repo, base, fake_npx(repo, document, 0), "--report", str(report))

    assert result.returncode != 0
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "ERROR"
    assert record["promptfoo_version"] == ""
    assert "Promptfoo version" in record["reason"]


def test_registered_corpora_count_every_executable_case(prompt_eval_runner: ModuleType) -> None:
    registry = json.loads((REPOSITORY_ROOT / "prompt-evals/registry.json").read_text())
    counts = {}
    for registered in registry["targets"]:
        files = sorted({path for pattern in registered["cases"] for path in glob.glob(str(REPOSITORY_ROOT / pattern), recursive=True)})
        counts[registered["id"]] = prompt_eval_runner._case_count(files)

    assert counts == {
        "task-scoped-test-execution": 3,
        "chatgpt-review-adjudication": 6,
        "individual-objective-scope": 2,
        "decomposition-objective-scope": 5,
        "short-objective-contract": 5,
        "parent-child-contract-boundary": 5,
        "test-oracle-gap-completion": 4,
        "incremental-pr-rereview": 4,
        "specification-candidate": 10,
        "specification-product-verification": 3,
    }


def test_top_level_yaml_case_list_is_executed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = selected_repo(tmp_path)
    cases = repo / "prompt-evals/targets/a/cases/case.yaml"
    cases.write_text("- vars: {id: semantic-case}\n")
    commit(repo, "use supported top-level case list")
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    report = repo / "advisory/report.json"

    result = invoke(repo, base, fake_npx(repo, exit_code=0), "--report", str(report))

    assert result.returncode == 0, result.stderr
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "PASS"
    assert record["expected_cases"] == 1
    assert record["executed_cases"] == 1
    assert log.read_text().count("promptfoo@0.126.0") == 1


@pytest.mark.parametrize("corpus", ["description: no test list\n", "tests: invalid\n", "null\n"])
def test_unrecognized_corpus_shape_is_error_not_empty_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corpus: str) -> None:
    repo, base = selected_repo(tmp_path)
    (repo / "prompt-evals/targets/a/cases/case.yaml").write_text(corpus)
    commit(repo, "malformed selected corpus")
    log = repo / "npx.log"
    monkeypatch.setenv("NPX_LOG", str(log))
    report = repo / "advisory/report.json"

    result = invoke(repo, base, fake_npx(repo, exit_code=0), "--report", str(report))

    assert result.returncode != 0
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "ERROR"
    assert record["errors"]
    assert not log.exists()


def test_invalid_utf8_evaluator_artifact_retains_error_report(tmp_path: Path) -> None:
    repo, base = selected_repo(tmp_path)
    evaluator = repo / "invalid-utf8-npx"
    evaluator.write_text("#!/usr/bin/env python\n" "import sys\n" "from pathlib import Path\n" "Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(bytes([255, 254]))\n")
    evaluator.chmod(0o755)
    report = repo / "advisory/report.json"

    result = invoke(repo, base, evaluator, "--report", str(report))

    assert result.returncode != 0
    record = json.loads(report.read_text())["targets"][0]
    assert record["outcome"] == "ERROR"
    assert record["errors"]
    assert record["executed_cases"] == 0
    assert record["failures"] == []
    assert "Traceback" not in result.stderr
