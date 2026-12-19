"""Native managed settlement after scoped development sends, with offline GitHub."""

import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.development_pr_admission import REPOSITORY, DevelopmentAdmissionRefused, DevelopmentPRAdmission, development_merge_observation, development_pr_scope
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.merge_operation_state import ConfirmationSource, EffectName, EffectReceipt, EffectState, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_product_merge import ProductMergePolicy
from auto_coder.util.gh_cache import GitHubClient
from tests import test_managed_implementation_contract as contracts_fixture
from tests import test_role_merge_controller as controller_fixture
from tests import test_specification_candidate_publication as planning_fixture
from tests import test_specification_product_verification as verification_fixture

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.fixture
def product(tmp_path, monkeypatch):
    # Reuse the maintained managed-product fixture with actual Outliner scope.
    pair = replace(planning_fixture.PAIR, implementation=replace(planning_fixture.PAIR.implementation, canonical_name=REPOSITORY))
    for module in (planning_fixture, contracts_fixture, verification_fixture, controller_fixture):
        monkeypatch.setattr(module, "PRODUCT", REPOSITORY)
        monkeypatch.setattr(module, "PAIR", pair)
    controller = controller_fixture.ProductController(tmp_path, monkeypatch)
    controller.client.pr.update(html_url=f"https://github.com/{REPOSITORY}/pull/31", draft=False)
    admission = DevelopmentPRAdmission(31, controller.head)
    observations = []
    fault = SimpleNamespace(value="")

    def read(method, url, **kwargs):
        assert (method, url) == ("GET", f"https://api.github.com/repos/{REPOSITORY}/pulls/31")
        metadata = copy.deepcopy(controller.client.pr)
        if metadata.get("merged") is True:
            if fault.value == "head":
                metadata["head"]["sha"] = "f" * 40
            elif fault.value == "base":
                metadata["base"]["ref"] = "release"
            elif fault.value == "repo":
                metadata["base"]["repo"]["full_name"] = "other/repo"
            elif fault.value == "closed":
                metadata["merged"] = False
            elif fault.value == "receipt":
                metadata["merge_commit_sha"] = "e" * 40
            elif fault.value == "missing-receipt":
                metadata.pop("merge_commit_sha")
        observations.append(copy.deepcopy(metadata))
        return httpx.Response(200, json=metadata, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", read)
    reader = GitHubClient(token="offline-product-fixture")
    # Exercise the actual native strict reader and its ContextVars, including
    # reads inside ProductMergePolicy and ProductFinalizationService.
    monkeypatch.setattr(controller.client, "get_pull_request_metadata_strict", reader.get_pull_request_metadata_strict)
    controller.config.development_pr_admission = admission
    return SimpleNamespace(controller=controller, admission=admission, observations=observations, fault=fault)


def test_scoped_wire_success_reaches_native_managed_terminal_settlement(product):
    c, admission = product.controller, product.admission
    collector = get_trace_collector()
    from auto_coder.managed_work_settlement import reconcile_managed_delivery

    with development_pr_scope(admission), collector.start_execution(REPOSITORY, "pr", 31, origin="ordinary-explicit-process-issues"):
        with patch("auto_coder.managed_work_settlement.reconcile_managed_delivery", wraps=reconcile_managed_delivery) as settlement:
            assert c.run() is True
            terminal = c.env.work.work(REPOSITORY, 17).terminal
            assert terminal is not None and terminal.kind == "delivered"
            assert terminal.target.sha == c.head
            assert terminal.result_sha == c.client.pr["merge_commit_sha"]
            settlement.assert_called_once_with(c.client, terminal)
        effect = c.store.get(c.identity).effect(EffectName.MERGE)
        assert effect.state is EffectState.CONFIRMED_COMPLETE
        assert effect.receipt.target_head_sha == c.head
        assert effect.receipt.merge_commit_sha == terminal.result_sha
        assert any(row["state"] == "closed" and row["merged"] is True for row in product.observations)
        # The terminal read context has ended. Admission still refuses closed PRs.
        with pytest.raises(DevelopmentAdmissionRefused):
            c.client.get_pull_request_metadata_strict(REPOSITORY, 31)
        with development_merge_observation(REPOSITORY, 31, c.store), pytest.raises(DevelopmentAdmissionRefused):
            admission.require(REPOSITORY, 31, c.client.pr)
        # Repeating native finalization is observation only, never another PUT.
        assert pr_processor._finalize_merge_success(REPOSITORY, 31, c.config.MERGE_METHOD, c.client) is True
        assert c.run() is False
    assert c.sends == [c.head] and c.methods == ["squash"]
    events = collector.get_snapshot(repository=REPOSITORY, item_type="pr", item_number=31).events
    assert any(event.stage_id == "pr.merge-delivery" and event.outcome == Outcome.COMPLETED.value for event in events)


@pytest.mark.parametrize("fault", ["head", "base", "closed", "draft", "repo"])
def test_terminal_observation_never_admits_a_closed_or_changed_target_before_effect(product, fault):
    c = product.controller
    if fault == "head":
        c.client.pr["head"]["sha"] = "f" * 40
    elif fault == "base":
        c.client.pr["base"]["ref"] = "release"
    elif fault == "repo":
        c.client.pr["base"]["repo"]["full_name"] = "other/repo"
    elif fault == "draft":
        c.client.pr["draft"] = True
    else:
        c.client.pr.update(state="closed", merged=False)
    with development_pr_scope(product.admission):
        assert c.run() is False
    assert c.sends == []
    assert c.store.get(c.identity) is None
    assert c.env.work.work(REPOSITORY, 17).terminal is None
    assert c.env.work.work(REPOSITORY, 17).reservation is None


@pytest.mark.parametrize("fault", ["head", "base", "repo", "closed", "receipt", "missing-receipt"])
def test_confirmed_delivery_needs_matching_terminal_readback_before_settlement(product, fault):
    c = product.controller
    product.fault.value = fault
    with development_pr_scope(product.admission):
        assert c.run() is False
        assert c.env.work.work(REPOSITORY, 17).terminal is None
        assert c.store.get(c.identity).effect(EffectName.MERGE).state is EffectState.CONFIRMED_COMPLETE
        # Native reconciliation may finish once authoritative readback is available.
        product.fault.value = ""
        assert pr_processor._finalize_merge_success(REPOSITORY, 31, c.config.MERGE_METHOD, c.client) is True
    assert c.env.work.work(REPOSITORY, 17).terminal.result_sha == c.client.pr["merge_commit_sha"]
    assert c.sends == [c.head]


@pytest.mark.parametrize("fault", ["", "head", "base", "closed", "missing-receipt"])
def test_correlated_unknown_delivery_uses_native_receipt_reconciliation_without_resend(product, fault):
    c = product.controller
    c.hide_receipt = True
    with development_pr_scope(product.admission):
        assert c.run() is False
        assert c.store.get(c.identity).effect(EffectName.MERGE).state is EffectState.DELIVERY_UNKNOWN
        assert c.env.work.work(REPOSITORY, 17).terminal is None
        product.fault.value = fault
        policy = ProductMergePolicy(c.env.verifier(), c.store)
        result = policy.reconcile(REPOSITORY, 31)
        if fault:
            assert result.status == "pending"
            assert c.env.work.work(REPOSITORY, 17).terminal is None
            assert c.store.get(c.identity).effect(EffectName.MERGE).state is EffectState.DELIVERY_UNKNOWN
            product.fault.value = ""
            result = policy.reconcile(REPOSITORY, 31)
        assert result.status == "delivered"
        effect = c.store.get(c.identity).effect(EffectName.MERGE)
        assert effect.state is EffectState.CONFIRMED_COMPLETE
        assert effect.receipt.confirmation_source is ConfirmationSource.STATE_OBSERVATION
        assert effect.receipt.target_head_sha == c.head
        assert effect.receipt.merge_commit_sha == c.client.pr["merge_commit_sha"]
        assert policy.reconcile(REPOSITORY, 31) == result
        assert c.run() is False
    assert c.sends == [c.head] and c.methods == ["squash"]


@pytest.mark.parametrize("proof", ["absent", "unsent", "wrong-head", "foreign-target", "short-receipt", "unknown"])
def test_terminal_reads_need_a_correlated_full_native_receipt(product, tmp_path, proof):
    c = product.controller
    c.client.pr.update(state="closed", merged=True, merge_commit_sha="d" * 40)
    store = MergeOperationStore(tmp_path / "unrelated-operations.db")
    identity = MergeOperationIdentity("https://api.github.com", REPOSITORY, 32 if proof == "foreign-target" else 31)
    head = "f" * 40 if proof == "wrong-head" else c.head
    if proof != "absent":
        store.get_or_create(identity, expected_head_sha=head, merge_method="squash", approval_credential_role="reviewer", reviewer_identity="", needs_approval=False)
        if proof != "unsent":
            attempt = store.reserve_attempt(identity, EffectName.MERGE)
            if proof == "unknown":
                store.record_delivery_unknown(identity, EffectName.MERGE, attempt.attempt_id, attempt.generation)
            else:
                receipt = EffectReceipt(ConfirmationSource.OWN_RESPONSE, target_head_sha=head, merge_commit_sha="short" if proof == "short-receipt" else "d" * 40)
                store.record_confirmed_complete(identity, EffectName.MERGE, attempt.attempt_id, attempt.generation, receipt)
    with development_pr_scope(product.admission), development_merge_observation(REPOSITORY, 31, store), pytest.raises(DevelopmentAdmissionRefused):
        c.client.get_pull_request_metadata_strict(REPOSITORY, 31)
    assert c.sends == []
    assert c.env.work.work(REPOSITORY, 17).terminal is None
