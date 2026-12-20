"""Issue admission reuses valid HTTP evidence without repeating wire reads."""

from collections import Counter
from unittest.mock import patch

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.managed_family import FamilyDeferred, ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import GitHubClient, get_caching_client
from auto_coder.util.github_request_outcome import RequestProvenance, configure_github_request_boundary


@pytest.mark.parametrize("cache_control,expected", [("private, max-age=3600", 1), ("private, max-age=0", 2), ("no-store", 2)])
@pytest.mark.parametrize("relation", ["", "parent", "sub_issues", "dependencies/blocked_by", "dependencies/blocking"])
def test_relationship_reads_reuse_only_fresh_http_evidence(tmp_path, monkeypatch, cache_control, expected, relation):
    monkeypatch.chdir(tmp_path)
    sent = []
    payload = {"number": 10, "id": 100, "body": "current"}
    paginated = relation not in ("", "parent")

    def respond(_transport, request):
        sent.append(request)
        return httpx.Response(200, headers={"Cache-Control": cache_control}, json=[payload] if paginated else payload)

    with patch.object(httpx.HTTPTransport, "handle_request", respond), get_caching_client(admission_hook=lambda _: True) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached), patch("auto_coder.util.gh_cache.boundary_hooks", return_value=(None, None)):
            github = GitHubClient("test-token")
            for _ in range(2):
                assert github._read_issue_resource("o/r", 10, relation, paginated=paginated) == ([payload] if paginated else payload)
    assert len(sent) == expected
    assert all("no-cache" not in request.headers.get("Cache-Control", "") for request in sent)


def test_explicit_preflight_and_repeated_family_checks_send_each_resource_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sent = Counter()
    snapshots = {
        10: {"number": 10, "id": 100, "state": "open", "body": ""},
        11: {"number": 11, "id": 110, "state": "open", "body": "Parent-Issue: #10"},
    }
    payloads = {
        "/repos/o/r/issues": list(snapshots.values()),
        "/repos/o/r/issues/10": snapshots[10],
        "/repos/o/r/issues/11": snapshots[11],
        "/repos/o/r/issues/10/sub_issues": [snapshots[11]],
        "/repos/o/r/issues/11/sub_issues": [],
        "/repos/o/r/issues/10/parent": None,
        "/repos/o/r/issues/11/parent": snapshots[10],
    }

    def respond(_transport, request):
        sent[request.url.path] += 1
        payload = payloads[request.url.path]
        return httpx.Response(404 if payload is None else 200, headers={"Cache-Control": "private, max-age=3600"}, json=payload)

    with patch.object(httpx.HTTPTransport, "handle_request", respond), get_caching_client(admission_hook=lambda _: True) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached), patch("auto_coder.util.gh_cache.boundary_hooks", return_value=(None, None)):
            engine = AutomationEngine(GitHubClient("test-token"), AutomationConfig())
            assert engine._preflight_explicit_issue_relationships("o/r", 11, refresh_all=True) == snapshots[11]
            for _ in range(2):
                assert engine._fetch_authoritative_decomposition_set("o/r", 10) == (snapshots[10], [snapshots[11]])
    assert sent == Counter({path: 1 for path in payloads})


