"""Review-only absence reuse through the real HTTP cache and captured wire transport."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from types import SimpleNamespace

import httpx
import pytest

from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.issue_context import IssueOracleResolution, VerifiedIssueOracle, get_linked_issues_context
from auto_coder.util import gh_cache
from auto_coder.util.github_request_outcome import GitHubApiOutcome, GitHubRequestError


@dataclass
class ReviewWire:
    client: gh_cache.GitHubClient
    requests: list[httpx.Request] = field(default_factory=list)
    revision: str = "2026-12-09T13:00:00Z"
    body: str = "Child contract."
    parent: int | None = None
    parent_status: int = 404
    child_status: int = 200
    timeout: bool = False
    null_parent: bool = False
    now: float = 100.0
    invalidate_during_parent: bool = False

    def respond(self, request):
        self.requests.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/sub_issues"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/parent"):
            if self.invalidate_during_parent:
                self.client.invalidate_issue_reads_for_adjudication("owner/repo")
            if self.timeout:
                raise httpx.ReadTimeout("controlled parent timeout", request=request)
            if self.parent is not None:
                return httpx.Response(200, json={"number": self.parent})
            if self.null_parent:
                return httpx.Response(200, content=b"null")
            return httpx.Response(self.parent_status, json={"message": "Not Found"})
        number = int(request.url.path.rsplit("/", 1)[-1])
        if number == 99:
            return httpx.Response(200, json={"number": 99, "title": "Background", "body": "Parent context."})
        assert number == 100
        return httpx.Response(self.child_status, headers={"Cache-Control": "max-age=3600"} if self.child_status == 200 else {}, json={"number": 100, "title": "Child", "body": self.body, "updated_at": self.revision})

    @property
    def parent_gets(self):
        return sum(request.url.path.endswith("/parent") for request in self.requests)

    def context(self, repository="owner/repo", *, revision=None):
        # A verified child resolution is the normal renderer input. Read it via
        # the real client/cache, rather than manufacturing a successful parent.
        child = self.client.get_issue_dispatch_snapshot_strict(repository, 100)
        return self.render(repository, revision=revision or child["updated_at"], body=child["body"])

    def render(self, repository="owner/repo", *, revision=None, body=None):
        issue = VerifiedIssueOracle(100, "Child", self.body if body is None else body, updated_at=revision or self.revision)
        return get_linked_issues_context(self.client, repository, resolution=IssueOracleResolution((100,), (issue,)), strict=True)


@pytest.fixture
def wire(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gh_cache, "_local_storage", threading.local())
    captured = ReviewWire(gh_cache.GitHubClient(token="fixture-token"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _transport, request: captured.respond(request))
    monkeypatch.setattr(gh_cache, "time", SimpleNamespace(monotonic=lambda: captured.now, sleep=lambda _: None))
    yield captured
    cached = getattr(gh_cache._local_storage, "client", None)
    if cached is not None:
        cached.close()


@pytest.mark.parametrize("reuse", [False, True], ids=["original-strict-path", "review-only-reuse"])
def test_repeated_context_preserves_text_and_reduces_actual_wire_requests(wire, monkeypatch, reuse):
    if not reuse:
        monkeypatch.setattr(gh_cache.GitHubClient, "get_review_parent_issue_details_strict", None)
    contexts = [wire.context() for _ in range(3)]
    assert contexts == ["Linked Issues Context:\nLinked Issue #100: Child\n\nIssue Description:\nChild contract."] * 3
    assert wire.parent_gets == (1 if reuse else 3)
    assert len(wire.requests) == (2 if reuse else 4)
    assert all("etag" not in request.headers for request in wire.requests)


def test_legacy_parent_fallback_stays_validated_and_read_only(wire):
    wire.body += "\nParent-Issue: #99"
    contexts = [wire.context() for _ in range(3)]
    assert contexts[0] == contexts[1] == contexts[2]
    assert "Parent Issue #99 (CONTEXT ONLY - Parent of #100): Background" in contexts[0]
    assert "Parent Issue Description:\nParent context." in contexts[0]
    assert wire.parent_gets == 1
    assert sum(request.url.path.endswith("/issues/99") for request in wire.requests) == 3


@pytest.mark.parametrize("refresh", ["expiry", "invalidation", "revision", "repository", "credential"])
def test_changed_binding_or_expiry_observes_newly_attached_parent(wire, refresh):
    wire.context()
    wire.parent = 99
    repository = "owner/repo"
    if refresh == "expiry":
        wire.now += 30.0
    elif refresh == "invalidation":
        wire.client.invalidate_issue_reads_for_adjudication(repository)
    elif refresh == "revision":
        wire.revision = "2026-12-09T13:01:00Z"
    elif refresh == "repository":
        repository = "other/repo"
    else:
        wire.client.token = "different-fixture-token"
    context = wire.render(repository)
    assert "Parent Issue Description:\nParent context." in context
    assert wire.parent_gets == 2


def test_hierarchy_admission_reader_does_not_consume_warm_review_absence(wire, tmp_path):
    wire.context()
    wire.parent = 99
    slots = ImplementationSlotRepository("owner/repo", 1, storage_path=tmp_path / "slots.json")
    # Drive the composite generation/parent/children check used by dispatch.
    assert slots._read_issue_hierarchy(wire.client, 100) == (99, ())
    assert wire.parent_gets == 2
    assert "Parent Issue Description:\nParent context." in wire.context()
    assert wire.parent_gets == 3


@pytest.mark.parametrize("failure", ["forbidden", "throttled", "timeout", "null"])
def test_failed_native_parent_reads_never_establish_absence(wire, failure):
    expected = httpx.HTTPStatusError
    if failure == "forbidden":
        wire.parent_status = 403
    elif failure == "throttled":
        wire.parent_status = 429
        expected = GitHubRequestError
    elif failure == "timeout":
        wire.timeout = True
        expected = GitHubRequestError
    else:
        wire.parent_status = 200
        wire.null_parent = True
        expected = ValueError
    for count in (1, 2):
        with pytest.raises(expected) as caught:
            wire.context()
        if failure == "timeout":
            assert caught.value.outcome.classification is GitHubApiOutcome.TRANSPORT_FAILURE
            assert isinstance(caught.value.__cause__, httpx.ReadTimeout)
        elif failure == "throttled":
            assert caught.value.outcome.classification is GitHubApiOutcome.THROTTLED
        elif failure == "forbidden":
            assert caught.value.response.status_code == 403
        else:
            assert str(caught.value) == "GitHub returned a null relationship without a native 404"
        assert wire.parent_gets == count
    wire.timeout = False
    wire.parent = 99
    assert "Parent Issue Description:\nParent context." in wire.context()
    assert wire.parent_gets == 3


def test_absent_child_cannot_establish_parent_absence(wire):
    wire.child_status = 404
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            wire.render()
    assert wire.parent_gets == 0
    assert len(wire.requests) == 2


def test_mismatched_child_revision_cannot_establish_reusable_absence(wire):
    for _ in range(3):
        wire.render(revision="older-revision")
    assert wire.parent_gets == 3


def test_invalidation_during_pair_prevents_storing_old_generation(wire):
    wire.invalidate_during_parent = True
    wire.context()
    wire.invalidate_during_parent = False
    wire.parent = 99
    assert "Parent Issue Description:\nParent context." in wire.context()
    assert wire.parent_gets == 2


def test_reuse_does_not_extend_original_expiry(wire):
    wire.context()
    wire.now += 29.0
    wire.context()
    assert wire.parent_gets == 1
    wire.now += 1.0
    wire.parent = 99
    assert "Parent Issue Description:\nParent context." in wire.context()
    assert wire.parent_gets == 2


def test_strict_parent_reader_preserves_forbidden_failure_while_review_is_warm(wire):
    wire.context()
    wire.parent_status = 403
    with pytest.raises(httpx.HTTPStatusError) as caught:
        wire.client.get_parent_issue_number_strict("owner/repo", 100)
    assert caught.value.response.status_code == 403
    assert wire.parent_gets == 2


def test_pair_uses_one_credential_and_rotation_cannot_inherit_absence(wire):
    @dataclass
    class RotatingCredentials:
        calls: int = 0

        def credential_for(self, repository, permissions):
            self.calls += 1
            assert permissions == {"issues": "read"}
            return ControllerCredential(f"fixture-token-{self.calls}", "app", repository=repository, authority_key="fixture-installation")

    provider = RotatingCredentials()
    wire.client = gh_cache.GitHubClient(auth_provider=provider, repository="owner/repo")
    wire.render()
    assert provider.calls == 1
    assert [request.headers["Authorization"] for request in wire.requests] == ["Bearer fixture-token-1"] * 2
    wire.parent = 99
    assert "Parent Issue Description:\nParent context." in wire.render()
    assert wire.parent_gets == 2
    assert provider.calls == 3  # The second pair, then the separate parent description.
    assert [request.headers["Authorization"] for request in wire.requests[2:4]] == ["Bearer fixture-token-2"] * 2


def test_unknown_revision_never_reuses_absence(wire):
    issue = VerifiedIssueOracle(100, "Child", "Child contract.")
    for _ in range(3):
        get_linked_issues_context(wire.client, "owner/repo", resolution=IssueOracleResolution((100,), (issue,)), strict=True)
    assert wire.parent_gets == 3


@pytest.mark.parametrize("newer_reader", ["strict", "review"])
def test_newer_parent_observation_fences_inflight_review_absence(wire, monkeypatch, newer_reader):
    absent_parent_parsed = threading.Event()
    resume_absent_context = threading.Event()
    validate = gh_cache.GitHubClient._validate_parent_issue_details

    def pause_after_native_absence(repository, number, payload):
        result = validate(repository, number, payload)
        if payload is None:
            absent_parent_parsed.set()
            assert resume_absent_context.wait(10), "The older context was not released"
        return result

    def thread_read(read):
        try:
            return read()
        finally:
            cached = getattr(gh_cache._local_storage, "client", None)
            if cached is not None:
                cached.close()
                del gh_cache._local_storage.client

    monkeypatch.setattr(gh_cache.GitHubClient, "_validate_parent_issue_details", staticmethod(pause_after_native_absence))
    with ThreadPoolExecutor(max_workers=2) as threads:
        older_context = threads.submit(thread_read, wire.context)
        try:
            assert absent_parent_parsed.wait(10), "The actual native 404 was not read"
            assert wire.parent_gets == 1
            wire.parent = 99
            if newer_reader == "strict":
                newer = threads.submit(thread_read, lambda: wire.client.get_parent_issue_details_strict("owner/repo", 100))
                assert newer.result(timeout=10) == {"number": 99}
            else:
                newer = threads.submit(thread_read, wire.context)
                assert "Parent Issue Description:\nParent context." in newer.result(timeout=10)
            assert wire.parent_gets == 2
        finally:
            resume_absent_context.set()
        # Preserve the old operation's own completed observation, without
        # letting it republish absence after a newer read has found a parent.
        assert older_context.result(timeout=10) == "Linked Issues Context:\nLinked Issue #100: Child\n\nIssue Description:\nChild contract."

    assert wire.client._issue_read_generation.get("owner/repo", 0) == 0
    assert "Parent Issue Description:\nParent context." in wire.context()
    assert wire.parent_gets == 3
    assert len(wire.requests) == (5 if newer_reader == "strict" else 6)
