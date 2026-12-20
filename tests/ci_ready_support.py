"""Worker publication fixtures using the durable CI intake and real ledger."""

import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from auto_coder.ci_ready import Completion, ReadyEvent, ReadyTarget, ReadyVerdict
from auto_coder.entity_invalidation import CIWebhookDelivery, DurableInvalidationQueue


def successful_check(repository: str, number: int, head_sha: str, delivery_id: str | None = None) -> CIWebhookDelivery:
    identity = delivery_id or uuid4().hex
    completion = Completion(identity, "check_run", 40, "tests", 15368, "success")
    return CIWebhookDelivery(repository, identity, "check_run", "completed", (number,), head_sha, run_id="40", conclusion="success", completion=completion)


def publish_ready(path: Path, repository: str, number: int, head_sha: str) -> ReadyEvent:
    """Seed a real decision store at the verified verdict boundary for transport tests."""
    queue = DurableInvalidationQueue(path)
    with closing(queue._connection):
        assert queue.readiness is not None
        delivery = successful_check(repository, number, head_sha)
        assert queue.accept_ci_delivery(delivery, now=time.time() - 3)
        assert queue.promote_due_ci(repository)
        claim = queue.claim(repository)
        assert claim and claim.identity.number == number and queue.begin_processing(claim)
        batch = queue.readiness.take(ReadyTarget(repository, number, head_sha, "main"), claim.generation)
        assert batch
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        event = queue.readiness.publish(ReadyVerdict(batch, batch.completions[0], now))
        assert event
        assert not queue.complete(claim)
        return event