@pytest.mark.parametrize("change", [None, "membership", "prerequisite"])
def test_managed_family_refreshes_only_observed_evidence(tmp_path, monkeypatch, change):
    monkeypatch.chdir(tmp_path)
    root, unrelated, child, sibling = (f"/repos/o/r/issues/{number}" for number in (10, 20, 11, 12))

    def issue(number, path):
        return {"number": number, "id": number * 10, "state": "open", "body": "", "updated_at": "2026-12-09T00:00:00Z", "url": f"https://api.github.com{path}"}

    snapshots = {root: issue(10, root), unrelated: issue(20, unrelated), child: issue(11, child), sibling: issue(12, sibling)}
    payloads = {}
    for path, snapshot in snapshots.items():
        payloads.update({path: snapshot, f"{path}/parent": None, f"{path}/sub_issues": [], f"{path}/dependencies/blocked_by": []})
    if change == "prerequisite":
        payloads[f"{root}/sub_issues"] = [snapshots[child], snapshots[sibling]]
        payloads[f"{child}/parent"] = payloads[f"{sibling}/parent"] = snapshots[root]
    sent = []
    root_lists = 0

    def respond(_transport, request):
        nonlocal root_lists
        path = request.url.path
        sent.append((request.method, path, request.headers.get("Cache-Control")))
        if request.method == "POST":
            assert path == f"{root}/sub_issues"
            payloads[path] = [snapshots[unrelated]]
            payloads[f"{unrelated}/parent"] = snapshots[root]
            return httpx.Response(201, json={})
        assert request.method == "GET"
        if path == f"{root}/sub_issues":
            root_lists += 1
            if root_lists == 2:
                if change == "membership":
                    payloads[path] = [snapshots[child]]
                    payloads[f"{child}/parent"] = snapshots[root]
                elif change == "prerequisite":
                    payloads[f"{sibling}/dependencies/blocked_by"] = [snapshots[child]]
        payload = payloads[path]
        return httpx.Response(404 if payload is None else 200, headers={"Cache-Control": "private, max-age=3600"}, json=payload)

    def sample_requests(path, *, is_root=False):
        suffixes = ("/sub_issues", "", "/parent", "/dependencies/blocked_by") if is_root else ("", "/parent", "/sub_issues", "/dependencies/blocked_by")
        return [("GET", path + suffix, "no-cache") for suffix in suffixes]

    root_sample = sample_requests(root, is_root=True)

    with patch.object(httpx.HTTPTransport, "handle_request", respond), get_caching_client(admission_hook=lambda _: True) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached), patch("auto_coder.util.gh_cache.boundary_hooks", return_value=(None, None)):
            github = GitHubClient("test-token")
            authority = ManagedFamilyAuthority(github, store=ManagedFamilyStore(WorkStateStore(tmp_path / "work.sqlite")), pairs=SpecificationPairStore(tmp_path / "pairs.sqlite"))

            def read_unrelated():
                assert github.get_issue_dispatch_snapshot_strict("o/r", 20) == snapshots[unrelated]
                assert github.get_parent_issue_details_strict("o/r", 20) is None
                assert github.get_direct_sub_issues_strict("o/r", 20) == []
                assert github.get_blocked_by_strict("o/r", 20) == []

            read_unrelated()
            assert sent == [("GET", unrelated + suffix, None) for suffix in ("", "/parent", "/sub_issues", "/dependencies/blocked_by")]
            sent.clear()
            read_unrelated()
            assert sent == []
            if change:
                with pytest.raises(FamilyDeferred, match="native family or a submitted revision changed"):
                    authority._stable_issues("o/r", 10)
                read_unrelated()
                if change == "membership":
                    assert sent == root_sample * 2 + sample_requests(child)
                else:
                    assert sent == (root_sample + sample_requests(child) + sample_requests(sibling)) * 2
                return

            for _ in range(2):
                issues = authority._stable_issues("o/r", 10)
                assert [(issue.number, issue.native_id) for issue in issues] == [(10, 100)]
                read_unrelated()
                assert sent == root_sample * 2
                sent.clear()

            github.add_sub_issue_strict("o/r", 10, 20, 200)
            assert github.get_direct_sub_issues_strict("o/r", 10) == [snapshots[unrelated]]
            assert github.get_parent_issue_details_strict("o/r", 20) == snapshots[root]
            assert sent == [
                ("POST", f"{root}/sub_issues", None),
                ("GET", f"{root}/sub_issues", "no-cache"),
                ("GET", f"{unrelated}/parent", "no-cache"),
            ]


def test_relationship_mutation_revalidates_cached_absence_and_all_pages(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    linked = False
    sent = []
    children = [{"number": number, "id": number * 10} for number in range(11, 112)]

    def respond(_transport, request):
        nonlocal linked
        sent.append((request.method, request.url.path, request.url.params.get("page"), request.headers.get("Cache-Control")))
        if request.method == "POST":
            linked = True
            return httpx.Response(201, json={})
        if request.url.path.endswith("/parent"):
            return httpx.Response(200 if linked else 404, headers={"Cache-Control": "private, max-age=3600"}, json={"number": 10} if linked else None)
        page = int(request.url.params.get("page", "1"))
        payload = children[(page - 1) * 100 : page * 100] if linked else []
        return httpx.Response(200, headers={"Cache-Control": "private, max-age=3600"}, json=payload)

    with patch.object(httpx.HTTPTransport, "handle_request", respond), get_caching_client(admission_hook=lambda _: True) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached), patch("auto_coder.util.gh_cache.boundary_hooks", return_value=(None, None)):
            github = GitHubClient("test-token")
            assert github.get_parent_issue_details_strict("o/r", 11) is None
            assert github.get_direct_sub_issues_strict("o/r", 10) == []
            github.add_sub_issue_strict("o/r", 10, 11, 110)
            for _ in range(2):
                assert github.get_parent_issue_details_strict("o/r", 11) == {"number": 10}, sent
                assert github.get_direct_sub_issues_strict("o/r", 10) == children
    assert sent == [
        ("GET", "/repos/o/r/issues/11/parent", None, None),
        ("GET", "/repos/o/r/issues/10/sub_issues", "1", None),
        ("POST", "/repos/o/r/issues/10/sub_issues", None, None),
        ("GET", "/repos/o/r/issues/11/parent", None, "no-cache"),
        ("GET", "/repos/o/r/issues/10/sub_issues", "1", "no-cache"),
        ("GET", "/repos/o/r/issues/10/sub_issues", "2", "no-cache"),
    ]


