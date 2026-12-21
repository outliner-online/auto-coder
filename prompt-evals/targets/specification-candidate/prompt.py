"""Render the shipped candidate review template with a small immutable product fixture."""

import json
from pathlib import Path
from runpy import run_path
from string import Template

import yaml


def render(context):
    package = Path(__file__).resolve().parents[3] / "src/auto_coder"
    policy = run_path(str(package / "external_read_policy.py"))["external_read_policy"]()
    prompts = yaml.safe_load((package / "prompts.yaml").read_text(encoding="utf-8"))
    case = context["vars"]
    member = {"issue_number": 42, "objective": case["objective"], "source_identity": "owner-event-42:issue-id=1042:updated-at=2026-08-01T00:00:00Z"}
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
        "original_submitted_issues": [
            {
                "repository": "sample/product",
                "issue_number": 42,
                "native_issue_id": 1042,
                "source_identity": member["source_identity"],
                "title": case.get("issue_title", case["objective"]),
                "body": case.get("issue_body", "## Objective\n" + case["objective"]),
            }
        ],
        "documents": {"42": document},
        "previous_documents": {},
        "findings": case["findings"],
        "owner_selection": None,
    }
    if "sibling" in case:
        sibling = case["sibling"]

        def family_member(n, objective):
            return {"issue": n, "native_id": 1000 + n, "objective": objective, "source_identity": f"owner-event-{n}", "dependencies": []}

        data["family"] = {
            "plan_id": "family-fixture",
            "implementation_repository": data["implementation_repository"],
            "specification_repository": data["specification_repository"],
            "parent": family_member(20, case["parent"]),
            "children": [family_member(42, case["objective"]), family_member(43, sibling)],
            "groups": [[42], [43]],
            "selected": [42],
            "unconfirmed_siblings": [],
            "sibling_contracts": [
                {
                    "issue": 43,
                    "repository": data["specification_repository"],
                    "pr_number": 27,
                    "reviewed_head": "c" * 40,
                    "path": "changes/43.md",
                    "document": f"## Objective\n{sibling}\n\n## Requirements\nREQ-001: {sibling}",
                }
            ],
        }
    return prompts["header"].rstrip() + "\n\n" + Template(prompts["specification_candidate"]["assess"]).substitute(controller_external_read_policy=policy, evidence=json.dumps(data, ensure_ascii=False, sort_keys=True))
