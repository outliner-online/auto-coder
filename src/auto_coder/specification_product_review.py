"""Gather requirement-level evidence from the actual product tree at an immutable no-change target."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from .automation_config import AutomationConfig
from .git_info import parse_github_repo_from_url
from .prompt_loader import render_prompt
from .specification_candidate_assessment import _object, _source_preview, verified_source
from .specification_candidate_publication import _git
from .specification_product_evidence import ProductRevision
from .utils import bind_command_execution_cwd, reset_command_execution_cwd

if TYPE_CHECKING:
    from .managed_implementation_contract import ManagedImplementationContract


@dataclass(frozen=True)
class RequirementEvidence:
    requirement_id: str
    requirement_text: str
    disposition: str
    observed_behavior: str
    evidence: str


def reviewer_policy() -> tuple[str, bool]:
    from .llm_backend_config import get_llm_config

    cfg = get_llm_config()
    ordinary = cfg.get_backend_pr_adversarial_validation() or cfg.get_backend_adversarial_validation()
    strong = cfg.get_backend_strong_pr_adversarial_validation()
    routes = [cfg.get_pr_adversarial_validation_backend_order(), cfg.get_adversarial_validation_backend_order(), cfg.get_strong_pr_adversarial_validation_backend_order()]
    policies = [(b.name, b.backend_type, b.model, b.options) if b else None for b in (ordinary, strong)]
    fingerprint = json.dumps(["product-verification-v1", policies, routes, cfg.get_pr_adversarial_validation_default_backend(), cfg.get_adversarial_validation_default_backend(), cfg.get_strong_pr_adversarial_validation_default_backend()], default=str, sort_keys=True)
    return hashlib.sha256(fingerprint.encode()).hexdigest(), bool(strong or routes[2])


def model_review(role: str, prompt: str) -> str:
    from .backend_manager import run_llm_prompt
    from .cli_helpers import create_adversarial_validation_backend_manager

    manager = create_adversarial_validation_backend_manager(validation_kind=role)
    if manager is None:
        raise ValueError(f"No configured {role} reviewer is available for no-change verification")
    return run_llm_prompt(prompt, backend_manager=manager, is_noedit=True)


@contextmanager
def product_snapshot(source: Path | None, target: ProductRevision) -> Iterator[Path]:
    """Review only a disposable checkout. Even the optional Git object fetch stays outside P and S."""
    with TemporaryDirectory(prefix="auto-coder-product-verification-") as directory:
        root = Path(directory)
        checkout = root / "product"
        local = source if source is not None else Path.cwd()
        try:
            url = _git(local, "remote", "get-url", "origin").decode().strip()
            origin = parse_github_repo_from_url(url)
        except (OSError, subprocess.SubprocessError):
            url, origin = "", None
        if origin and origin.casefold() == target.repository.casefold():
            _git(root, "clone", "--shared", "--no-checkout", "--", str(local.resolve()), str(checkout))
            _git(checkout, "remote", "set-url", "origin", url)
        elif source is None:
            checkout.mkdir()
            _git(checkout, "init", "--quiet")
            _git(checkout, "remote", "add", "origin", f"https://github.com/{target.repository}.git")
        else:
            raise ValueError("No-change verification checkout is not the admitted product repository")
        try:
            _git(checkout, "cat-file", "-e", target.sha + "^{commit}")
        except subprocess.CalledProcessError:
            _git(checkout, "fetch", "--no-tags", "--no-write-fetch-head", "origin", target.sha)
        if _git(checkout, "rev-parse", "--verify", target.sha + "^{commit}").decode().strip() != target.sha:
            raise ValueError("The exact product target commit is unavailable")
        _git(checkout, "checkout", "--quiet", "--detach", target.sha)
        yield checkout


def review_no_change(contract: ManagedImplementationContract, target: ProductRevision, checkout: Path, role: str, runner: Callable[[str, str], str], config: AutomationConfig) -> tuple[RequirementEvidence, ...]:
    from .adversarial_validator import run_exact_head_dynamic_check

    manifest = contract.artifact.manifest.requirements
    evidence = {"specification": asdict(contract.artifact.reference), "specification_pr": contract.adoption.pr_number, "requirements": [asdict(r) for r in manifest], "specification_document": contract.artifact.text, "product": asdict(target), "product_files": _source_preview(checkout, target.sha)}
    prompt = render_prompt("specification_product_verification.no_change", evidence=json.dumps(evidence, sort_keys=True, ensure_ascii=False))
    cwd = bind_command_execution_cwd(str(checkout))
    try:
        raw = runner(role, prompt)
    finally:
        reset_command_execution_cwd(cwd)
    rows = json.loads(raw, object_pairs_hook=_object)
    if not isinstance(rows, dict) or set(rows) != {"requirements"} or not isinstance(rows["requirements"], list):
        raise ValueError("Malformed no-change review result")
    supplied: dict[str, dict] = {}
    for row in rows["requirements"]:
        if not isinstance(row, dict) or not isinstance(row.get("requirement_id"), str) or row["requirement_id"] in supplied:
            raise ValueError("No-change verification has missing or duplicate requirement identities")
        supplied[row["requirement_id"]] = row
    if set(supplied) != {r.requirement_id for r in manifest}:
        raise ValueError("No-change verification omitted or added an adopted requirement")
    result = []
    checks: dict[str, str] = {}
    for requirement in manifest:
        row = supplied[requirement.requirement_id]
        status, behavior, anchors, test = row.get("disposition"), row.get("observed_behavior"), row.get("anchors"), row.get("test_target")
        if status not in {"verified", "failed", "pending", "conflict"} or not isinstance(behavior, str) or not behavior.strip() or not isinstance(anchors, list) or (status in {"verified", "conflict"} and not anchors) or (test is not None and (not isinstance(test, str) or not test.strip())):
            raise ValueError("Each no-change requirement needs a disposition and concrete attributable evidence")
        sources = [f"{target.repository}@{target.sha} {verified_source(checkout, target.sha, anchor)}" for anchor in anchors]
        if status == "verified" and test:
            if test not in checks:
                run = run_exact_head_dynamic_check(config, test, target.sha, str(checkout))
                if not run.success or run.executed_sha != target.sha or run.final_sha != target.sha or run.returncode != 0 or run.error_stage:
                    raise ValueError(f"The requested product check did not verify {test} at {target.sha}")
                checks[test] = f"Verified {test} with {run.profile_name} at {target.sha} (exit 0)"
            sources.append(checks[test])
        result.append(RequirementEvidence(requirement.requirement_id, requirement.text, status, behavior.strip(), "\n".join(sources)))
    if _git(checkout, "rev-parse", "HEAD").decode().strip() != target.sha or _git(checkout, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("The verifier changed its no-change product snapshot")
    return tuple(result)
