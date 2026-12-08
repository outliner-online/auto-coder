"""Check production runtime composition, recorded remotes and scoped private object fetching."""

import asyncio
import base64
import subprocess
from types import SimpleNamespace

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.specification_candidate_publication import _checkout_objects
from auto_coder.specification_merge_runtime import _object_checkout, specification_candidates_for_pair
from auto_coder.specification_repository import workflow_repository_client
from auto_coder.util.gh_cache import GitHubClient
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git, make_repo

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def test_bound_controller_uses_a_distinct_recorded_planning_repository_and_checkout(tmp_path, monkeypatch):
    checkout = tmp_path / "product"
    make_repo(checkout, PRODUCT, "main")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    product = GitHubClient(auth_provider=object(), repository=PRODUCT, disable_labels=True)
    planning = GitHubClient(auth_provider=object(), repository=SPEC, disable_labels=True)
    calls = []

    def resolve(repo, *, disable_labels):
        calls.append(repo)
        assert repo == SPEC and disable_labels
        return planning

    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", resolve)
    svc = specification_candidates_for_pair(product, PAIR)
    assert svc.product is product and svc.planning is planning and calls == [SPEC]
    assert svc.product_checkout == checkout
    assert svc.specification_checkout != checkout
    assert git(svc.specification_checkout, "remote", "get-url", "origin") == f"https://github.com/{SPEC}.git"
    assert workflow_repository_client(product, PRODUCT) is product
    git(svc.specification_checkout, "remote", "set-url", "origin", f"https://github.com/{PRODUCT}.git")
    with pytest.raises(ValueError, match="recorded repository"):
        _object_checkout(PAIR.specification)


def test_cold_planning_checkout_fetches_exact_commit_with_only_scoped_read_credentials(tmp_path, monkeypatch):
    source = tmp_path / "fixture-origin"
    sha = make_repo(source, SPEC, "planned")
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    checkout = _object_checkout(PAIR.specification)
    token = "synthetic-read-grant"
    permissions = []
    observed = []
    real_run = subprocess.run

    def grant(repo, scope):
        permissions.append((repo, scope))
        return ControllerCredential(token, "app", repository=repo)

    def native_fixture(args, **kw):
        if "fetch" in args:
            url = f"https://github.com/{SPEC}.git"
            observed.append(args)
            assert args[-2:] == [url, sha] and token not in " ".join(args)
            encoded = base64.b64encode(("x-access-token:" + token).encode()).decode()
            assert encoded not in " ".join(args)
            assert kw["env"]["AUTO_CODER_GIT_READ_HEADER"] == "Authorization: Basic " + encoded
            # A local remote supplies the exact Git commit at this HTTP boundary.
            return real_run(["git", "fetch", "--no-tags", "--no-write-fetch-head", "--", str(source), sha], cwd=checkout, capture_output=True)
        return real_run(args, **kw)

    planning = GitHubClient(auth_provider=SimpleNamespace(credential_for=grant), repository=SPEC)
    monkeypatch.setattr(subprocess, "run", native_fixture)
    _checkout_objects(checkout, SPEC, sha, github=planning)
    _checkout_objects(checkout, SPEC, sha, github=planning)
    assert len(observed) == 1 and permissions == [(SPEC, {"contents": "read"})]
    assert token not in (checkout / ".git" / "config").read_text()
    assert git(checkout, "rev-parse", sha + "^{commit}") == sha


def test_registered_specification_observation_drives_just_its_planning_role(tmp_path, monkeypatch):
    from auto_coder.specification_adoption import AdoptionOutcome
    from auto_coder.specification_work_state import WorkStateStore
    from tests.test_specification_product_verification import ProductScenario

    scenario = ProductScenario(tmp_path)
    role = scenario.work.specification(scenario.adoption.adoption_id)
    observation = SimpleNamespace(binding_id=role.binding.binding_id, repository=SPEC, pr_number=role.binding.pr_number)
    engine = object.__new__(AutomationEngine)
    engine.github = scenario.github
    monkeypatch.setattr(engine, "current_planning_pr_observations", lambda name, kind: [observation] if (name, kind) == (PRODUCT, "specification") else pytest.fail("Incorrect role selected"))
    calls, acks = [], []
    monkeypatch.setattr(engine, "acknowledge_planning_pr_observation", acks.append)
    monkeypatch.setattr("auto_coder.specification_work_state.WorkStateStore", lambda: WorkStateStore(scenario.work.path))
    monkeypatch.setattr("auto_coder.specification_merge_runtime.specification_candidates_for_pair", lambda client, pair: (client, pair))

    async def advance(service, actual_engine, actual_observation):
        assert service.adoption.candidates == (scenario.github, PAIR)
        assert actual_engine is engine and actual_observation is observation
        calls.append(observation)
        return AdoptionOutcome("adopted" if len(calls) > 1 else "pending", observation.binding_id)

    monkeypatch.setattr("auto_coder.specification_merge.SpecificationMergeService.advance", advance)
    asyncio.run(engine._advance_registered_specification_merges(PRODUCT))
    assert calls == [observation] and acks == []
    asyncio.run(engine._advance_registered_specification_merges(PRODUCT))
    assert calls == [observation, observation] and acks == [observation]


def test_registered_observer_reads_planning_pr_with_the_planning_controller(tmp_path, monkeypatch):
    from tests.test_planning_pr_observer import Github, binding, observation_path, role_handoff_path

    product, registered = "owner/app", binding("spec-17", pr_number=17)
    client = GitHubClient(auth_provider=object(), repository=product)
    planning = Github()
    engine = AutomationEngine(client)
    deliveries = []
    engine.planning_pr_observation_consumer = lambda item: deliveries.append(item) or False
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda name: [registered] if name == product else [])
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda name, **kw: planning if name == registered.repository else pytest.fail("Unknown planning repository"))
    observation_path(monkeypatch, tmp_path)
    role_handoff_path(monkeypatch, tmp_path)
    asyncio.run(engine._reconcile_registered_planning_prs(product))
    assert len(deliveries) == 1 and deliveries[0].binding_id == registered.binding_id
    assert planning.reads == [(registered.repository, 17), (registered.repository, 17)]
