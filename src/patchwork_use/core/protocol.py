"""Canonical v2 data contracts shared across core, live, adapters, telemetry, and grounding."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from PIL import Image

INCIDENT_SCHEMA_V2 = "patchwork.incident_bundle/v2"

AdapterState = Literal["IDLE", "RUNNING", "STOPPED", "ERROR"]


@dataclass(slots=True)
class SomBox:
    """Set-of-Mark bounding box (default: pixel coordinates; optionally ``norm`` 0..1000)."""

    box_id: str
    label: str
    x1: int
    y1: int
    x2: int
    y2: int
    score: float = 1.0
    source: str = "ocr"
    coord_space: Literal["pixel", "norm"] = "pixel"

    @property
    def center_px(self) -> tuple[int, int]:
        return ((self.x1 + self.x2) // 2, (self.y1 + self.y2) // 2)

    def to_dict(self) -> dict[str, Any]:
        cx, cy = self.center_px
        return {
            "box_id": self.box_id,
            "label": self.label,
            "x1": self.x1,
            "y1": self.y1,
            "x2": self.x2,
            "y2": self.y2,
            "center_x": cx,
            "center_y": cy,
            "score": round(self.score, 4),
            "source": self.source,
            "coord_space": self.coord_space,
        }


@dataclass(slots=True)
class FramePacket:
    """Single captured frame with optional Set-of-Mark annotations."""

    image: Image.Image
    timestamp_ms: int
    source_label: str
    width: int
    height: int
    som_boxes: list[SomBox] = field(default_factory=list)


@dataclass(slots=True)
class ActionSpec:
    """Normalized input action dispatched to an adapter or input backend."""

    kind: Literal["click", "key", "drag", "scroll", "relative_move"]
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ActionResult:
    """Outcome of executing an ``ActionSpec``."""

    ok: bool
    kind: str
    detail: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False


@dataclass(slots=True)
class AdapterEvent:
    """Normalized lifecycle or error event emitted by an underlying automation runner."""

    timestamp_ms: int
    adapter: str
    kind: str
    task_name: str
    node_name: str = ""
    ocr_texts: list[str] = field(default_factory=list)
    screenshot_path: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AdapterStatus:
    """Point-in-time status snapshot of a skill automation adapter."""

    adapter: str
    state: AdapterState
    active_task: str = ""
    last_node: str = ""
    last_5_nodes: list[str] = field(default_factory=list)
    supports_background: bool = False
    pid: int | None = None


@dataclass(slots=True)
class TelemetrySlice:
    """Structured telemetry excerpt from an observer or backend log."""

    source: str
    window_s: float = 5.0
    lines: list[str] = field(default_factory=list)
    exceptions: list[str] = field(default_factory=list)
    net_events: list[dict[str, Any]] = field(default_factory=list)
    ui_events: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RepairVerdict:
    """Decision written by an external repair agent into ``repair_verdict.json``."""

    incident_id: str
    decision: Literal["REPAIRED_RETEST", "CLIENT_ONLY_IGNORE", "NEEDS_HUMAN"]
    note: str = ""
    patch_files: list[str] = field(default_factory=list)


__all__ = [
    "INCIDENT_SCHEMA_V2",
    "ActionResult",
    "ActionSpec",
    "AdapterEvent",
    "AdapterState",
    "AdapterStatus",
    "FramePacket",
    "RepairVerdict",
    "SomBox",
    "TelemetrySlice",
]
