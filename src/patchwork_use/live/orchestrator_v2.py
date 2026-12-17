"""Patchwork-Use v2 Multi-Model Orchestrator.

Composes 5 pillars into a single persistent multi-stage computer-use session:
1. ``SegmentedVideoRecorder`` — 1280x720 @ 5fps H.264 MP4 recording + JPEG fan-out.
2. ``GeminiLiveProactiveSession`` — persistent long-lived WebSocket with
   ``proactive_video=True`` + 6 ``NON_BLOCKING`` tools spanning all stages.
3. ``GeminiDecision2Engine`` — fast real-time ``classify_frame`` + full-clip
   ``.mp4`` ``audit_video_clip`` (free-first -> paid fallback).
4. ``GeminiEmbedding2Memory`` — SQLite 768-D multimodal vector memory
   for stuck detection and historical anomaly retrieval (free-first -> paid fallback).
5. ``RoboticsER2Client`` — free-first -> paid-fallback 2D spatial grounding (0 local VRAM).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from PIL import Image

from ..adapters.win32_desktop import (
    capture_hwnd_image as _win32_capture_hwnd_image,
    click_window_norm1000,
    send_vk_key,
)
from ..core.config import ApiKeyResolver, default_work_home
from ..core.gateway import ActionGateway, ActionIntent, ControlLease, PRIORITY_LIVE
from ..core.grounding import GroundingResult, RoboticsER2Client, RoboticsER2Config
from ..core.input_guard import resolve_vk_code
from ..telemetry.sqlite_observer import ReadOnlySqliteObserver
from .decision_engine import GeminiDecision2Engine, VideoAuditReport
from .embedding_memory import GeminiEmbedding2Memory
from .proactive_live import GeminiLiveProactiveSession, ProactiveEvent
from .video_recorder import SegmentedVideoRecorder, TimeSlicePacket

DEFAULT_V2_WORKDIR: Path = default_work_home() / "sessions"

DEFAULT_V2_SYSTEM_INSTRUCTION = (
    "You are the Patchwork-Use v2 Proactive Visual Supervision Agent. "
    "You continuously observe the live 720p application video stream across multiple stages "
    "on a single persistent WebSocket session. "
    "Whenever you notice an error popup, missing asset, UI freeze, desync, or anomaly, "
    "immediately call `flag_anomaly` (NON_BLOCKING). "
    "You may also call `click_ui`, `press_key`, `query_truth_db`, or `invoke_ok_skill` when helpful, "
    "and call `report_stage_complete` once the active stage goal is clearly verified."
)

ObsDeltaHook = Callable[[], dict[str, Any]]


def capture_hwnd_image(hwnd: int) -> Image.Image | None:
    """Capture ``hwnd`` client area directly to an in-memory PIL Image (DPI-aware)."""
    return _win32_capture_hwnd_image(hwnd)


_capture_hwnd_image = capture_hwnd_image


def serialize_proactive_event(ev: ProactiveEvent) -> dict[str, Any]:
    """Serialize a :class:`ProactiveEvent` into a JSON-compatible dictionary."""
    return {
        "ts": round(float(ev.ts), 3),
        "kind": str(ev.kind),
        "payload": dict(ev.payload),
    }


_serialize_proactive_event = serialize_proactive_event


@dataclass(slots=True)
class StageV2Report:
    """Complete telemetry and verification verdict for one recorded v2 stage."""

    stage_id: str
    segment_id: str
    clip_path: str
    clip_bytes: int
    duration_s: float
    frame_count: int
    encoder_used: str
    live_events: list[dict[str, Any]] = field(default_factory=list)
    live_stats: dict[str, Any] = field(default_factory=dict)
    decision_audit: dict[str, Any] = field(default_factory=dict)
    decision_checks: list[dict[str, Any]] = field(default_factory=list)
    embedding_index: dict[str, Any] = field(default_factory=dict)
    robotics_clicks: list[dict[str, Any]] = field(default_factory=list)
    actions_log: list[str] = field(default_factory=list)
    anomalies: list[dict[str, Any]] = field(default_factory=list)
    obs_sc_count: int = 0
    obs_excp_count: int = 0
    obs_uiclick_count: int = 0
    changed_tables: list[str] = field(default_factory=list)
    stage_verdict: str = "AUTO"
    passed: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report into a JSON-compatible dict."""
        return {
            "stage_id": self.stage_id,
            "segment_id": self.segment_id,
            "clip_path": self.clip_path,
            "clip_bytes": self.clip_bytes,
            "duration_s": round(self.duration_s, 3),
            "frame_count": self.frame_count,
            "encoder_used": self.encoder_used,
            "live_events": list(self.live_events),
            "live_stats": dict(self.live_stats),
            "decision_audit": dict(self.decision_audit),
            "decision_checks": list(self.decision_checks),
            "embedding_index": dict(self.embedding_index),
            "robotics_clicks": list(self.robotics_clicks),
            "actions_log": list(self.actions_log),
            "anomalies": list(self.anomalies),
            "obs_sc_count": self.obs_sc_count,
            "obs_excp_count": self.obs_excp_count,
            "obs_uiclick_count": self.obs_uiclick_count,
            "changed_tables": list(self.changed_tables),
            "stage_verdict": self.stage_verdict,
            "passed": self.passed,
            "error": self.error,
        }


