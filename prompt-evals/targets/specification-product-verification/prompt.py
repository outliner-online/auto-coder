"""Render the shipped no-change review with complete tracked blobs from real fixture commits."""

import json
import os
import subprocess
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory

import yaml


def git(checkout, *args):
    env = dict(os.environ, GIT_AUTHOR_DATE="2025-01-01T00:00:00Z", GIT_COMMITTER_DATE="2025-01-01T00:00:00Z")
    return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "-c", "commit.gpgSign=false", *args], cwd=checkout, env=env).decode("utf-8")


def commit_files(checkout, branch, files):
    checkout.mkdir()
    git(checkout, "init", "--quiet", "--initial-branch", branch)
    for name, contents in files.items():
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    git(checkout, "add", ".")
    git(checkout, "commit", "--quiet", "-m", "Fixture")
    return git(checkout, "rev-parse", "HEAD").strip()


def evidence_for(case, root):
    product, planning = root / "product", root / "planning"
    files = {
        "AGENTS.md": "The public API and its retained tests are documented in docs/contract.md.\n",
        "product.py": case["code"],
        "docs/contract.md": case["current_guarantee"],
        "tests/test_public_api.py": case["regression"],
    }
    product_sha = commit_files(product, "main", files)
    git(product, "checkout", "--quiet", "--detach", product_sha)
    document = "## Requirements\nREQ-001: " + case["requirement"] + "\n## Implementation guidance\n" + case["guidance"]
    spec_path = "changes/13.md"
    spec_sha = commit_files(planning, "planning", {spec_path: document})
    paths = git(product, "ls-tree", "-r", "-z", "--name-only", product_sha).rstrip("\0").split("\0")
    return {
        "product": {"repository": "sample/product", "issue_number": 13, "branch": "main", "sha": product_sha, "base_sha": product_sha, "pr_number": None, "binding_id": ""},
        "specification": {"implementation_repository": "sample/product", "specification_repository": "sample/planning", "issue_number": 13, "commit": spec_sha, "path": spec_path},
        "specification_pr": 71,
        "requirements": [{"requirement_id": "REQ-001", "text": case["requirement"]}],
        "specification_document": git(planning, "show", f"{spec_sha}:{spec_path}"),
        "product_files": {path: git(product, "show", f"{product_sha}:{path}") for path in paths},
    }


def render(context):
    prompts = yaml.safe_load((Path(__file__).resolve().parents[3] / "src/auto_coder/prompts.yaml").read_text(encoding="utf-8"))
    with TemporaryDirectory() as directory:
        evidence = evidence_for(context["vars"], Path(directory))
    return prompts["header"].rstrip() + "\n\n" + Template(prompts["specification_product_verification"]["no_change"]).substitute(evidence=json.dumps(evidence, ensure_ascii=False, sort_keys=True))
