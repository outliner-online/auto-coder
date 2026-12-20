from pathlib import Path
from unittest.mock import MagicMock

from auto_coder.automation_config import AutomationConfig
from auto_coder.execution_trace import get_trace_collector
from auto_coder.issue_processor import _dispatch_issue_candidates
from auto_coder.issue_stage_routing import ImplementationRetryRequest
from auto_coder.specification_repository import ResolvedRepositoryIdentity, SpecificationPairStore, SpecificationRepositoryAdmission, resolve_specification_pair


def test_product_head_identity_distinguishes_pinned_product_from_registered_fork():
    product = ResolvedRepositoryIdentity("owner/app", 1, "main")
    assert product.matches_pr_head("owner/app", {"full_name": "owner/app", "id": 1})
    assert not product.matches_pr_head("owner/app", {"full_name": "owner/app", "id": True})
    assert not product.matches_pr_head("owner/app", {"full_name": "other/app", "id": 1})
    assert not product.matches_pr_head("OWNER/app", {"full_name": "OWNER/app", "id": 4})
    assert product.matches_pr_head("other/app", {"full_name": "other/app", "id": 4})
    assert ResolvedRepositoryIdentity("owner/app", None, "main").matches_pr_head("owner/app", {"full_name": "owner/app"})


class RepositoryClient:
    def __init__(self) -> None:
        self.repositories = {
            "owner/app": {"id": 1, "full_name": "owner/app", "default_branch": "main"},
            "owner/renamed-app": {"id": 1, "full_name": "owner/renamed-app", "default_branch": "main"},
            "other/app": {"id": 4, "full_name": "other/app", "default_branch": "main"},
            "owner/specs": {"id": 2, "full_name": "owner/specs", "default_branch": "trunk"},
            "owner/specs-alias": {"id": 2, "full_name": "owner/specs", "default_branch": "trunk"},
            "other/specs": {"id": 3, "full_name": "other/specs", "default_branch": "next"},
        }
        self.branches = {("owner/app", "main"), ("owner/renamed-app", "main"), ("other/app", "main"), ("owner/specs", "trunk"), ("other/specs", "next")}

    def get_repository(self, name: str):
        return self.repositories[name]

    def get_repository_branch(self, name: str, branch: str):
        if (name, branch) not in self.branches:
            raise KeyError(f"missing branch {name}:{branch}")
        return {"name": branch}


def test_resolver_verifies_distinct_repositories_and_branches() -> None:
    client = RepositoryClient()
    result = resolve_specification_pair(client, "owner/app", "main", "owner/specs")

    assert result.available
    assert result.pair is not None
    assert result.pair.implementation.repository_id == 1
    assert result.pair.specification.canonical_name == "owner/specs"
    assert result.pair.specification.target_branch == "trunk"


def test_resolver_fails_closed_for_missing_same_or_unavailable_configuration() -> None:
    client = RepositoryClient()

    assert "not configured" in resolve_specification_pair(client, "owner/app", "main", None).diagnostic
    assert "must be distinct" in resolve_specification_pair(client, "owner/app", "main", "owner/app").diagnostic
    assert "missing branch" in resolve_specification_pair(client, "owner/app", "missing", "owner/specs").diagnostic
    assert "unavailable" in resolve_specification_pair(client, "owner/app", "main", "owner/absent").diagnostic


def test_store_keeps_original_pair_when_configuration_changes(tmp_path: Path) -> None:
    client = RepositoryClient()
    store = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    original = resolve_specification_pair(client, "owner/app", "main", "owner/specs").pair
    changed = resolve_specification_pair(client, "owner/app", "main", "other/specs").pair
    assert original is not None and changed is not None

    assert store.bind(42, "0", original) == original
    assert store.bind(42, "0", changed) == original
    reopened = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    assert reopened.read("owner/app", 42, "0") == original
    assert reopened.bind(43, "0", changed) == changed


def test_retry_attempt_recovers_active_issue_pair_after_configuration_change(tmp_path: Path) -> None:
    client = RepositoryClient()
    store = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    admission = SpecificationRepositoryAdmission(client, store)
    original = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=44,
        attempt_id="0",
        specification_repository="owner/specs",
    )

    retry = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="changed",
        issue_number=44,
        attempt_id="1",
        specification_repository="other/specs",
        specification_branch="next",
        require_recorded_pair=True,
    )

    assert retry == original


