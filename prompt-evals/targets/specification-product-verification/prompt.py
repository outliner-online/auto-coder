"""Render the shipped no-change reviewer template against immutable product/specification inputs."""

import json
from pathlib import Path
from string import Template

import yaml


def render(context):
    case = context["vars"]
    prompts = yaml.safe_load((Path(__file__).resolve().parents[3] / "src/auto_coder/prompts.yaml").read_text(encoding="utf-8"))
    evidence = {
        "product": {"repository": "sample/product", "branch": "main", "sha": "1" * 40, "pr_number": None},
        "specification": {"implementation_repository": "sample/product", "specification_repository": "sample/planning", "issue_number": 13, "commit": "2" * 40, "path": "changes/13.md"},
        "specification_pr": 71,
        "requirements": [{"requirement_id": "REQ-001", "text": case["requirement"]}],
        "specification_document": "## Requirements\nREQ-001: " + case["requirement"] + "\n## Implementation guidance\n" + case["guidance"],
        "product_files": {"product.py": case["code"], "docs/contract.md": case["current_guarantee"]},
    }
    return prompts["header"].rstrip() + "\n\n" + Template(prompts["specification_product_verification"]["no_change"]).substitute(evidence=json.dumps(evidence))
