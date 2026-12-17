"""Four-state Arbitrator FSM (``MODE_MAA`` / ``MODE_LIVE`` / ``MODE_REPAIR`` / ``MODE_HUMAN``).

Coordinates deterministic skill adapters, Gemini 4 Live tool calls, and external repair handoffs.
``MODE_SKILL`` is exposed as a semantic alias for ``MODE_MAA``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, Any, Literal

from PIL import Image

from ..live.frame_pipeline import FrameSource, crop_roi_hd, mad_frame_diff
from ..telemetry.base import TelemetryProvider
from .config import PatchworkConfig
from .cost_guard import CostGuard, StagnationDetectedError
from .gateway import ActionGateway
from .grounding import GroundingCascade
from .input_guard import (
    DryRunInputBackend,
    InputBackend,
    InputMutex,
    InputPermissionError,
    KillSwitchMonitor,
    UnattendedGuard,
)
from .protocol import AdapterEvent, RepairVerdict, SomBox
from .repair_bridge import IncidentBundler, RepairBridge

if TYPE_CHECKING:
    from ..adapters.base import SkillAdapter

ArbitratorMode = Literal["MODE_MAA", "MODE_LIVE", "MODE_REPAIR", "MODE_HUMAN"]

MODE_MAA: ArbitratorMode = "MODE_MAA"
MODE_SKILL: ArbitratorMode = "MODE_MAA"
MODE_LIVE: ArbitratorMode = "MODE_LIVE"
MODE_REPAIR: ArbitratorMode = "MODE_REPAIR"
MODE_HUMAN: ArbitratorMode = "MODE_HUMAN"


def _is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with ``pid`` currently exists."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return int(code.value) == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@dataclass(slots=True)
class ArbitratorTransition:
    timestamp_ms: int
    from_mode: ArbitratorMode
    to_mode: ArbitratorMode
    reason: str


@dataclass(slots=True)
class ActionVerifier:
    """Verifies click impact via MAD frame delta and telemetry, feeding ``CostGuard``."""

    cost_guard: CostGuard
    providers: list[TelemetryProvider] = field(default_factory=list)
    last_mad: float = 255.0

    def verify_click(
        self,
        *,
        x_px: float,
        y_px: float,
        before_frame: Image.Image | None,
        after_frame: Image.Image | None,
        since_ms: int,
    ) -> dict[str, Any]:
        if before_frame is not None and after_frame is not None:
            mad = mad_frame_diff(before_frame, after_frame)
        else:
            mad = self.cost_guard.cfg.stagnation_mad_threshold + 1.0
        self.last_mad = mad

        telemetry_hits: dict[str, Any] = {}
        for prov in self.providers:
            try:
                telemetry_hits[prov.name] = prov.check_action_hit(since_ms)
            except Exception as exc:  # noqa: BLE001
                telemetry_hits[prov.name] = {"error": f"{type(exc).__name__}: {exc}"}

        stagnation_tripped = False
        stagnation_error = ""
        try:
            self.cost_guard.record_click(x_px, y_px, mad)
        except StagnationDetectedError as exc:
            stagnation_tripped = True
            stagnation_error = str(exc)

        return {
            "mad": round(mad, 4),
            "stagnation_tripped": stagnation_tripped,
            "stagnation_error": stagnation_error,
            "telemetry_hits": telemetry_hits,
        }


@dataclass(slots=True)
class SkillRouter:
    """Routes deterministic skill invocations against an adapter's catalog."""

    adapter: SkillAdapter

    def list_skills(self) -> list[str]:
        try:
            return list(self.adapter.list_skills())
        except Exception:  # noqa: BLE001
            return []

    def resolve_skill(self, requested: str, *, allow_unlisted: bool = False) -> tuple[bool, str]:
        req = requested.strip()
        if not req:
            return False, "MISSING_SKILL_NAME"
        catalog = self.list_skills()
        if not catalog:
            return True, req
        if req in catalog:
            return True, req
        low = req.lower()
        for item in catalog:
            if item.lower() == low:
                return True, item
        if allow_unlisted:
            return True, req
        return False, f"UNKNOWN_SKILL:{req}"


