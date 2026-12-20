"""Exercise explicit recovery through management and durable publication boundaries."""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_coder.cli_commands_management import management_group
from auto_coder.managed_family import FamilyBlocked, ManagedFamilyStore
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.specification_candidate_publication import specification_candidate_branch
from auto_coder.specification_candidate_state import CandidateStore
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_specification_workflow import FamilyScenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, MissingRef, git

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def setup_root(tmp_path, monkeypatch, *, tracking=True):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {19: (17,)})
    env.github.children[7] = ()
    if tracking:
        env.github.issues[7]["body"] += "\n## Coordination\n\nTracking only; implementation contracts belong to child issues.\n\n## Children\n\n- [ ] #17 First\n- [ ] #19 Second\n"
    env.github.get_authenticated_user_login = lambda: "admin"
    api_for = env.github.api_for
    env.permission = "admin"

    def api(repository, **kwargs):
        if kwargs.get("required_permissions") == {"metadata": "read"}:
            assert repository == PRODUCT
            return SimpleNamespace(repos=SimpleNamespace(get_collaborator_permission_level=lambda owner, name, login: {"permission": env.permission, "user": {"login": login}}))
        return api_for(repository, **kwargs)

    def content(owner, name, path, ref):
        assert (owner + "/" + name, path, ref) == (SPEC, "changes/7.md", "planned")
        raise MissingRef()

    env.planning.api.repos.get_content = content
    env.github.api_for = api
    CandidateStore()
    old = env.workflow.authority.submit(PRODUCT, 7, "original", pair=PAIR, capture_submission=True)
    env.github.children[7] = (17, 19)
    return env, old


def submit(plan, request="recovery", *, recover=True):
    args = ["submit-work", "--repo", PRODUCT, "--issue", "7", "--request-id", request, "--expected-plan", plan]
    if recover:
        args.append("--recover-tracking-parent")
    return CliRunner().invoke(management_group, args)


@pytest.mark.asyncio
async def test_recover_and_resume(tmp_path, monkeypatch):
    env, old = setup_root(tmp_path, monkeypatch)
    refused = submit(old.plan_id, "ordinary", recover=False)
    assert refused.exit_code == 1 and "tracking role" in refused.output
    first = submit(old.plan_id)
    assert first.exit_code == 0, first.output
    report = json.loads(first.output)
    assert [(g["members"], g["status"], g["specification_pr"]) for g in report["groups"]] == [([17, 19], "submitted", 61)], report
    work = WorkStateStore()
    plans = ManagedFamilyStore(work)
    (current,) = plans.active(PRODUCT)
    assert current.plan_id == report["plan_id"] and current.tracking
    assert plans.request("original") == (old, None)
    assert plans.request("recovery") == (current, old.plan_id)
    assert all(plans.for_issue(PRODUCT, n) == current for n in (7, 17, 19))
    attempt = old.group_attempt((7,))
    assert work.specification_for_attempt(PAIR, attempt) is None
    with pytest.raises(FamilyBlocked, match="group differs"):
        work.register_intent(PAIR, (7,), attempt, {7: 1}, lambda: pytest.fail("prepared"), lambda _: pytest.fail("reserved"))
    assert work.work(PRODUCT, 7).generation == 0
    assert work.work(PRODUCT, 17).hold == work.work(PRODUCT, 19).hold is not None
    assert all(not managed_family_gate(env.github, PRODUCT, n).eligible for n in (7, 17, 19))
    retry = submit(old.plan_id)
    assert retry.exit_code == 0 and json.loads(retry.output)["plan_id"] == current.plan_id
    assert submit(old.plan_id, "competitor").exit_code == 1
    assert len(env.planning.pulls) == len(env.prompts) == 1 and not env.sends
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    await env.engine._advance_registered_specification_merges(PRODUCT)
    assert work.work(PRODUCT, 7).adopted is None
    assert {work.work(PRODUCT, n).adopted.path for n in (17, 19)} == {"changes/17.md", "changes/19.md"}
    gate = managed_family_gate(env.github, PRODUCT, 17)
    assert gate.eligible, gate
    await env.engine._reconcile_managed_families(PRODUCT)
    assert {row.target_number for row in env.engine.issue_stage_routing.pending(PRODUCT, "implementation")} == {17}


@pytest.mark.parametrize("case", ["unauthorized", "standalone", "partial", "graph", "closed", "identity", "stale", "remote", "source", "claim", "pair", "missing", "reservation", "artifact", "unavailable"])
def test_refuse_recovery(tmp_path, monkeypatch, case):
    env, old = setup_root(tmp_path, monkeypatch, tracking=case != "standalone")
    attempt = old.group_attempt((7,))
    if case == "unauthorized":
        env.permission = "read"
    elif case == "partial":
        env.github.children[7] = (17,)
    elif case == "graph":
        env.github.dependencies[19] = ()
    elif case == "closed":
        env.github.issues[7]["state"] = "closed"
    elif case == "identity":
        env.github.issues[7]["id"] += 1
    elif case == "artifact":
        env.planning.api.repos.get_content = lambda *args, **kwargs: {"type": "file"}
    elif case == "unavailable":
        env.github.offline.add(17)
    elif case == "remote":
        git(env.s, "branch", specification_candidate_branch(attempt), "planned")
    elif case == "source":
        CandidateStore().bind_source("pair", attempt, (7,), env.product_head)
    elif case == "pair":
        object.__setattr__(env.config, "SPECIFICATION_TARGET_BRANCH", "wrong")
    elif case == "missing":
        with env.workflow.work._transaction(write=True) as db:
            db.execute("DELETE FROM work_issue_identities WHERE issue=7")
    elif case == "reservation":
        with env.workflow.work._transaction(write=True) as db:
            db.execute("UPDATE work SET reservation='pending' WHERE issue=7")
    elif case == "claim":
        env.github.children[7] = ()
        env.candidates(env.github, PAIR).register_formal_change(env.workflow.work, (7,), attempt, {7: 1})
        env.github.children[7] = (17, 19)
    result = submit("wrong" if case == "stale" else old.plan_id)
    assert result.exit_code == 1, result.output
    assert ManagedFamilyStore().active(PRODUCT) == (old,)
    assert not env.prompts and not env.sends and not env.planning.pulls


def test_restart_between_acceptance_and_publication(tmp_path, monkeypatch):
    from auto_coder.managed_specification_workflow import ManagedSpecificationWorkflow

    env, old = setup_root(tmp_path, monkeypatch)

    def interrupted(self, plan):
        raise RuntimeError("interrupted after acceptance")

    with monkeypatch.context() as restart:
        restart.setattr(ManagedSpecificationWorkflow, "advance", interrupted)
        failed = submit(old.plan_id)
        assert failed.exit_code == 1 and "interrupted after acceptance" in failed.output
    (current,) = ManagedFamilyStore().active(PRODUCT)
    assert current.tracking and not env.planning.pulls and not env.prompts
    assert submit(old.plan_id, recover=False).exit_code == 1
    result = submit(old.plan_id)
    assert result.exit_code == 0 and json.loads(result.output)["plan_id"] == current.plan_id
    assert len(env.planning.pulls) == len(env.prompts) == 1
