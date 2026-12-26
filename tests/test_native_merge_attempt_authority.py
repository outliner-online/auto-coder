"""Correlate final role-specific authorization and the controller's native merge attempt."""

import sqlite3
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest

from auto_coder.github_controller_auth import ControllerCredential, ControllerIdentity
from auto_coder.merge_operation_adapter import AdapterOutcomeKind, MergeOperationAdapterError, attempt_merge, controller_merge_sender
from auto_coder.merge_operation_state import EffectName, EffectState
from auto_coder.util.gh_cache import GitHubClient
from tests.test_merge_operation_adapter import OWNER_REPO, Clock, create_operation, make_governor, make_identity, make_store, routing_handler, wired


@pytest.mark.parametrize("refuse", [False, True])
@pytest.mark.parametrize("role,app", [("implementation", False), ("implementation", True), ("specification", True)])
def test_exact_reserved_attempt_authorized_after_the_existing_guard_and_before_the_put(tmp_path, refuse, role, app):
    store = make_store(tmp_path)
    identity = make_identity()
    operation = create_operation(store, identity, needs_approval=False)
    scope = role + ":workflow-binding"
    specification = role == "specification"
    provider = Mock()
    provider.credential_for.return_value = ControllerCredential("installation-test-token", "app", repository=identity.repository, permissions=(("contents", "write"),), app_id=501, installation_id=12)
    provider.identity_for.return_value = ControllerIdentity("controller[bot]", account_id=502, app_id=501)
    client = GitHubClient(auth_provider=provider, repository=identity.repository) if app else GitHubClient(token="personal-test-token")
    token, sender = controller_merge_sender(client, identity.repository, require_app=specification)
    seen = []

    def authorize(target, generation, attempt_id):
        current = make_store(tmp_path).get(target)
        effect = current.effect(EffectName.MERGE)
        assert (target, generation, attempt_id) == (identity, operation.generation, effect.attempt_id)
        assert effect.generation == generation and effect.state is EffectState.RUNNING
        assert make_store(tmp_path).get_attempt(target, EffectName.MERGE, generation, attempt_id).attempt_scope == scope
        assert seen == ["existing-guard"]
        seen.append("role-guard")
        if refuse:
            raise ValueError("adoption was superseded")

    def send(request):
        assert seen == ["existing-guard", "role-guard"]
        assert request.headers["authorization"].split()[-1] == ("installation-test-token" if app else "personal-test-token")
        seen.append("put")
        return httpx.Response(200, json={"merged": True, "sha": "result"})

    handler, calls = routing_handler(on_merge=send)
    with wired(make_governor(tmp_path, Clock()), handler):
        kwargs = {"new_effect_authorizer": lambda: seen.append("existing-guard"), "attempt_authorizer": authorize, "attempt_scope": scope, "sender_binding": sender}
        if refuse:
            with pytest.raises(ValueError, match="adoption was superseded"):
                attempt_merge(store, token, identity, **kwargs)
        else:
            result = attempt_merge(store, token, identity, **kwargs)
            assert result.kind is (AdapterOutcomeKind.INDETERMINATE if specification else AdapterOutcomeKind.CONFIRMED_COMPLETE)
            again = attempt_merge(store, token, identity, **kwargs)
            assert again.kind is AdapterOutcomeKind.ALREADY_SATISFIED
    effect = make_store(tmp_path).get(identity).effect(EffectName.MERGE)
    expected_success = EffectState.DELIVERY_UNKNOWN if specification else EffectState.CONFIRMED_COMPLETE
    assert effect.state is (EffectState.CONFIRMED_UNSENT if refuse else expected_success)
    assert make_store(tmp_path).get_attempt(identity, EffectName.MERGE, effect.generation, effect.attempt_id).attempt_scope == scope
    assert seen == (["existing-guard", "role-guard"] if refuse else ["existing-guard", "role-guard", "put"])
    assert len(calls["merge"]) == (0 if refuse else 1)


def test_existing_guard_refusal_prevents_attempt_authorizer_and_put(tmp_path):
    store = make_store(tmp_path)
    identity = make_identity()
    create_operation(store, identity, needs_approval=False)

    def refuse():
        raise RuntimeError("existing freshness check failed")

    role_guard = Mock()
    handler, calls = routing_handler()
    with wired(make_governor(tmp_path, Clock()), handler), pytest.raises(RuntimeError, match="existing freshness check failed"):
        attempt_merge(store, "controller", identity, new_effect_authorizer=refuse, attempt_authorizer=role_guard)
    role_guard.assert_not_called()
    assert not calls["merge"] and store.get(identity).effect(EffectName.MERGE).state is EffectState.CONFIRMED_UNSENT


def test_personal_controller_merge_uses_existing_repository_token():
    assert controller_merge_sender(GitHubClient(token="personal"), OWNER_REPO) == ("personal", None)


@pytest.mark.parametrize("fault", ["", "repo", "origin", "identity", "missing-installation"])
def test_app_merge_sender_is_bound_to_current_controller_and_exact_target(monkeypatch, fault):
    credential = ControllerCredential("scoped-token", "app", repository=OWNER_REPO, app_id=501, installation_id=12)
    if fault == "repo":
        credential = replace(credential, repository="other/repository")
    elif fault == "origin":
        credential = replace(credential, api_origin="https://other.example")
    elif fault == "missing-installation":
        credential = replace(credential, installation_id=None)
    provider = Mock()
    provider.credential_for.return_value = credential
    github = GitHubClient(auth_provider=provider, repository=OWNER_REPO)
    monkeypatch.setattr(github, "get_authenticated_controller_identity", lambda repo: ControllerIdentity("controller[bot]", app_id=502 if fault == "identity" else 501))
    if fault:
        with pytest.raises(MergeOperationAdapterError):
            controller_merge_sender(github, OWNER_REPO)
    else:
        token, sender = controller_merge_sender(github, OWNER_REPO)
        assert token == "scoped-token" and sender is not None
        assert sender.valid_for(make_identity(), EffectName.MERGE)
        assert (sender.app_id, sender.installation_id, sender.bot_login) == (501, 12, "controller[bot]")
    provider.credential_for.assert_called_once_with(OWNER_REPO, {"contents": "write"})


def test_scoped_merge_requires_its_authorizer_before_reservation(tmp_path):
    store = make_store(tmp_path)
    identity = make_identity()
    create_operation(store, identity, needs_approval=False)
    with pytest.raises(MergeOperationAdapterError, match="final attempt authorizer"):
        attempt_merge(store, "controller", identity, attempt_scope="implementation:some-binding")
    assert store.get(identity).effect(EffectName.MERGE).state is EffectState.NOT_ATTEMPTED


def test_pre_upgrade_unknown_attempt_keeps_no_proof_of_a_managed_claim(tmp_path):
    store = make_store(tmp_path)
    identity = make_identity()
    create_operation(store, identity, needs_approval=False)
    old = store.reserve_attempt(identity, EffectName.MERGE)
    assert old.granted
    with sqlite3.connect(tmp_path / "merge_ops.db") as db:
        db.execute("ALTER TABLE merge_operation_effect_attempts DROP COLUMN attempt_scope")
    reopened = make_store(tmp_path)
    reopened.recover_after_restart()
    assert reopened.get(identity).effect(EffectName.MERGE).state is EffectState.DELIVERY_UNKNOWN
    assert reopened.get_attempt(identity, EffectName.MERGE, old.generation, old.attempt_id).attempt_scope == ""
