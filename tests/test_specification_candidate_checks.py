from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastcore.xtras import dict2obj

from auto_coder.planning_pr_observer import PlanningPrObservation
from auto_coder.specification_candidate_checks import candidate_feedback
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment

SPEC = "owner/planning"
SHA = "a" * 40
OBS = PlanningPrObservation("spec-1", "specification", "owner/product", SPEC, 9, SHA, SPEC, "candidate", SPEC, "plan", "open", False, (), (), "revision", "delivery")


def run(name, success="success", *, publisher=11, head=SHA, state="completed"):
    return {"name": name, "app": {"id": publisher}, "head_sha": head, "status": state, "conclusion": success}


class PlanningClient:
    """Return the GhApi mapping and sequence types used by the native REST boundary."""

    def __init__(self, classic=None, rules=()):
        self.branch = {"name": "plan", "protected": True, "protection": {"required_status_checks": classic or {"contexts": [], "checks": []}}}
        self.rules = list(rules)
        self.statuses = []
        self.threads = []
        self.qualified = []
        self.metadata = {"mergeable": True, "mergeable_state": "clean", "head": {"sha": SHA}, "base": {"ref": "plan", "repo": {"full_name": SPEC}}}

    def api_for(self, repo, *, required_permissions, extra_headers):
        assert repo == SPEC and extra_headers == {"Cache-Control": "no-cache"}
        self.qualified.append(set(required_permissions))
        routes = {
            "contents": {"get_branch": self.get_branch},
            "metadata": {"get_branch_rules": self.get_branch_rules},
            "statuses": {"get_combined_status_for_ref": self.get_combined_status_for_ref},
        }
        return SimpleNamespace(repos=SimpleNamespace(**routes[next(iter(required_permissions))]))

    def get_branch(self, owner, repo, branch):
        assert (owner + "/" + repo, branch) == (SPEC, "plan")
        return dict2obj(self.branch)

    def get_branch_rules(self, owner, repo, branch, per_page, page):
        assert (owner + "/" + repo, branch) == (SPEC, "plan")
        return dict2obj(self.rules[(page - 1) * per_page : page * per_page])

    def get_combined_status_for_ref(self, owner, repo, sha, per_page, page):
        assert (owner + "/" + repo, sha) == (SPEC, SHA)
        return dict2obj({"sha": sha, "total_count": len(self.statuses), "statuses": self.statuses[(page - 1) * per_page : page * per_page]})

    def get_pr_review_threads_strict(self, repo, pr):
        assert (repo, pr) == (SPEC, 9)
        return self.threads

    def get_pull_request_metadata_strict(self, repo, pr):
        assert (repo, pr) == (SPEC, 9)
        return self.metadata


