"""Unified automation adapter interface for desktop, HTTP JSON-RPC, and custom skill runners."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..core.protocol import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterState,
    AdapterStatus,
    FramePacket,
    SomBox,
)


class SkillAdapter(ABC):
    """Abstract adapter bridging a deterministic automation engine into ``PatchworkArbitrator``."""

    name: str = "base"

    @abstractmethod
    def attach(self, *, dry_run: bool = True) -> dict[str, Any]: ...

    def list_skills(self) -> list[str]:
        return []

    def capabilities(self) -> list[str]:
        """Return the list of capabilities / skills supported by this adapter."""
        return self.list_skills()

    def supports(self, capability: str) -> bool:
        """Return True if ``capability`` is advertised by :meth:`capabilities`."""
        wanted = capability.strip().lower()
        if not wanted:
            return False
        return any(cap.strip().lower() == wanted for cap in self.capabilities())

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        if type(self).run_task is not SkillAdapter.run_task:
            return self.run_task(skill_name, options)
        raise NotImplementedError(f"{type(self).__name__} must implement run_skill()")

    def stop_skill(self) -> dict[str, Any]:
        if type(self).stop_task is not SkillAdapter.stop_task:
            return self.stop_task()
        raise NotImplementedError(f"{type(self).__name__} must implement stop_skill()")

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        _ = (timeout_s, exit_nodes)
        return {"ok": False, "reason": f"CAPABILITY_NOT_SUPPORTED:autofight:{self.name}"}

    def grab_frame_som(self) -> FramePacket | None:
        return None

    def send_input(self, action: ActionSpec) -> ActionResult:
        return ActionResult(
            ok=False,
            kind=action.kind,
            detail={"reason": f"SEND_INPUT_NOT_IMPLEMENTED:{self.name}"},
            dry_run=True,
        )

    @abstractmethod
    def poll_events(self) -> list[AdapterEvent]: ...

    @abstractmethod
    def get_status(self) -> AdapterStatus: ...

    @abstractmethod
    def tail_logs(self, lines: int = 80) -> list[str]: ...

    # Backward-compatible non-abstract aliases
    def run_task(self, task_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.run_skill(task_name, options)

    def stop_task(self) -> dict[str, Any]:
        return self.stop_skill()


ZoneAdapter = SkillAdapter
AutomationAdapter = SkillAdapter

__all__ = [
    "ActionResult",
    "ActionSpec",
    "AdapterEvent",
    "AdapterState",
    "AdapterStatus",
    "AutomationAdapter",
    "FramePacket",
    "SkillAdapter",
    "SomBox",
    "ZoneAdapter",
]
