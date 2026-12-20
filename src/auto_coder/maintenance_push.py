"""Read-only verification of one Release maintenance push, independent of publication."""

import argparse
import os
import re

from .tested_source_refs import REQUIRED_JOBS, WORKFLOW_PATH, TestedSourceError, _object, _require_sha
from .util.gh_cache import GitHubGitDataClient


def verify_push(client: GitHubGitDataClient, repository: str, branch: str, sha: str, run: int, attempt: int) -> str:
    _require_sha(sha, "maintenance commit")
    if not re.fullmatch(r"release/[^/\s]+", branch) or run <= 0 or attempt <= 0:
        raise TestedSourceError("Expected a maintenance branch, run ID and positive attempt")
    workflow = _object(client.request("GET", "actions/workflows/test-source-for-runtime.yml"), "source workflow")
    workflow_id = workflow.get("id")
    if type(workflow_id) is not int or workflow_id <= 0 or workflow.get("path") != WORKFLOW_PATH:
        raise TestedSourceError("Source workflow identity is unavailable")
    path = f"actions/runs/{run}/attempts/{attempt}"
    result = _object(client.request("GET", path), "maintenance attempt")
    expected = {"id": run, "run_attempt": attempt, "workflow_id": workflow_id, "path": WORKFLOW_PATH, "name": "Test Source for Runtime", "event": "push", "head_branch": branch, "head_sha": sha, "status": "completed", "conclusion": "success"}
    origin = result.get("repository")
    if not isinstance(origin, dict) or origin.get("full_name") != repository or any(result.get(k) != v for k, v in expected.items()):
        raise TestedSourceError("No matching successful maintenance push")
    evidence = _object(client.request("GET", f"{path}/jobs?per_page=100"), "maintenance jobs")
    jobs = evidence.get("jobs")
    if not isinstance(jobs, list) or evidence.get("total_count") != len(jobs):
        raise TestedSourceError("Incomplete job inventory")
    required = {"run_id": run, "run_attempt": attempt, "head_sha": sha, "head_branch": branch, "status": "completed", "conclusion": "success"}
    for name in REQUIRED_JOBS:
        matches = [job for job in jobs if isinstance(job, dict) and job.get("name") == name]
        if len(matches) != 1 or any(matches[0].get(k) != v for k, v in required.items()):
            raise TestedSourceError(f"Missing or unsuccessful maintenance job: {name}")
    return f"https://github.com/{repository}/{path}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("branch")
    parser.add_argument("sha")
    parser.add_argument("run", type=int)
    parser.add_argument("attempt", type=int)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository):
        parser.error("Expected owner/repository")
    client = GitHubGitDataClient(os.getenv("GITHUB_TOKEN", ""), args.repository)
    try:
        url = verify_push(client, args.repository, args.branch, args.sha, args.run, args.attempt)
    except RuntimeError as exc:
        parser.error(str(exc))
    print(args.branch, args.sha, url)


if __name__ == "__main__":
    main()
