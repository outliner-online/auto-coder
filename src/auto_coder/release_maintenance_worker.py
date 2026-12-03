"""Dedicated scoped guidance worker: no AutomationEngine or recovery schedulers."""

from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .release_maintenance import GuidanceAuthorization, terminal_identity
from .worker_management_bridge import WorkerManagementBridge, configured_identity
from .worker_supervisor import WorkerSupervisor
from .worker_supervisor_store import SupervisorStore


@dataclass
class MaintenanceServices:
    _github: Any = None
    is_draining: bool = False
    startup_failure_recovery_enabled: bool = False

    @property
    def github(self) -> Any:
        if self._github is None:
            from .util.gh_cache import create_controller_client

            self._github = create_controller_client(os.environ["AUTO_CODER_REPOSITORY"])
        return self._github


class ReleaseMaintenanceBridge(WorkerManagementBridge):
    def __init__(self, identity: Any, github: Any, authorization: GuidanceAuthorization) -> None:
        self.guidance_authorization = authorization
        self.guidance_root = identity.runtime_root / "supervisor" / ("maintenance-" + authorization.authorization_id)
        self.guidance_root.mkdir(mode=0o700, exist_ok=True)
        super().__init__(identity, MaintenanceServices(github))

    def _register_routes(self) -> None:
        # Keep the existing nonce/header and native consumer version contract.
        # Reevaluation, public API and AutomationEngine routes are not registered.
        self._register_observation_routes()

    def _observation(self, nonce: str) -> dict[str, object]:
        ready = bool(self.server is not None and self.server.started and self.issue_guidance.task is not None and not self.issue_guidance.task.done() and self.issue_guidance._can_write())
        return {
            **self._observation_identity(nonce),
            "lifecycle": {"state": "maintenance_ready" if ready else "maintenance_suspended", "startup_reconciled": False, "daemon_serving": False, "daemon_serving_reason": "legacy_automation_suspended"},
            "invocations": {"state": "suspended", "legacy_work": "unresolved_suspended"},
            "maintenance": {**asdict(self.guidance_authorization), "status": "READY" if ready else "SUSPENDED", "all_automation_suspended": True},
        }


def admitted_scope() -> tuple[Any, GuidanceAuthorization]:
    """Require the current Supervisor's durable admission, including spawn race."""
    repository = os.environ["AUTO_CODER_REPOSITORY"]
    identity = configured_identity(repository)
    if identity is None or identity.channel != "release" or identity.socket_path != identity.runtime_root / "management.sock" or os.environ.get("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION") != "1":
        raise ValueError("explicit canonical maintenance launch required")
    state = SupervisorStore(identity.runtime_root / "supervisor" / "state.json").read()
    maintenance = state["legacy_maintenance"]
    if maintenance["scope"] != {"repository": repository, "channel": identity.channel, "instance_id": os.environ["AUTO_CODER_SUPERVISOR_INSTANCE_ID"]} or maintenance["automation_suspended"] is not True or state["operations"] != maintenance["retained_operations"]:
        raise ValueError("maintenance scope mismatch")
    authorization = GuidanceAuthorization.parse(maintenance["authorization"])
    if not authorization.permits({"operation_id": authorization.operation_id}):
        raise ValueError("maintenance authorization expired")
    intent, worker = maintenance.get("pending_launch"), state.get("worker")
    if intent is not None:
        if intent["generation"] != identity.deployment_generation or intent["supervisor_pid"] != os.getppid() or WorkerSupervisor._start_token(os.getppid()) != intent["supervisor_start_token"]:
            raise ValueError("maintenance parent lifetime mismatch")
    elif not isinstance(worker, dict) or worker.get("mode") != "release_maintenance" or worker["pid"] != os.getpid() or worker["start_token"] != WorkerSupervisor._start_token(os.getpid()) or worker["deployment_generation"] != identity.deployment_generation:
        raise ValueError("maintenance worker lifetime mismatch")
    # Independent normal READY/interpreter verification is owned by Supervisor.
    # Also require this process's installed runtime marker, not an ambient flag.
    import sys

    from .worker_versions import RUNTIME_ID_FILENAME

    marker = Path(sys.prefix) / RUNTIME_ID_FILENAME
    if marker.read_text().strip() != maintenance["runtime"]["runtime_id"] or state["selected_runtime_id"] != maintenance["runtime"]["runtime_id"]:
        raise ValueError("installed maintenance runtime mismatch")
    return identity, authorization


async def run() -> None:
    identity, authorization = admitted_scope()
    bridge = ReleaseMaintenanceBridge(identity, None, authorization)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    await bridge.start()
    try:
        assert bridge.task is not None
        requested = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait({requested, bridge.task}, return_when=asyncio.FIRST_COMPLETED)
        if requested not in done:
            raise RuntimeError("maintenance listener exited unexpectedly")
        bridge.engine.is_draining = True
        await bridge.close()
        state = SupervisorStore(identity.runtime_root / "supervisor" / "state.json").read()
        worker = state["worker"]
        if worker["pid"] != os.getpid() or worker["start_token"] != WorkerSupervisor._start_token(os.getpid()) or worker["deployment_generation"] != identity.deployment_generation:
            raise ValueError("maintenance closure identity changed")
        worker = {**worker, "process_run_id": bridge.artifact.process_run_id}
        SupervisorStore(identity.runtime_root / "supervisor" / "maintenance-terminal.json").write(terminal_identity(state, worker))
    finally:
        bridge.engine.is_draining = True
        await bridge.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
