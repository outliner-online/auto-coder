"""Trusted-only preflight and aggregate entry points for legacy qualification."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import cast

from auto_coder.ci_shard_plan import _canonical
from auto_coder.maintenance_qualification import BRANCH, REPOSITORY, MaintenancePolicy, launch_context, prepare_launch, verify_maintenance_source_attempt
from auto_coder.source_ci_evidence import _object_response
from auto_coder.util.gh_cache import GitHubGitDataClient


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("launch")
    launch.add_argument("--source-sha", required=True)
    launch.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("check")
    check.add_argument("--binding", type=Path, required=True)
    check.add_argument("--plan", type=Path, required=True)
    check.add_argument("--artifacts", type=Path, required=True)
    args = parser.parse_args(argv)
    # Only immutable, non-secret native Actions identity fields are consumed.
    # Public GETs avoid discovering or forwarding any ambient credential.
    client = GitHubGitDataClient("", REPOSITORY)
    run_id, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    if args.command == "launch":
        if os.environ["GITHUB_REPOSITORY"] != REPOSITORY or os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch":
            raise ValueError("only the fixed repository main dispatch may launch maintenance tests")
        workflow_sha = os.environ["GITHUB_WORKFLOW_SHA"]
        run = _object_response(client, f"actions/runs/{run_id}/attempts/{attempt}", "launch run")
        policy = MaintenancePolicy(REPOSITORY, BRANCH, workflow_sha, cast(int, run["workflow_id"]))
        checkout = subprocess.run(["git", "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
        binding = prepare_launch(client, policy, args.source_sha, run_id, attempt, workflow_sha=workflow_sha, workflow_ref=os.environ["GITHUB_WORKFLOW_REF"], event_ref=os.environ["GITHUB_REF"], checkout_sha=checkout)
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "binding.json").write_bytes(_canonical(binding))
        (args.output / "context.json").write_bytes(_canonical(launch_context(binding)))
        # Staged by trusted source before candidate execution; kept outside its
        # checkout so no candidate workflow or plugin is loaded as this producer.
        for name in ("source_ci_receipt_plugin.py", "maintenance_shard.py"):
            (args.output / name).write_bytes((Path("scripts") / name).read_bytes())
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write(f"source-sha={args.source_sha}\n")
    else:
        binding = json.loads(args.binding.read_bytes())
        policy = MaintenancePolicy(binding["repository"], binding["branch"], binding["workflow_revision"], binding["workflow_id"])
        if os.environ["GITHUB_SHA"] != policy.workflow_revision or os.environ["GITHUB_WORKFLOW_SHA"] != policy.workflow_revision:
            raise ValueError("aggregate is not executing the original trusted workflow revision")
        verify_maintenance_source_attempt(client, policy, binding["source_sha"], run_id, attempt, binding, args.plan, args.artifacts, completed=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