class PatchworkArbitrator:
    """Coordinates ``SkillAdapter``, Gemini 4 Live tool calls, and external repair handoffs."""

    def __init__(
        self,
        cfg: PatchworkConfig,
        adapter: SkillAdapter,
        *,
        input_backend: InputBackend | None = None,
        cost_guard: CostGuard | None = None,
        bundler: IncidentBundler | None = None,
        kill_switch: KillSwitchMonitor | None = None,
        guard: UnattendedGuard | None = None,
        telemetry_providers: list[TelemetryProvider] | None = None,
        grounding: GroundingCascade | None = None,
        frame_source: FrameSource | None = None,
        gateway: ActionGateway | None = None,
    ) -> None:
        self.cfg = cfg
        self.adapter = adapter
        self.input_backend: InputBackend = input_backend if input_backend is not None else DryRunInputBackend()
        self.cost_guard: CostGuard = cost_guard if cost_guard is not None else CostGuard(cfg=cfg.budget)
        self.telemetry_providers: list[TelemetryProvider] = list(telemetry_providers or [])
        self.grounding: GroundingCascade = (
            grounding if grounding is not None else GroundingCascade(enable_deixis=False)
        )
        self.frame_source: FrameSource | None = frame_source

        session_id = datetime.now(timezone.utc).strftime("sess_%Y%m%d_%H%M%S")
        self.bundler: RepairBridge = (
            bundler
            if bundler is not None
            else RepairBridge(
                incident_root=cfg.incident_root,
                session_id=session_id,
                zone=cfg.zone,
                profile=cfg.profile,
                providers=self.telemetry_providers,
            )
        )
        if guard is not None:
            self.guard = guard
        else:
            ks = kill_switch if kill_switch is not None else KillSwitchMonitor()
            self.guard = UnattendedGuard(
                execution_mode=cfg.execution_mode,
                stop_sentinel_path=cfg.stop_sentinel_path,
                kill_switch=ks,
            )
        self.kill_switch: KillSwitchMonitor = self.guard.kill_switch
        self.verifier = ActionVerifier(cost_guard=self.cost_guard, providers=self.telemetry_providers)
        self.skill_router = SkillRouter(adapter=self.adapter)
        self.gateway: ActionGateway = (
            gateway
            if gateway is not None
            else ActionGateway(cost_guard=self.cost_guard, dry_run=isinstance(self.input_backend, DryRunInputBackend))
        )

        self.mutex = InputMutex()
        self.mode: ArbitratorMode = MODE_MAA
        self.transitions: list[ArbitratorTransition] = []
        self.recent_actions: list[dict[str, Any]] = []
        self.last_keyframe: Image.Image | None = None
        self.last_som_boxes: list[SomBox] = []
        self.last_incident_path: Path | None = None
        self._active_incident_id: str | None = None
        self._repair_counts: dict[str, int] = {}
        self._live_steps: int = 0
        self.mutex.acquire("MAA")

    def _record_transition(self, target: ArbitratorMode, reason: str) -> None:
        prev = self.mode
        self.mode = target
        if prev == MODE_REPAIR and target != MODE_REPAIR:
            self._active_incident_id = None
        self.transitions.append(
            ArbitratorTransition(
                timestamp_ms=int(time.time() * 1000),
                from_mode=prev,
                to_mode=target,
                reason=reason,
            )
        )

    def _note_action(self, actor: str, action: str, detail: dict[str, Any] | None = None) -> None:
        self.recent_actions.append(
            {
                "t_ms": int(time.time() * 1000),
                "actor": actor,
                "action": action,
                "detail": detail or {},
            }
        )
        if len(self.recent_actions) > 40:
            self.recent_actions = self.recent_actions[-40:]

    def update_frame(self, image: Image.Image, som_boxes: list[SomBox] | None = None) -> None:
        self.last_keyframe = image
        if som_boxes is not None:
            self.last_som_boxes = list(som_boxes)

    def switch_to_live(self, reason: str) -> dict[str, Any]:
        if self.mode == MODE_HUMAN:
            return {"ok": False, "reason": "LOCKED_BY_HUMAN"}
        if self.mode == MODE_MAA:
            self.adapter.stop_skill()
            self.mutex.release("MAA")
        if self.mutex.owner != "LIVE":
            self.mutex.acquire("LIVE")
        self._live_steps = 0
        self._record_transition(MODE_LIVE, reason)
        return {"ok": True, "mode": self.mode}

    def switch_to_maa(
        self,
        task_name: str,
        reason: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.mode == MODE_HUMAN:
            return {"ok": False, "reason": "LOCKED_BY_HUMAN"}
        if self.mutex.owner == "LIVE":
            self.mutex.release("LIVE")
        if self.mutex.owner != "MAA":
            self.mutex.acquire("MAA")
        res = self.adapter.run_skill(task_name, options=options)
        if not res.get("ok"):
            return res
        self._record_transition(MODE_MAA, reason)
        self._note_action("skill_adapter", f"run_skill:{task_name}", res)
        return {"ok": True, "mode": self.mode, "task": task_name}

    def switch_to_skill(
        self,
        skill_name: str,
        reason: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Semantic alias for :meth:`switch_to_maa`."""
        return self.switch_to_maa(skill_name, reason, options=options)

    def trigger_human_kill_switch(self, reason: str = "MANUAL_KILL_SWITCH") -> dict[str, Any]:
        self.adapter.stop_skill()
        self.mutex.force_human_takeover()
        self.gateway.lease_manager.force_human_takeover(reason)
        self._record_transition(MODE_HUMAN, reason)
        self._note_action("human", "kill_switch", {"reason": reason})
        return {"ok": True, "mode": self.mode, "reason": reason}

    def resume_from_human(self) -> dict[str, Any]:
        if self.mode != MODE_HUMAN:
            return {"ok": False, "reason": f"NOT_IN_MODE_HUMAN (mode={self.mode})"}
        self.guard.reset()
        self.mutex.resume_from_human()
        self.gateway.lease_manager.resume_from_human()
        self.mutex.acquire("MAA")
        self._record_transition(MODE_MAA, "HUMAN_EXPLICIT_RESUME")
        return {"ok": True, "mode": self.mode}

    def enter_repair(
        self,
        *,
        trigger_source: str,
        symptom: str,
        expected: str = "",
        failed_node: str = "",
        ocr_texts: list[str] | None = None,
    ) -> dict[str, Any]:
        prev_mode = self.mode
        pre_stop_status = self.adapter.get_status()
        self.adapter.stop_skill()
        if self.mutex.owner in ("MAA", "LIVE"):
            self.mutex.release(self.mutex.owner)
        self._record_transition(MODE_REPAIR, f"{trigger_source}:{symptom[:80]}")

        node_key = failed_node or pre_stop_status.last_node or symptom[:40]
        count = self._repair_counts.get(node_key, 0) + 1
        self._repair_counts[node_key] = count
        cap_reached = count > self.cfg.max_repair_rounds_per_node

        maa_ctx = {
            "adapter": pre_stop_status.adapter,
            "state_before_stop": pre_stop_status.state,
            "task_name": pre_stop_status.active_task,
            "failed_node": failed_node or pre_stop_status.last_node,
            "last_5_nodes": list(pre_stop_status.last_5_nodes),
            "pid": pre_stop_status.pid,
            "ocr_texts": list(ocr_texts or []),
            "repair_round": count,
            "repair_cap_reached": cap_reached,
        }
        bundle_path, bundle = self.bundler.emit_bundle(
            trigger_source=trigger_source,
            mode_before_incident=prev_mode,
            symptom=symptom,
            expected=expected,
            maa_context=maa_ctx,
            recent_actions=self.recent_actions,
            keyframe=self.last_keyframe,
            som_boxes=[b.to_dict() for b in self.last_som_boxes],
            cost_summary=self.cost_guard.summary(),
        )
        self.last_incident_path = bundle_path
        self._active_incident_id = str(bundle["incident_id"])
        if cap_reached:
            self.mutex.force_human_takeover()
            self.gateway.lease_manager.force_human_takeover(f"REPAIR_CAP_REACHED:{node_key}")
            self._record_transition(MODE_HUMAN, f"REPAIR_CAP_REACHED:{node_key}")
            self._note_action("arbitrator", "repair_cap_escalation", {"node": node_key, "round": count})
        return {
            "ok": True,
            "mode": self.mode,
            "incident_id": bundle["incident_id"],
            "bundle_path": str(bundle_path),
            "repair_round": count,
            "repair_cap_reached": cap_reached,
            "task_name_captured": pre_stop_status.active_task,
        }

    def apply_repair_verdict(self, verdict: RepairVerdict) -> dict[str, Any]:
        """Transition out of MODE_REPAIR based on an external repair agent's verdict."""
        if self.mode != MODE_REPAIR:
            return {
                "ok": False,
                "mode": self.mode,
                "reason": f"NOT_IN_MODE_REPAIR:{self.mode}",
            }
        if self._active_incident_id and verdict.incident_id != self._active_incident_id:
            return {
                "ok": False,
                "mode": self.mode,
                "reason": f"INCIDENT_ID_MISMATCH:expected={self._active_incident_id},got={verdict.incident_id}",
            }
        if verdict.decision == "NEEDS_HUMAN":
            return self.trigger_human_kill_switch(f"VERDICT_NEEDS_HUMAN:{verdict.note[:60]}")
        if verdict.decision in ("REPAIRED_RETEST", "CLIENT_ONLY_IGNORE"):
            return self.switch_to_live(f"verdict:{verdict.decision}:{verdict.incident_id}")
        return {"ok": False, "reason": f"UNKNOWN_VERDICT:{verdict.decision}"}

    def handle_adapter_event(self, event: AdapterEvent) -> dict[str, Any]:
        self._note_action(event.adapter, f"{event.kind}:{event.node_name}", event.detail)
        if event.kind in ("on_error", "task_failed"):
            return self.enter_repair(
                trigger_source="adapter_on_error",
                symptom=f"Adapter {event.adapter} failed at node {event.node_name or event.task_name}",
                expected="Pipeline node should transition cleanly",
                failed_node=event.node_name,
                ocr_texts=event.ocr_texts,
            )
        return {"ok": True, "mode": self.mode, "handled": event.kind}

    def _resolve_click_target(self, args: dict[str, Any]) -> tuple[int, int, str]:
        """Resolve click target through ``GroundingCascade`` (SoM -> Robotics-ER 2 -> Deixis -> direct)."""
        som_id = args.get("box_id") or args.get("som_id")
        target_desc = args.get("label") or args.get("target_desc")
        x_norm_arg = args.get("x_norm")
        y_norm_arg = args.get("y_norm")
        img_size = self.last_keyframe.size if self.last_keyframe is not None else (1280, 720)

        res = self.grounding.resolve(
            image=self.last_keyframe,
            image_size=img_size,
            som_id=som_id,
            target_desc=str(target_desc) if target_desc is not None else None,
            som_boxes=self.last_som_boxes,
            x_norm=x_norm_arg,
            y_norm=y_norm_arg,
        )
        if res.ok and res.x_norm is not None and res.y_norm is not None:
            if res.tier == "som" and res.reason.startswith("som_box:"):
                via = "som:" + res.reason[len("som_box:"):]
            else:
                via = f"{res.tier}:{res.reason}"
            return res.x_norm, res.y_norm, via

        xn = int(x_norm_arg) if x_norm_arg is not None else 500
        yn = int(y_norm_arg) if y_norm_arg is not None else 500
        return xn, yn, f"norm_fallback:{res.reason}"

    def _grab_post_action_frame(self) -> Image.Image | None:
        pkt = None
        if self.frame_source is not None:
            try:
                pkt = self.frame_source.grab()
            except Exception:  # noqa: BLE001
                pkt = None
        if pkt is None:
            try:
                pkt = self.adapter.grab_frame_som()
            except Exception:  # noqa: BLE001
                pkt = None
        if pkt is not None:
            self.update_frame(pkt.image, pkt.som_boxes)
            return pkt.image
        return None

    def _execute_verified_click(
        self,
        x_norm: int,
        y_norm: int,
        *,
        button: str = "left",
        clicks: int = 1,
        resolved_via: str = "norm",
        post_frame: Image.Image | None = None,
    ) -> dict[str, Any]:
        before_frame = self.last_keyframe
        since_ms = int(time.time() * 1000)
        res = self.input_backend.click_norm(x_norm, y_norm, button=button, clicks=clicks)
        x_px = float(res.get("x_px", x_norm))
        y_px = float(res.get("y_px", y_norm))
        self.guard.note_synthetic_cursor(x_px, y_px)

        after_frame = post_frame if post_frame is not None else self._grab_post_action_frame()
        if post_frame is not None:
            self.last_keyframe = post_frame
        ver = self.verifier.verify_click(
            x_px=x_px,
            y_px=y_px,
            before_frame=before_frame,
            after_frame=after_frame,
            since_ms=since_ms,
        )
        res["resolved_via"] = resolved_via
        res["verification"] = ver
        if ver["stagnation_tripped"]:
            return self.enter_repair(
                trigger_source="click_stagnation_breaker",
                symptom=ver["stagnation_error"],
                expected="UI state should change after repeated clicks",
            )
        return res

    def dispatch_live_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Single entry point for all NON_BLOCKING tool calls from ``GeminiLiveDriver``."""
        if self.guard.triggered and self.mode != MODE_HUMAN:
            self.trigger_human_kill_switch(self.guard.trigger_reason or "KILL_SWITCH")

        if name in ("query_telemetry_tail", "query_truth_snapshot"):
            win = int(args.get("window_lines", 25))
            return {"ok": True, **self.bundler.query_tail_summary(window_lines=win)}

        if name == "report_visual_anomaly":
            sev = str(args.get("severity", "LOW")).upper()
            symptom = str(args.get("symptom", ""))
            expected = str(args.get("expected", ""))
            needs_takeover = bool(args.get("needs_takeover", False))
            self._note_action("gemini_live", "report_visual_anomaly", {"severity": sev, "symptom": symptom})
            if sev == "HIGH":
                return self.enter_repair(
                    trigger_source="gemini_proactive_video",
                    symptom=symptom,
                    expected=expected,
                )
            if needs_takeover and self.mode == MODE_MAA:
                return self.switch_to_live(f"visual_anomaly_takeover:{symptom[:60]}")
            return {"ok": True, "mode": self.mode, "logged": True}

        if name == "request_takeover":
            reason = str(args.get("reason", "gemini_requested_takeover"))
            return self.switch_to_live(reason)

        if name == "emit_incident_bundle":
            return self.enter_repair(
                trigger_source="gemini_proactive_video",
                symptom=str(args.get("symptom", "unspecified")),
                expected=str(args.get("expected", "")),
            )

        if name == "inspect_roi_hd":
            if self.last_keyframe is None:
                return {"ok": False, "reason": "NO_KEYFRAME_AVAILABLE"}
            x1 = int(args.get("x1_norm", 0))
            y1 = int(args.get("y1_norm", 0))
            x2 = int(args.get("x2_norm", 1000))
            y2 = int(args.get("y2_norm", 1000))
            jpg_bytes = crop_roi_hd(self.last_keyframe, x1, y1, x2, y2, max_dim=1024)
            self._note_action("gemini_live", "inspect_roi_hd", {"roi": [x1, y1, x2, y2], "bytes": len(jpg_bytes)})
            return {
                "ok": True,
                "roi": [x1, y1, x2, y2],
                "bytes": len(jpg_bytes),
                "_inline_jpeg_bytes": jpg_bytes,
                "_scheduling": "WHEN_IDLE",
            }

        if name in ("request_maa_task", "run_deterministic_skill"):
            req_name = str(args.get("skill_name") or args.get("task_name") or "")
            ok_skill, resolved = self.skill_router.resolve_skill(req_name)
            if not ok_skill:
                return {"ok": False, "reason": resolved}
            opts = args.get("options")
            if opts is None and isinstance(args.get("options_json"), str) and args["options_json"].strip():
                try:
                    parsed_opts = json.loads(args["options_json"])
                    if isinstance(parsed_opts, dict):
                        opts = parsed_opts
                except ValueError:
                    opts = None
            return self.switch_to_maa(resolved, f"live_requested:{name}", opts)

        if name in ("invoke_maa_autofight", "invoke_autofight"):
            if self.mode != MODE_LIVE:
                return {"ok": False, "reason": f"AUTOFIGHT_BORROW_REQUIRES_MODE_LIVE (mode={self.mode})"}
            timeout_s = float(args.get("timeout_s", 90.0))
            self.mutex.release("LIVE")
            self.mutex.acquire("MAA")
            try:
                af_kwargs: dict[str, Any] = {"timeout_s": timeout_s}
                if self.cfg.stop_sentinel_path is not None:
                    if "stop_sentinel" in inspect.signature(self.adapter.invoke_autofight).parameters:
                        af_kwargs["stop_sentinel"] = self.cfg.stop_sentinel_path
                res = self.adapter.invoke_autofight(**af_kwargs)
                self._note_action("skill_adapter", "invoke_autofight", res)
            finally:
                self.mutex.release("MAA")
                self.mutex.acquire("LIVE")
            return res

        if name in ("click_target", "key_or_camera", "click_norm", "key_action", "drag_norm", "scroll"):
            try:
                self.mutex.require("LIVE")
            except InputPermissionError as exc:
                return {"ok": False, "reason": str(exc)}
            if self._live_steps >= self.cfg.max_live_explore_steps:
                return self.enter_repair(
                    trigger_source="live_max_steps_exceeded",
                    symptom=f"Exceeded max_live_explore_steps={self.cfg.max_live_explore_steps}",
                )
            self._live_steps += 1

            if name == "click_target":
                xn, yn, via = self._resolve_click_target(args)
                res = self._execute_verified_click(
                    xn,
                    yn,
                    button=str(args.get("button", "left")),
                    clicks=int(args.get("clicks", 1)),
                    resolved_via=via,
                )
            elif name == "click_norm":
                res = self._execute_verified_click(
                    int(args.get("x_norm", 500)),
                    int(args.get("y_norm", 500)),
                    button=str(args.get("button", "left")),
                    clicks=int(args.get("clicks", 1)),
                    resolved_via="click_norm",
                )
            elif name == "key_or_camera":
                act = str(args.get("action", "key")).lower()
                if act == "key":
                    res = self.input_backend.key_action(
                        str(args.get("vk_name", "ESC")),
                        hold_ms=int(args.get("hold_ms", 80)),
                    )
                elif act == "scroll":
                    res = self.input_backend.scroll(int(args.get("delta", 0)))
                elif act == "relative_move":
                    res = self.input_backend.relative_move(int(args.get("dx", 0)), int(args.get("dy", 0)))
                elif act == "drag":
                    res = self.input_backend.drag_norm(
                        int(args.get("x1_norm", 500)),
                        int(args.get("y1_norm", 500)),
                        int(args.get("x2_norm", 500)),
                        int(args.get("y2_norm", 500)),
                        duration_ms=int(args.get("duration_ms", 250)),
                    )
                else:
                    res = {"ok": False, "reason": f"UNKNOWN_KEY_OR_CAMERA_ACTION:{act}"}
            elif name == "key_action":
                res = self.input_backend.key_action(
                    str(args.get("vk_name", "ESC")),
                    hold_ms=int(args.get("hold_ms", 80)),
                )
            elif name == "drag_norm":
                res = self.input_backend.drag_norm(
                    int(args.get("x1_norm", 500)),
                    int(args.get("y1_norm", 500)),
                    int(args.get("x2_norm", 500)),
                    int(args.get("y2_norm", 500)),
                    duration_ms=int(args.get("duration_ms", 250)),
                )
            else:
                res = self.input_backend.scroll(int(args.get("delta", 0)))

            self._note_action("gemini_live", name, res)
            return res

        return {"ok": False, "reason": f"UNKNOWN_TOOL:{name}"}

    def _check_process_alive(self) -> bool:
        try:
            st = self.adapter.get_status()
        except Exception:  # noqa: BLE001
            return False
        if st.state == "ERROR":
            return False
        if st.pid is not None and not getattr(self.adapter, "_dry_run", True):
            return _is_pid_alive(st.pid)
        return True

    async def run_session(
        self,
        frame_source: FrameSource,
        *,
        max_ticks: int = 10,
        tick_interval_s: float = 0.05,
        wait_for_verdict: bool = False,
        verdict_timeout_s: float | None = None,
        process_alive_provider: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Async supervisor loop polling frames, adapter events, watchdogs, and repair verdicts."""
        ticks = 0
        verdicts_applied: list[str] = []
        stop_reason = "MAX_TICKS"

        while ticks < max_ticks:
            ticks += 1
            proc_alive = (
                bool(process_alive_provider())
                if process_alive_provider is not None
                else self._check_process_alive()
            )
            ok_wd, wd_reason = self.guard.check_watchdogs(
                live_steps=self._live_steps,
                max_live_steps=self.cfg.max_live_explore_steps,
                session_usd=self.cost_guard.session_usd,
                max_session_usd=self.cfg.budget.max_session_usd,
                process_alive=proc_alive,
            )
            if not ok_wd:
                self.trigger_human_kill_switch(wd_reason)
                stop_reason = wd_reason
                break

            frame = frame_source.grab()
            if frame is None:
                stop_reason = "FRAME_SOURCE_EXHAUSTED"
                break
            self.update_frame(frame.image, frame.som_boxes)

            for ev in self.adapter.poll_events():
                self.handle_adapter_event(ev)

            if self.mode == MODE_REPAIR and wait_for_verdict and self.last_incident_path is not None:
                verdict = await self.bundler.await_verdict(
                    self.last_incident_path.parent,
                    timeout_s=(
                        self.cfg.repair_verdict_timeout_s
                        if verdict_timeout_s is None
                        else verdict_timeout_s
                    ),
                    poll_interval_s=min(0.2, self.cfg.repair_verdict_poll_s),
                )
                if verdict is not None:
                    self.apply_repair_verdict(verdict)
                    verdicts_applied.append(verdict.decision)

            if self.mode == MODE_HUMAN:
                stop_reason = "MODE_HUMAN"
                break

            await asyncio.sleep(tick_interval_s)

        return {
            "ok": True,
            "ticks": ticks,
            "final_mode": self.mode,
            "stop_reason": stop_reason,
            "transitions": len(self.transitions),
            "verdicts_applied": verdicts_applied,
            "last_incident_path": str(self.last_incident_path) if self.last_incident_path else "",
            "cost": self.cost_guard.summary(),
        }


LiveAutoloopArbitrator = PatchworkArbitrator

__all__ = [
    "ActionVerifier",
    "ArbitratorMode",
    "ArbitratorTransition",
    "LiveAutoloopArbitrator",
    "MODE_HUMAN",
    "MODE_LIVE",
    "MODE_MAA",
    "MODE_REPAIR",
    "MODE_SKILL",
    "PatchworkArbitrator",
    "SkillRouter",
]