def test_retry_recovers_pair_when_repository_name_casing_changes(tmp_path: Path) -> None:
    store = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    admission = SpecificationRepositoryAdmission(RepositoryClient(), store)
    original = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=45,
        attempt_id="0",
        specification_repository="owner/specs",
    )

    recovered = admission.admit(
        implementation_repository="OWNER/APP",
        implementation_branch="changed",
        issue_number=45,
        attempt_id="1",
        specification_repository=None,
        require_recorded_pair=True,
    )

    assert recovered == original


def test_admission_recovers_active_pair_when_implementation_repository_is_renamed(tmp_path: Path) -> None:
    store = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    admission = SpecificationRepositoryAdmission(RepositoryClient(), store)
    original = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=451,
        attempt_id="0",
        specification_repository="owner/specs",
    )

    reopened = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    recovered = SpecificationRepositoryAdmission(RepositoryClient(), reopened).admit(
        implementation_repository="owner/renamed-app",
        implementation_branch="main",
        issue_number=451,
        attempt_id="1",
        specification_repository="other/specs",
        specification_branch="next",
    )
    retry = SpecificationRepositoryAdmission(RepositoryClient(), reopened).admit(
        implementation_repository="owner/renamed-app",
        implementation_branch="changed",
        issue_number=451,
        attempt_id="2",
        specification_repository=None,
        require_recorded_pair=True,
    )

    assert recovered == original
    assert retry == original
    assert reopened.read("owner/renamed-app", 451, "1", implementation_repository_id=1) == original.pair


def test_admission_rejects_recorded_pair_when_repository_name_is_reused(tmp_path: Path) -> None:
    client = RepositoryClient()
    store = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    admission = SpecificationRepositoryAdmission(client, store)
    original = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=452,
        attempt_id="0",
        specification_repository="owner/specs",
    )
    assert original.available
    client.repositories["owner/app"] = {
        "id": 99,
        "full_name": "owner/app",
        "default_branch": "main",
    }

    reused_name = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=452,
        attempt_id="1",
        specification_repository="other/specs",
        specification_branch="next",
    )

    assert not reused_name.available
    assert reused_name.pair is None
    assert "implementation repository identity conflicts" in reused_name.diagnostic


def test_canonical_specification_alias_cannot_be_bound_to_another_implementation(tmp_path: Path) -> None:
    admission = SpecificationRepositoryAdmission(RepositoryClient(), SpecificationPairStore(tmp_path / "bindings.sqlite3"))
    configured_ownership = (("owner/app", "owner/specs-alias"), ("other/app", "owner/specs"))
    first = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=46,
        attempt_id="0",
        specification_repository="owner/specs-alias",
        configured_ownership=configured_ownership,
    )
    conflicting = admission.admit(
        implementation_repository="other/app",
        implementation_branch="main",
        issue_number=47,
        attempt_id="0",
        specification_repository="owner/specs",
        configured_ownership=configured_ownership,
    )

    assert not first.available
    assert not conflicting.available
    assert "assigned to both" in first.diagnostic
    assert conflicting.diagnostic == first.diagnostic


def test_same_issue_number_in_different_implementation_repositories_isolated(tmp_path: Path) -> None:
    store = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    first = resolve_specification_pair(RepositoryClient(), "owner/app", "main", "owner/specs").pair
    assert first is not None
    store.bind(7, "0", first)

    assert store.read("other/app", 7, "0") is None


def test_admission_fails_before_binding_and_recovers_original_pair(tmp_path: Path) -> None:
    client = RepositoryClient()
    store = SpecificationPairStore(tmp_path / "bindings.sqlite3")
    admission = SpecificationRepositoryAdmission(client, store)

    unavailable = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=9,
        attempt_id="0",
        specification_repository=None,
    )
    assert not unavailable.available
    assert store.read("owner/app", 9, "0") is None

    accepted = admission.admit(
        implementation_repository="owner/app",
        implementation_branch="main",
        issue_number=9,
        attempt_id="0",
        specification_repository="owner/specs",
    )
    assert accepted.available

    recovered = SpecificationRepositoryAdmission(client, SpecificationPairStore(tmp_path / "bindings.sqlite3")).admit(
        implementation_repository="owner/app",
        implementation_branch="changed-after-admission",
        issue_number=9,
        attempt_id="0",
        specification_repository="other/specs",
        configuration_conflict="new configuration conflict",
    )
    assert recovered == accepted


