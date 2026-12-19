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
    """Seed an explicitly submitted historical Objective without activating new work."""
    from auto_coder.objective_evidence import submission_source_identity

    target = store if store is not None else ObjectiveAnchorStore(repository)
    for snapshot in snapshots:
        number = snapshot["number"]
        assert isinstance(snapshot.get("body"), str), "Submit an explicit fixture body"
        revision = hashlib.sha256(snapshot["body"].encode()).hexdigest()
        source = submission_source_identity(
            {"id": snapshot.get("id", number * 100), "updated_at": snapshot.get("updated_at", "2026-12-04T10:00:00Z")},
            f"historical-owner-submission:{number}:{revision}",
        )
        target.capture_submission(number, snapshot["body"], source)
