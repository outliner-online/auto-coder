"""Formal change intake coordinates publication with product-work ordering."""

from types import SimpleNamespace

import pytest

from auto_coder.specification_artifact import SpecificationArtifactReference
from auto_coder.specification_finalization import ProductFinalizationService, ProductVerification
from auto_coder.specification_work_state import FinalTarget, WorkConflict, WorkStateStore
from tests.test_specification_adoption import GroupScenario
from tests.test_specification_candidate_publication import PAIR, SPEC
from tests.test_specification_candidates import ATTEMPT, DOCUMENT, PRODUCT, Scenario

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def test_registration_survives_before_external_publication_and_attaches_one_pr(tmp_path):
    env = Scenario(tmp_path)
    env.confirm()
    state = WorkStateStore(tmp_path / "ordering.db")
    assert state.work(PRODUCT, 17).hold is None
    intent = env.service.register_formal_change(state, (17,), ATTEMPT, {17: 0})
    assert intent.binding.pr_number is None
    assert state.work(PRODUCT, 17).hold == intent.binding.binding_id
    assert not env.prompts and env.planning.pr is None

    reopened = WorkStateStore(tmp_path / "ordering.db")
    env.restart()
    env.expect("draft", "written", documents={"17": DOCUMENT})
    submitted = env.service.author_registered(reopened, intent.binding.binding_id)
    assert submitted.binding.pr_number == 61
    assert state.specification(intent.binding.binding_id).binding.pr_number == 61
    assert state.work(PRODUCT, 17).adopted is None
    assert state.work(PRODUCT, 17).hold == intent.binding.binding_id
    assert env.service.author_registered(state, intent.binding.binding_id).binding == submitted.binding
    assert env.planning.creations == 1 and len(env.prompts) == 1


def test_withdrawal_during_draft_cannot_publish_or_recreate_request(tmp_path):
    env = Scenario(tmp_path)
    env.confirm()
    state = WorkStateStore(tmp_path / "ordering.db")
    intent = env.service.register_formal_change(state, (17,), ATTEMPT, {17: 0})
    binding = intent.binding
    env.expect("draft", "written", documents={"17": DOCUMENT})

    def withdraw_before_return(prompt):
        drafted = env.answer(prompt)
        assert WorkStateStore(tmp_path / "ordering.db").withdraw(binding.binding_id, "Owner withdrew this initial change")
        return drafted

    env.service.prompt_runner = withdraw_before_return
    with pytest.raises(WorkConflict):
        env.service.author_registered(state, binding.binding_id)
    assert env.planning.pr is None and state.work(PRODUCT, 17).adopted is None
    with pytest.raises(WorkConflict):
        env.service.author_registered(state, binding.binding_id)
    assert len(env.prompts) == 1


@pytest.mark.asyncio
async def test_delivery_uses_integrated_group_member_and_actual_product_target(tmp_path):
    env = GroupScenario(tmp_path)
    binding, ticket = await env.reviewed()
    assert (await env.adoption.authorize(env.engine, ticket)).status == "authorized"
    integrated = env.merge(binding)
    adoption = env.reopen().reconcile(binding.binding_id)
    assert adoption.status == "adopted"
    revision = next(item for item in adoption.revisions if item.issue_number == 17)
    target = FinalTarget("no_change", PRODUCT, "main", env.source, verification_id="verified-current-product")
    verified = ProductVerification(17, revision.adoption_id, SpecificationArtifactReference(PRODUCT, SPEC, 17, integrated, "changes/17.md"), target)
    verifier = SimpleNamespace(current_pass={target.verification_id: verified}.get)

    def product_api(repository, **kwargs):
        assert repository == PRODUCT
        return SimpleNamespace(git=env.product, repos=SimpleNamespace(get=lambda *_: {"id": PAIR.implementation.repository_id, "full_name": PRODUCT}))

    github = SimpleNamespace(api_for=product_api)
    service = ProductFinalizationService(env.reopen().store, github, verifier)
    request = service.reserve("terminal-delivery", target.verification_id)
    after_restart = ProductFinalizationService(env.reopen().store, github, verifier)
    delivered = after_restart.reconcile(request.request_id, request.token)
    assert delivered.adoption_id == revision.adoption_id
    assert delivered.result_sha == env.source and delivered.target == target
    assert env.reopen().store.work(PRODUCT, 19).terminal is None
    assert env.reopen().reconcile(binding.binding_id).revisions == adoption.revisions