def test_configured_ordinary_entry_binds_and_exposes_pair_after_restart(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    (config_home / "config.toml").write_text(
        '[repository."owner/app".specification]\nrepository = "owner/specs"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    observed = []

    def dispatch(_composition, request):
        observed.append(request.specification_pair)
        return MagicMock()

    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)
    config = AutomationConfig(repo_name="owner/app")

    _dispatch_issue_candidates("owner/app", {"number": 23}, config, RepositoryClient(), ["codex"])

    assert observed[0] is not None
    reopened = SpecificationPairStore(config_home / "specification_repository_bindings.sqlite3")
    assert reopened.read("owner/app", 23, "0") == observed[0]


def test_production_retry_entry_keeps_original_pair_across_attempt_id(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    config_path = config_home / "config.toml"
    config_path.write_text('[repository."owner/app".specification]\nrepository = "owner/specs"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    observed = []

    def dispatch(_composition, request):
        observed.append(request.specification_pair)
        return MagicMock()

    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)
    _dispatch_issue_candidates("owner/app", {"number": 26}, AutomationConfig(repo_name="owner/app"), RepositoryClient(), ["codex"])
    config_path.write_text('[repository."owner/app".specification]\nrepository = "other/specs"\ntarget_branch = "next"\n', encoding="utf-8")
    retry = ImplementationRetryRequest("request-1", "owner/app", 26, "generation-1", "retry-1", "owned", "execution-1")
    monkeypatch.setattr("auto_coder.issue_processor._durable_retry_authority", lambda *_args: retry)

    _dispatch_issue_candidates("owner/app", {"number": 26}, AutomationConfig(repo_name="owner/app"), RepositoryClient(), ["codex"], retry_authority=retry)

    assert observed[1] == observed[0]
    assert observed[1].specification.canonical_name == "owner/specs"
    assert observed[1].specification.target_branch == "trunk"


def test_production_admission_recovers_active_pair_after_implementation_repository_rename(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    config_path = config_home / "config.toml"
    config_path.write_text('[repository."owner/app".specification]\nrepository = "owner/specs"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    observed = []

    def dispatch(_composition, request):
        observed.append(request.specification_pair)
        return MagicMock()

    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)
    client = RepositoryClient()
    _dispatch_issue_candidates("owner/app", {"number": 261}, AutomationConfig(repo_name="owner/app"), client, ["codex"])

    config_path.write_text(
        '[repository."owner/renamed-app".specification]\nrepository = "other/specs"\ntarget_branch = "next"\n',
        encoding="utf-8",
    )
    _dispatch_issue_candidates(
        "owner/renamed-app",
        {"number": 261},
        AutomationConfig(repo_name="owner/renamed-app"),
        client,
        ["codex"],
    )
    retry = ImplementationRetryRequest(
        "request-renamed",
        "owner/renamed-app",
        261,
        "generation-renamed",
        "retry-renamed",
        "owned",
        "execution-renamed",
    )
    monkeypatch.setattr("auto_coder.issue_processor._durable_retry_authority", lambda *_args: retry)
    _dispatch_issue_candidates(
        "owner/renamed-app",
        {"number": 261},
        AutomationConfig(repo_name="owner/renamed-app"),
        client,
        ["codex"],
        retry_authority=retry,
    )

    assert observed[1] == observed[0]
    assert observed[2] == observed[0]
    assert observed[1].implementation.canonical_name == "owner/app"
    assert observed[1].specification.canonical_name == "owner/specs"
    reopened = SpecificationPairStore(config_home / "specification_repository_bindings.sqlite3")
    assert reopened.read("owner/renamed-app", 261, "0", implementation_repository_id=1) == observed[0]


def test_production_admission_defers_when_implementation_repository_name_is_reused(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    config_path = config_home / "config.toml"
    config_path.write_text(
        '[repository."owner/app".specification]\nrepository = "owner/specs"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    observed = []

    def dispatch(_composition, request):
        observed.append(request.specification_pair)
        return MagicMock()

    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)
    client = RepositoryClient()

    _dispatch_issue_candidates(
        "owner/app",
        {"number": 262},
        AutomationConfig(repo_name="owner/app"),
        client,
        ["codex"],
    )
    client.repositories["owner/app"] = {
        "id": 99,
        "full_name": "owner/app",
        "default_branch": "main",
    }
    config_path.write_text(
        '[repository."owner/app".specification]\nrepository = "other/specs"\ntarget_branch = "next"\n',
        encoding="utf-8",
    )

    reused_name = _dispatch_issue_candidates(
        "owner/app",
        {"number": 262},
        AutomationConfig(repo_name="owner/app"),
        client,
        ["codex"],
    )

    assert reused_name.result.outcome.value == "deferred"
    assert "implementation repository identity conflicts" in reused_name.result.diagnostic
    assert len(observed) == 1
    assert observed[0].implementation.repository_id == 1
    assert observed[0].specification.canonical_name == "owner/specs"


def test_production_admission_defers_when_retained_binding_identity_is_ambiguous(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    config_path = config_home / "config.toml"
    config_path.write_text(
        '[repository."owner/app".specification]\nrepository = "owner/specs"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    observed = []

    def dispatch(_composition, request):
        observed.append(request.specification_pair)
        return MagicMock()

    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)
    client = RepositoryClient()

    _dispatch_issue_candidates(
        "owner/app",
        {"number": 263},
        AutomationConfig(repo_name="owner/app"),
        client,
        ["codex"],
    )
    retained = SpecificationPairStore(config_home / "specification_repository_bindings.sqlite3").read("owner/app", 263, "0")
    assert retained is not None
    client.repositories["owner/app"] = {
        "id": 1,
        "full_name": "ambiguous-name",
        "default_branch": "main",
    }
    config_path.write_text(
        '[repository."owner/app".specification]\nrepository = "other/specs"\ntarget_branch = "next"\n',
        encoding="utf-8",
    )

    ambiguous = _dispatch_issue_candidates(
        "owner/app",
        {"number": 263},
        AutomationConfig(repo_name="owner/app"),
        client,
        ["codex"],
    )

    assert ambiguous.result.outcome.value == "deferred"
    assert "ambiguous canonical identity" in ambiguous.result.diagnostic
    assert len(observed) == 1
    assert SpecificationPairStore(config_home / "specification_repository_bindings.sqlite3").read("owner/app", 263, "0") == retained


def test_production_retry_with_missing_record_defers_without_rebinding_current_configuration(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    config_path = config_home / "config.toml"
    config_path.write_text('[repository."owner/app".specification]\nrepository = "owner/specs"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    observed = []

    def dispatch(_composition, request):
        observed.append(request.specification_pair)
        return MagicMock()

    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)
    client = MagicMock(wraps=RepositoryClient())
    _dispatch_issue_candidates("owner/app", {"number": 50}, AutomationConfig(repo_name="owner/app"), client, ["codex"])
    assert len(observed) == 1
    binding_path = config_home / "specification_repository_bindings.sqlite3"
    binding_path.unlink()
    config_path.write_text(
        '[repository."owner/app".specification]\nrepository = "other/specs"\ntarget_branch = "next"\n',
        encoding="utf-8",
    )
    retry = ImplementationRetryRequest("request-missing", "owner/app", 50, "generation-1", "retry-missing", "owned", "execution-1")
    monkeypatch.setattr("auto_coder.issue_processor._durable_retry_authority", lambda *_args: retry)
    client.reset_mock()

    result = _dispatch_issue_candidates(
        "owner/app",
        {"number": 50},
        AutomationConfig(repo_name="owner/app"),
        client,
        ["codex"],
        retry_authority=retry,
    )

    assert result.result.outcome.value == "deferred"
    assert "recorded specification repository pair is missing" in result.result.diagnostic
    assert len(observed) == 1
    assert observed[0].specification.canonical_name == "owner/specs"
    assert SpecificationPairStore(binding_path).read("owner/app", 50, "retry-missing") is None
    client.get_repository.assert_called_once_with("owner/app")
    client.get_repository_branch.assert_not_called()


def test_configured_ordinary_entry_stops_before_dispatch_when_pair_unavailable(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    (config_home / "config.toml").write_text(
        '[repository."owner/app".specification]\nrepository = "owner/missing"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    dispatch = MagicMock()
    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)

    result = _dispatch_issue_candidates("owner/app", {"number": 24}, AutomationConfig(repo_name="owner/app"), RepositoryClient(), ["codex"])

    assert result.result.outcome.value == "deferred"
    assert "unavailable" in result.result.diagnostic
    dispatch.assert_not_called()


def test_production_admission_rejects_canonical_specification_alias_shared_by_two_repositories(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    (config_home / "config.toml").write_text(
        '[repository."owner/app".specification]\nrepository = "owner/specs-alias"\n' '[repository."other/app".specification]\nrepository = "owner/specs"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    dispatch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)
    client = RepositoryClient()

    _dispatch_issue_candidates("owner/app", {"number": 48}, AutomationConfig(repo_name="owner/app"), client, ["codex"])
    conflicting = _dispatch_issue_candidates("other/app", {"number": 49}, AutomationConfig(repo_name="other/app"), client, ["codex"])

    assert dispatch.call_count == 0
    assert conflicting.result.outcome.value == "deferred"
    assert "assigned to both" in conflicting.result.diagnostic


def test_requirements_bearing_ordinary_entry_requires_configuration(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    dispatch = MagicMock()
    monkeypatch.setattr("auto_coder.issue_processor.OrdinaryIssueAdapterComposition.dispatch", dispatch)

    result = _dispatch_issue_candidates(
        "owner/app",
        {
            "number": 25,
            "body": "## Objective\n\nDeliver the requested behavior.\n\n## Requirements\n\nREQ-001: Do the work.\n",
        },
        AutomationConfig(repo_name="owner/app"),
        RepositoryClient(),
        ["codex"],
    )

    assert result.result.outcome.value == "deferred"
    assert "not configured" in result.result.diagnostic
    dispatch.assert_not_called()


def test_production_entry_carries_verified_pair_into_downstream_dispatch(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / ".auto-coder"
    config_home.mkdir()
    (config_home / "config.toml").write_text(
        '[repository."owner/app".specification]\nrepository = "owner/specs"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    collector = get_trace_collector()
    collector.clear()
    observed = []

    def controlled_provider(*_args, **kwargs):
        observed.append(kwargs["specification_pair"])
        return []

    monkeypatch.setattr("auto_coder.issue_processor._process_issue_codex_cloud_mode", controlled_provider)

    from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair
    from tests.issue_execution_support import adopt_issue, invoke_adopted

    verified = ResolvedSpecificationPair(ResolvedRepositoryIdentity("owner/app", 1, "main"), ResolvedRepositoryIdentity("owner/specs", 2, "trunk"), "owner/specs")
    adopt_issue("owner/app", 27, pair=verified)
    result = invoke_adopted(
        _dispatch_issue_candidates,
        "owner/app",
        {"number": 27, "body": "## Requirements\nREQ-001: Do the work.\n"},
        AutomationConfig(repo_name="owner/app"),
        RepositoryClient(),
        ["codex-cloud"],
    )

    assert result.result.outcome.value == "indeterminate", result.result.diagnostic
    assert len(observed) == 1
    assert observed[0].specification.canonical_name == "owner/specs"
    assert observed[0].specification.target_branch == "trunk"
    selection = [event for event in collector.get_snapshot().events if event.stage_id == "issue.dispatch.selection"]
    assert len(selection) == 1
    assert selection[0].facts["implementation_repository"] == "owner/app"
    assert selection[0].facts["implementation_branch"] == "main"
    assert selection[0].facts["specification_repository"] == "owner/specs"
    assert selection[0].facts["specification_branch"] == "trunk"
    reopened = SpecificationPairStore(config_home / "specification_repository_bindings.sqlite3")
    assert reopened.read("owner/app", 27, "0") is not None


def test_production_entry_without_configuration_never_reaches_downstream_dispatch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    collector = get_trace_collector()
    collector.clear()

    result = _dispatch_issue_candidates(
        "owner/app",
        {
            "number": 28,
            "body": "## Objective\n\nDo the work.\n",
        },
        AutomationConfig(repo_name="owner/app"),
        RepositoryClient(),
        ["unsupported-provider"],
    )

    assert result.result.outcome.value == "deferred"
    assert "not configured" in result.result.diagnostic
    assert not [event for event in collector.get_snapshot().events if event.stage_id == "issue.dispatch.selection"]