def test_expired_issue_uses_etag_revalidation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sent = []

    def respond(_transport, request):
        sent.append(request.headers.get("If-None-Match"))
        if len(sent) == 1:
            return httpx.Response(200, headers={"Cache-Control": "private, max-age=0", "ETag": '"revision-1"'}, json={"number": 10})
        return httpx.Response(304, headers={"Cache-Control": "private, max-age=3600", "ETag": '"revision-1"'})

    with patch.object(httpx.HTTPTransport, "handle_request", respond), get_caching_client(admission_hook=lambda _: True) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached), patch("auto_coder.util.gh_cache.boundary_hooks", return_value=(None, None)):
            github = GitHubClient("test-token")
            for _ in range(3):
                assert github.get_issue_dispatch_snapshot_strict("o/r", 10) == {"number": 10}
    assert sent == [None, '"revision-1"']


def test_issue_cache_hit_records_local_provenance_without_admission(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    admitted = []
    observed = []
    configure_github_request_boundary(lambda context: admitted.append(context) or True, observed.append)
    try:
        with patch.object(httpx.HTTPTransport, "handle_request", lambda _transport, request: httpx.Response(200, headers={"Cache-Control": "private, max-age=3600"}, json={"number": 10})):
            github = GitHubClient("test-token")
            for _ in range(2):
                assert github.get_issue_dispatch_snapshot_strict("o/r", 10) == {"number": 10}
        assert len(admitted) == 1
        assert observed[-1].provenance is RequestProvenance.LOCAL_CACHE
    finally:
        configure_github_request_boundary(None, None)


def test_expired_relationship_failure_never_uses_stale_success(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sent = []

    def respond(_transport, request):
        sent.append(request.url.path)
        return httpx.Response(200 if len(sent) == 1 else 503, headers={"Cache-Control": "private, max-age=0"}, json=[{"number": 11}])

    with patch.object(httpx.HTTPTransport, "handle_request", respond), get_caching_client(admission_hook=lambda _: True) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached), patch("auto_coder.util.gh_cache.boundary_hooks", return_value=(None, None)):
            github = GitHubClient("test-token")
            assert github.get_direct_sub_issues_strict("o/r", 10) == [{"number": 11}]
            with pytest.raises(httpx.HTTPStatusError):
                github.get_direct_sub_issues_strict("o/r", 10)
    assert sent == ["/repos/o/r/issues/10/sub_issues"] * 2


def test_cancelled_webhook_observation_read_does_not_create_http_authority(tmp_path, monkeypatch):
    import sqlite3
    import threading

    from auto_coder.github_request_governor import GitHubRequestGovernor
    from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubReadCancelled, GitHubRequestContext, GitHubRequestOutcome, GitHubResponseMetadata, cancel_github_reads_when

    monkeypatch.chdir(tmp_path)
    observed = threading.Event()
    governor = GitHubRequestGovernor(store_path=tmp_path / "governor.sqlite3", waiter=lambda _seconds: observed.set())
    held = GitHubRequestContext("held", "held", "test", "https://api.github.com", "GET", "read", "/held")
    assert governor.admit(held)
    configure_github_request_boundary(governor.admit_blocking, governor.observe)
    sent = []
    payload = {"number": 10, "state": "open", "body": "HTTP authority"}

    def respond(_transport, request):
        sent.append(request.url.path)
        return httpx.Response(200, headers={"Cache-Control": "private, max-age=3600"}, json=payload)

    try:
        with patch.object(httpx.HTTPTransport, "handle_request", respond):
            github = GitHubClient("test-token")
            with cancel_github_reads_when(lambda _context: observed.is_set()):
                with pytest.raises(GitHubReadCancelled):
                    github.get_issue_dispatch_snapshot_strict("o/r", 10)
            assert sent == []
            governor.observe(GitHubRequestOutcome(held, 200, GitHubApiOutcome.SUCCESS, RequestProvenance.NETWORK, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, GitHubResponseMetadata(), 1.0))
            # The cancelled GET never populated HTTP authority. The next strict
            # read must send, and only its actual response can be cached.
            assert github.get_issue_dispatch_snapshot_strict("o/r", 10) == payload
            assert github.get_issue_dispatch_snapshot_strict("o/r", 10) == payload
            assert sent == ["/repos/o/r/issues/10"]
            with sqlite3.connect(governor.path) as observer:
                assert observer.execute("SELECT COUNT(*),SUM(resolved),SUM(recovered) FROM reservations").fetchone() == (2, 2, 0)
                assert observer.execute("SELECT COUNT(*) FROM admission_waiters").fetchone() == (0,)
    finally:
        configure_github_request_boundary()
        governor.close()


@pytest.mark.parametrize("mode", ["serial", "overlap", "drain", "between-pages"])
def test_startup_pagination_owns_one_transport_per_resource(tmp_path, monkeypatch, mode):
    import asyncio
    import json
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubReadCancelled, GitHubRequestError, cancel_github_reads_when

    monkeypatch.chdir(tmp_path)
    admissions = []
    observations = []
    transports = {}
    events = {10: [], 20: []}
    draining = threading.Event()
    first_pages = threading.Barrier(2, timeout=5)

    def observe(outcome):
        observations.append(outcome)
        if mode == "between-pages":
            draining.set()

    configure_github_request_boundary(admissions.append, observe)

    class Peer(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            root = int(request.url.path.split("/")[-2])
            page = int(request.url.params["page"])
            if page == 1:
                transports[root] = self
                self.root = root
                self.loop = asyncio.get_running_loop()
                if mode == "overlap":
                    first_pages.wait()
            assert transports[root] is self
            assert asyncio.get_running_loop() is self.loop
            events[root].append(page)
            if mode == "drain" and page == 2:
                draining.set()
                try:
                    await asyncio.wait_for(asyncio.Event().wait(), timeout=2)
                except asyncio.CancelledError:
                    events[root].append("cancelled")
                    raise
            rows = [{"number": 1000 + n} for n in range(100)] if page == 1 else [{"number": 1100}]
            return httpx.Response(200, stream=httpx.ByteStream(json.dumps(rows).encode()))

        async def aclose(self):
            assert asyncio.get_running_loop() is self.loop
            events[self.root].append("closed")
            await super().aclose()

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Peer)
    github = GitHubClient("fixture")

    def read(root):
        rows = github.get_direct_sub_issues_strict("o/r", root, fresh=True)
        assert [r["number"] for r in rows] == list(range(1000, 1101))

    with cancel_github_reads_when(lambda _: draining.is_set(), interrupt_in_flight=True):
        if mode == "between-pages":
            with pytest.raises(GitHubReadCancelled):
                read(10)
            assert events == {10: [1, "closed"], 20: []}
            assert [o.delivery for o in observations] == [DeliveryCertainty.HTTP_RESPONSE_RECEIVED, DeliveryCertainty.DEFINITELY_NOT_SENT]
        elif mode == "drain":
            with pytest.raises(GitHubRequestError):
                read(10)
            assert events == {10: [1, 2, "cancelled", "closed"], 20: []}
            assert observations[-1].delivery is DeliveryCertainty.INDETERMINATE
        else:
            if mode == "overlap":
                # Initialize the shared SQLite cache before concurrent first use.
                # Racing journal_mode=WAL can strand one reader at the barrier.
                with get_caching_client() as cache:
                    assert cache.storage.get_entries("startup-pagination") == []
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(copy_context().run, read, root) for root in events]
                    for future in futures:
                        future.result(timeout=10)
            else:
                for root in events:
                    read(root)
            assert events == {10: [1, 2, "closed"], 20: [1, 2, "closed"]}
            assert transports[10] is not transports[20]
            assert transports[10].loop is not transports[20].loop
    assert all(peer.loop.is_closed() for peer in transports.values())
    assert len(admissions) == (2 if mode in {"drain", "between-pages"} else 4)
    assert Counter(o.context.attempt_id for o in observations) == Counter(a.attempt_id for a in admissions)
