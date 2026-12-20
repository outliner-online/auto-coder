"""Fetch the original plan or qualify native executions in a sealed source generation."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from auto_coder.ci_shard_plan import _canonical
from auto_coder.source_ci_contract import PlanSeal, digest, env_number
from auto_coder.source_ci_qualification import fetch_plan, qualify
from auto_coder.tested_source_refs import TestedSourceError, verify_source_shard_attempt
from auto_coder.util.gh_cache import GitHubGitDataClient


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--run-attempt", required=True, type=int)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--mode", choices=("fetch", "verify", "final", "same-attempt"), default="same-attempt")
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise TestedSourceError("GITHUB_TOKEN is unavailable")
    client = GitHubGitDataClient(token, args.repository)
    if args.mode != "fetch" and not args.artifacts:
        parser.error("--artifacts is required for qualification")
    if args.mode == "same-attempt":
        verify_source_shard_attempt(client, args.run_id, args.run_attempt, args.source_sha, plan_path=args.plan, artifacts_root=args.artifacts)
        return 0
    try:
        seal = PlanSeal.from_environment()
        if args.mode == "fetch":
            fetch_plan(client, seal, args.repository, args.source_sha, args.run_id, args.run_attempt, args.plan)
            return 0
        if os.environ.get("GITHUB_JOB") != "complete-source-tests":
            raise ValueError("Only the required native source aggregate can qualify receipts")
        final = args.mode == "final"
        result = qualify(client, seal, args.repository, args.source_sha, args.run_id, args.run_attempt, env_number("SOURCE_CHECK_RUN_ID"), args.plan, args.artifacts, final=final)
        result_digest = digest(_canonical(result))
        if not final:
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                output.write(f"evidence={result_digest}\n")
        else:
            if result_digest != os.environ.get("SOURCE_QUALIFICATION_SHA"):
                raise ValueError("Source contribution selection changed after qualification")
            publication = str(args.run_attempt) if result["same_attempt"] else "mixed"
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                output.write(f"publication={publication}\n")
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
                output.write(f"### Complete source evidence\n\nPlanning attempt {seal.attempt}, aggregate attempt {args.run_attempt}.\n\n")
                output.write("| Shard | Producing attempt | Native job | Artifact |\n|---|---|---|---|\n")
                shards = result["shards"]
                assert isinstance(shards, list)
                for shard in shards:
                    output.write(f"| {shard['shard']} | {shard['attempt']} | {shard['job_id']} | {shard['artifact_id']} |\n")
                if not result["same_attempt"]:
                    output.write("\nMixed attempts can recover the required check only. For main publication, use **Re-run all jobs**.\n")
    except (KeyError, TypeError, ValueError, RuntimeError, OSError) as error:
        print(f"Source evidence refused: {error}. Use Re-run all jobs for a fresh complete verification.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