class PatchworkV2Session:
    """Multi-stage Patchwork-Use v2 orchestrator sharing one persistent Live WebSocket."""

    def __init__(
        self,
        *,
        workdir: Path | None = None,
        zone: str = "default",
        db_path: Path | None = None,
        env_file: Path | None = None,
        usage_path: Path | None = None,
        api_key_resolver: ApiKeyResolver | None = None,
        default_proxy: str | None = None,
        system_instruction: str = "",
        truth_db_topics: dict[str, str] | None = None,
        recorder: SegmentedVideoRecorder | None = None,
        proactive_live: GeminiLiveProactiveSession | None = None,
        decision_engine: GeminiDecision2Engine | None = None,
        embedding_memory: GeminiEmbedding2Memory | None = None,
        robotics_client: RoboticsER2Client | None = None,
        ok_skill_handler: Callable[[str, float], dict[str, Any]] | None = None,
        click_fn: Callable[[int, float, float], dict[str, Any]] | None = None,
        key_fn: Callable[[int, int], dict[str, Any]] | None = None,
        obs_snapshot_fn: Callable[[str], Any] | None = None,
        obs_delta_fn: Callable[[str, Any], dict[str, Any]] | None = None,
        gateway: ActionGateway | None = None,
    ) -> None:
        self.workdir = Path(workdir) if workdir is not None else (default_work_home() / "sessions")
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.zone = zone
        self.db_path = Path(db_path) if db_path is not None else (self.workdir / "state.db")
        self.env_file = env_file
        self.usage_path = Path(usage_path) if usage_path is not None else (self.workdir / "api_usage_v2.json")
        self._api_key_resolver = api_key_resolver
        self._default_proxy = default_proxy
        self._default_system_instruction = system_instruction.strip() or DEFAULT_V2_SYSTEM_INSTRUCTION
        self._truth_db_topics: dict[str, str] = dict(truth_db_topics or {})

        self.recorder = (
            recorder
            if recorder is not None
            else SegmentedVideoRecorder(
                output_dir=self.workdir / "clips",
                zone=self.zone,
                width=1280,
                height=720,
                fps=5,
                prefer_amf=True,
            )
        )
        self.proactive_live = (
            proactive_live
            if proactive_live is not None
            else GeminiLiveProactiveSession(
                env_file=self.env_file,
                usage_path=self.workdir / "live_usage_v2.jsonl",
                max_fps=1.5,
                default_tier="free",
                fallback_to_paid=True,
                api_key_resolver=self._api_key_resolver,
                default_proxy=self._default_proxy,
            )
        )
        self.decision_engine = (
            decision_engine
            if decision_engine is not None
            else GeminiDecision2Engine(
                env_file=self.env_file,
                usage_path=self.usage_path,
                api_key_resolver=self._api_key_resolver,
                default_proxy=self._default_proxy,
            )
        )
        self.embedding_memory = (
            embedding_memory
            if embedding_memory is not None
            else GeminiEmbedding2Memory(
                db_path=self.workdir / "vector_memory.db",
                env_file=self.env_file,
                usage_path=self.usage_path,
                api_key_resolver=self._api_key_resolver,
                default_proxy=self._default_proxy,
            )
        )
        self.robotics_client = (
            robotics_client
            if robotics_client is not None
            else RoboticsER2Client(
                RoboticsER2Config(
                    tier="free",
                    fallback_to_paid=True,
                    env_file=self.env_file,
                    usage_path=self.workdir / "robotics_usage_v2.jsonl",
                    default_proxy=self._default_proxy,
                ),
                api_key_resolver=self._api_key_resolver,
            )
        )

        self._ok_skill_handler = ok_skill_handler
        self._click_fn = click_fn
        self._key_fn = key_fn
        self._obs_snapshot_fn = obs_snapshot_fn
        self._obs_delta_fn = obs_delta_fn

        self.gateway: ActionGateway = gateway if gateway is not None else ActionGateway(dry_run=False)
        self._session_lease: ControlLease = self.gateway.lease_manager.acquire(
            "live_session",
            PRIORITY_LIVE,
        )
        if getattr(self.proactive_live, "_on_cancel_callback", None) is None:
            self.proactive_live._on_cancel_callback = self._on_live_tools_cancelled

        self._state_lock = threading.Lock()
        self._active_hwnd: int = 0
        self._active_db_path: Path = self.db_path
        self._active_stage_dry_run: bool = False
        self._latest_jpeg: bytes = b""
        self._anomalies: list[dict[str, Any]] = []
        self._stage_anomalies: list[dict[str, Any]] = []
        self._stage_actions_log: list[str] = []
        self._stage_action_outcomes: list[dict[str, Any]] = []
        self._stage_robotics_clicks: list[dict[str, Any]] = []
        self._stage_decision_checks: list[dict[str, Any]] = []
        self._stage_verdict: str = "AUTO"
        self._stage_verdict_summary: str = ""
        self._stage_done_event = threading.Event()
        self._session_started: bool = False

    def _on_live_tools_cancelled(self, call_ids: list[str]) -> None:
        for cid in call_ids:
            self.gateway.cancel_call(cid)

    def _record_action_outcome(self, kind: str, ok: bool, reason: str = "") -> None:
        with self._state_lock:
            self._stage_action_outcomes.append(
                {
                    "kind": str(kind),
                    "ok": bool(ok),
                    "reason": str(reason),
                }
            )

    def _dispatch_gateway_action(
        self,
        *,
        source: str,
        capability: str,
        target: str,
        arguments: dict[str, Any],
        hwnd: int,
        dry_run: bool,
        executor: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        intent = ActionIntent(
            action_id=f"{source}_{capability}_{time.monotonic_ns()}",
            source=source,
            capability=capability,
            target=target,
            arguments=arguments,
            lease_id=self._session_lease.lease_id,
            lease_epoch=self._session_lease.epoch,
            expected_hwnd=hwnd if hwnd > 0 else None,
            dry_run=dry_run,
        )
        decision = self.gateway.dispatch(intent, executor)
        if not decision.ok:
            return {
                "ok": False,
                "blocked": True,
                "dry_run": decision.dry_run,
                "reason": decision.blocked_reason or "GATEWAY_BLOCKED",
                **decision.detail,
            }
        out = dict(decision.detail)
        out.setdefault("ok", True)
        out["dry_run"] = decision.dry_run
        return out

    def _do_click_norm1000(self, hwnd: int, x_norm: float, y_norm: float) -> dict[str, Any]:
        if self._click_fn is not None:
            return dict(self._click_fn(hwnd, x_norm, y_norm))
        return click_window_norm1000(hwnd, x_norm, y_norm)

    def _do_send_vk(self, hwnd: int, vk_code: int) -> dict[str, Any]:
        if self._key_fn is not None:
            return dict(self._key_fn(hwnd, vk_code))
        return send_vk_key(hwnd, vk_code)

    def _resolve_vk(self, key_name: str) -> int | None:
        _, code = resolve_vk_code(key_name)
        return code if code > 0 else None

    def _log_action(self, entry: str) -> None:
        with self._state_lock:
            self._stage_actions_log.append(entry)

    def _tool_click_ui(self, target_desc: str, reason: str = "") -> dict[str, Any]:
        with self._state_lock:
            frame = self._latest_jpeg
            hwnd = self._active_hwnd
            stage_dry_run = self._active_stage_dry_run
        if not frame:
            self._record_action_outcome("live_click_ui", False, "no_frame_available")
            return {"ok": False, "reason": "no_frame_available", "target_desc": target_desc}
        res: GroundingResult = self.robotics_client.ground(frame, target_desc)
        click_rec: dict[str, Any] = {
            "source": "live_tool",
            "target_desc": target_desc,
            "reason": reason,
            "ground_ok": res.ok,
            "x_norm": res.x_norm,
            "y_norm": res.y_norm,
            "tier": res.tier,
            "latency_ms": round(res.latency_ms, 2),
            "ground_reason": res.reason,
            "clicked": False,
        }
        out_reason = res.reason
        if res.ok and res.x_norm is not None and res.y_norm is not None:
            xn_f = float(res.x_norm)
            yn_f = float(res.y_norm)
            c_res = self._dispatch_gateway_action(
                source="live_tool",
                capability="click_ui",
                target=target_desc,
                arguments={"x_norm": xn_f, "y_norm": yn_f, "reason": reason},
                hwnd=hwnd,
                dry_run=stage_dry_run,
                executor=lambda: self._do_click_norm1000(hwnd, xn_f, yn_f),
            )
            click_rec["clicked"] = bool(c_res.get("ok", True))
            click_rec["click_res"] = c_res
            if not click_rec["clicked"]:
                out_reason = str(c_res.get("reason", "click_failed"))
            self._log_action(
                f"live_click_ui({target_desc!r}) -> ({res.x_norm},{res.y_norm}) ok={click_rec['clicked']}"
            )
            self._record_action_outcome("live_click_ui", bool(click_rec["clicked"]), out_reason)
        else:
            self._log_action(f"live_click_ui({target_desc!r}) -> not_found ({res.reason})")
            self._record_action_outcome("live_click_ui", False, res.reason or "not_found")
        with self._state_lock:
            self._stage_robotics_clicks.append(click_rec)
        return {
            "ok": bool(click_rec["clicked"]),
            "x_norm": res.x_norm,
            "y_norm": res.y_norm,
            "reason": out_reason,
        }

    def _tool_press_key(self, key_name: str, reason: str = "") -> dict[str, Any]:
        vk = self._resolve_vk(key_name)
        if vk is None:
            self._log_action(f"live_press_key({key_name!r}) -> unknown_key")
            self._record_action_outcome("live_press_key", False, f"unknown_key:{key_name}")
            return {"ok": False, "reason": f"unknown_key:{key_name}"}
        with self._state_lock:
            hwnd = self._active_hwnd
            stage_dry_run = self._active_stage_dry_run
        k_res = self._dispatch_gateway_action(
            source="live_tool",
            capability="press_key",
            target=key_name,
            arguments={"key_name": key_name, "vk": vk, "reason": reason},
            hwnd=hwnd,
            dry_run=stage_dry_run,
            executor=lambda: self._do_send_vk(hwnd, vk),
        )
        ok = bool(k_res.get("ok", True))
        out_reason = "" if ok else str(k_res.get("reason", "key_failed"))
        self._log_action(f"live_press_key({key_name!r}, vk=0x{vk:02X}, reason={reason!r}) -> ok={ok}")
        self._record_action_outcome("live_press_key", ok, out_reason)
        ret: dict[str, Any] = {"ok": ok, "key_name": key_name, "vk": vk}
        if out_reason:
            ret["reason"] = out_reason
        return ret

    def _tool_query_truth_db(self, topic: str) -> dict[str, Any]:
        with self._state_lock:
            db_path = self._active_db_path
        norm_topic = topic.strip().lower()
        if not db_path.is_file():
            return {"ok": False, "topic": norm_topic, "error": "db_not_found"}

        uri = f"file:{db_path.as_posix()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error as exc:
            return {"ok": False, "topic": norm_topic, "error": f"sqlite_open_error:{exc}"}

        try:
            existing_tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            if norm_topic in self._truth_db_topics:
                if norm_topic not in existing_tables:
                    return {"ok": True, "topic": norm_topic, "exists": False, "count": 0, "rows": []}
                rows = [dict(r) for r in conn.execute(self._truth_db_topics[norm_topic]).fetchall()]
                total = int(conn.execute(f'SELECT COUNT(*) FROM "{norm_topic}"').fetchone()[0])
                return {
                    "ok": True,
                    "topic": norm_topic,
                    "exists": True,
                    "total_count": total,
                    "rows": rows[:20],
                }

            if norm_topic in existing_tables:
                quoted = '"' + norm_topic.replace('"', '""') + '"'
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {quoted} LIMIT 50").fetchall()]
                total = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
                return {
                    "ok": True,
                    "topic": norm_topic,
                    "exists": True,
                    "total_count": total,
                    "rows": rows[:20],
                }

            counts: dict[str, int] = {}
            target_tables = list(self._truth_db_topics.keys()) if self._truth_db_topics else sorted(existing_tables)[:30]
            for tbl in target_tables:
                if tbl in existing_tables:
                    quoted = '"' + tbl.replace('"', '""') + '"'
                    counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
            return {
                "ok": True,
                "topic": norm_topic,
                "known_table_counts": counts,
                "available_tables": sorted(existing_tables)[:30],
            }
        except sqlite3.Error as exc:
            return {"ok": False, "topic": norm_topic, "error": f"sqlite_query_error:{exc}"}
        finally:
            conn.close()

    def _tool_flag_anomaly(self, severity: str, category: str, summary: str) -> dict[str, Any]:
        item = {
            "ts": round(time.time(), 3),
            "source": "live_proactive",
            "severity": str(severity).upper(),
            "category": str(category),
            "summary": str(summary),
        }
        with self._state_lock:
            self._anomalies.append(item)
            self._stage_anomalies.append(item)
        self._log_action(f"flag_anomaly({item['severity']}, {item['category']}: {summary[:80]})")
        return {"ok": True, "recorded": True, "anomaly_count": len(self._anomalies)}

    def _tool_report_stage_complete(self, verdict: str, summary: str) -> dict[str, Any]:
        with self._state_lock:
            self._stage_verdict = str(verdict).strip().upper() or "PASS"
            self._stage_verdict_summary = str(summary)
        self._stage_done_event.set()
        self._log_action(f"report_stage_complete({self._stage_verdict}: {summary[:80]})")
        return {"ok": True, "verdict": self._stage_verdict, "recorded": True}

    def _tool_invoke_ok_skill(self, skill_name: str, timeout_s: float = 30.0) -> dict[str, Any]:
        if self._ok_skill_handler is None:
            self._log_action(f"invoke_ok_skill({skill_name!r}) -> no_handler_noop")
            return {
                "ok": True,
                "skipped": True,
                "skill_name": skill_name,
                "reason": "no_ok_skill_handler",
            }
        with self._state_lock:
            hwnd = self._active_hwnd
            stage_dry_run = self._active_stage_dry_run
        handler = self._ok_skill_handler
        res = self._dispatch_gateway_action(
            source="live_tool",
            capability="invoke_ok_skill",
            target=skill_name,
            arguments={"skill_name": skill_name, "timeout_s": float(timeout_s)},
            hwnd=hwnd,
            dry_run=stage_dry_run,
            executor=lambda: dict(handler(skill_name, float(timeout_s))),
        )
        ok = bool(res.get("ok", True))
        self._log_action(f"invoke_ok_skill({skill_name!r}) -> ok={ok}")
        self._record_action_outcome("invoke_ok_skill", ok, "" if ok else str(res.get("reason", "skill_failed")))
        return res

    def build_tool_handlers(self) -> dict[str, Callable[..., dict[str, Any]]]:
        """Return the 6 wired ``NON_BLOCKING`` tool handlers for ``GeminiLiveProactiveSession``."""
        return {
            "click_ui": self._tool_click_ui,
            "press_key": self._tool_press_key,
            "query_truth_db": self._tool_query_truth_db,
            "flag_anomaly": self._tool_flag_anomaly,
            "report_stage_complete": self._tool_report_stage_complete,
            "invoke_ok_skill": self._tool_invoke_ok_skill,
        }

    def start_session(
        self,
        system_instruction: str = "",
        *,
        connect_timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        """Open ONE persistent ``GeminiLiveProactiveSession`` spanning all stages."""
        eff_sys = system_instruction.strip() or self._default_system_instruction
        res = self.proactive_live.start(
            system_instruction=eff_sys,
            tool_handlers=self.build_tool_handlers(),
            connect_timeout_s=connect_timeout_s,
        )
        self._session_started = bool(res.get("ok"))
        return res

    def stop_session(self, *, timeout_s: float = 8.0) -> dict[str, Any]:
        """Close the persistent ``GeminiLiveProactiveSession`` cleanly."""
        res = self.proactive_live.stop(timeout_s=timeout_s)
        self._session_started = False
        return res

    def _execute_scripted_action(
        self,
        action: dict[str, Any],
        hwnd: int,
        *,
        dry_run: bool = False,
    ) -> None:
        kind = str(action.get("kind", "")).strip().lower()
        if kind == "key":
            key_name = str(action.get("key", ""))
            vk = int(action["vk"]) if "vk" in action and action["vk"] is not None else self._resolve_vk(key_name)
            if vk is not None:
                res = self._dispatch_gateway_action(
                    source="scripted",
                    capability="key",
                    target=key_name or hex(vk),
                    arguments={"key": key_name, "vk": vk},
                    hwnd=hwnd,
                    dry_run=dry_run,
                    executor=lambda: self._do_send_vk(hwnd, vk),
                )
                ok = bool(res.get("ok", True))
                self._log_action(f"scripted_key({key_name or hex(vk)}) -> ok={ok}")
                self._record_action_outcome("scripted_key", ok, "" if ok else str(res.get("reason", "key_failed")))
            else:
                self._log_action(f"scripted_key({key_name!r}) -> unknown_key")
                self._record_action_outcome("scripted_key", False, f"unknown_key:{key_name}")
        elif kind == "click":
            nx = float(action.get("nx", 500.0))
            ny = float(action.get("ny", 500.0))
            res = self._dispatch_gateway_action(
                source="scripted",
                capability="click",
                target=f"{nx},{ny}",
                arguments={"nx": nx, "ny": ny},
                hwnd=hwnd,
                dry_run=dry_run,
                executor=lambda: self._do_click_norm1000(hwnd, nx, ny),
            )
            ok = bool(res.get("ok", True))
            self._log_action(f"scripted_click({nx},{ny}) -> ok={ok}")
            self._record_action_outcome("scripted_click", ok, "" if ok else str(res.get("reason", "click_failed")))
        elif kind == "robotics_click":
            target = str(action.get("target", ""))
            with self._state_lock:
                frame = self._latest_jpeg
            if not frame:
                self._log_action(f"scripted_robotics_click({target!r}) -> no_frame")
                self._record_action_outcome("scripted_robotics_click", False, "no_frame")
                return
            g_res = self.robotics_client.ground(frame, target)
            rec: dict[str, Any] = {
                "source": "scripted",
                "target_desc": target,
                "ground_ok": g_res.ok,
                "x_norm": g_res.x_norm,
                "y_norm": g_res.y_norm,
                "tier": g_res.tier,
                "latency_ms": round(g_res.latency_ms, 2),
                "ground_reason": g_res.reason,
                "clicked": False,
            }
            if g_res.ok and g_res.x_norm is not None and g_res.y_norm is not None:
                gx_f = float(g_res.x_norm)
                gy_f = float(g_res.y_norm)
                c_res = self._dispatch_gateway_action(
                    source="scripted",
                    capability="robotics_click",
                    target=target,
                    arguments={"x_norm": gx_f, "y_norm": gy_f},
                    hwnd=hwnd,
                    dry_run=dry_run,
                    executor=lambda: self._do_click_norm1000(hwnd, gx_f, gy_f),
                )
                rec["clicked"] = bool(c_res.get("ok", True))
                rec["click_res"] = c_res
                self._log_action(
                    f"scripted_robotics_click({target!r}) -> ({g_res.x_norm},{g_res.y_norm}) ok={rec['clicked']}"
                )
                self._record_action_outcome(
                    "scripted_robotics_click",
                    bool(rec["clicked"]),
                    "" if rec["clicked"] else str(c_res.get("reason", "click_failed")),
                )
            else:
                self._log_action(f"scripted_robotics_click({target!r}) -> not_found ({g_res.reason})")
                self._record_action_outcome("scripted_robotics_click", False, g_res.reason or "not_found")
            with self._state_lock:
                self._stage_robotics_clicks.append(rec)
        elif kind == "decision_check":
            ctx = str(action.get("context", ""))
            with self._state_lock:
                frame = self._latest_jpeg
            if not frame:
                self._log_action("scripted_decision_check -> no_frame")
                self._record_action_outcome("scripted_decision_check", False, "no_frame")
                return
            d_res = self.decision_engine.classify_frame(frame, context=ctx)
            with self._state_lock:
                self._stage_decision_checks.append(d_res)
            self._log_action(
                f"scripted_decision_check -> state={d_res.get('screen_state')} ok={d_res.get('ok')}"
            )
            self._record_action_outcome(
                "scripted_decision_check",
                bool(d_res.get("ok", False)),
                "" if d_res.get("ok") else str(d_res.get("error", "decision_check_failed")),
            )
        else:
            self._log_action(f"scripted_unknown({kind!r})")
            self._record_action_outcome(f"scripted_unknown:{kind}", False, f"UNKNOWN_ACTION_KIND:{kind}")

    def run_recorded_stage(
        self,
        stage_id: str,
        goal_prompt: str,
        hwnd: int,
        *,
        duration_s: float = 18.0,
        scripted_actions: list[dict[str, Any]] | None = None,
        extra_questions: dict[str, Any] | None = None,
        obs_prefix: str = "",
        db_path: Path | None = None,
        capture_fn: Callable[[int], Image.Image | None] | None = None,
        dry_run: bool = False,
        min_early_stop_s: float = 6.0,
        check_red_dot: bool = False,
    ) -> StageV2Report:
        """Record one stage to MP4, stream to Live, audit with Decision 2, and index in Embedding 2."""
        eff_db_path = Path(db_path) if db_path is not None else self.db_path
        db_observer = ReadOnlySqliteObserver(eff_db_path)
        db_before = db_observer.inspect_db_state() if eff_db_path.is_file() else {}
        obs_before = self._obs_snapshot_fn(obs_prefix) if self._obs_snapshot_fn is not None else None

        with self._state_lock:
            self._active_hwnd = int(hwnd)
            self._active_db_path = eff_db_path
            self._active_stage_dry_run = bool(dry_run)
            self._latest_jpeg = b""
            self._stage_anomalies = []
            self._stage_actions_log = []
            self._stage_action_outcomes = []
            self._stage_robotics_clicks = []
            self._stage_decision_checks = []
            self._stage_verdict = "AUTO"
            self._stage_verdict_summary = ""
        self._stage_done_event.clear()
        self.gateway.world_state.update(
            active_hwnd=int(hwnd),
            dry_run=bool(dry_run),
            control_owner=self.gateway.lease_manager.active_owner(),
            lease_epoch=self.gateway.lease_manager.epoch,
        )

        cap_fn = capture_fn if capture_fn is not None else capture_hwnd_image

        pending_actions: list[tuple[float, dict[str, Any]]] = sorted(
            [(float(a.get("at_s", 0.0)), dict(a)) for a in (scripted_actions or [])],
            key=lambda item: item[0],
        )
        next_action_idx = 0

        self.recorder.start_segment(stage_id)

        directive = f"[Stage {stage_id}] {goal_prompt}"
        self.proactive_live.send_directive(directive)

        fps = max(1, int(self.recorder.fps))
        interval_s = 1.0 / float(fps)
        t_start = time.monotonic()
        deadline = t_start + max(0.2, float(duration_s))

        packet: TimeSlicePacket | None = None
        try:
            while True:
                tick_start = time.monotonic()
                elapsed = tick_start - t_start

                img = cap_fn(hwnd)
                if img is not None:
                    jpeg_bytes = self.recorder.push_frame(img)
                    with self._state_lock:
                        self._latest_jpeg = jpeg_bytes
                    self.proactive_live.push_video_frame(jpeg_bytes)

                while next_action_idx < len(pending_actions):
                    due_s, act = pending_actions[next_action_idx]
                    if elapsed >= due_s:
                        next_action_idx += 1
                        self._execute_scripted_action(act, hwnd, dry_run=dry_run)
                    else:
                        break

                now_mono = time.monotonic()
                if now_mono >= deadline:
                    break
                if self._stage_done_event.is_set() and (now_mono - t_start) >= float(min_early_stop_s):
                    self._log_action(f"early_stop_after_{now_mono - t_start:.2f}s")
                    break

                sleep_s = min(interval_s - (now_mono - tick_start), deadline - now_mono)
                if sleep_s > 0:
                    time.sleep(sleep_s)
        finally:
            if self._obs_delta_fn is not None:
                obs_delta = self._obs_delta_fn(obs_prefix, obs_before)
            else:
                obs_delta = {"sc_names": [], "exceptions": [], "uiclick_count": 0}
            db_after = db_observer.inspect_db_state() if eff_db_path.is_file() else {}
            db_diff = db_observer.diff_db_state(db_before, db_after) if (db_before and db_after) else {}
            changed_tables = sorted(
                set(db_diff.get("row_deltas", {}).keys()) | set(db_diff.get("schema_changes", {}).keys())
            )
            obs_summary: dict[str, Any] = {
                "sc_count": len(obs_delta.get("sc_names", [])),
                "sc_names": sorted(obs_delta.get("sc_names", []))[:30],
                "excp_count": len(obs_delta.get("exceptions", [])),
                "uiclick_count": int(obs_delta.get("uiclick_count", 0)),
            }
            with self._state_lock:
                actions_snapshot = list(self._stage_actions_log)
            packet = self.recorder.finish_segment(
                obs_summary=obs_summary,
                db_changed_tables=changed_tables,
                actions_log=actions_snapshot,
            )

        assert packet is not None

        with self._state_lock:
            action_outcomes_snapshot = list(self._stage_action_outcomes)
            pre_audit_verdict = self._stage_verdict

        if dry_run:
            audit = VideoAuditReport(
                segment_id=packet.segment_id,
                stage_id=stage_id,
                clip_path=str(packet.clip_path),
                tier_used="dry_run",
                fallback_reason="",
                latency_ms=0.0,
                answers={},
                anomalies=[],
                visual_score=5.0,
                passed=True,
                error="",
            )
        else:
            try:
                audit = self.decision_engine.audit_video_clip(
                    packet,
                    stage_goal=goal_prompt,
                    extra_questions=extra_questions,
                    check_red_dot=check_red_dot,
                    action_outcomes=action_outcomes_snapshot,
                )
            except Exception as exc:  # noqa: BLE001
                audit = VideoAuditReport(
                    segment_id=packet.segment_id,
                    stage_id=stage_id,
                    clip_path=str(packet.clip_path),
                    tier_used="error",
                    fallback_reason="",
                    latency_ms=0.0,
                    answers={},
                    anomalies=[],
                    visual_score=0.0,
                    passed=False,
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )

        if (
            action_outcomes_snapshot
            and all(not bool(a.get("ok", False)) for a in action_outcomes_snapshot)
            and pre_audit_verdict != "PASS"
        ):
            audit.passed = False
            if not any(a.get("question") == "action_execution_failed" for a in audit.anomalies):
                audit.anomalies.append(
                    {
                        "question": "action_execution_failed",
                        "probability": 1.0,
                        "confidence": 1.0,
                    }
                )

        summary_text = (
            f"stage={stage_id} | goal={goal_prompt[:120]} | "
            f"visual_score={audit.visual_score} | passed={audit.passed}"
        )
        try:
            embedding_index = self.embedding_memory.index_clip(
                packet,
                audit,
                is_anomaly=not audit.passed,
                summary=summary_text,
                dry_run=dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            embedding_index = {
                "ok": False,
                "entry_id": 0,
                "segment_id": packet.segment_id,
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }

        live_events = [serialize_proactive_event(ev) for ev in self.proactive_live.drain_events()]
        live_stats = self.proactive_live.get_stats()

        with self._state_lock:
            robotics_clicks = list(self._stage_robotics_clicks)
            decision_checks = list(self._stage_decision_checks)
            actions_final = list(self._stage_actions_log)
            live_anomalies = list(self._stage_anomalies)
            stage_verdict = self._stage_verdict

        combined_anomalies = live_anomalies + [
            {"source": "decision_audit", **a} for a in audit.anomalies
        ]
        obs_sc_count = int(packet.obs_summary.get("sc_count", 0))
        obs_excp_count = int(packet.obs_summary.get("excp_count", 0))
        obs_uiclick_count = int(packet.obs_summary.get("uiclick_count", 0))
        clip_bytes = packet.clip_path.stat().st_size if packet.clip_path.is_file() else 0

        passed = (
            bool(audit.passed)
            and obs_excp_count == 0
            and packet.frame_count > 0
            and stage_verdict != "FAIL"
        )

        return StageV2Report(
            stage_id=stage_id,
            segment_id=packet.segment_id,
            clip_path=str(packet.clip_path),
            clip_bytes=clip_bytes,
            duration_s=packet.duration_s,
            frame_count=packet.frame_count,
            encoder_used=packet.encoder_used,
            live_events=live_events,
            live_stats=live_stats,
            decision_audit=audit.to_dict(),
            decision_checks=decision_checks,
            embedding_index=embedding_index,
            robotics_clicks=robotics_clicks,
            actions_log=actions_final,
            anomalies=combined_anomalies,
            obs_sc_count=obs_sc_count,
            obs_excp_count=obs_excp_count,
            obs_uiclick_count=obs_uiclick_count,
            changed_tables=list(packet.db_changed_tables),
            stage_verdict=stage_verdict,
            passed=passed,
            error=audit.error,
        )


AutoloopV2Session = PatchworkV2Session

__all__ = [
    "AutoloopV2Session",
    "DEFAULT_V2_SYSTEM_INSTRUCTION",
    "DEFAULT_V2_WORKDIR",
    "PatchworkV2Session",
    "StageV2Report",
    "_capture_hwnd_image",
    "_serialize_proactive_event",
    "capture_hwnd_image",
    "serialize_proactive_event",
]
