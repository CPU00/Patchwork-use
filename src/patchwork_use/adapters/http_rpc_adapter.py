"""Generic loopback HTTP JSON-RPC 2.0 deterministic actuator adapter.

Bridges any localhost automation daemon exposing standard JSON-RPC methods
(``health``, ``list_tasks``, ``run_task``, ``stop_task``, ``get_run_status``,
``grab_frame``, ``send_input``, ``get_events``) into ``PatchworkArbitrator``.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import error as url_error
from urllib import request as url_request

from PIL import Image

from ..core.protocol import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterState,
    AdapterStatus,
    FramePacket,
    SomBox,
)
from ..core.state_source import (
    DEFAULT_MAX_RESPONSE_BYTES,
    LoopbackStateSource,
    StateObservation,
    StateReadResult,
    StateSourceError,
    validate_loopback_state_url,
)
from ..telemetry.base import stream_tail_lines
from .base import SkillAdapter

_LOGGER = logging.getLogger(__name__)


def _assert_loopback_url(url: str) -> None:
    validate_loopback_state_url(url)


@dataclass(slots=True)
class HttpRpcConfig:
    """Configuration for :class:`HttpRpcAdapter`."""

    target: str = "default"
    backend: str = "http_rpc"
    endpoint_url: str = "http://127.0.0.1:18765/rpc"
    bearer_token: str = ""
    timeout_s: float = 8.0
    log_file: Path | None = None
    state_url: str = ""
    tick_pointer: str = "/tickId"
    max_state_bytes: int = DEFAULT_MAX_RESPONSE_BYTES


class HttpRpcAdapter(SkillAdapter):
    """Loopback JSON-RPC 2.0 deterministic skill adapter with offline dry-run fallback."""

    name = "http_rpc"

    def __init__(
        self,
        cfg: HttpRpcConfig | None = None,
        *,
        state_source: LoopbackStateSource | None = None,
    ) -> None:
        self.cfg = cfg if cfg is not None else HttpRpcConfig()
        self.name = f"http_rpc:{self.cfg.backend}"
        self._state: AdapterState = "IDLE"
        self._active_task: str = ""
        self._active_run_id: str = ""
        self._last_nodes: list[str] = []
        self._events: list[AdapterEvent] = []
        self._event_cursor: int = 0
        self._dry_run: bool = True
        self._req_seq: int = 0
        self._remote_pid: int | None = None
        if state_source is not None:
            self._state_source: LoopbackStateSource | None = state_source
        elif self.cfg.state_url.strip():
            self._state_source = LoopbackStateSource(
                self.cfg.state_url,
                source_id=self.name,
                tick_pointer=self.cfg.tick_pointer,
                max_response_bytes=self.cfg.max_state_bytes,
                timeout_s=self.cfg.timeout_s,
            )
        else:
            self._state_source = None

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        _assert_loopback_url(self.cfg.endpoint_url)
        self._req_seq += 1
        body = json.dumps(
            {"jsonrpc": "2.0", "id": self._req_seq, "method": method, "params": dict(params or {})}
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cfg.bearer_token:
            headers["Authorization"] = f"Bearer {self.cfg.bearer_token}"
        req = url_request.Request(self.cfg.endpoint_url, data=body, headers=headers, method="POST")
        try:
            with url_request.urlopen(req, timeout=self.cfg.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except url_error.HTTPError as exc:
            raise RuntimeError(f"http_rpc HTTP {exc.code}: {exc.reason}") from exc
        doc = json.loads(raw)
        if "error" in doc and doc["error"] is not None:
            raise RuntimeError(f"http_rpc error: {doc['error']}")
        return doc.get("result")

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        self._dry_run = dry_run
        self._state = "IDLE"
        if not dry_run:
            try:
                health = self._rpc("health")
                if isinstance(health, dict) and health.get("pid"):
                    self._remote_pid = int(health["pid"])
                return {
                    "ok": True,
                    "adapter": self.name,
                    "dry_run": False,
                    "health": health,
                }
            except (
                StateSourceError,
                url_error.URLError,
                json.JSONDecodeError,
                OSError,
                RuntimeError,
                ValueError,
            ) as exc:
                self._state = "ERROR"
                return {"ok": False, "adapter": self.name, "reason": str(exc)}
        return {
            "ok": True,
            "adapter": self.name,
            "dry_run": True,
            "target": self.cfg.target,
            "backend": self.cfg.backend,
        }

    def list_skills(self) -> list[str]:
        if self._dry_run:
            return ["default_routine", "clear_popup", "verify_state"]
        res = self._rpc("list_tasks")
        if isinstance(res, list):
            return [str(x.get("name") or x.get("id") or "") for x in res if isinstance(x, dict)]
        return []

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        self._active_task = skill_name
        self._state = "RUNNING"
        self._push_node(skill_name)
        if self._dry_run:
            self._active_run_id = f"dry_{int(time.time() * 1000)}"
            self._events.append(
                AdapterEvent(
                    timestamp_ms=int(time.time() * 1000),
                    adapter=self.name,
                    kind="task_started",
                    task_name=skill_name,
                    node_name=skill_name,
                    detail={"run_id": self._active_run_id, "dry_run": True},
                )
            )
            return {"ok": True, "run_id": self._active_run_id, "task": skill_name, "dry_run": True}

        res = self._rpc("run_task", {"task_name": skill_name, "params": dict(options or {})})
        self._active_run_id = str(res.get("run_id", "")) if isinstance(res, dict) else ""
        return {"ok": True, "run_id": self._active_run_id, "raw": res, "dry_run": False}

    def stop_skill(self) -> dict[str, Any]:
        prev = self._active_task
        run_id = self._active_run_id
        if self._dry_run or not run_id:
            self._active_task = ""
            self._active_run_id = ""
            self._state = "STOPPED"
            return {"ok": True, "stopped_task": prev, "dry_run": self._dry_run}

        res = self._rpc("stop_task", {"run_id": run_id})
        self._active_task = ""
        self._active_run_id = ""
        self._state = "STOPPED"
        return {"ok": True, "stopped_task": prev, "raw": res, "dry_run": False}

    def get_run_status(self, run_id: str | None = None) -> dict[str, Any]:
        rid = run_id or self._active_run_id
        if self._dry_run or not rid:
            return {"run_id": rid, "state": "succeeded", "dry_run": True}
        res = self._rpc("get_run_status", {"run_id": rid})
        return res if isinstance(res, dict) else {"raw": res}

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.run_skill(
            "default_routine",
            {"timeout_s": timeout_s, "exit_nodes": list(exit_nodes or [])},
        )

    def grab_frame_som(self) -> FramePacket | None:
        ts_ms = int(time.time() * 1000)
        if self._dry_run:
            img = Image.new("RGB", (64, 36), (18, 22, 28))
            return FramePacket(
                image=img,
                timestamp_ms=ts_ms,
                source_label=f"{self.name}:dry_run",
                width=img.width,
                height=img.height,
                som_boxes=[],
            )
        res = self._rpc("grab_frame")
        if not isinstance(res, dict) or not res.get("image_b64"):
            return None
        img = Image.open(io.BytesIO(base64.b64decode(res["image_b64"]))).convert("RGB")
        boxes: list[SomBox] = []
        for idx, b in enumerate(res.get("boxes") or []):
            if not isinstance(b, dict):
                continue
            x1 = int(b.get("x1", b.get("x", 0)))
            y1 = int(b.get("y1", b.get("y", 0)))
            x2 = int(b.get("x2", x1 + int(b.get("w", 0))))
            y2 = int(b.get("y2", y1 + int(b.get("h", 0))))
            boxes.append(
                SomBox(
                    box_id=str(b.get("box_id", f"rpc_{idx}")),
                    label=str(b.get("label", b.get("name", ""))),
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                    score=float(b.get("score", 1.0)),
                    source=self.name,
                )
            )
        return FramePacket(
            image=img,
            timestamp_ms=ts_ms,
            source_label=self.name,
            width=img.width,
            height=img.height,
            som_boxes=boxes,
        )

    def send_input(self, action: ActionSpec) -> ActionResult:
        if self._dry_run:
            return ActionResult(ok=True, kind=action.kind, detail=dict(action.params), dry_run=True)
        try:
            res = self._rpc("send_input", {"kind": action.kind, "params": dict(action.params)})
            ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
            return ActionResult(ok=ok, kind=action.kind, detail={"raw": res}, dry_run=False)
        except (
            StateSourceError,
            url_error.URLError,
            json.JSONDecodeError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            return ActionResult(ok=False, kind=action.kind, detail={"error": str(exc)}, dry_run=False)

    def poll_events(self) -> list[AdapterEvent]:
        if not self._dry_run:
            try:
                res = self._rpc("get_events", {"since": self._event_cursor})
                if isinstance(res, dict):
                    self._event_cursor = int(res.get("cursor", self._event_cursor))
                    for item in res.get("events") or []:
                        if isinstance(item, dict):
                            self._events.append(
                                AdapterEvent(
                                    timestamp_ms=int(float(item.get("ts", time.time())) * 1000),
                                    adapter=self.name,
                                    kind=str(item.get("kind", "event")),
                                    task_name=self._active_task,
                                    detail=dict(item.get("payload") or {}),
                                )
                            )
            except (
                StateSourceError,
                url_error.URLError,
                json.JSONDecodeError,
                OSError,
                RuntimeError,
                ValueError,
            ) as exc:
                _LOGGER.debug("http_rpc poll_events failed: %s", exc)
        out = list(self._events)
        self._events.clear()
        return out

    def poll_state(self) -> StateReadResult | None:
        """Read the optional read-only loopback ``StateSource`` configured on this adapter."""
        if self._dry_run:
            return StateReadResult(
                status="changed",
                modified=True,
                source_id=self.name,
                etag=None,
                observation=StateObservation(
                    source_id=self.name,
                    tick=0,
                    schema_version="",
                    etag=None,
                    state={"dry_run": True, "target": self.cfg.target},
                ),
            )
        if self._state_source is None:
            return None
        return self._state_source.poll()

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._last_nodes[-1] if self._last_nodes else "",
            last_5_nodes=list(self._last_nodes[-5:]),
            supports_background=False,
            pid=self._remote_pid,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        return stream_tail_lines(self.cfg.log_file, max_lines=lines)

    def _push_node(self, node_name: str) -> None:
        self._last_nodes.append(node_name)
        if len(self._last_nodes) > 20:
            self._last_nodes = self._last_nodes[-20:]


RpcShimConfig = HttpRpcConfig
RpcShimAdapter = HttpRpcAdapter

__all__ = [
    "HttpRpcAdapter",
    "HttpRpcConfig",
    "RpcShimAdapter",
    "RpcShimConfig",
]
