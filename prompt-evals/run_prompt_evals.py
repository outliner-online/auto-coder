#!/usr/bin/env python3
"""Select affected Promptfoo targets and produce an advisory execution record."""

from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import os
import subprocess
import sys
import hashlib
import io
import runpy
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

PROMPTFOO_PACKAGE = "promptfoo@latest"
EVALUATOR_TIMEOUT_SECONDS = 600
PROMPTFOO_FAILURE_EXIT_CODE = 100
INFRASTRUCTURE_PATHS = {
    ".github/workflows/prompt-regression.yml",
    ".github/workflows/prompt-regression-report.yml",
    "prompt-evals/registry.json",
    "prompt-evals/run_prompt_evals.py",
    "prompt-evals/report_prompt_evals.py",
}


class SelectionError(RuntimeError):
    """Raised when affected targets cannot be determined safely."""


@dataclass
class TargetRecord:
    id: str
    outcome: str = "NOT_RUN"
    reason: str = "not reached"
    expected_cases: int = 0
    executed_cases: int = 0
    failures: list[dict[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    promptfoo_version: str = ""
    input_fingerprint: str = ""
    source: dict[str, object] = field(default_factory=dict)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True)
    if result.returncode:
        raise SelectionError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def resolve_revision(repo: Path, revision: str, label: str) -> str:
    if not revision:
        raise SelectionError(f"{label} revision is empty")
    sha = _git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}")
    if len(sha) != 40:
        raise SelectionError(f"{label} revision did not resolve to a full commit SHA")
    return sha


def _value_at(document: object, dotted_key: str) -> object:
    if isinstance(document, dict) and dotted_key in document:
        return document[dotted_key]
    value = document
    for part in dotted_key.split("."):
        if not isinstance(value, dict) or part not in value:
            return {"__prompt_eval_missing__": True}
        value = value[part]
    return value


def _glob_matches(path: str, pattern: str) -> bool:
    path_parts, pattern_parts = Path(path).parts, Path(pattern).parts

    def match(path_index: int, pattern_index: int) -> bool:
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        if pattern_parts[pattern_index] == "**":
            return match(path_index, pattern_index + 1) or (path_index < len(path_parts) and not path_parts[path_index].startswith(".") and match(path_index + 1, pattern_index))
        part = pattern_parts[pattern_index]
        return path_index < len(path_parts) and (not path_parts[path_index].startswith(".") or part.startswith(".")) and fnmatch.fnmatchcase(path_parts[path_index], part) and match(path_index + 1, pattern_index + 1)

    return match(0, 0)


def _revision_yaml(repo: Path, revision: str, path: str) -> object:
    result = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=repo, text=True, capture_output=True)
    if result.returncode:
        return {"__prompt_eval_file_missing__": True}
    try:
        return yaml.safe_load(result.stdout)
    except yaml.YAMLError as exc:
        raise SelectionError(f"cannot parse {path} at {revision}: {exc}") from exc


