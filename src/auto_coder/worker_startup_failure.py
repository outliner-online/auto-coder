"""Closed, non-secret startup failure facts shared by worker and its observers."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from .worker_network_protocol import valid_token

_LAUNCH_OPERATIONS = {"START", "RESTART_WORKER", "RECOVER_PREVIOUS", "RECOVER_PREVIOUS_REBOOT"}


@dataclass(frozen=True)
class StartupLaunchBinding:
    """Closed launch scope corroborated by the Supervisor's pre-spawn record."""

    launch_operation_id: str
    effect_generation: str
    repository: str
    channel: str
    deployment_generation: str
    runtime_id: str

    @classmethod
    def from_value(cls, value: object) -> StartupLaunchBinding | None:
        if not isinstance(value, dict) or set(value) != {"launch_operation_id", "effect_generation", "repository", "channel", "deployment_generation", "runtime_id"}:
            return None
        if not all(isinstance(item, str) for item in value.values()):
            return None
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value["launch_operation_id"]) is None
            or not valid_token(value["effect_generation"])
            or not valid_token(value["deployment_generation"])
            or len(value["repository"]) > 200
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", value["repository"]) is None
            or value["repository"].split("/")[-1] in {".", ".."}
            or value["channel"] not in {"beta", "release"}
            or re.fullmatch(r"[A-Za-z0-9]{1,128}", value["runtime_id"]) is None
        ):
            return None
        return cls(**value)

    def matches_launch(self, state: dict[str, object]) -> bool:
        """Require the original accepted record, never reconstruct missing scope."""
        operations = state.get("operations")
        launch = operations.get(self.launch_operation_id) if isinstance(operations, dict) else None
        if not isinstance(launch, dict):
            return False
        request, runtime = launch.get("request"), launch.get("runtime")
        return (
            launch.get("startup_binding") == asdict(self)
            and launch.get("effect_generation") == self.effect_generation
            and isinstance(request, dict)
            and request.get("operation_id") == self.launch_operation_id
            and request.get("operation") in _LAUNCH_OPERATIONS
            and isinstance(runtime, dict)
            and runtime.get("runtime_id") == self.runtime_id
            and state.get("selected_runtime_id") == self.runtime_id
        )


@dataclass(frozen=True)
class StartupReconciliationFailure:
    """A sticky terminal startup disposition, bound by the enclosing worker identity."""

    failure_id: str
    reason: str = "startup_reconciliation_abandoned"


def observed_startup_failure(observation: object) -> StartupReconciliationFailure | None:
    """Recognize only a closed typed fact, never an error message or timeout."""
    if not isinstance(observation, dict):
        return None
    lifecycle, invocations = observation.get("lifecycle"), observation.get("invocations")
    if not isinstance(lifecycle, dict) or not isinstance(invocations, dict) or lifecycle.get("state") not in {"failed_awaiting_drain", "draining"} or lifecycle.get("startup_reconciled") is not False or lifecycle.get("daemon_serving") is not False or invocations.get("state") != "draining":
        return None
    return startup_failure_fact(lifecycle.get("startup_failure"))


def startup_failure_fact(failure: object) -> StartupReconciliationFailure | None:
    """Validate the closed durable fact independently of live observation state."""
    if not isinstance(failure, dict) or set(failure) != {"failure_id", "reason"} or failure.get("reason") != "startup_reconciliation_abandoned":
        return None
    identity = failure.get("failure_id")
    if not isinstance(identity, str) or re.fullmatch(r"[0-9a-f]{32}", identity) is None:
        return None
    return StartupReconciliationFailure(identity)


@dataclass(frozen=True)
class StartupAccessFailure:
    """Terminal pre-dispatch outcome, distinct from worker graceful closure."""

    launch_operation_id: str
    effect_generation: str
    repository: str
    channel: str
    deployment_generation: str
    runtime_id: str
    pid: int
    start_token: str
    schema_version: int = 1
    outcome: str = "startup_access_failed"
    dispatch_state: str = "not_entered"


def persist_startup_access_failure(repository: str | None) -> None:
    """Write a closed terminal fact only from the CLI's pre-dispatch access check.

    The launch grant is supplied by the Supervisor, never inferred for old runs.
    No exception text, request URL, token or GitHub response is retained.
    """
    import json
    import os
    from pathlib import Path

    from .worker_supervisor_store import SupervisorStore

    try:

        def closed_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
            value: dict[str, object] = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("duplicate startup binding field")
                value[key] = item
            return value

        binding = StartupLaunchBinding.from_value(json.loads(os.environ.get("AUTO_CODER_STARTUP_BINDING", "null"), object_pairs_hook=closed_object))
        if binding is None or binding.repository != repository or binding.repository != os.environ.get("AUTO_CODER_REPOSITORY") or binding.channel != os.environ.get("AUTO_CODER_CHANNEL") or binding.deployment_generation != os.environ.get("AUTO_CODER_DEPLOYMENT_GENERATION"):
            return
        root = Path(os.environ["AUTO_CODER_RUNTIME_ROOT"])
        if not root.is_absolute():
            return
        state = SupervisorStore(root / "supervisor" / "state.json").read()
        if not binding.matches_launch(state):
            return
        pid = os.getpid()
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        if re.fullmatch(r"[0-9]+", fields[19]) is None:
            return
        intent = state.get("launch_intent")
        launch = state["operations"][binding.launch_operation_id]
        if intent is not None:
            # This record is fsynced before Popen. PID publication may race the
            # child's access check, so it is optional here, never fabricated.
            if not isinstance(intent, dict) or intent.get("startup_binding") != asdict(binding) or intent.get("generation") != binding.deployment_generation or intent.get("runtime") != launch["runtime"] or ("pid" in intent and intent["pid"] != pid):
                return
        else:
            worker = state.get("worker")
            expected = {
                "pid": pid,
                "start_token": fields[19],
                "process_run_id": None,
                "launch_operation_id": binding.launch_operation_id,
                "deployment_generation": binding.deployment_generation,
                "runtime_id": binding.runtime_id,
                "ready": launch["runtime"].get("ready"),
                "ready_path": launch["runtime"].get("ready_path"),
            }
            if not isinstance(worker, dict) or not expected.keys() <= worker.keys() or any(worker[key] != item for key, item in expected.items()):
                return
        outcome = StartupAccessFailure(**asdict(binding), pid=pid, start_token=fields[19])
        SupervisorStore(root / "supervisor" / "startup-outcomes" / (binding.deployment_generation + ".json")).write(asdict(outcome))
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        # Failure to persist proof must leave the original UNKNOWN fence intact.
        return
