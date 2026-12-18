"""Stdlib-only structural Protocol contracts shared across Patchwork-Use layers."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .types import StateEntity


@runtime_checkable
class MiddlewareProtocol(Protocol):
    """Composable gateway middleware invoked around action execution."""

    name: str

    def before(self, ctx: Any) -> Any: ...

    def after(self, ctx: Any, decision: Any) -> Any: ...


@runtime_checkable
class ObserverProtocol(Protocol):
    """Domain observer emitting typed :class:`StateEntity` items."""

    scope: str
    detail: str
    source: str
    reliability: float

    def observe(self) -> list[StateEntity]: ...


@runtime_checkable
class VerifierProtocol(Protocol):
    """Named verification predicate evaluated against world state and action outputs."""

    name: str

    def __call__(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class RecipeProtocol(Protocol):
    """Parameterized domain recipe runnable inside a Session or Code Mode program."""

    name: str

    def __call__(self, pw: Any, params: dict[str, Any]) -> Any: ...


@runtime_checkable
class BridgeTransportProtocol(Protocol):
    """In-proc or local JSON-RPC bridge transport to a resident application."""

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def close(self) -> None: ...


@runtime_checkable
class SnapshotProviderProtocol(Protocol):
    """Application history snapshot & rollback hook for reversible execution."""

    def take_snapshot(self) -> str: ...

    def restore_snapshot(self, snapshot_id: str) -> bool: ...


__all__ = [
    "BridgeTransportProtocol",
    "MiddlewareProtocol",
    "ObserverProtocol",
    "RecipeProtocol",
    "SnapshotProviderProtocol",
    "VerifierProtocol",
]
