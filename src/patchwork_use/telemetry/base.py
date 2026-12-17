"""Base telemetry provider interface and bounded EOF reverse-seek log tailer."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.protocol import TelemetrySlice


def stream_tail_lines(
    path: Path | None,
    max_lines: int = 150,
    max_bytes: int = 512_000,
) -> list[str]:
    """Read at most ``max_lines`` from the end of ``path`` using bounded EOF reverse-seek.

    Never reads the entire file into memory, making it safe on multi-GB log files.
    """
    if path is None or max_lines <= 0 or max_bytes <= 0:
        return []
    try:
        if not path.is_file():
            return []
        with path.open("rb") as f:
            f.seek(0, 2)
            file_size = f.tell()
            if file_size <= 0:
                return []
            read_size = min(file_size, max_bytes)
            start_pos = file_size - read_size
            f.seek(start_pos, 0)
            chunk = f.read(read_size)
    except OSError:
        return []

    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start_pos > 0 and lines:
        lines = lines[1:]
    return lines[-max_lines:]


@dataclass(slots=True)
class TelemetrySources:
    """Optional log and database paths for slicing client, server, and runner telemetry."""

    obs_log_path: Path | None = None
    obs_cmd_out_path: Path | None = None
    server_log_path: Path | None = None
    maa_log_path: Path | None = None
    db_path: Path | None = None


class TelemetryProvider(ABC):
    """Abstract telemetry observer for an application, service, or backend database."""

    name: str = "base"

    @abstractmethod
    def query_tail(self, *, window_lines: int = 25, window_s: float = 5.0) -> TelemetrySlice: ...

    @abstractmethod
    def slice_incident(
        self,
        out_dir: Path,
        *,
        center_ts_us: int | None = None,
        window_s: float = 5.0,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def check_action_hit(self, since_ms: int) -> dict[str, Any]: ...


ZoneTelemetryProvider = TelemetryProvider

__all__ = [
    "TelemetryProvider",
    "TelemetrySlice",
    "TelemetrySources",
    "ZoneTelemetryProvider",
    "stream_tail_lines",
]
