"""Private production adapter for the Issue guidance correction queue."""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import JSONResponse

from .cli_helpers import create_issue_guidance_backend_manager
from .issue_guidance_correction import FIELDS, HEX, PATH, PUBLISH_FIELDS, Correction, CorrectionQueue, IssueSnapshot
from .llm_backend_config import active_repo_context
from .logger_config import get_logger

if TYPE_CHECKING:
    from .worker_management_bridge import WorkerManagementBridge

logger = get_logger(__name__)


class WorkerIssueGuidance:
    def __init__(self, bridge: WorkerManagementBridge) -> None:
        self.bridge = bridge
        self.repository = bridge.identity.repository
        self.authorization = getattr(bridge, "guidance_authorization", None)
        self.enabled = os.environ.get("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION") == "1"
        self.stopping = False
        self.task: asyncio.Task[None] | None = None
        self.queue = CorrectionQueue(getattr(bridge, "guidance_root", bridge.identity.runtime_root), self._read, self._write, self._generate, self._can_write)
        self._register()

    def _can_write(self) -> bool:
        return self.enabled and not self.stopping and not self.bridge.engine.is_draining and (self.authorization is None or self.authorization.permits({"operation_id": self.authorization.operation_id}))

    def _read(self, number: int) -> IssueSnapshot:
        if self.authorization is not None and number != self.authorization.issue_number:
            raise ValueError("outside maintenance authorization")
        owner, repo = self.repository.split("/")
        # Force a GitHub read, including when status is read back after an
        # ambiguous PATCH. A cached body is never a publication receipt.
        api = self.bridge.engine.github.api_for(self.repository, required_permissions={"issues": "read"}, extra_headers={"Cache-Control": "no-cache"}, subsystem="issue-guidance-correction")
        data = api.issues.get(owner, repo, number)
        body, updated = data.get("body"), data.get("updated_at")
        labels = data.get("labels")
        if data.get("number") != number or not isinstance(body, str) or not isinstance(updated, str) or not updated or not isinstance(labels, list):
            raise ValueError("malformed issue snapshot")
        names = {label.get("name") for label in labels if isinstance(label, dict)}
        allowed = data.get("state") == "open" and "pull_request" not in data and "review-ready" in names and "implementation-ready" not in names
        standalone = not data.get("parent_issue_url") and not re.search(r"(?mi)^[ \t]*Parent-Issue\s*:", body)
        return IssueSnapshot(number, body, updated, allowed and standalone)

    def _write(self, number: int, body: str) -> None:
        if self.authorization is not None and (number != self.authorization.issue_number or not self._can_write()):
            raise ValueError("outside maintenance authorization")
        owner, repo = self.repository.split("/")
        github = self.bridge.engine.github
        api = github.api_for(self.repository, required_permissions={"issues": "write"}, subsystem="issue-guidance-correction")
        # Use the ordinary controller, never the independent Reviewer App.
        # No retry wraps this PATCH, and only the body field is transmitted.
        with github._issue_read_mutation(self.repository):
            api.issues.update(owner, repo, number, body=body)

    def _generate(self, prompt: str) -> str:
        # A new read-only backend manager has automatic session resume disabled
        # by the existing factory. No review transcript or continuation ID.
        with active_repo_context(self.repository):
            manager = create_issue_guidance_backend_manager()
            if manager is None:
                raise RuntimeError("read-only model unavailable")
            result: str = manager._run_llm_cli(prompt, is_noedit=True)
            return result

    def _target_matches(self, data: dict[str, object]) -> bool:
        return (
            (self.authorization is None or self.authorization.permits(data))
            and data["repository"] == self.repository
            and data["channel"] == self.bridge.identity.channel
            and bool(self.bridge.artifact.process_run_id)
            and data["expected_process_run_id"] == self.bridge.artifact.process_run_id
            and data["expected_deployment_generation"] == self.bridge.identity.deployment_generation
        )

    def _register(self) -> None:
        @self.bridge.app.post(PATH, include_in_schema=False)
        async def enqueue(request: Request) -> JSONResponse:
            if not self.enabled:
                return self.bridge._error("disabled", "Issue guidance correction is disabled.", 503)
            try:
                raw = await request.body()
                if len(raw) > 16_384 or request.query_params:
                    raise ValueError("request exceeds scope")
                data = json.loads(raw)
                if not isinstance(data, dict) or set(data) != FIELDS:
                    raise ValueError("wrong fields")
                if not self._target_matches(data):
                    return self.bridge._error("wrong_target", "Worker identity does not match.", 409)
                correction = Correction(data["operation_id"], data["number"], data["expected_body_sha256"], data["findings"], data["expires_at"])
                result = await asyncio.to_thread(self.queue.submit, correction)
                status = result["status"]
                return JSONResponse(result, status_code=409 if status == "CONFLICT" else 202 if status == "QUEUED" else 200)
            except (ValueError, TypeError, AttributeError):
                return self.bridge._error("invalid_request", "Request is invalid.", 422)
            except Exception:
                return self.bridge._error("storage_unavailable", "Correction journal unavailable.", 503)

        @self.bridge.app.post(PATH + "/publish", include_in_schema=False)
        async def publish(request: Request) -> JSONResponse:
            if not self.enabled:
                return self.bridge._error("disabled", "Issue guidance correction is disabled.", 503)
            try:
                raw = await request.body()
                if len(raw) > 4096 or request.query_params:
                    raise ValueError("request exceeds scope")
                data = json.loads(raw)
                if not isinstance(data, dict) or set(data) != PUBLISH_FIELDS:
                    raise ValueError("wrong fields")
                if not self._target_matches(data):
                    return self.bridge._error("wrong_target", "Worker identity does not match.", 409)
                op, candidate, expiry = data["operation_id"], data["candidate_sha256"], data["expires_at"]
                if not isinstance(op, str) or not HEX.fullmatch(op) or not isinstance(candidate, str) or not HEX.fullmatch(candidate) or type(expiry) is not int:
                    raise ValueError("invalid publish parameters")
                result = await asyncio.to_thread(self.queue.publish, op, candidate, expiry)
                if result is None:
                    return self.bridge._error("not_found", "No committed correction receipt exists.", 404)
                return JSONResponse(result, status_code=409 if result["status"] == "CONFLICT" else 503 if result["status"] == "UNAVAILABLE" else 200)
            except (ValueError, TypeError):
                return self.bridge._error("invalid_request", "Request is invalid.", 422)
            except Exception:
                return self.bridge._error("storage_unavailable", "Correction journal unavailable.", 503)

        @self.bridge.app.get(PATH + "/{operation_id}", include_in_schema=False)
        async def read(operation_id: str, request: Request) -> JSONResponse:
            if not self.enabled:
                return self.bridge._error("disabled", "Issue guidance correction is disabled.", 503)
            if self.authorization is not None and operation_id != self.authorization.operation_id:
                return self.bridge._error("not_found", "No authorized correction receipt exists.", 404)
            if request.query_params or not HEX.fullmatch(operation_id):
                return self.bridge._error("invalid_request", "Request is invalid.", 422)
            try:
                result = await asyncio.to_thread(self.queue.status, operation_id)
            except Exception:
                return self.bridge._error("storage_unavailable", "Correction journal unavailable.", 503)
            if result is None:
                return self.bridge._error("not_found", "No committed correction receipt exists.", 404)
            return JSONResponse(result)

    async def _poll(self) -> None:
        while not self.stopping:
            try:
                await asyncio.to_thread(self.queue.step)
            except Exception as error:
                logger.warning("Issue guidance journal processing unavailable: {}", type(error).__name__)
            await asyncio.sleep(1)

    def start(self) -> None:
        if self.enabled:
            self.task = asyncio.create_task(self._poll(), name="private-issue-guidance-correction")

    async def close(self) -> None:
        self.stopping = True
        if self.task is not None:
            # Do not abandon an entered publication thread on graceful stop.
            await self.task
