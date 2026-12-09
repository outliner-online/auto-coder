"""Legacy ordinary review producer to captured GitHub wire, without injected oracles."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from types import SimpleNamespace

import httpx
import pytest

from auto_coder.adversarial_validator import build_adversarial_validation_context
from auto_coder.automation_config import AutomationConfig
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.issue_context import get_linked_issues_context
from auto_coder.util import gh_cache
from auto_coder.util.github_request_outcome import RequestProvenance


@dataclass
class FixtureAuthority:
    token: str = "fixture-token"
    authority_key: str = "fixture-installation"

    def credential_for(self, repository, permissions):
        if repository != "owner/repo":
            raise RuntimeError("Fixture repository is not authorized")
        return ControllerCredential(self.token, "app", repository=repository, permissions=tuple(sorted(permissions.items())), authority_key=self.authority_key)


@dataclass
class ReviewWire:
    authority: FixtureAuthority = field(default_factory=FixtureAuthority)
    requests: list[httpx.Request] = field(default_factory=list)
    revision: str = "2026-12-09T13:00:00Z"
    body: str = "## Requirements\nREQ-001: Preserve the value."
    parent: int | None = None
    child_status: int = 200
    parent_status: int = 404
    parent_cache_control: str = ""
    timeout: bool = False
    cache_child: bool = True
    child_is_pr: bool = False
    allow_declared_promotion_attempt: bool = False
    null_parent: bool = False
    now: float = 100.0
    client: gh_cache.GitHubClient = field(init=False)

    def __post_init__(self):
        self.client = gh_cache.GitHubClient(auth_provider=self.authority, repository="owner/repo")

    def respond(self, request):
        self.requests.append(request)
        if self.allow_declared_promotion_attempt and request.method == "POST" and request.url.path.endswith("/issues/99/sub_issues"):
            return httpx.Response(403, json={"message": "Fixture promotion is unavailable"})
        assert request.method == "GET"
        if request.url.path.endswith("/pulls/42"):
            headers = {"Cache-Control": "max-age=3600", "Vary": "Accept"}
            if "diff" in request.headers.get("Accept", ""):
                return httpx.Response(200, headers=headers, text="diff --git a/src/value.py b/src/value.py\n+++ b/src/value.py\n@@ -0,0 +1 @@\n+value = True\n")
            return httpx.Response(200, headers=headers, json={"changed_files": 1})
        if request.url.path.endswith("/parent"):
            headers = {"Cache-Control": self.parent_cache_control} if self.parent_cache_control else {}
            if self.timeout:
                raise httpx.ReadTimeout("controlled parent timeout", request=request)
            if self.parent is not None:
                return httpx.Response(200, headers=headers, json={"number": self.parent, "title": "Background"})
            if self.null_parent:
                return httpx.Response(200, content=b"null")
            return httpx.Response(self.parent_status, headers=headers, json={"message": "Not Found"})
        if request.url.path.endswith("/sub_issues"):
            return httpx.Response(200, json=[])
        number = int(request.url.path.rsplit("/", 1)[-1])
        if number == 99:
            return httpx.Response(200, json={"number": 99, "title": "Background", "body": "Parent context."})
        assert number == 100
        payload = {"id": 1000, "number": 100, "title": "Child", "body": self.body, "updated_at": self.revision}
        if self.child_is_pr:
            payload["pull_request"] = {"url": "https://api.github.com/repos/owner/repo/pulls/100"}
        return httpx.Response(self.child_status, headers={"Cache-Control": "max-age=3600"} if self.child_status == 200 and self.cache_child else {}, json=payload)

    @property
    def parent_gets(self):
        return sum(request.url.path.endswith("/parent") for request in self.requests)

    def build(self, **kwargs):
        return build_adversarial_validation_context("owner/repo", {"number": 42, "title": "Implement value", "body": "Fixes #100", "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}, AutomationConfig(), self.client, **kwargs)


@pytest.fixture
def wire(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gh_cache, "_local_storage", threading.local())
    captured = ReviewWire()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _transport, request: captured.respond(request))
    monkeypatch.setattr(gh_cache, "time", SimpleNamespace(monotonic=lambda: captured.now, sleep=lambda _: None))
    yield captured
    cached = getattr(gh_cache._local_storage, "client", None)
    if cached is not None:
        cached.close()


@pytest.mark.parametrize("reuse", [False, True], ids=["original-renderer", "ordinary-reuse"])
def test_ordinary_worker_context_reuses_one_native_parent_absence(wire, monkeypatch, reuse):
    if not reuse:
        monkeypatch.setattr(gh_cache.GitHubClient, "get_review_parent_issue_details", None, raising=False)
    contexts = [wire.build() for _ in range(3)]
    expected = "Linked Issues Context:\nLinked Issue #100: Child\n\nIssue Description:\n## Requirements\nREQ-001: Preserve the value."
    assert [context.issue_context for context in contexts] == [expected] * 3
    assert all(context.requirement_manifest_error is None and context.evidence_retrieval_error is None for context in contexts)
    assert [requirement.requirement_id for requirement in contexts[0].issue_requirements] == ["#100/REQ-001"]
    assert wire.parent_gets == (1 if reuse else 3)
    assert sum(request.url.path.endswith("/issues/100") for request in wire.requests) == 1
    assert len(wire.requests) == (4 if reuse else 6)
    assert {request.method for request in wire.requests} == {"GET"}
    assert all(request.headers["Authorization"].split()[-1] == "fixture-token" for request in wire.requests)


@pytest.mark.parametrize("reuse", [False, True], ids=["original-renderer", "ordinary-reuse"])
def test_http_fresh_native_parent_keeps_original_single_wire_get(wire, monkeypatch, reuse):
    if not reuse:
        monkeypatch.setattr(gh_cache.GitHubClient, "get_review_parent_issue_details", None)
    wire.parent = 99
    wire.parent_cache_control = "max-age=3600"
    contexts = [wire.build().issue_context for _ in range(3)]
    assert contexts[0] == contexts[1] == contexts[2]
    assert "Parent Issue #99 (CONTEXT ONLY - Parent of #100): Background" in contexts[0]
    assert "Parent Issue Description:\nParent context." in contexts[0]
    assert wire.parent_gets == 1
    assert len(wire.requests) == 7
    assert wire.client._review_parent_absence is None


@pytest.mark.parametrize("refresh", ["expiry", "invalidation", "revision", "credential", "authority"])
def test_ordinary_producer_refreshes_absence_bindings(wire, refresh):
    if refresh == "revision":
        wire.cache_child = False
    wire.build()
    wire.parent = 99
    if refresh == "expiry":
        wire.now += 30.0
    elif refresh == "invalidation":
        wire.client.invalidate_issue_reads_for_adjudication("owner/repo")
    elif refresh == "revision":
        wire.revision = "2026-12-09T13:01:00Z"
    elif refresh == "credential":
        wire.authority.token = "rotated-fixture-token"
    else:
        wire.authority.authority_key = "different-fixture-installation"
    assert "Parent Issue Description:\nParent context." in wire.build().issue_context
    # Preserve the ordinary renderer's separate parent-body lookup.
    assert wire.parent_gets == 3


@pytest.mark.parametrize("refresh", ["expiry", "invalidation"])
@pytest.mark.parametrize("attached", [False, True], ids=["still-absent", "late-parent"])
def test_review_lease_refresh_requires_new_wire_evidence_despite_http_fresh_404(wire, monkeypatch, refresh, attached):
    finalize = gh_cache._finalize_caching_response
    parent_observations = []

    def capture_provenance(response, **kwargs):
        outcome = finalize(response, **kwargs)
        if kwargs["path_template"].endswith("/parent"):
            parent_observations.append((response.status_code, outcome.provenance))
        return outcome

    monkeypatch.setattr(gh_cache, "_finalize_caching_response", capture_provenance)
    wire.parent_cache_control = "max-age=3600"
    original = wire.build().issue_context
    assert wire.parent_gets == 1
    if attached:
        wire.parent = 99
    wire.now += 29.0
    assert wire.build().issue_context == original
    assert wire.parent_gets == 1
    if refresh == "expiry":
        wire.now += 2.0
    else:
        wire.client.invalidate_issue_reads_for_adjudication("owner/repo")

    refreshed = wire.build().issue_context
    # Only one new parent GET: the existing body reader can reuse the fresh 200.
    assert wire.parent_gets == 2
    parents = [request for request in wire.requests if request.url.path.endswith("/parent")]
    assert parents[-1].headers["Cache-Control"] == "no-cache"
    assert {str(request.url) for request in parents} == {"https://api.github.com/repos/owner/repo/issues/100/parent"}
    assert {request.headers["Authorization"] for request in parents} == {"Bearer fixture-token"}
    expected_observations = [(404, RequestProvenance.NETWORK)]
    if refresh == "expiry":
        expected_observations.append((404, RequestProvenance.LOCAL_CACHE))
    expected_observations.append((200 if attached else 404, RequestProvenance.NETWORK))
    assert parent_observations == expected_observations
    if attached:
        assert "Parent Issue Description:\nParent context." in refreshed
        assert wire.client._review_parent_absence is None
    else:
        assert refreshed == original
        assert wire.client._review_parent_absence.expires_at == wire.now + 30.0
        assert wire.build().issue_context == original
        assert wire.parent_gets == 2


@pytest.mark.parametrize("strict", [False, True])
def test_forced_validation_producer_does_not_consume_warm_absence(wire, strict):
    wire.build()
    wire.parent = 99
    current = wire.build(bypass_cache=True, strict_issue_context=strict)
    assert "Parent Issue Description:\nParent context." in current.issue_context
    assert current.requirement_manifest_error is None and current.evidence_retrieval_error is None
    assert wire.parent_gets == (2 if strict else 3)
    assert "Parent Issue Description:\nParent context." in wire.build().issue_context
    assert wire.parent_gets == (4 if strict else 5)


def test_forced_absence_allows_safe_ordinary_reuse_to_resume(wire):
    wire.build()
    wire.build(bypass_cache=True)
    assert wire.parent_gets == 2
    wire.build()
    wire.build()
    assert wire.parent_gets == 3


def test_dispatch_composite_hierarchy_check_reads_attached_parent(wire, tmp_path):
    wire.build()
    wire.parent = 99
    slots = ImplementationSlotRepository("owner/repo", 1, storage_path=tmp_path / "slots.json")
    assert slots._read_issue_hierarchy(wire.client, 100) == (99, ())
    assert wire.parent_gets == 2
    assert "Parent Issue Description:\nParent context." in wire.build().issue_context
    assert wire.parent_gets == 4


@pytest.mark.parametrize("failure", ["forbidden", "throttled", "timeout", "null"])
def test_failed_ordinary_parent_read_never_establishes_absence(wire, failure):
    if failure == "forbidden":
        wire.parent_status = 403
    elif failure == "throttled":
        wire.parent_status = 429
    elif failure == "timeout":
        wire.timeout = True
    else:
        wire.null_parent = True
    for count in (1, 2):
        assert "Parent Issue Description" not in wire.build().issue_context
        assert wire.parent_gets == count
    wire.timeout = False
    wire.parent = 99
    assert "Parent Issue Description:\nParent context." in wire.build().issue_context
    assert wire.parent_gets == 4


@pytest.mark.parametrize("failure", ["absent", "forbidden", "pull_request"])
def test_failed_child_producer_never_supplies_absence_evidence(wire, failure):
    if failure == "absent":
        wire.child_status = 404
    elif failure == "forbidden":
        wire.child_status = 403
    else:
        wire.child_is_pr = True
    for _ in range(2):
        assert wire.build().issue_context == ""
    assert wire.parent_gets == 0


def test_unbound_repository_cannot_inherit_context(wire):
    wire.build()
    assert get_linked_issues_context(wire.client, "other/repo", "Fixes #100") == ""
    assert wire.parent_gets == 1
    assert len(wire.requests) == 4


def test_forced_strict_denial_preserves_error_and_fences_warm_absence(wire):
    wire.build()
    wire.parent_status = 403
    with pytest.raises(httpx.HTTPStatusError) as caught:
        wire.build(bypass_cache=True, strict_issue_context=True)
    assert caught.value.response.status_code == 403
    assert wire.parent_gets == 2
    wire.parent = 99
    assert "Parent Issue Description:\nParent context." in wire.build().issue_context
    assert wire.parent_gets == 4


@pytest.mark.parametrize("reuse", [False, True])
def test_declared_legacy_parent_keeps_existing_fallback_context(wire, monkeypatch, reuse):
    if not reuse:
        monkeypatch.setattr(gh_cache.GitHubClient, "get_review_parent_issue_details", None)
    wire.body += "\nParent-Issue: #99"
    wire.allow_declared_promotion_attempt = True
    contexts = [wire.build().issue_context for _ in range(2)]
    assert contexts[0] == contexts[1]
    assert "Parent Issue Description:\nParent context." in contexts[0]
    assert wire.parent_gets == 4
    assert sum(request.method == "POST" for request in wire.requests) == 4


@pytest.mark.parametrize("reuse", [False, True], ids=["original-renderer", "ordinary-reuse"])
def test_legacy_parent_declared_during_captured_ordinary_context(wire, monkeypatch, reuse):
    if not reuse:
        monkeypatch.setattr(gh_cache.GitHubClient, "get_review_parent_issue_details", None)
    wire.cache_child = False
    wire.allow_declared_promotion_attempt = True
    respond = wire.respond
    child_responses = []
    parent_statuses = []
    original_body = wire.body
    original_revision = wire.revision
    changed_revision = "2026-12-09T13:01:00Z"

    def declare_parent_after_verified_child(request):
        response = respond(request)
        if request.url.path.endswith("/issues/100"):
            child_responses.append(response.json())
            if len(child_responses) == 1:
                wire.revision = changed_revision
                wire.body += "\nParent-Issue: #99"
        if request.url.path.endswith("/parent"):
            parent_statuses.append(response.status_code)
        return response

    monkeypatch.setattr(wire, "respond", declare_parent_after_verified_child)
    context = wire.build()
    assert context.issue_context == (
        "Linked Issues Context:\nLinked Issue #100: Child\n\nIssue Description:\n"
        f"{original_body}\n\n"
        "Parent Issue #99 (CONTEXT ONLY - Parent of #100): Background\n"
        "[SCOPE BOUNDARY NOTICE: The following parent issue description is provided for background context only. "
        "The implementation scope and acceptance criteria for this PR are defined strictly by the child issue #100. "
        "Do NOT require parent requirements outside the child issue scope.]\n"
        "Parent Issue Description:\nParent context."
    )
    assert child_responses[0]["updated_at"] == original_revision
    assert child_responses[0]["body"] == original_body
    assert all(child["updated_at"] == changed_revision and child["body"] == original_body + "\nParent-Issue: #99" for child in child_responses[1:])
    assert len(child_responses) >= 2
    assert parent_statuses == [404, 404]
    assert wire.client._review_parent_absence is None
    # Preserve exactly the existing reader's two promotion attempts; no new writer.
    assert [request.url.path for request in wire.requests if request.method != "GET"] == ["/repos/owner/repo/issues/99/sub_issues"] * 2
    assert sum(request.method == "POST" for request in wire.requests) == 2


@pytest.mark.parametrize("newer_reader", ["strict", "forced", "ordinary"])
def test_newer_parent_read_fences_inflight_absence_from_normal_producer(wire, monkeypatch, newer_reader):
    absent_parent_parsed = threading.Event()
    resume_absent_context = threading.Event()
    validate = gh_cache.GitHubClient._validate_parent_issue_details

    def pause_after_absence(repository, number, payload):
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

    monkeypatch.setattr(gh_cache.GitHubClient, "_validate_parent_issue_details", staticmethod(pause_after_absence))
    with ThreadPoolExecutor(max_workers=2) as threads:
        older = threads.submit(thread_read, wire.build)
        try:
            assert absent_parent_parsed.wait(10), "The actual native 404 was not read"
            assert wire.parent_gets == 1
            wire.parent = 99
            if newer_reader == "strict":
                newer = threads.submit(thread_read, lambda: wire.client.get_parent_issue_details_strict("owner/repo", 100))
                assert newer.result(timeout=10) == {"number": 99, "title": "Background"}
            else:
                newer = threads.submit(thread_read, lambda: wire.build(bypass_cache=newer_reader == "forced"))
                assert "Parent Issue Description:\nParent context." in newer.result(timeout=10).issue_context
            before_resume = wire.parent_gets
        finally:
            resume_absent_context.set()
        assert "Parent Issue Description" not in older.result(timeout=10).issue_context
        assert wire.parent_gets == before_resume
    assert "Parent Issue Description:\nParent context." in wire.build().issue_context
    assert wire.parent_gets == before_resume + 2
