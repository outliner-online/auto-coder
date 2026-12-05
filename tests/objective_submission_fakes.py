"""Synthetic webhook requests and explicit pre-intake legacy review fixtures."""

import asyncio
import hashlib
import hmac
import json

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

    return asyncio.run(post())


def record_legacy_review(repository, *snapshots, store=None):
    """Model work with durable review evidence predating readiness intake.

    Call explicitly before routing, never from a production read or an autouse
    fixture. This deliberately does not assert owner-confirmed provenance.
    """
    target = store if store is not None else ObjectiveAnchorStore(repository)
    for snapshot in snapshots:
        target.capture(snapshot["number"], snapshot.get("body", ""), "fixture:pre-intake-review")
