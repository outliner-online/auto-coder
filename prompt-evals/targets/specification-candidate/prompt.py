"""Render the shipped candidate review template with a small immutable product fixture."""

import json
from pathlib import Path
from string import Template

import yaml


def render(context):
    prompts = yaml.safe_load((Path(__file__).resolve().parents[3] / "src/auto_coder/prompts.yaml").read_text(encoding="utf-8"))
    case = context["vars"]
    member = {"issue_number": 42, "objective": case["objective"], "source_identity": "owner-event-42"}
    document = "\n\n".join(
        (
            "## Objective\n" + case["objective"],
            "## Requirements\n" + case["requirements"],
            "## Acceptance Scenarios\n" + case["acceptance"],
            "## Non-goals\n" + case["exclusions"],
            "## Initial Implementation Prompt\n" + case["plan"],
        )
    )
    data = {
        "operation": "review",
        "implementation_repository": "sample/product",
        "source_revision": "a" * 40,
        "product_files": {"retry.py": case["source"]},
        "specification_repository": "sample/planning",
        "candidate_head": "b" * 40,
        "members": [member],
        "documents": {"42": document},
        "previous_documents": {},
        "findings": case["findings"],
        "owner_selection": None,
    }
    return prompts["header"].rstrip() + "\n\n" + Template(prompts["specification_candidate"]["assess"]).substitute(evidence=json.dumps(data, ensure_ascii=False, sort_keys=True))