def load_registry(repo: Path) -> list[dict[str, object]]:
    try:
        registry = json.loads((repo / "prompt-evals/registry.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SelectionError(f"cannot load target registry: {exc}") from exc
    if registry.get("schema_version") != 1 or not isinstance(registry.get("targets"), list):
        raise SelectionError("registry must contain schema_version 1 and a targets list")
    targets = registry["targets"]
    ids: set[str] = set()
    for target in targets:
        if not isinstance(target, dict) or not isinstance(target.get("id"), str) or target["id"] in ids:
            raise SelectionError("every target must have a unique string id")
        ids.add(target["id"])
        if not isinstance(target.get("config"), str) or not isinstance(target.get("cases"), list) or not all(isinstance(pattern, str) and pattern for pattern in target["cases"]) or not isinstance(target.get("prompt_dependencies"), list):
            raise SelectionError(f"target {target['id']} has an invalid registration")
        for dependency in target["prompt_dependencies"]:
            if not isinstance(dependency, dict) or not isinstance(dependency.get("path"), str):
                raise SelectionError(f"target {target['id']} has an invalid prompt dependency")
            keys = dependency.get("keys", [])
            if not isinstance(keys, list) or not all(isinstance(key, str) and key for key in keys):
                raise SelectionError(f"target {target['id']} has invalid dependency keys")
    return targets


def select_targets(repo: Path, base: str, head: str, changed: set[str], targets: list[dict[str, object]]) -> list[dict[str, object]]:
    if changed & INFRASTRUCTURE_PATHS:
        return targets
    selected = []
    for target in targets:
        patterns = [str(item) for item in target["cases"]]
        affected = str(target["config"]) in changed or any(any(_glob_matches(path, pattern) for pattern in patterns) for path in changed)
        for dependency in target["prompt_dependencies"]:
            path = str(dependency["path"])
            if path not in changed:
                continue
            keys = dependency.get("keys", [])
            if not keys or any(_value_at(_revision_yaml(repo, base, path), key) != _value_at(_revision_yaml(repo, head, path), key) for key in keys):
                affected = True
        if affected:
            selected.append(target)
    return selected


def _case_count(files: list[str]) -> int:
    count = 0
    for filename in files:
        try:
            value = yaml.safe_load(Path(filename).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise SelectionError(f"cannot parse corpus {filename}: {exc}") from exc
        tests = value if isinstance(value, list) else value.get("tests") if isinstance(value, dict) else None
        if not isinstance(tests, list) or not all(isinstance(case, dict) for case in tests):
            raise SelectionError(f"corpus {filename} must be a case list or contain a tests list")
        count += len(tests)
    return count


@dataclass
class ParsedResults:
    executed_cases: int = 0
    failures: list[dict[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    promptfoo_version: str = ""


def _assertion_results(grading: dict[str, object]) -> list[dict[str, object]]:
    """Flatten assertion groups while rejecting incomplete grading evidence."""
    components = grading.get("componentResults")
    if not isinstance(components, list) or not components:
        raise SelectionError("assertion component results are missing")
    results = []
    for component in components:
        if not isinstance(component, dict) or not isinstance(component.get("pass"), bool):
            raise SelectionError("an assertion component result is malformed")
        if component.get("componentResults"):
            results.extend(_assertion_results(component))
        else:
            assertion = component.get("assertion")
            if not isinstance(assertion, dict) or not isinstance(assertion.get("type"), str):
                raise SelectionError("an assertion component has no assertion identity")
            results.append(component)
    return results


def _parse_results(path: Path, expected: int) -> ParsedResults:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SelectionError(f"result parsing failed: {exc}") from exc
    summary = document.get("results") if isinstance(document, dict) else None
    rows = summary.get("results") if isinstance(summary, dict) else None
    if not isinstance(rows, list):
        raise SelectionError("result parsing failed: results.results is missing")
    parsed = ParsedResults(executed_cases=len(rows))
    metadata = document.get("metadata")
    version = metadata.get("promptfooVersion") if isinstance(metadata, dict) else None
    if isinstance(version, str) and version.strip():
        parsed.promptfoo_version = version
    else:
        parsed.errors.append("result metadata is missing the executed Promptfoo version")
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("success"), bool):
            parsed.errors.append(f"result parsing failed at case {index + 1}")
            continue
        case = row.get("testCase")
        variables = case.get("vars") if isinstance(case, dict) else None
        case_id = str(variables.get("id", index + 1)) if isinstance(variables, dict) else str(index + 1)
        response = row.get("response")
        failure_reason = row.get("failureReason")
        # Promptfoo also puts ordinary assertion failures in row.error.
        if failure_reason == 2 or (isinstance(response, dict) and response.get("error")):
            error = response.get("error") if isinstance(response, dict) else None
            parsed.errors.append(f"case {case_id}: {error or row.get('error') or 'provider or evaluator error'}")
            continue
        if type(failure_reason) is not int or failure_reason not in (0, 1):
            parsed.errors.append(f"case {case_id}: missing or invalid evaluator failure reason")
            continue
        if not isinstance(response, dict) or response.get("output") in (None, ""):
            parsed.errors.append(f"case {case_id}: provider produced no output")
            continue
        raw = response.get("raw")
        if not isinstance(raw, dict) or raw.get("status") != "completed":
            status = raw.get("status") if isinstance(raw, dict) else None
            detail = raw.get("incomplete_details") if isinstance(raw, dict) else None
            parsed.errors.append(f"case {case_id}: Responses API output is not completed (status={status}, details={detail})")
        grading = row.get("gradingResult")
        if not isinstance(grading, dict) or not isinstance(grading.get("pass"), bool):
            parsed.errors.append(f"case {case_id}: completed assertion grading is missing")
            continue
        try:
            components = _assertion_results(grading)
        except SelectionError as exc:
            parsed.errors.append(f"case {case_id}: {exc}")
            continue
        failed_components = [component for component in components if not component["pass"]]
        if row["success"] != grading["pass"] or row["success"] != (failure_reason == 0) or grading["pass"] != (not failed_components):
            parsed.errors.append(f"case {case_id}: inconsistent evaluator and assertion outcomes")
        for component in failed_components:
            reason = str(component.get("reason", ""))
            # The JavaScript assertion handler reports thrown exceptions as ASSERT.
            if reason.startswith("Custom function threw error:"):
                parsed.errors.append(f"case {case_id}: assertion execution error: {reason}")
                continue
            assertion = component["assertion"]
            parsed.failures.append(
                {
                    "case_id": case_id,
                    "assertion_id": assertion["type"],
                    "expected": assertion.get("value"),
                    "actual": response.get("output"),
                }
            )
    if len(rows) != expected:
        parsed.errors.append(f"partial evaluation: executed {len(rows)} of {expected} cases")
    if not rows and expected == 0:
        parsed.errors.append("evaluation produced no executable cases")
    return parsed


def write_report(path: Path, report: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _resolved_promptfoo_version(npm: str, repo: Path) -> str:
    """Resolve latest from package metadata without launching Promptfoo."""
    result = subprocess.run(
        [npm, "view", PROMPTFOO_PACKAGE, "version", "--json"],
        cwd=repo,
        text=True,
        capture_output=True,
        timeout=60,
    )
    if result.returncode or not result.stdout.strip():
        raise SelectionError(result.stderr.strip() or "could not resolve the latest Promptfoo version")
    try:
        version = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SelectionError("npm returned invalid Promptfoo package metadata") from exc
    if not isinstance(version, str) or not version.strip():
        raise SelectionError("npm returned no Promptfoo package version")
    return version.strip().lstrip("v")


def _target_fingerprint(repo: Path, target: dict[str, object], files: list[str], version: str) -> str:
    """Hash the complete target inputs, including renderer/assertion helper code.

    Promptfoo loads file:// helpers relative to the target config.  Hashing every
    regular file in that directory deliberately includes those executable inputs,
    while the normalized config and corpus include provider settings, assertions,
    expanded variables, and prompt-rendering inputs.
    """
    config = (repo / str(target["config"])).resolve()
    root = config.parent
    inputs: list[dict[str, object]] = [{"promptfoo_version": version}]
    paths = {config, *(Path(item).resolve() for item in files)}
    paths.update(path for path in root.rglob("*") if path.is_file() and "__pycache__" not in path.parts)
    for path in sorted(paths):
        try:
            relative = path.relative_to(repo).as_posix()
            content = path.read_bytes()
        except (OSError, ValueError) as exc:
            raise SelectionError(f"cannot fingerprint target input {path}: {exc}") from exc
        inputs.append({"path": relative, "sha256": hashlib.sha256(content).hexdigest()})
    renderer_path = root / "prompt.py"
    if renderer_path.is_file():
        try:
            renderer = runpy.run_path(str(renderer_path)).get("render")
            rendered = []
            for filename in files:
                document = yaml.safe_load(Path(filename).read_text(encoding="utf-8"))
                cases = document if isinstance(document, list) else document.get("tests", [])
                for case in cases:
                    if not isinstance(case, dict) or not callable(renderer):
                        raise SelectionError(f"cannot render fingerprint case from {filename}")
                    # This is the same public callback shape Promptfoo sends to file:// renderers.
                    rendered.append({"vars": case.get("vars", {}), "prompt": renderer({"vars": case.get("vars", {})}), "assert": case.get("assert", [])})
            inputs.append({"rendered_cases": rendered})
        except (OSError, UnicodeError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
            raise SelectionError(f"cannot render effective prompts for {target['id']}: {exc}") from exc
    payload = json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _verified_reuse(record: TargetRecord, history: list[dict[str, object]], identity: dict[str, object]) -> dict[str, object] | None:
    """Return the newest authoritative matching PASS, never an older fallback."""
    repository, pr_number = identity.get("repository"), identity.get("pr_number")
    if not repository or not isinstance(pr_number, int) or pr_number <= 0:
        return None
    candidate = None
    ordered_history = sorted(
        history,
        key=lambda item: (
            int(item.get("identity", {}).get("run_id", 0)) if isinstance(item, dict) and isinstance(item.get("identity"), dict) else 0,
            int(item.get("identity", {}).get("run_attempt", 0)) if isinstance(item, dict) and isinstance(item.get("identity"), dict) else 0,
        ),
        reverse=True,
    )
    for report in ordered_history:
        supplied = report.get("identity") if isinstance(report, dict) else None
        targets = report.get("targets") if isinstance(report, dict) else None
        if not isinstance(report, dict) or not isinstance(supplied, dict):
            continue
        if report.get("_history_blocks_unknown_targets"):
            return None
        if supplied.get("repository") != repository or supplied.get("pr_number") != pr_number or not isinstance(targets, list):
            continue
        matching = next((item for item in targets if isinstance(item, dict) and item.get("id") == record.id), None)
        if matching is not None:
            candidate = (report, supplied, matching)
            break
        selected = report.get("selected_targets")
        positively_excluded = isinstance(selected, list) and record.id not in selected and not report.get("error")
        selected_but_missing = isinstance(selected, list) and record.id in selected
        if not positively_excluded and (report.get("error") or report.get("_github_run_conclusion") != "success" or selected_but_missing):
            return None
    if candidate is None:
        return None
    report, supplied, matching = candidate
    source = matching.get("source")
    original_report = (
        next(
            (item for item in ordered_history if isinstance(item, dict) and isinstance(item.get("identity"), dict) and item["identity"].get("run_id") == source.get("run_id") and item["identity"].get("run_attempt") == source.get("run_attempt") and item.get("head_sha") == source.get("head_sha")),
            None,
        )
        if isinstance(source, dict)
        else None
    )
    original_target = (
        next(
            (item for item in original_report.get("targets", []) if isinstance(item, dict) and item.get("id") == record.id),
            None,
        )
        if isinstance(original_report, dict)
        else None
    )
    original_source = original_target.get("source") if isinstance(original_target, dict) else None
    if (
        matching.get("outcome") not in ("PASS", "REUSED")
        or report.get("_github_run_conclusion") != "success"
        or matching.get("input_fingerprint") != record.input_fingerprint
        or not isinstance(source, dict)
        or not all(source.get(key) for key in ("run_id", "run_attempt", "head_sha"))
        or source.get("repository") != repository
        or source.get("pr_number") != pr_number
        or source.get("workflow_path") != ".github/workflows/prompt-regression.yml"
        or matching.get("expected_cases") != matching.get("executed_cases")
        or matching.get("failures")
        or matching.get("errors")
        or not isinstance(original_target, dict)
        or original_report.get("_github_run_conclusion") != "success"
        or original_target.get("outcome") != "PASS"
        or original_target.get("input_fingerprint") != record.input_fingerprint
        or original_target.get("expected_cases") != original_target.get("executed_cases")
        or original_target.get("failures")
        or original_target.get("errors")
        or not isinstance(original_source, dict)
        or original_source.get("repository") != repository
        or original_source.get("pr_number") != pr_number
        or original_source.get("run_id") != original_report["identity"].get("run_id")
        or original_source.get("run_attempt") != original_report["identity"].get("run_attempt")
        or original_source.get("head_sha") != original_report.get("head_sha")
        or original_source.get("workflow_path") != ".github/workflows/prompt-regression.yml"
    ):
        return None
    return dict(source)


def _github_json(url: str, token: str) -> object:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def load_github_history(identity: dict[str, object]) -> list[dict[str, object]]:
    """Download and authenticate earlier artifacts for this repository PR."""
    repository, pr_number = identity.get("repository"), identity.get("pr_number")
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    current_run = int(identity.get("run_id", 0))
    current_attempt = int(identity.get("run_attempt", 0))
    if not token or not repository or not pr_number or not current_run:
        return []
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    try:
        pr = _github_json(f"{api}/repos/{repository}/pulls/{pr_number}", token)
        if not isinstance(pr, dict) or pr.get("head", {}).get("repo", {}).get("full_name") != repository:
            return []
        runs = _github_json(f"{api}/repos/{repository}/actions/workflows/prompt-regression.yml/runs?event=pull_request&per_page=100", token)
        histories = []
        workflow_runs = runs.get("workflow_runs", []) if isinstance(runs, dict) else []
        if current_attempt > 1:
            previous_attempt = current_attempt - 1
            try:
                previous = _github_json(f"{api}/repos/{repository}/actions/runs/{current_run}/attempts/{previous_attempt}", token)
                if not isinstance(previous, dict) or int(previous.get("id", 0)) != current_run or int(previous.get("run_attempt", 0)) != previous_attempt:
                    raise SelectionError("previous workflow attempt identity is unverifiable")
                workflow_runs.append(previous)
            except (SelectionError, OSError, urllib.error.URLError, json.JSONDecodeError, KeyError):
                workflow_runs.append(
                    {
                        "id": current_run,
                        "run_attempt": previous_attempt,
                        "status": "unverifiable",
                        "path": ".github/workflows/prompt-regression.yml",
                        "repository": {"full_name": repository},
                        "pull_requests": [{"number": pr_number}],
                    }
                )
        pending_runs = sorted(workflow_runs, key=lambda item: (int(item.get("id", 0)), int(item.get("run_attempt", 0))), reverse=True)
        known_attempts = {(int(item.get("id", 0)), int(item.get("run_attempt", 0))) for item in pending_runs}
        while pending_runs:
            run = pending_runs.pop(0)
            pulls = run.get("pull_requests")
            if run.get("path") != ".github/workflows/prompt-regression.yml" or run.get("repository", {}).get("full_name") != repository or not isinstance(pulls, list) or len(pulls) != 1 or pulls[0].get("number") != pr_number:
                continue
            run_id = int(run.get("id", 0))
            run_attempt = int(run.get("run_attempt", 0))
            if run_id == current_run and run_attempt == current_attempt:
                continue
            if run.get("status") != "completed":
                # Applicability cannot be authenticated until the associated
                # run finishes and publishes its report.  Never fall back.
                histories.append(
                    {
                        "identity": {"repository": repository, "pr_number": pr_number, "run_id": run_id, "run_attempt": run_attempt},
                        "_history_blocks_unknown_targets": True,
                    }
                )
                continue
            try:
                artifacts = _github_json(f"{api}/repos/{repository}/actions/runs/{run['id']}/artifacts?per_page=100", token)
                name = f"prompt-regression-report-{run.get('run_attempt')}"
                artifact = next((a for a in artifacts.get("artifacts", []) if a.get("name") == name and not a.get("expired")), None) if isinstance(artifacts, dict) else None
                if artifact is None:
                    raise SelectionError("authenticated report artifact is unavailable")
                request = urllib.request.Request(artifact["archive_download_url"], headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(request, timeout=30) as response, zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                    report = json.loads(archive.read("report.json"))
                supplied = report.get("identity", {})
                if report.get("head_sha") != run.get("head_sha") or supplied.get("repository") != repository or supplied.get("pr_number") != pr_number or supplied.get("run_id") != run.get("id") or supplied.get("run_attempt") != run.get("run_attempt"):
                    raise SelectionError("authenticated report identity does not match its source run")
            except (SelectionError, OSError, urllib.error.URLError, json.JSONDecodeError, KeyError, zipfile.BadZipFile):
                histories.append(
                    {
                        "identity": {"repository": repository, "pr_number": pr_number, "run_id": run_id, "run_attempt": run_attempt},
                        "_history_blocks_unknown_targets": True,
                    }
                )
                continue
            supplied["head_sha"] = run.get("head_sha")
            report["_github_run_conclusion"] = run.get("conclusion")
            histories.append(report)
            for target in report.get("targets", []):
                source = target.get("source") if isinstance(target, dict) else None
                if not isinstance(source, dict):
                    continue
                source_key = (int(source.get("run_id", 0)), int(source.get("run_attempt", 0)))
                if not all(source_key) or source_key in known_attempts:
                    continue
                known_attempts.add(source_key)
                try:
                    referenced = _github_json(f"{api}/repos/{repository}/actions/runs/{source_key[0]}/attempts/{source_key[1]}", token)
                    if not isinstance(referenced, dict) or int(referenced.get("id", 0)) != source_key[0] or int(referenced.get("run_attempt", 0)) != source_key[1]:
                        raise SelectionError("referenced workflow attempt identity is unverifiable")
                    pending_runs.append(referenced)
                except (SelectionError, OSError, urllib.error.URLError, json.JSONDecodeError, KeyError):
                    pending_runs.append(
                        {
                            "id": source_key[0],
                            "run_attempt": source_key[1],
                            "status": "unverifiable",
                            "path": ".github/workflows/prompt-regression.yml",
                            "repository": {"full_name": repository},
                            "pull_requests": [{"number": pr_number}],
                        }
                    )
                pending_runs.sort(key=lambda item: (int(item.get("id", 0)), int(item.get("run_attempt", 0))), reverse=True)
        return histories
    except (OSError, urllib.error.URLError, json.JSONDecodeError, KeyError, zipfile.BadZipFile):
        return []


def run(repo: Path, base: str, head: str, npx: str, report_path: Path | None = None, trusted: bool = True, require_credentials: bool = False, identity: dict[str, object] | None = None, history: list[dict[str, object]] | None = None, npm: str = "npm") -> int:
    report: dict[str, object] = {"schema_version": 1, "base_sha": "", "head_sha": "", "selected_targets": [], "targets": [], "identity": identity or {}, "promptfoo_package": PROMPTFOO_PACKAGE}
    records: list[TargetRecord] = []
    exit_code = 0
    try:
        base_sha, head_sha = resolve_revision(repo, base, "base"), resolve_revision(repo, head, "head")
        report.update(base_sha=base_sha, head_sha=head_sha)
        targets = load_registry(repo)
        changed = set(_git(repo, "diff", "--name-only", "--no-renames", "--diff-filter=ACDMRT", base_sha, head_sha).splitlines())
        selected = select_targets(repo, base_sha, head_sha, changed, targets)
        report["selected_targets"] = [target["id"] for target in selected]
        if not selected:
            report["reason"] = "No registered target was affected; no provider was invoked."
            print("No prompt-evaluation targets affected; no provider will be invoked.")
        resolved_version: str | None = None
        history = load_github_history(identity or {}) if history is None and trusted else (history or [])
        for target in selected:
            record = TargetRecord(str(target["id"]))
            records.append(record)
            returncode = 0
            try:
                files = sorted({path for pattern in target["cases"] for path in glob.glob(str(repo / str(pattern)), recursive=True) if Path(path).is_file()})
                record.expected_cases = _case_count(files)
                if not files or record.expected_cases == 0:
                    record.reason = "Selected corpus has no executable cases; no provider was invoked."
                    print(f"Selected {record.id}, but its corpus is empty; skipping Promptfoo.")
                    continue
                if not trusted:
                    record.reason = "Credentialed evaluation is not authorized for an untrusted fork pull request."
                    continue
                if require_credentials and not os.environ.get("OPENAI_API_KEY", "").strip():
                    raise SelectionError("OPENAI_API_KEY is missing for selected work.")
                if resolved_version is None:
                    resolved_version = _resolved_promptfoo_version(npm, repo)
                config = repo / str(target["config"])
                if not config.is_file():
                    raise SelectionError(f"selected target {record.id} has no config: {target['config']}")
                record.promptfoo_version = resolved_version
                record.input_fingerprint = _target_fingerprint(repo, target, files, resolved_version)
                source = _verified_reuse(record, history, identity or {})
                if source is not None:
                    record.outcome = "REUSED"
                    record.reason = "Reused an identical, fully successful advisory evaluation."
                    record.executed_cases = record.expected_cases
                    record.source = source
                    print(f"Reusing successful target: {record.id} from run {source['run_id']} attempt {source['run_attempt']}")
                    continue
                output = (report_path.parent if report_path else repo) / f"promptfoo-{record.id}.json"
                output.parent.mkdir(parents=True, exist_ok=True)
                # A failed launch must not reuse evidence from an earlier attempt.
                output.unlink(missing_ok=True)
                print(f"Evaluating affected target: {record.id}", flush=True)
                result = subprocess.run(
                    [npx, "--yes", f"promptfoo@{resolved_version}", "eval", "--config", str(config), "--no-cache", "--max-concurrency", "2", "--output", str(output)],
                    cwd=repo,
                    timeout=EVALUATOR_TIMEOUT_SECONDS,
                )
                returncode = result.returncode
                parsed = _parse_results(output, record.expected_cases)
                record.executed_cases = parsed.executed_cases
                record.failures = parsed.failures
                record.errors = parsed.errors
                record.promptfoo_version = parsed.promptfoo_version
                if parsed.promptfoo_version and parsed.promptfoo_version.lstrip("v") != resolved_version:
                    record.errors.append(f"executed Promptfoo version {parsed.promptfoo_version} did not match resolved version {resolved_version}")
                if returncode not in (0, PROMPTFOO_FAILURE_EXIT_CODE):
                    record.errors.append(f"Evaluator exited {returncode}.")
                elif returncode and not record.failures and not record.errors:
                    record.errors.append(f"Evaluator exited {returncode} without complete semantic failure evidence.")
            except (SelectionError, OSError, subprocess.TimeoutExpired) as exc:
                record.errors.append(str(exc))
            if record.errors:
                record.outcome = "ERROR"
                record.reason = record.errors[0]
                if len(record.errors) > 1:
                    record.reason += f" ({len(record.errors)} execution errors; see the structured report.)"
                exit_code = returncode if returncode > 0 else 2
            elif record.failures:
                record.outcome, record.reason = "MISMATCH", "Semantic assertions failed."
                if not exit_code:
                    exit_code = returncode or 1
            else:
                record.outcome, record.reason = "PASS", "All semantic assertions passed."
                record.source = {**(identity or {}), "head_sha": head_sha, "workflow_path": ".github/workflows/prompt-regression.yml"}
    except (SelectionError, OSError, UnicodeError) as exc:
        report["error"] = str(exc)
        print(f"Prompt evaluation selection failed closed: {exc}", file=sys.stderr)
        exit_code = 2
    finally:
        report["targets"] = [record.__dict__ for record in records]
        if report_path:
            write_report(report_path, report)
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--npx", default="npx")
    parser.add_argument("--npm", default="npm")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--untrusted", action="store_true")
    parser.add_argument("--require-credentials", action="store_true")
    parser.add_argument("--repository", default="")
    parser.add_argument("--pr-number", type=int, default=0)
    parser.add_argument("--run-id", type=int, default=0)
    parser.add_argument("--run-attempt", type=int, default=0)
    args = parser.parse_args()
    identity = {"repository": args.repository, "pr_number": args.pr_number, "run_id": args.run_id, "run_attempt": args.run_attempt}
    return run(args.repo.resolve(), args.base, args.head, args.npx, args.report, not args.untrusted, args.require_credentials, identity, npm=args.npm)


if __name__ == "__main__":
    raise SystemExit(main())
