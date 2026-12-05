"""Explicit synthetic owner submissions and historical review observations."""

import asyncio
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor

import httpx

from auto_coder.objective_evidence import ObjectiveAnchorStore


def post_webhook(app, payload, delivery, secret=None, event_type="issues"):
    """Drive the actual ASGI boundary in memory, without a service or socket."""
    encoded = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "X-GitHub-Event": event_type, "X-GitHub-Delivery": delivery}
    if secret:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(secret.encode(), encoded, hashlib.sha256).hexdigest()

    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            return await client.post("/hooks/github", content=encoded, headers=headers)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(post())
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(lambda: asyncio.run(post())).result()


def record_legacy_review(repository, *snapshots, store=None):
    """Model work with durable review evidence predating readiness intake.

    Call explicitly before routing, never from a production read or an autouse
    fixture. This deliberately does not assert owner-confirmed provenance.
    """
    target = store if store is not None else ObjectiveAnchorStore(repository)
    for snapshot in snapshots:
        target.capture(snapshot["number"], snapshot.get("body", ""), "fixture:pre-intake-review")


def record_owner_submission(repository, *snapshots, store=None):
    """Submit explicit fixture Objectives through signed owner readiness intake.

    Only the unrelated scheduling port is replaced. Authentication, owner
    allowlisting, source-revision validation and durable capture are production
    code. No current snapshot is read or inferred by this helper.
    """
    from unittest.mock import AsyncMock, Mock, patch

    from auto_coder.automation_config import AutomationConfig, get_author_id
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.webhook_server import create_app

    target = store if store is not None else ObjectiveAnchorStore(repository)
    owners = [get_author_id(snapshot) or 7001 for snapshot in snapshots]
    engine = AutomationEngine(Mock(), AutomationConfig(repo_name=repository, issue_allowlist=owners, env_override=False))
    engine._get_specification_validator(repository).objective_store = target
    try:
        with patch("auto_coder.webhook_server.init_dashboard"), patch.object(engine, "invalidate_entity", new=AsyncMock(return_value=True)):
            app = create_app(engine, repository, github_secret="fixture-secret")
            for snapshot, owner_id in zip(snapshots, owners):
                number = snapshot["number"]
                assert isinstance(snapshot.get("body"), str), "Submit an explicit fixture body"
                revision = hashlib.sha256(snapshot["body"].encode()).hexdigest()
                owner = {"id": owner_id, "login": snapshot.get("user", {}).get("login", "fixture-owner")}
                submitted = {
                    **snapshot,
                    "id": snapshot.get("id", number * 100),
                    "updated_at": snapshot.get("updated_at", "2026-12-04T10:00:00Z"),
                    "labels": [{"name": "implementation-ready"}],
                    "user": owner,
                }
                response = post_webhook(
                    app,
                    {"action": "labeled", "issue": submitted, "label": {"name": "implementation-ready"}, "repository": {"full_name": repository}, "sender": owner},
                    f"fixture-owner-{number}-{revision}",
                    "fixture-secret",
                )
                assert response.status_code == 200, response.text
                target.require_confirmed_submission(number, snapshot["body"])
    finally:
        engine.review_scheduler.shutdown()
        engine.validation_scheduler.shutdown()
