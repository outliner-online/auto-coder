"""Retained Issue-body validation settings cannot authorize dispatch after cutover."""

from unittest.mock import Mock

import pytest

from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_issue_intake import NEW, installation, run
from tests.test_managed_specification_workflow import PRODUCT


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("historical_state", ["ready", "blocked"])
def test_legacy_specification_setting_cannot_bypass_formal_adoption(tmp_path, monkeypatch, _use_real_commands, enabled, historical_state):
    env = installation(tmp_path, monkeypatch)
    env.config.issue_specification_validation = enabled
    raw = env.github.issues[7]
    raw.update(created_at=NEW, updated_at=NEW, labels=[{"name": "implementation-ready"}])
    raw["body"] += "\n## Requirements\nREQ-001: Preserve this historical body.\n"
    original = raw["body"]
    historical = env.engine._get_specification_validator(PRODUCT)
    from auto_coder.requirement_contract import build_normative_issue_manifest
    from auto_coder.specification_analyzer import SpecificationAnalysisResult

    historical.analyzer = Mock(return_value=SpecificationAnalysisResult(historical_state.upper()))
    manifest = build_normative_issue_manifest(7, raw["title"], original)
    decision = historical.decide(manifest, raw["title"], original)
    historical.store.save(decision)
    persisted = historical.store.path.read_bytes()
    assert decision.verdict == historical_state.upper()
    historical.analyzer.reset_mock()
    provider = Mock()
    env.engine._process_single_candidate_reserved = provider
    result = run(env)
    assert not result.success and "adoption" in result.target_reason, result
    assert len(env.planning.pulls) == 1 and not WorkStateStore().work(PRODUCT, 7).adopted
    assert raw["body"] == original
    assert historical.store.path.read_bytes() == persisted
    historical.analyzer.assert_not_called()
    provider.assert_not_called()
