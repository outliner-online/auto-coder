"""Native persistent Codex turn, shared by the broker and the cold-resume probe."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, cast

from .opensandbox_broker_transport import BrokerError, CodexTurn, object_response, sandbox_identity


@dataclass
class Evidence:
    sandbox: str = ""
    thread: str = ""
    turn: str = ""
    earlier_turns: tuple[str, ...] = ()

    @property
    def history(self) -> tuple[str, ...]:
        return (*self.earlier_turns, self.turn)


class ThreadStartRefused(BrokerError):
    """The app server explicitly refused the fresh thread before any turn."""


class PersistentTurn(CodexTurn):
    def __init__(self, reader, writer, home: Path, audit: Callable[[dict[str, object]], None], current: Evidence, prior: Evidence | None, public_output=None, partial_output=None, *, before_resume: Callable[[], None] | None = None) -> None:
        super().__init__(reader, writer, public_output, partial_output)
        self.home = home
        self.audit = audit
        self.current = current
        self.prior = prior
        self.before_resume = before_resume
        self.rpc_method = ""

    async def call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        self.rpc_method = method
        try:
            return await super().call(method, params)
        finally:
            self.rpc_method = ""

    async def receive(self) -> dict[str, object]:
        reply = await super().receive()
        if self.rpc_method and reply.get("id") == self.sequence and "method" not in reply and "error" in reply:
            error = reply["error"]
            code = error.get("code") if isinstance(error, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            classification = "unclassified"
            if isinstance(message, str):
                bounded = message[:512].lower()
                if "not materialized" in bounded:
                    classification = "thread_not_materialized"
                elif "thread not found" in bounded or "no rollout found" in bounded:
                    classification = "thread_unavailable"
                elif "invalid params" in bounded or "invalid parameters" in bounded:
                    classification = "invalid_parameters"
            numeric = f" code={code}" if type(code) is int and -(2**63) <= code < 2**63 else ""
            error_type = ThreadStartRefused if self.rpc_method == "thread/start" and type(code) is int and isinstance(message, str) and "result" not in reply else BrokerError
            raise error_type(f"Codex refused {self.rpc_method}{numeric} classification={classification}")
        return reply

    @staticmethod
    def verify_environment(selected: object, cwd: str) -> None:
        if not isinstance(selected, list) or len(selected) != 1:
            raise BrokerError("Codex did not select exactly one executor")
        environment = object_response(selected[0])
        if environment.get("environmentId") != "fixture" or environment.get("cwd") not in (cwd, "file://" + cwd):
            raise BrokerError("Codex did not bind the new fixture executor")

    def inspect_thread(self, result: dict[str, object], expected: str, turns: tuple[str, ...]) -> dict[str, object]:
        thread = object_response(result.get("thread"))
        status = object_response(thread.get("status"))
        if thread.get("id") != expected or thread.get("ephemeral") is not False or status.get("type") != "idle":
            raise BrokerError("Codex did not return the exact idle persistent thread")
        history = thread.get("turns")
        if not isinstance(history, list):
            raise BrokerError("Codex did not return native turn history")
        actual = [(row.get("id"), row.get("status"), row.get("error")) for row in map(object_response, history)]
        if actual != [(turn_id, "completed", None) for turn_id in turns]:
            raise BrokerError("Codex did not return the exact completed turn history")
        if turns:
            path = thread.get("path")
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise BrokerError("Codex did not identify its persisted rollout file")
            rollout = Path(path).resolve(strict=True)
            if not rollout.is_relative_to(self.home) or not rollout.is_file():
                raise BrokerError("Codex rollout is outside the private Codex home")
        return thread

    async def implement(self, model: str, cwd: str, endpoint: str, bearer: str, prompt: str) -> str:
        environments = await self.attach_executor(cwd, endpoint, bearer)
        params: dict[str, object] = {
            "model": model,
            "cwd": cwd,
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
            "config": {
                "shell_environment_policy": {
                    "inherit": "none",
                    "set": {"PATH": "/usr/bin:/bin", "HOME": str(Path(cwd).parent / "home"), "TMPDIR": str(Path(cwd).parent / "tmp")},
                }
            },
        }
        prior_turns: tuple[str, ...] = ()
        if self.prior is None:
            metadata = await self.call("thread/start", {**params, "ephemeral": False, "historyMode": "legacy", "environments": environments})
            self.thread_id = sandbox_identity(object_response(metadata.get("thread")).get("id"))
        else:
            self.thread_id = self.prior.thread
            prior_turns = self.prior.history
            if self.before_resume is not None:
                self.before_resume()
            metadata = await self.call("thread/resume", {**params, "threadId": self.thread_id, "excludeTurns": False})
        if (metadata.get("cwd"), metadata.get("model"), metadata.get("approvalPolicy"), object_response(metadata.get("sandbox")).get("type")) != (cwd, model, "never", "dangerFullAccess"):
            raise BrokerError("Codex did not confirm the fixture execution policy")
        self.confirmed_model = cast(str, metadata["model"])
        thread = self.inspect_thread(metadata, self.thread_id, prior_turns)
        if self.prior is None:
            # A new thread can have no rollout yet. The single explicit start
            # selection and verified executor cwd cover servers that return null.
            if thread.get("environments") is not None:
                self.verify_environment(thread["environments"], cwd)
        else:
            self.audit({"stage": "cold_resume_history_verified", **vars(self.prior), "new_sandbox": self.current.sandbox})
            # Resume restores history. Select the authenticated host explicitly
            # before execution, then confirm the singleton binding by readback.
            await self.call("thread/settings/update", {"threadId": self.thread_id, "cwd": cwd, "environments": environments})
            bound = self.inspect_thread(await self.call("thread/read", {"threadId": self.thread_id, "includeTurns": True}), self.thread_id, prior_turns)
            self.verify_environment(bound.get("environments"), cwd)
        self.audit({"stage": "executor_verified", "thread": self.thread_id, "sandbox": self.current.sandbox})
        turn = await self.complete_turn(environments, prompt, previous_turn=prior_turns[-1] if prior_turns else "")
        if turn in prior_turns:
            raise BrokerError("Codex reused a completed turn identity")
        completed = self.inspect_thread(await self.call("thread/read", {"threadId": self.thread_id, "includeTurns": True}), self.thread_id, (*prior_turns, turn))
        self.verify_environment(completed.get("environments"), cwd)
        self.current.thread, self.current.turn = self.thread_id, turn
        return self.agent_messages.get(turn, "")
