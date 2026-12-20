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


def populated_queue(path: Path, repository: str, monkeypatch, rows: int = 288423) -> None:
    """Create native history without ever enabling readiness or importing worker data."""
    with monkeypatch.context() as disabled:
        disabled.delenv("AUTO_CODER_CI_READY_ENABLED", raising=False)
        queue = DurableInvalidationQueue(path)
        assert queue.readiness is None
        with closing(queue._connection) as db, db:
            db.execute(
                """WITH RECURSIVE history(i) AS (
                          VALUES(1) UNION ALL SELECT i+1 FROM history WHERE i < ?)
                          INSERT INTO ci_webhook_deliveries
                          (repository,delivery_id,event_type,action,head_sha,received_at)
                          SELECT ?,printf('history-%032x',i),'check_run','completed',printf('%040x',i),i FROM history""",
                (rows, repository),
            )
            assert db.execute("SELECT COUNT(*) FROM ci_webhook_deliveries").fetchone() == (rows,)
            assert not db.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ci_ready_*'").fetchall()


def finish_install(queue: DurableInvalidationQueue) -> None:
    thread = queue._readiness_thread
    assert thread is not None
    thread.join(timeout=10)
    assert not thread.is_alive()
