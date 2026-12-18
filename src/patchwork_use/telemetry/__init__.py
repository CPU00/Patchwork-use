"""Telemetry providers and bounded log tailers for Patchwork-Use."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .base import TelemetryProvider, TelemetrySlice, TelemetrySources, ZoneTelemetryProvider, stream_tail_lines
    from .sqlite_observer import ReadOnlySqliteObserver, ServerObserver

_EXPORTS: dict[str, tuple[str, str]] = {
    "TelemetryProvider": (".base", "TelemetryProvider"),
    "TelemetrySlice": (".base", "TelemetrySlice"),
    "TelemetrySources": (".base", "TelemetrySources"),
    "ZoneTelemetryProvider": (".base", "ZoneTelemetryProvider"),
    "stream_tail_lines": (".base", "stream_tail_lines"),
    "ReadOnlySqliteObserver": (".sqlite_observer", "ReadOnlySqliteObserver"),
    "ServerObserver": (".sqlite_observer", "ServerObserver"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "ReadOnlySqliteObserver",
    "ServerObserver",
    "TelemetryProvider",
    "TelemetrySlice",
    "TelemetrySources",
    "ZoneTelemetryProvider",
    "stream_tail_lines",
]
