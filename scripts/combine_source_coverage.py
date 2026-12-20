"""Combine coverage from every shard of one verified complete-source plan."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from coverage import Coverage, CoverageData
from coverage.exceptions import CoverageException
from loguru import logger

from auto_coder.ci_shard_plan import read_plan
from auto_coder.source_ci_contract import digest
from auto_coder.source_ci_evidence import _artifact_name
from auto_coder.source_ci_qualification import selected_contributions

LOG_FORMAT = "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level}</level> | {file.name}:{function}:{line} | {message}"


def combine(plan_path: Path, artifacts: Path, output: Path) -> float:
    """Require each planned shard's measured data before creating any report."""
    plan, _raw = read_plan(plan_path)
    run_id = int(str(plan.context.origin["run_id"]))
    planning_attempt = int(str(plan.context.origin["run_attempt"]))
    qualified = selected_contributions(artifacts, plan) if "execution_contract" in plan.context.origin else []
    coverage = Coverage(data_file=str(output / "coverage.db"), source=["src/auto_coder"], config_file=False)
    combined = coverage.get_data()
    for shard in range(1, len(plan.shards) + 1):
        attempt = int(str(qualified[shard - 1]["attempt"])) if qualified else planning_attempt
        path = artifacts / _artifact_name(run_id, attempt, shard) / "coverage" / "coverage.db"
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"coverage is missing for planned source shard {shard}")
        if qualified and digest(path.read_bytes()) != qualified[shard - 1]["coverage_sha256"]:
            raise ValueError(f"coverage changed after qualification for source shard {shard}")
        data = CoverageData(basename=str(path))
        data.read()
        if not data.measured_files():
            raise ValueError(f"coverage is empty for planned source shard {shard}")
        combined.update(data)
        logger.info("Included source coverage for run {} attempt {} shard {}/{}", run_id, attempt, shard, len(plan.shards))
    output.mkdir(parents=True, exist_ok=True)
    if qualified:
        (output / "qualification.json").write_bytes((artifacts / "qualification.json").read_bytes())
    coverage.save()
    coverage.html_report(directory=str(output / "htmlcov"))
    coverage.xml_report(outfile=str(output / "coverage.xml"))
    with (output / "summary.txt").open("w", encoding="utf-8") as stream:
        percent = coverage.report(file=stream)
    logger.info("Combined coverage for tested source {}: {:.2f}%", plan.context.checkout_sha, percent)
    return percent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    logger.remove()
    logger.add(sys.stdout, format=LOG_FORMAT, colorize=True)
    logger.add(args.output / "coverage-aggregation.log", format=LOG_FORMAT, rotation="10 MB", retention=5)
    try:
        combine(args.plan, args.artifacts, args.output)
    except (CoverageException, OSError, ValueError, KeyError) as error:
        logger.error("Complete source coverage refused: {}", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