def rule(name, publisher=None):
    return {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": name, "integration_id": publisher}]}}


def test_ruleset_and_classic_requirements_use_only_the_planning_branch_and_qualified_publishers():
    client = PlanningClient({"contexts": ["classic", "old-check"], "checks": [{"context": "classic", "app_id": 7}]}, [rule("rules", 9), rule("native")])
    client.statuses = [{"context": "old-check", "state": "success"}, {"context": "unrelated", "state": "failure"}]
    observation = replace(OBS, checks=(run("classic", publisher=1), run("rules", publisher=9), run("rules", "failure", publisher=1), run("native", "failure"), run("product application CI", "failure")))
    assert candidate_feedback(client, observation).checks == ("classic", "native")
    client.statuses.append({"context": "classic", "state": "success"})
    observation = replace(observation, checks=(*observation.checks[:3], run("native", "neutral"), run("classic", "skipped", publisher=7)))
    assert candidate_feedback(client, observation).checks == ()
    assert client.qualified == [{"contents"}, {"metadata"}, {"statuses"}] * 2


@pytest.mark.parametrize("run_value", [None, run("doc", state="in_progress"), run("doc", head="c" * 40), run("doc", "cancelled")])
def test_missing_pending_stale_and_unsuccessful_required_runs_hold_the_candidate(run_value):
    configured = PlanningClient(rules=[rule("doc", 11)])
    assert candidate_feedback(configured, replace(OBS, checks=() if run_value is None else (run_value,))).checks == ("doc",)


def test_unqualified_same_name_status_and_check_must_both_pass_and_unrelated_failures_are_optional():
    client = PlanningClient(rules=[rule("doc")])
    client.statuses = [{"context": "doc", "state": "failure"}]
    assert candidate_feedback(client, replace(OBS, checks=(run("doc"),))).checks == ("doc",)
    client.statuses = [{"context": "DOC", "state": "success"}]
    assert candidate_feedback(client, replace(OBS, checks=(run("doc", "failure"),))).checks == ("doc",)
    assert candidate_feedback(client, replace(OBS, checks=(run("unrelated", "failure"),))).checks == ()


def test_complete_native_pagination_is_used_for_rules_and_statuses():
    client = PlanningClient(rules=[{"type": "deletion"}] * 100 + [rule("last")])
    client.statuses = [{"context": f"old-{n}", "state": "failure"} for n in range(100)] + [{"context": "last", "state": "success"}]
    assert candidate_feedback(client, OBS).checks == ()
    client.statuses[-1]["state"] = "pending"
    assert candidate_feedback(client, OBS).checks == ("last",)


def test_native_workflow_rules_require_positive_evidence_for_the_bound_revision():
    client = PlanningClient(rules=[{"type": "workflows"}])
    client.metadata["mergeable_state"] = "blocked"
    assert candidate_feedback(client, OBS).checks == ("Unverified specification branch rule: workflows",)
    client.metadata["mergeable_state"] = "clean"
    assert candidate_feedback(client, OBS).checks == ()
    client.metadata["head"] = {"sha": "b" * 40}
    with pytest.raises(ValueError, match="changed"):
        candidate_feedback(client, OBS)


def test_unprotected_specification_branch_has_no_product_status_requirements():
    client = PlanningClient()
    client.branch = {"name": "plan", "protected": False}
    assert candidate_feedback(client, replace(OBS, checks=(run("product-ci", "failure"),))).checks == ()
    assert client.qualified == [{"contents"}]


def test_unknown_check_configuration_or_partial_status_read_never_becomes_a_pass():
    client = PlanningClient()
    client.branch = {"name": "plan", "protected": True, "protection": {}}
    with pytest.raises(ValueError, match="configuration"):
        candidate_feedback(client, OBS)
    client = PlanningClient(rules=[{"type": "required_status_checks", "parameters": {}}])
    with pytest.raises(ValueError, match="required status checks"):
        candidate_feedback(client, OBS)
    client = PlanningClient(rules=[rule("adoption")])
    client.get_combined_status_for_ref = lambda *_a, **_kw: {"sha": SHA, "statuses": [], "total_count": 1}
    with pytest.raises(ValueError, match="incomplete"):
        candidate_feedback(client, OBS)
    client.get_branch_rules = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("service unavailable"))
    with pytest.raises(RuntimeError, match="unavailable"):
        candidate_feedback(client, OBS)


def test_unresolved_finding_survives_reanchoring_and_passive_comment_until_settled():
    client = PlanningClient()
    request = {"commit_id": "b" * 40, "state": "CHANGES_REQUESTED", "user": {"login": "Reviewer"}, "body": "Specify the outcome."}
    suggestion = {"commit_id": SHA, "state": "COMMENTED", "user": {"login": "Reviewer"}, "body": "Consider a dashboard."}
    client.threads = [ReviewThread("thread", is_outdated=True, comments=[ReviewThreadComment(body="Ambiguous limit.")]), ReviewThread("settled", is_resolved=True)]
    feedback = candidate_feedback(client, replace(OBS, reviews=(request, suggestion), conversation=({"id": 17, "body": "Should we raise the limit to five?"},)))
    assert feedback.comments == ("Consider a dashboard.", "PR discussion #17: Should we raise the limit to five?")
    assert feedback.blockers == ("reviewer requested changes: Specify the outcome.", "Open review thread thread: Ambiguous limit.")
    client.threads[0].is_resolved = True
    accepted = {**request, "state": "APPROVED", "user": {"login": "reviewer"}, "commit_id": SHA, "body": ""}
    assert candidate_feedback(client, replace(OBS, reviews=(request, suggestion, accepted))).blockers == ()
    client.threads[0].comments_truncated = True
    with pytest.raises(ValueError, match="incomplete"):
        candidate_feedback(client, OBS)
