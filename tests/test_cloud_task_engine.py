"""Configured supported-provider transport resolution."""

from unittest.mock import Mock

from auto_coder.cloud_task_engine import CloudTaskEngine


def test_injected_routine_resolution_preserves_backend_identity():
    client_type = type("ClaudeRoutineClient", (), {})
    first, second = client_type(), client_type()
    first.backend_name, second.backend_name = "first", "second"
    engine = CloudTaskEngine(clients=[first, second])
    assert engine.get_client_for_provider("claude-routine", "o/r", "second") is second
    assert engine.get_client_for_provider("claude-routine", "o/r", "missing") is None


def test_retired_and_unknown_providers_do_not_resolve_or_start_work():
    client = type("JulesClient", (), {})()
    client.list_tasks = Mock(side_effect=AssertionError("unexpected task discovery"))
    engine = CloudTaskEngine(clients=[client])
    assert engine.get_client_for_provider("jules", "o/r") is None
    assert CloudTaskEngine().get_client_for_provider("unsupported", "o/r") is None
    client.list_tasks.assert_not_called()
