"""Explicit Objective scope decisions through authenticated Issue comment intake."""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone

from .adopted_specification_section import issue_author_text
from .objective_evidence import ObjectiveAnchorStore, ObjectiveScopeReceipt, ObjectiveScopeSelection, extract_objective

OBJECTIVE_SCOPE_COMMAND = re.compile(r"/auto-coder objective-(preflight|confirm) ([A-Za-z0-9_-]{1,80}) ([0-9a-f]{64})(?: (objective-preflight:[0-9a-f]{32}))?")


def handle_objective_scope_command(store: ObjectiveAnchorStore, snapshot: dict[str, object], comment: dict[str, object], owner_identity: str) -> ObjectiveScopeReceipt:
    """Bind the owner's literal selection, then assess or consume its preflight.

    Call only after verified delivery, Issue-owner/allowlist and comment-author
    checks at the existing webhook boundary. No text is obtained at dispatch.
    """
    text = comment.get("body")
    if not isinstance(text, str):
        raise ValueError("Objective scope command is missing its exact selection")
    header, separator, objective = text.partition("\n")
    command = OBJECTIVE_SCOPE_COMMAND.fullmatch(header)
    if command is None or not separator or not objective:
        raise ValueError("Use objective-preflight or objective-confirm with request id, body SHA256, and exact Objective on the next line")
    body = snapshot.get("body")
    if not isinstance(body, str):
        raise ValueError("Selected Issue body is unavailable")
    body = issue_author_text(body)
    extracted = extract_objective(body)
    if extracted.status != "PRESENT" or extracted.text != objective:
        raise ValueError("The explicitly selected Objective must equal the identified Issue revision")
    revision = hashlib.sha256(body.encode()).hexdigest()
    if command.group(3) != revision:
        raise ValueError("The explicitly selected Issue body revision has changed")
    number, issue_id, comment_id = snapshot.get("number"), snapshot.get("id"), comment.get("id")
    if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in (number, issue_id, comment_id)):
        raise ValueError("Objective scope command requires Issue and comment identities")
    assert isinstance(number, int) and isinstance(issue_id, int) and isinstance(comment_id, int)
    created_at = comment.get("created_at")
    if not isinstance(created_at, str) or comment.get("updated_at") != created_at:
        raise ValueError("Objective decisions require an unedited created comment")
    created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    if created.tzinfo is None:
        raise ValueError("Objective comment timestamp must identify its timezone")
    created = created.astimezone(timezone.utc)
    selected = ObjectiveScopeSelection(
        issue_number=int(number),
        issue_id=int(issue_id),
        request_id=command.group(2),
        revision=revision,
        objective=objective,
        owner_identity=owner_identity,
        comment_id=int(comment_id),
        comment_created_at=created.isoformat(),
        preflight_identity=command.group(4) or "",
        title=title if isinstance(title := snapshot.get("title"), str) else None,
        body=body,
    )
    if command.group(1) == "preflight" and command.group(4) is not None:
        raise ValueError("A scope preflight request cannot select a prior preflight identity")
    now = time.time()
    if command.group(1) == "preflight":
        return store.prepare_scope_decision(selected, now)
    return store.confirm_scope_decision(selected, now)
