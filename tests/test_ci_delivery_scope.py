"""Concurrent repair admission through durable GitHub webhook intake."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from auto_coder.ci_repair_authority import current_ci_failure_authority
from auto_coder.entity_invalidation import DurableInvalidationQueue
from auto_coder.webhook_server import create_app

A, B = "a" * 40, "b" * 40
REPO = "owner/repo"


@pytest.mark.parametrize(
    "repo,numbers,sha,duplicate,expected",
    [
        (REPO, [8], B, False, [7, 9]),
        (REPO, [7], A, False, [8]),
        (REPO, [], A, False, [8]),
        (REPO, [8], A, False, []),
        (REPO, [8], None, False, []),
        (REPO, [8], "incomplete", False, []),
        ("owner/other", [7], A, False, [7, 8, 9]),
        (REPO, [7], A, True, [7, 8, 9]),
    ],
)
def test_concurrent_repair_at_webhook_intake(tmp_path, repo, numbers, sha, duplicate, expected):
    queue = DurableInvalidationQueue(tmp_path / "inbox.db")
    engine = SimpleNamespace(invalidations=queue)
    started = Barrier(4)
    release = Event()
    effects = []

    class GitHub:
        def get_pull_request_metadata_strict(self, repository, number):
            return {"state": "open", "head": {"sha": B if number == 8 else A}}

        def authority_key_for(self, *args, **kwargs):
            return "credential"

        def api_for(self, *args, **kwargs):
            return SimpleNamespace(actions=SimpleNamespace(list_workflow_runs_for_repo=self.runs), checks=SimpleNamespace(list_for_ref=self.checks))

        def checks(self, owner, name, **query):
            started.wait(timeout=10)
            assert release.wait(10)
            return {"check_runs": []}

        def runs(self, owner, name, **query):
            return {"workflow_runs": [{"id": 11, "workflow_id": 1, "run_attempt": 1, "head_sha": query["head_sha"], "status": "completed", "conclusion": "failure", "path": ".github/workflows/tests.yml"}]}

    def repair(number):
        with current_ci_failure_authority(GitHub(), REPO, number, B if number == 8 else A) as decision:
            if decision.allowed:
                effects.append(number)
            return decision.reason

    def post():
        response = client.post(
            "/hooks/github",
            json={"repository": {"full_name": repo}, "action": "in_progress", "workflow_run": {"id": 11, "run_attempt": 2, "pull_requests": [{"number": n} for n in numbers], "head_sha": sha}},
            headers={"X-GitHub-Event": "workflow_run", "X-GitHub-Delivery": "delivery"},
        )
        assert response.status_code == 200

    with patch("auto_coder.webhook_server.init_dashboard"), TestClient(create_app(engine, repo)) as client, ThreadPoolExecutor(max_workers=3) as pool:
        if duplicate:
            post()
        futures = [pool.submit(repair, n) for n in (7, 8, 9)]
        try:
            started.wait(timeout=10)
            post()
        finally:
            release.set()
        reasons = [future.result() for future in futures]
        assert sorted(effects) == expected, reasons
        assert queue._connection.execute("SELECT repository, delivery_id, head_sha FROM ci_webhook_deliveries").fetchall() == [(repo, "delivery", sha)]
        assert queue._connection.execute("SELECT pr_number FROM ci_delivery_targets ORDER BY pr_number").fetchall() == [(n,) for n in numbers]
        assert queue._connection.execute("SELECT head_sha FROM ci_correlations").fetchall() == ([] if numbers else [(sha,)])
        queue._connection.close()
