"""Structural protocol and result contracts for game automation backends."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..capture import TimestampedFrame


@dataclass(slots=True)
class BackendTaskResult:
    """Normalized outcome of executing a named automation task on a backend."""

    ok: bool
    backend: str
    task_name: str
    state: str = "succeeded"
    duration_ms: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "backend": self.backend,
            "task_name": self.task_name,
            "state": self.state,
            "duration_ms": round(float(self.duration_ms), 3),
            "data": dict(self.data),
            "error": self.error,
        }


@runtime_checkable
class GameBackendProtocol(Protocol):
    """Uniform structural protocol implemented by all game automation backends."""

    name: str
    kind: str

    def attach(self, *, dry_run: bool = False) -> dict[str, Any]: ...

    def detach(self) -> None: ...

    def health(self) -> dict[str, Any]: ...

    def list_tasks(self) -> list[str]: ...

    def run_task(
        self,
        task_name: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 60.0,
    ) -> BackendTaskResult: ...

    def stop_task(self) -> dict[str, Any]: ...

    def grab_frame(self) -> TimestampedFrame | None: ...

    def send_input(
        self,
        kind: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


__all__ = [
    "BackendTaskResult",
    "GameBackendProtocol",
]
