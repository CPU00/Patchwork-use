"""Bidirectional MaaFramework bridge for Patchwork-Use (zero hard dependency on ``maafw``).

Provides:
- Exact MaaFramework Win32 screencap, Win32 input, and controller option flag tables.
- Direction A (``Patchwork-Use -> MaaFramework``): :class:`MaaBridgeConfig` and
  :class:`MaaFrameworkAdapter` implementing :class:`SkillAdapter` with lazy/injectable
  ``maa_module`` binding and full offline dry-run support.
- Direction B (``MaaFramework -> Patchwork-Use``): :class:`PatchworkGroundingRecognition`,
  :class:`PatchworkDecisionRecognition`, :class:`PatchworkLiveEscapeAction`, BGR->RGB and
  norm1000->pixel helpers, and :func:`register_patchwork_extensions`.
- Bi-Directional Schema Converter: :class:`PipelineSchemaConverter` translating between
  Patchwork macro graphs and MaaFramework pipeline JSON graphs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import importlib
import io
import json
from pathlib import Path
import re
import time
from typing import Any, Literal

import numpy as np
from PIL import Image

from ..core.protocol import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterState,
    AdapterStatus,
    FramePacket,
)
from .base import SkillAdapter

# ---------------------------------------------------------------------------
# 1. Exact MaaFramework Flag Tables (aligned with MaaFramework maa/define.py)
# ---------------------------------------------------------------------------

MAA_WIN32_SCREENCAP_FLAGS: dict[str, int] = {
    "gdi": 1,
    "frame_pool": 1 << 1,
    "dxgi": 1 << 2,
    "dxgi_window": 1 << 3,
    "print_window": 1 << 4,
    "screen_dc": 1 << 5,
    "foreground": (1 << 3) | (1 << 5),
    "background": (1 << 1) | (1 << 4),
}

MAA_WIN32_INPUT_FLAGS: dict[str, int] = {
    "seize": 1,
    "send_message": 1 << 1,
    "post_message": 1 << 2,
    "legacy_event": 1 << 3,
    "post_thread_message": 1 << 4,
    "send_message_cursor": 1 << 5,
    "post_message_cursor": 1 << 6,
    "send_message_window": 1 << 7,
    "post_message_window": 1 << 8,
}

MAA_CTRL_OPTIONS: dict[str, int] = {
    "screenshot_target_long_side": 1,
    "screenshot_target_short_side": 2,
    "screenshot_use_raw_size": 3,
    "mouse_lock_follow": 4,
    "screenshot_resize_method": 6,
    "background_managed_keys": 7,
    "screenshot_target_expand": 8,
}

MaaControllerKind = Literal["win32", "adb", "browser", "linux", "gamepad", "playcover"]

_KEY_NAME_TO_VK: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "delete": 0x2E,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}


def resolve_screencap_flag(mode: str | int) -> int:
    """Resolve a Win32 screencap mode name, ``|``-joined expression, or int mask."""
    if isinstance(mode, int):
        return mode
    raw = mode.strip().lower()
    if not raw:
        return MAA_WIN32_SCREENCAP_FLAGS["background"]
    if raw in MAA_WIN32_SCREENCAP_FLAGS:
        return MAA_WIN32_SCREENCAP_FLAGS[raw]
    mask = 0
    for part in raw.split("|"):
        token = part.strip()
        if not token:
            continue
        if token not in MAA_WIN32_SCREENCAP_FLAGS:
            raise ValueError(f"Unknown MaaFramework screencap mode: {token!r}")
        mask |= MAA_WIN32_SCREENCAP_FLAGS[token]
    if mask == 0:
        raise ValueError(f"Empty MaaFramework screencap mode: {mode!r}")
    return mask


def resolve_input_flag(mode: str | int) -> int:
    """Resolve a Win32 input mode name, ``|``-joined expression, or int mask."""
    if isinstance(mode, int):
        return mode
    raw = mode.strip().lower()
    if not raw:
        return MAA_WIN32_INPUT_FLAGS["post_message_cursor"]
    if raw in MAA_WIN32_INPUT_FLAGS:
        return MAA_WIN32_INPUT_FLAGS[raw]
    mask = 0
    for part in raw.split("|"):
        token = part.strip()
        if not token:
            continue
        if token not in MAA_WIN32_INPUT_FLAGS:
            raise ValueError(f"Unknown MaaFramework input mode: {token!r}")
        mask |= MAA_WIN32_INPUT_FLAGS[token]
    if mask == 0:
        raise ValueError(f"Empty MaaFramework input mode: {mode!r}")
    return mask


def _resolve_key_code(key: Any) -> int:
    if isinstance(key, int):
        return key
    if isinstance(key, str):
        s = key.strip().lower()
        if s in _KEY_NAME_TO_VK:
            return _KEY_NAME_TO_VK[s]
        if len(s) == 1 and s.isalnum():
            return ord(s.upper())
        try:
            return int(s, 0)
        except ValueError as exc:
            raise ValueError(f"Unsupported key specification: {key!r}") from exc
    raise ValueError(f"Unsupported key specification: {key!r}")


def _wait_if_job(obj: Any) -> Any:
    """Wait on a MaaFramework async job handle if it exposes ``wait()``."""
    if obj is not None and hasattr(obj, "wait") and callable(obj.wait):
        return obj.wait()
    return obj


def _resolve_maa_attr(maa_mod: Any, submodule_name: str, attr_name: str) -> Any:
    """Look up a MaaFramework class on either a flat mock module or the real ``maa`` package."""
    direct = getattr(maa_mod, attr_name, None)
    if direct is not None:
        return direct
    sub = getattr(maa_mod, submodule_name, None)
    if sub is not None:
        found = getattr(sub, attr_name, None)
        if found is not None:
            return found
    mod_name = getattr(maa_mod, "__name__", "")
    if mod_name == "maa":
        try:
            imported = importlib.import_module(f"maa.{submodule_name}")
            return getattr(imported, attr_name, None)
        except ImportError:
            return None
    return None


def _parse_json_param(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"raw": text}
    return {}


def _pil_to_jpeg_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _normalize_notification_kind(msg: str) -> str:
    known: dict[str, str] = {
        "Node.Recognition.Starting": "node_recognition_starting",
        "Node.Recognition.Succeeded": "node_recognition_succeeded",
        "Node.Recognition.Failed": "node_recognition_failed",
        "Node.Action.Starting": "node_action_starting",
        "Node.Action.Succeeded": "node_action_succeeded",
        "Node.Action.Failed": "node_action_failed",
        "Task.Starting": "task_starting",
        "Task.Succeeded": "task_succeeded",
        "Task.Failed": "task_failed",
        "Resource.Loading.Starting": "resource_loading_starting",
        "Resource.Loading.Succeeded": "resource_loading_succeeded",
        "Resource.Loading.Failed": "resource_loading_failed",
        "Controller.Action.Starting": "controller_action_starting",
        "Controller.Action.Succeeded": "controller_action_succeeded",
        "Controller.Action.Failed": "controller_action_failed",
    }
    if msg in known:
        return known[msg]
    slug = re.sub(r"[^a-z0-9]+", "_", msg.strip().lower()).strip("_")
    return f"maa_{slug}" if slug else "maa_notification"


# ---------------------------------------------------------------------------
# 2. Direction A — Patchwork-Use -> MaaFramework
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class MaaBridgeConfig:
    """Configuration for :class:`MaaFrameworkAdapter`."""

    controller_kind: MaaControllerKind = "win32"
    hwnd: int = 0
    window_title: str = ""
    adb_path: str = "adb"
    adb_address: str = ""
    browser_url: str = ""
    screencap_mode: str = "background"
    input_mode: str = "post_message_cursor"
    screenshot_target_expand: tuple[int, int] | None = None
    mouse_lock_follow: bool = False
    background_managed_keys: list[int] = field(default_factory=list)
    resource_dirs: list[Path] = field(default_factory=list)
    dry_run: bool = True
    default_size: tuple[int, int] = (1280, 720)


class MaaFrameworkAdapter(SkillAdapter):
    """Direction-A adapter driving MaaFramework from Patchwork-Use with optional ``maafw``."""

    name: str = "maa_framework"

    def __init__(
        self,
        cfg: MaaBridgeConfig | None = None,
        *,
        maa_module: Any = None,
        event_sink: Callable[[AdapterEvent], None] | None = None,
    ) -> None:
        self.cfg = cfg if cfg is not None else MaaBridgeConfig()
        self.name = f"maa:{self.cfg.controller_kind}"
        self._maa_module: Any = maa_module
        self._event_sink = event_sink
        self._dry_run: bool = self.cfg.dry_run
        self._state: AdapterState = "IDLE"
        self._active_task: str = ""
        self._last_nodes: list[str] = []
        self._events: list[AdapterEvent] = []
        self._logs: list[str] = []
        self._attached: bool = False
        self._controller: Any = None
        self._resource: Any = None
        self._tasker: Any = None
        self._discovered_skills: list[str] = []
        self._resolved_flags: dict[str, int] = {}
        self._applied_options: dict[str, Any] = {}

    @property
    def controller(self) -> Any:
        return self._controller

    @property
    def resource(self) -> Any:
        return self._resource

    @property
    def tasker(self) -> Any:
        return self._tasker

    def _log(self, message: str) -> None:
        ts_ms = int(time.time() * 1000)
        self._logs.append(f"[{ts_ms}] {message}")
        if len(self._logs) > 2000:
            del self._logs[:-2000]

    def _emit_event(
        self,
        *,
        kind: str,
        task_name: str = "",
        node_name: str = "",
        ocr_texts: list[str] | None = None,
        screenshot_path: str = "",
        detail: dict[str, Any] | None = None,
    ) -> AdapterEvent:
        ev = AdapterEvent(
            timestamp_ms=int(time.time() * 1000),
            adapter=self.name,
            kind=kind,
            task_name=task_name or self._active_task,
            node_name=node_name,
            ocr_texts=list(ocr_texts) if ocr_texts else [],
            screenshot_path=screenshot_path,
            detail=dict(detail) if detail else {},
        )
        self._events.append(ev)
        if self._event_sink is not None:
            self._event_sink(ev)
        return ev

    def _load_maa_module(self) -> Any | None:
        if self._maa_module is not None:
            return self._maa_module
        try:
            self._maa_module = importlib.import_module("maa")
            return self._maa_module
        except ImportError:
            return None

    def _scan_resource_skills(self) -> list[str]:
        skills: list[str] = []
        seen: set[str] = set()
        for rdir in self.cfg.resource_dirs:
            root = Path(rdir)
            if not root.is_dir():
                continue
            search_dirs = [root / "pipeline", root]
            for sdir in search_dirs:
                if not sdir.is_dir():
                    continue
                for p in sorted(sdir.glob("*.json")):
                    try:
                        data = json.loads(p.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if isinstance(data, dict):
                        for key in data:
                            k = str(key)
                            if k not in seen:
                                seen.add(k)
                                skills.append(k)
        return skills

    def _instantiate_controller(
        self,
        maa_mod: Any,
        screencap_flag: int,
        input_flag: int,
    ) -> Any:
        kind = self.cfg.controller_kind
        if kind == "win32":
            cls = _resolve_maa_attr(maa_mod, "controller", "Win32Controller")
            if cls is None:
                raise RuntimeError("Win32Controller not available in maa module")
            return cls(
                self.cfg.hwnd,
                screencap_method=screencap_flag,
                mouse_method=input_flag,
                keyboard_method=input_flag,
            )
        if kind == "adb":
            cls = _resolve_maa_attr(maa_mod, "controller", "AdbController")
            if cls is None:
                raise RuntimeError("AdbController not available in maa module")
            return cls(adb_path=self.cfg.adb_path, address=self.cfg.adb_address)
        if kind == "browser":
            cls = _resolve_maa_attr(maa_mod, "controller", "BrowserController")
            if cls is None:
                raise RuntimeError("BrowserController not available in maa module")
            return cls(url=self.cfg.browser_url)
        if kind == "linux":
            cls = _resolve_maa_attr(maa_mod, "controller", "LinuxController")
            if cls is None:
                raise RuntimeError("LinuxController not available in maa module")
            return cls(window_title=self.cfg.window_title)
        if kind == "gamepad":
            cls = _resolve_maa_attr(maa_mod, "controller", "GamepadController")
            if cls is None:
                raise RuntimeError("GamepadController not available in maa module")
            return cls(hwnd=self.cfg.hwnd, screencap_method=screencap_flag)
        if kind == "playcover":
            cls = _resolve_maa_attr(maa_mod, "controller", "PlayCoverController")
            if cls is None:
                raise RuntimeError("PlayCoverController not available in maa module")
            return cls(address=self.cfg.adb_address)
        raise ValueError(f"Unsupported controller_kind: {kind!r}")

    def _apply_controller_options(self, controller: Any) -> dict[str, Any]:
        applied: dict[str, Any] = {}
        if self.cfg.screenshot_target_expand is not None:
            opt_id = MAA_CTRL_OPTIONS["screenshot_target_expand"]
            w, h = self.cfg.screenshot_target_expand
            if hasattr(controller, "set_screenshot_target_expand"):
                controller.set_screenshot_target_expand(w, h)
            elif hasattr(controller, "set_option"):
                controller.set_option(opt_id, (w, h))
            applied["screenshot_target_expand"] = {"option_id": opt_id, "value": [w, h]}

        if self.cfg.mouse_lock_follow:
            opt_id = MAA_CTRL_OPTIONS["mouse_lock_follow"]
            if hasattr(controller, "set_mouse_lock_follow"):
                controller.set_mouse_lock_follow(True)
            elif hasattr(controller, "set_option"):
                controller.set_option(opt_id, True)
            applied["mouse_lock_follow"] = {"option_id": opt_id, "value": True}

        if self.cfg.background_managed_keys:
            opt_id = MAA_CTRL_OPTIONS["background_managed_keys"]
            keys = [int(k) for k in self.cfg.background_managed_keys]
            if hasattr(controller, "set_background_managed_keys"):
                controller.set_background_managed_keys(keys)
            elif hasattr(controller, "set_option"):
                controller.set_option(opt_id, keys)
            applied["background_managed_keys"] = {"option_id": opt_id, "value": keys}

        return applied

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        """Attach to MaaFramework (or record dry-run configuration and resolved flags)."""
        self._dry_run = dry_run
        screencap_flag = resolve_screencap_flag(self.cfg.screencap_mode)
        input_flag = resolve_input_flag(self.cfg.input_mode)
        self._resolved_flags = {
            "screencap_flag": screencap_flag,
            "input_flag": input_flag,
        }
        self._discovered_skills = self._scan_resource_skills()

        planned_options: dict[str, Any] = {}
        if self.cfg.screenshot_target_expand is not None:
            planned_options["screenshot_target_expand"] = {
                "option_id": MAA_CTRL_OPTIONS["screenshot_target_expand"],
                "value": list(self.cfg.screenshot_target_expand),
            }
        if self.cfg.mouse_lock_follow:
            planned_options["mouse_lock_follow"] = {
                "option_id": MAA_CTRL_OPTIONS["mouse_lock_follow"],
                "value": True,
            }
        if self.cfg.background_managed_keys:
            planned_options["background_managed_keys"] = {
                "option_id": MAA_CTRL_OPTIONS["background_managed_keys"],
                "value": [int(k) for k in self.cfg.background_managed_keys],
            }

        if dry_run:
            self._attached = True
            self._state = "IDLE"
            self._applied_options = planned_options
            self._log(
                f"attach(dry_run=True) kind={self.cfg.controller_kind} "
                f"screencap={screencap_flag} input={input_flag}"
            )
            self._emit_event(
                kind="attached",
                detail={
                    "dry_run": True,
                    "controller_kind": self.cfg.controller_kind,
                    "screencap_flag": screencap_flag,
                    "input_flag": input_flag,
                },
            )
            return {
                "ok": True,
                "adapter": self.name,
                "dry_run": True,
                "controller_kind": self.cfg.controller_kind,
                "screencap_flag": screencap_flag,
                "input_flag": input_flag,
                "applied_options": planned_options,
                "resource_dirs": [str(p) for p in self.cfg.resource_dirs],
            }

        maa_mod = self._load_maa_module()
        if maa_mod is None:
            self._attached = False
            self._state = "ERROR"
            self._log("attach(dry_run=False) failed: MAA_FRAMEWORK_NOT_INSTALLED")
            self._emit_event(
                kind="attach_failed",
                detail={"reason": "MAA_FRAMEWORK_NOT_INSTALLED"},
            )
            return {
                "ok": False,
                "adapter": self.name,
                "dry_run": False,
                "error": "MAA_FRAMEWORK_NOT_INSTALLED",
                "reason": "MAA_FRAMEWORK_NOT_INSTALLED",
            }

        try:
            controller = self._instantiate_controller(maa_mod, screencap_flag, input_flag)
            if hasattr(controller, "post_connection"):
                _wait_if_job(controller.post_connection())
            applied_options = self._apply_controller_options(controller)

            resource_cls = _resolve_maa_attr(maa_mod, "resource", "Resource")
            if resource_cls is None:
                raise RuntimeError("Resource class not available in maa module")
            resource = resource_cls()
            for rdir in self.cfg.resource_dirs:
                path_str = str(rdir)
                if hasattr(resource, "post_bundle"):
                    _wait_if_job(resource.post_bundle(path_str))
                elif hasattr(resource, "post_path"):
                    _wait_if_job(resource.post_path(path_str))

            tasker_cls = _resolve_maa_attr(maa_mod, "tasker", "Tasker")
            if tasker_cls is None:
                raise RuntimeError("Tasker class not available in maa module")
            try:
                tasker = tasker_cls(notification_handler=self.on_maa_notification)
            except TypeError:
                tasker = tasker_cls()
                if hasattr(tasker, "add_sink"):
                    tasker.add_sink(self.on_maa_notification)
                elif hasattr(tasker, "set_notification_handler"):
                    tasker.set_notification_handler(self.on_maa_notification)

            if hasattr(tasker, "bind"):
                tasker.bind(resource, controller)

            self._controller = controller
            self._resource = resource
            self._tasker = tasker
            self._attached = True
            self._state = "IDLE"
            self._applied_options = applied_options
            self._log(
                f"attach(dry_run=False) kind={self.cfg.controller_kind} "
                f"screencap={screencap_flag} input={input_flag} resources={len(self.cfg.resource_dirs)}"
            )
            self._emit_event(
                kind="attached",
                detail={
                    "dry_run": False,
                    "controller_kind": self.cfg.controller_kind,
                    "screencap_flag": screencap_flag,
                    "input_flag": input_flag,
                },
            )
            return {
                "ok": True,
                "adapter": self.name,
                "dry_run": False,
                "controller_kind": self.cfg.controller_kind,
                "screencap_flag": screencap_flag,
                "input_flag": input_flag,
                "applied_options": applied_options,
                "resource_dirs": [str(p) for p in self.cfg.resource_dirs],
            }
        except Exception as exc:  # noqa: BLE001
            self._attached = False
            self._state = "ERROR"
            self._log(f"attach(dry_run=False) error: {exc}")
            self._emit_event(kind="attach_failed", detail={"reason": str(exc)})
            return {
                "ok": False,
                "adapter": self.name,
                "dry_run": False,
                "error": str(exc),
                "reason": str(exc),
            }

    def list_skills(self) -> list[str]:
        if self._resource is not None:
            node_list = getattr(self._resource, "node_list", None)
            if callable(node_list):
                items = node_list()
                if isinstance(items, (list, tuple)):
                    return [str(x) for x in items]
            elif isinstance(node_list, (list, tuple)):
                return [str(x) for x in node_list]
        if self._discovered_skills:
            return list(self._discovered_skills)
        scanned = self._scan_resource_skills()
        if scanned:
            self._discovered_skills = scanned
            return list(scanned)
        if self._dry_run:
            return ["default_routine", "AutoFight", "recovery_check"]
        return []

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(options or {})
        pipeline_override = opts.get("pipeline_override")
        override_dict: dict[str, Any] = (
            dict(pipeline_override) if isinstance(pipeline_override, dict) else {}
        )

        self._active_task = skill_name
        self._state = "RUNNING"
        self._last_nodes.append(skill_name)
        if len(self._last_nodes) > 50:
            del self._last_nodes[:-50]

        self._log(f"run_skill({skill_name!r}) dry_run={self._dry_run} override_keys={list(override_dict)}")
        self._emit_event(
            kind="task_started",
            task_name=skill_name,
            node_name=skill_name,
            detail={"dry_run": self._dry_run, "pipeline_override": override_dict},
        )

        if self._dry_run:
            self._state = "IDLE"
            self._emit_event(
                kind="task_succeeded",
                task_name=skill_name,
                node_name=skill_name,
                detail={"dry_run": True},
            )
            return {
                "ok": True,
                "dry_run": True,
                "skill": skill_name,
                "pipeline_override": override_dict,
            }

        if self._tasker is None:
            self._state = "ERROR"
            return {
                "ok": False,
                "dry_run": False,
                "skill": skill_name,
                "reason": "TASKER_NOT_ATTACHED",
            }

        try:
            if hasattr(self._tasker, "post_task"):
                job = self._tasker.post_task(skill_name, override_dict)
            elif hasattr(self._tasker, "post_pipeline"):
                job = self._tasker.post_pipeline(skill_name, override_dict)
            else:
                raise RuntimeError("Tasker does not expose post_task or post_pipeline")

            if not opts.get("async", False):
                job = _wait_if_job(job)

            succeeded = True
            if hasattr(job, "succeeded"):
                val = job.succeeded
                succeeded = bool(val() if callable(val) else val)
            elif isinstance(job, dict) and "ok" in job:
                succeeded = bool(job["ok"])

            self._state = "IDLE" if succeeded else "ERROR"
            self._emit_event(
                kind="task_succeeded" if succeeded else "task_failed",
                task_name=skill_name,
                node_name=skill_name,
                detail={"dry_run": False, "succeeded": succeeded},
            )
            return {
                "ok": succeeded,
                "dry_run": False,
                "skill": skill_name,
                "pipeline_override": override_dict,
            }
        except Exception as exc:  # noqa: BLE001
            self._state = "ERROR"
            self._log(f"run_skill({skill_name!r}) error: {exc}")
            self._emit_event(
                kind="task_failed",
                task_name=skill_name,
                node_name=skill_name,
                detail={"error": str(exc)},
            )
            return {
                "ok": False,
                "dry_run": False,
                "skill": skill_name,
                "reason": str(exc),
            }

    def stop_skill(self) -> dict[str, Any]:
        prev = self._active_task
        if not self._dry_run and self._tasker is not None and hasattr(self._tasker, "post_stop"):
            _wait_if_job(self._tasker.post_stop())
        self._state = "STOPPED"
        self._active_task = ""
        self._log(f"stop_skill(prev={prev!r})")
        self._emit_event(kind="task_stopped", task_name=prev)
        return {"ok": True, "dry_run": self._dry_run, "stopped_task": prev}

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        override: dict[str, Any] = {
            "AutoFight": {
                "timeout": int(max(1.0, timeout_s) * 1000),
            }
        }
        if exit_nodes:
            override["AutoFight"]["next"] = list(exit_nodes)
        return self.run_skill(
            "AutoFight",
            {
                "pipeline_override": override,
                "timeout_s": timeout_s,
                "exit_nodes": list(exit_nodes or []),
            },
        )

    def grab_frame_som(self) -> FramePacket | None:
        ts_ms = int(time.time() * 1000)
        if self._dry_run:
            w, h = self.cfg.default_size
            img = Image.new("RGB", (w, h), color=(24, 28, 36))
            return FramePacket(
                image=img,
                timestamp_ms=ts_ms,
                source_label=f"{self.name}:dry_run",
                width=w,
                height=h,
                som_boxes=[],
            )

        if self._controller is None:
            return None

        job = self._controller.post_screencap()
        waited = _wait_if_job(job)
        raw_img = getattr(self._controller, "cached_image", None)
        if raw_img is None and hasattr(waited, "get") and callable(waited.get):
            raw_img = waited.get()
        if raw_img is None:
            return None

        pil_img = bgr_ndarray_to_pil(raw_img)
        return FramePacket(
            image=pil_img,
            timestamp_ms=ts_ms,
            source_label=f"{self.name}:screencap",
            width=pil_img.width,
            height=pil_img.height,
            som_boxes=[],
        )

    def _resolve_xy(self, params: dict[str, Any], x_key: str = "x", y_key: str = "y") -> tuple[int, int]:
        w, h = self.cfg.default_size
        if x_key in params and y_key in params:
            return int(params[x_key]), int(params[y_key])
        if "x_norm" in params and "y_norm" in params:
            x = int(round((float(params["x_norm"]) / 1000.0) * w))
            y = int(round((float(params["y_norm"]) / 1000.0) * h))
            return x, y
        return 0, 0

    def send_input(self, action: ActionSpec) -> ActionResult:
        params = dict(action.params)
        if action.kind == "click":
            x, y = self._resolve_xy(params)
            if self._dry_run:
                self._log(f"send_input(dry_run) post_click({x}, {y})")
                return ActionResult(
                    ok=True,
                    kind="click",
                    detail={"method": "post_click", "x": x, "y": y},
                    dry_run=True,
                )
            if self._controller is None:
                return ActionResult(ok=False, kind="click", detail={"reason": "CONTROLLER_NOT_ATTACHED"})
            _wait_if_job(self._controller.post_click(x, y))
            return ActionResult(
                ok=True,
                kind="click",
                detail={"method": "post_click", "x": x, "y": y},
                dry_run=False,
            )

        if action.kind == "drag":
            x1 = int(params.get("x1", params.get("start_x", 0)))
            y1 = int(params.get("y1", params.get("start_y", 0)))
            x2 = int(params.get("x2", params.get("end_x", 0)))
            y2 = int(params.get("y2", params.get("end_y", 0)))
            duration = int(params.get("duration_ms", params.get("duration", 300)))
            if self._dry_run:
                self._log(f"send_input(dry_run) post_swipe({x1}, {y1}, {x2}, {y2}, {duration})")
                return ActionResult(
                    ok=True,
                    kind="drag",
                    detail={
                        "method": "post_swipe",
                        "x1": x1,
                        "y1": y1,
                        "x2": x2,
                        "y2": y2,
                        "duration": duration,
                    },
                    dry_run=True,
                )
            if self._controller is None:
                return ActionResult(ok=False, kind="drag", detail={"reason": "CONTROLLER_NOT_ATTACHED"})
            _wait_if_job(self._controller.post_swipe(x1, y1, x2, y2, duration))
            return ActionResult(
                ok=True,
                kind="drag",
                detail={
                    "method": "post_swipe",
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                    "duration": duration,
                },
                dry_run=False,
            )

        if action.kind == "scroll":
            dx = int(params.get("dx", 0))
            dy = int(params.get("dy", params.get("delta", -120)))
            if self._dry_run:
                self._log(f"send_input(dry_run) post_scroll({dx}, {dy})")
                return ActionResult(
                    ok=True,
                    kind="scroll",
                    detail={"method": "post_scroll", "dx": dx, "dy": dy},
                    dry_run=True,
                )
            if self._controller is None:
                return ActionResult(ok=False, kind="scroll", detail={"reason": "CONTROLLER_NOT_ATTACHED"})
            _wait_if_job(self._controller.post_scroll(dx, dy))
            return ActionResult(
                ok=True,
                kind="scroll",
                detail={"method": "post_scroll", "dx": dx, "dy": dy},
                dry_run=False,
            )

        if action.kind == "key":
            raw_key = params.get("keycode", params.get("key", 0))
            vk = _resolve_key_code(raw_key)
            if self._dry_run:
                self._log(f"send_input(dry_run) post_click_key({vk})")
                return ActionResult(
                    ok=True,
                    kind="key",
                    detail={"method": "post_click_key", "keycode": vk},
                    dry_run=True,
                )
            if self._controller is None:
                return ActionResult(ok=False, kind="key", detail={"reason": "CONTROLLER_NOT_ATTACHED"})
            _wait_if_job(self._controller.post_click_key(vk))
            return ActionResult(
                ok=True,
                kind="key",
                detail={"method": "post_click_key", "keycode": vk},
                dry_run=False,
            )

        return ActionResult(
            ok=False,
            kind=action.kind,
            detail={"reason": f"UNSUPPORTED_ACTION_KIND:{action.kind}"},
            dry_run=self._dry_run,
        )

    def on_maa_notification(self, msg: str, detail_json: str | dict[str, Any]) -> AdapterEvent:
        """Convert MaaFramework notification callbacks into :class:`AdapterEvent`."""
        detail = _parse_json_param(detail_json)
        detail["maa_msg"] = msg
        kind = _normalize_notification_kind(msg)
        node_name = str(detail.get("name") or detail.get("node") or "")
        task_name = str(detail.get("entry") or self._active_task)

        if node_name:
            self._last_nodes.append(node_name)
            if len(self._last_nodes) > 50:
                del self._last_nodes[:-50]

        if msg == "Task.Failed":
            self._state = "ERROR"
        elif msg == "Task.Succeeded":
            self._state = "IDLE"
        elif msg == "Task.Starting":
            self._state = "RUNNING"
            if task_name:
                self._active_task = task_name

        ocr_texts: list[str] = []
        raw_ocr = detail.get("ocr_texts")
        if isinstance(raw_ocr, list):
            ocr_texts = [str(t) for t in raw_ocr]
        elif isinstance(detail.get("text"), str) and detail["text"]:
            ocr_texts = [detail["text"]]

        self._log(f"notification msg={msg} node={node_name!r} task={task_name!r}")
        return self._emit_event(
            kind=kind,
            task_name=task_name,
            node_name=node_name,
            ocr_texts=ocr_texts,
            screenshot_path=str(detail.get("screenshot_path") or ""),
            detail=detail,
        )

    def poll_events(self) -> list[AdapterEvent]:
        out = list(self._events)
        self._events.clear()
        return out

    def get_status(self) -> AdapterStatus:
        sc_flag = self._resolved_flags.get(
            "screencap_flag",
            resolve_screencap_flag(self.cfg.screencap_mode),
        )
        bg_mask = MAA_WIN32_SCREENCAP_FLAGS["background"]
        supports_bg = (
            self.cfg.controller_kind in ("adb", "browser")
            or (self.cfg.controller_kind == "win32" and (sc_flag & bg_mask) != 0)
        )
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._last_nodes[-1] if self._last_nodes else "",
            last_5_nodes=list(self._last_nodes[-5:]),
            supports_background=supports_bg,
            pid=None,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        if lines <= 0:
            return []
        return list(self._logs[-lines:])


# ---------------------------------------------------------------------------
# 3. Direction B — MaaFramework -> Patchwork-Use (Embedded Multimodal Intelligence)
# ---------------------------------------------------------------------------


def bgr_ndarray_to_pil(arr: Any) -> Image.Image:
    """Convert a MaaFramework BGR ``numpy.ndarray`` (or PIL Image) into an RGB ``PIL.Image``."""
    if isinstance(arr, Image.Image):
        return arr.convert("RGB")
    np_arr = np.asarray(arr)
    if np_arr.ndim == 2:
        return Image.fromarray(np.ascontiguousarray(np_arr, dtype=np.uint8), mode="L").convert("RGB")
    if np_arr.ndim == 3 and np_arr.shape[2] == 3:
        rgb = np.ascontiguousarray(np_arr[..., ::-1], dtype=np.uint8)
        return Image.fromarray(rgb, mode="RGB")
    if np_arr.ndim == 3 and np_arr.shape[2] == 4:
        rgb = np.ascontiguousarray(np_arr[..., [2, 1, 0]], dtype=np.uint8)
        return Image.fromarray(rgb, mode="RGB")
    raise ValueError(f"Unsupported image array shape for BGR->RGB conversion: {np_arr.shape!r}")


def norm1000_to_pixel_rect(
    x_norm: int,
    y_norm: int,
    width: int,
    height: int,
    box_px: int = 24,
) -> tuple[int, int, int, int]:
    """Project normalized ``(0..1000, 0..1000)`` coordinates into a clamped ``(x, y, w, h)`` rect."""
    w = max(1, int(width))
    h = max(1, int(height))
    xn = max(0, min(1000, int(x_norm)))
    yn = max(0, min(1000, int(y_norm)))
    bw = max(1, min(w, int(box_px)))
    bh = max(1, min(h, int(box_px)))

    cx = int(round((xn / 1000.0) * w))
    cy = int(round((yn / 1000.0) * h))
    x = max(0, min(w - bw, cx - bw // 2))
    y = max(0, min(h - bh, cy - bh // 2))
    return (x, y, bw, bh)


def _wrap_analyze_result(
    maa_module: Any,
    box: tuple[int, int, int, int],
    detail: dict[str, Any],
) -> Any:
    if maa_module is not None:
        custom_rec = _resolve_maa_attr(maa_module, "custom_recognition", "CustomRecognition")
        result_cls = getattr(custom_rec, "AnalyzeResult", None) if custom_rec is not None else None
        if result_cls is not None:
            return result_cls(box=box, detail=detail)
    return {"box": box, "detail": detail}


class PatchworkGroundingRecognition:
    """MaaFramework ``CustomRecognition`` powered by Patchwork's multi-tier grounding cascade."""

    def __init__(
        self,
        grounding: Any,
        *,
        maa_module: Any = None,
        default_box_px: int = 24,
    ) -> None:
        self.grounding = grounding
        self._maa_module = maa_module
        self.default_box_px = max(1, int(default_box_px))

    def analyze(self, context: Any, argv: Any) -> Any:
        del context
        params = _parse_json_param(getattr(argv, "custom_recognition_param", "{}"))
        target = str(params.get("target") or params.get("target_desc") or "").strip()
        if not target:
            return None
        box_px = int(params.get("box_px", self.default_box_px))
        pil_img = bgr_ndarray_to_pil(getattr(argv, "image"))

        res = self.grounding.resolve(image=pil_img, target_desc=target)
        ok = bool(getattr(res, "ok", False))
        not_found = bool(getattr(res, "not_found", False))
        x_norm = getattr(res, "x_norm", None)
        y_norm = getattr(res, "y_norm", None)
        if not ok or not_found or x_norm is None or y_norm is None:
            return None

        box = norm1000_to_pixel_rect(
            int(x_norm),
            int(y_norm),
            pil_img.width,
            pil_img.height,
            box_px=box_px,
        )
        detail: dict[str, Any] = {
            "tier": str(getattr(res, "tier", "unknown")),
            "latency_ms": float(getattr(res, "latency_ms", 0.0)),
            "x_norm": int(x_norm),
            "y_norm": int(y_norm),
        }
        return _wrap_analyze_result(self._maa_module, box, detail)


class PatchworkDecisionRecognition:
    """MaaFramework ``CustomRecognition`` that branches DAG transitions via a decision engine."""

    def __init__(
        self,
        decision_engine: Any,
        *,
        maa_module: Any = None,
    ) -> None:
        self.decision_engine = decision_engine
        self._maa_module = maa_module

    def _call_classify(
        self,
        pil_img: Image.Image,
        *,
        extra_questions: dict[str, Any] | None,
    ) -> dict[str, Any]:
        # Real GeminiDecision2Engine expects JPEG bytes; duck-typed engines may accept PIL.Image.
        engine_cls_name = type(self.decision_engine).__name__
        if engine_cls_name == "GeminiDecision2Engine":
            raw = self.decision_engine.classify_frame(
                _pil_to_jpeg_bytes(pil_img),
                extra_questions=extra_questions,
            )
        else:
            raw = self.decision_engine.classify_frame(
                pil_img,
                extra_questions=extra_questions,
            )
        return raw if isinstance(raw, dict) else {}

    @staticmethod
    def _matches_expected_answers(
        result: dict[str, Any],
        expected_answer: dict[str, Any],
        *,
        default_min_noul: float = 0.5,
    ) -> bool:
        answers = result.get("answers", {})
        if not isinstance(answers, dict):
            answers = {}
        flags = result.get("flags", {})
        if not isinstance(flags, dict):
            flags = {}

        for key, expected in expected_answer.items():
            ans = answers.get(key)
            flag_val = flags.get(key)

            if isinstance(expected, bool):
                if isinstance(ans, dict) and "noul" in ans:
                    prob = float(ans["noul"])
                elif flag_val is not None:
                    prob = float(flag_val)
                elif isinstance(ans, bool):
                    prob = 1.0 if ans else 0.0
                else:
                    return False
                if expected and prob < default_min_noul:
                    return False
                if (not expected) and prob >= default_min_noul:
                    return False
            elif isinstance(expected, str):
                actual = ans.get("choice") if isinstance(ans, dict) else ans
                if str(actual) != expected:
                    return False
            elif isinstance(expected, (int, float)):
                if isinstance(ans, dict):
                    val = float(ans.get("score", ans.get("noul", 0.0)))
                elif ans is not None:
                    val = float(ans)
                elif flag_val is not None:
                    val = float(flag_val)
                else:
                    return False
                if val < float(expected):
                    return False
            elif isinstance(expected, dict):
                if "choice" in expected:
                    actual_choice = ans.get("choice") if isinstance(ans, dict) else ans
                    if str(actual_choice) != str(expected["choice"]):
                        return False
                if "min_noul" in expected:
                    prob = (
                        float(ans["noul"])
                        if isinstance(ans, dict) and "noul" in ans
                        else float(flag_val or 0.0)
                    )
                    if prob < float(expected["min_noul"]):
                        return False
                if "max_noul" in expected:
                    prob = (
                        float(ans["noul"])
                        if isinstance(ans, dict) and "noul" in ans
                        else float(flag_val or 0.0)
                    )
                    if prob > float(expected["max_noul"]):
                        return False
                if "min_score" in expected:
                    sc = float(ans.get("score", 0.0)) if isinstance(ans, dict) else 0.0
                    if sc < float(expected["min_score"]):
                        return False
        return True

    def analyze(self, context: Any, argv: Any) -> Any:
        del context
        params = _parse_json_param(getattr(argv, "custom_recognition_param", "{}"))
        pil_img = bgr_ndarray_to_pil(getattr(argv, "image"))
        extra_q = params.get("extra_questions")
        extra_questions = extra_q if isinstance(extra_q, dict) else None

        res = self._call_classify(pil_img, extra_questions=extra_questions)
        if not res.get("ok", True):
            return None

        screen_state = str(res.get("screen_state", ""))
        visual_quality = float(res.get("visual_quality", 0.0))

        expected_state = params.get("expected_state")
        if expected_state is not None:
            if isinstance(expected_state, str):
                if screen_state != expected_state:
                    return None
            elif isinstance(expected_state, (list, tuple, set)):
                if screen_state not in expected_state:
                    return None

        min_score = params.get("min_score")
        if min_score is not None and visual_quality < float(min_score):
            return None

        expected_answer = params.get("expected_answer")
        if isinstance(expected_answer, dict) and expected_answer:
            min_noul = float(params.get("min_noul", 0.5))
            if not self._matches_expected_answers(res, expected_answer, default_min_noul=min_noul):
                return None

        box = (0, 0, pil_img.width, pil_img.height)
        detail: dict[str, Any] = {
            "screen_state": screen_state,
            "visual_quality": visual_quality,
            "answers": res.get("answers", {}),
            "flags": res.get("flags", {}),
        }
        return _wrap_analyze_result(self._maa_module, box, detail)


class PatchworkLiveEscapeAction:
    """MaaFramework ``CustomAction`` invoking a bounded live recovery handler on ``on_error``."""

    def __init__(
        self,
        escape_handler: Callable[[Any, str, dict[str, Any]], bool] | None = None,
        *,
        max_steps: int = 5,
    ) -> None:
        self.escape_handler = escape_handler
        self.max_steps = max(1, int(max_steps))
        self.invocations: int = 0

    def run(self, context: Any, argv: Any) -> bool:
        if self.escape_handler is None:
            return False
        params = _parse_json_param(getattr(argv, "custom_action_param", "{}"))
        node_name = str(getattr(argv, "node_name", "") or params.get("node_name") or "")
        requested_steps = int(params.get("max_steps", self.max_steps))
        bounded_steps = max(1, min(requested_steps, self.max_steps))
        effective_params = dict(params)
        effective_params["max_steps"] = bounded_steps

        self.invocations += 1
        try:
            return bool(self.escape_handler(context, node_name, effective_params))
        except Exception:  # noqa: BLE001
            return False


def register_patchwork_extensions(
    resource: Any,
    *,
    grounding: Any = None,
    decision_engine: Any = None,
    escape_handler: Callable[[Any, str, dict[str, Any]], bool] | None = None,
    maa_module: Any = None,
    max_escape_steps: int = 5,
) -> list[str]:
    """Register Patchwork grounding, decision, and live-escape extensions on a Maa ``Resource``."""
    registered: list[str] = []
    if grounding is not None:
        rec = PatchworkGroundingRecognition(grounding, maa_module=maa_module)
        resource.register_custom_recognition("PatchworkGrounding", rec)
        registered.append("PatchworkGrounding")
    if decision_engine is not None:
        dec = PatchworkDecisionRecognition(decision_engine, maa_module=maa_module)
        resource.register_custom_recognition("PatchworkDecision", dec)
        registered.append("PatchworkDecision")
    if escape_handler is not None:
        act = PatchworkLiveEscapeAction(escape_handler, max_steps=max_escape_steps)
        resource.register_custom_action("PatchworkLiveEscape", act)
        registered.append("PatchworkLiveEscape")
    return registered


# ---------------------------------------------------------------------------
# 4. Bi-Directional Schema Converter (Patchwork Macro <-> MaaFramework Pipeline)
# ---------------------------------------------------------------------------

_NODE_PASSTHROUGH_KEYS: tuple[str, ...] = (
    "timeout",
    "pre_delay",
    "post_delay",
    "rate_limit",
    "inverse",
    "enabled",
    "max_hit",
    "focus",
)


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v)]
    return []


class PipelineSchemaConverter:
    """Lossless bi-directional converter between Patchwork macro graphs and MaaFramework pipelines."""

    @classmethod
    def _patchwork_rec_to_maa_fields(cls, match: dict[str, Any]) -> dict[str, Any]:
        rec_type = str(match.get("type", "direct")).strip().lower()
        out: dict[str, Any] = {}

        if rec_type == "direct":
            out["recognition"] = "DirectHit"
        elif rec_type == "template":
            out["recognition"] = "TemplateMatch"
            if "templates" in match:
                out["template"] = list(match["templates"]) if isinstance(match["templates"], list) else match["templates"]
            elif "template" in match:
                out["template"] = match["template"]
            for key in ("roi", "threshold", "green_mask"):
                if key in match:
                    out[key] = match[key]
        elif rec_type == "feature":
            out["recognition"] = "FeatureMatch"
            if "templates" in match:
                out["template"] = list(match["templates"]) if isinstance(match["templates"], list) else match["templates"]
            elif "template" in match:
                out["template"] = match["template"]
            for key in ("roi", "detector", "count", "ratio", "green_mask"):
                if key in match:
                    out[key] = match[key]
        elif rec_type == "color":
            out["recognition"] = "ColorMatch"
            for key in ("roi", "lower", "upper", "method", "connected", "count"):
                if key in match:
                    out[key] = match[key]
        elif rec_type == "ocr":
            out["recognition"] = "OCR"
            for key in ("roi", "expected", "replace", "only_rec"):
                if key in match:
                    out[key] = match[key]
        elif rec_type == "all":
            out["recognition"] = "And"
            items = match.get("all_of", [])
            out["all_of"] = [
                cls._patchwork_rec_to_maa_fields(it) if isinstance(it, dict) else str(it)
                for it in items
            ]
        elif rec_type == "any":
            out["recognition"] = "Or"
            items = match.get("any_of", [])
            out["any_of"] = [
                cls._patchwork_rec_to_maa_fields(it) if isinstance(it, dict) else str(it)
                for it in items
            ]
        elif rec_type == "vlm_ground":
            out["recognition"] = "Custom"
            out["custom_recognition"] = "PatchworkGrounding"
            param = {k: v for k, v in match.items() if k != "type"}
            out["custom_recognition_param"] = param
        elif rec_type == "vlm_decision":
            out["recognition"] = "Custom"
            out["custom_recognition"] = "PatchworkDecision"
            param = {k: v for k, v in match.items() if k != "type"}
            out["custom_recognition_param"] = param
        else:
            out["recognition"] = "Custom"
            out["custom_recognition"] = str(match.get("custom_recognition") or rec_type)
            param = {k: v for k, v in match.items() if k not in ("type", "custom_recognition")}
            if param:
                out["custom_recognition_param"] = param

        return out

    @classmethod
    def _maa_rec_to_patchwork(cls, node: dict[str, Any]) -> dict[str, Any]:
        raw_rec = node.get("recognition", "DirectHit")
        if isinstance(raw_rec, dict):
            rec_name = str(raw_rec.get("type", "DirectHit"))
            src: dict[str, Any] = dict(raw_rec.get("param", {}))
            if "custom_recognition" in raw_rec:
                src["custom_recognition"] = raw_rec["custom_recognition"]
            if "custom_recognition_param" in raw_rec:
                src["custom_recognition_param"] = raw_rec["custom_recognition_param"]
        else:
            rec_name = str(raw_rec)
            src = node

        if rec_name == "DirectHit":
            return {"type": "direct"}

        if rec_name == "TemplateMatch":
            out: dict[str, Any] = {"type": "template"}
            if "template" in src:
                tpl = src["template"]
                out["templates"] = list(tpl) if isinstance(tpl, list) else [tpl]
            for key in ("roi", "threshold", "green_mask"):
                if key in src:
                    out[key] = src[key]
            return out

        if rec_name == "FeatureMatch":
            out = {"type": "feature"}
            if "template" in src:
                tpl = src["template"]
                out["templates"] = list(tpl) if isinstance(tpl, list) else [tpl]
            for key in ("roi", "detector", "count", "ratio", "green_mask"):
                if key in src:
                    out[key] = src[key]
            return out

        if rec_name == "ColorMatch":
            out = {"type": "color"}
            for key in ("roi", "lower", "upper", "method", "connected", "count"):
                if key in src:
                    out[key] = src[key]
            return out

        if rec_name == "OCR":
            out = {"type": "ocr"}
            for key in ("roi", "expected", "replace", "only_rec"):
                if key in src:
                    out[key] = src[key]
            return out

        if rec_name == "And":
            items = src.get("all_of", [])
            return {
                "type": "all",
                "all_of": [
                    cls._maa_rec_to_patchwork(it) if isinstance(it, dict) else str(it)
                    for it in items
                ],
            }

        if rec_name == "Or":
            items = src.get("any_of", [])
            return {
                "type": "any",
                "any_of": [
                    cls._maa_rec_to_patchwork(it) if isinstance(it, dict) else str(it)
                    for it in items
                ],
            }

        if rec_name == "Custom":
            custom_name = str(src.get("custom_recognition", ""))
            custom_param = _parse_json_param(src.get("custom_recognition_param", {}))
            if custom_name == "PatchworkGrounding":
                return {"type": "vlm_ground", **custom_param}
            if custom_name == "PatchworkDecision":
                return {"type": "vlm_decision", **custom_param}
            return {"type": "custom", "custom_recognition": custom_name, **custom_param}

        return {"type": "direct"}

    @classmethod
    def _patchwork_action_to_maa_fields(cls, action: dict[str, Any]) -> dict[str, Any]:
        act_type = str(action.get("type", "noop")).strip().lower()
        out: dict[str, Any] = {}

        if act_type == "click":
            out["action"] = "Click"
            for key in ("target", "target_offset"):
                if key in action:
                    out[key] = action[key]
        elif act_type == "swipe":
            out["action"] = "Swipe"
            for key in ("begin", "end", "duration"):
                if key in action:
                    out[key] = action[key]
        elif act_type == "key":
            out["action"] = "ClickKey"
            if "key" in action:
                out["key"] = action["key"]
        elif act_type == "type_text":
            out["action"] = "InputText"
            text_val = action.get("input_text", action.get("text", ""))
            out["input_text"] = str(text_val)
        elif act_type == "scroll":
            out["action"] = "Scroll"
            for key in ("dx", "dy", "target"):
                if key in action:
                    out[key] = action[key]
        elif act_type == "wait_freeze":
            out["action"] = "DoNothing"
            freeze_cfg = {k: v for k, v in action.items() if k != "type"}
            out["wait_freezes"] = freeze_cfg
        elif act_type == "live_escape":
            out["action"] = "Custom"
            out["custom_action"] = "PatchworkLiveEscape"
            param = {k: v for k, v in action.items() if k != "type"}
            if param:
                out["custom_action_param"] = param
        elif act_type in ("noop", "do_nothing"):
            out["action"] = "DoNothing"
        else:
            out["action"] = "Custom"
            out["custom_action"] = str(action.get("custom_action") or act_type)
            param = {k: v for k, v in action.items() if k not in ("type", "custom_action")}
            if param:
                out["custom_action_param"] = param

        return out

    @classmethod
    def _maa_action_to_patchwork(cls, node: dict[str, Any]) -> dict[str, Any]:
        raw_act = node.get("action", "DoNothing")
        if isinstance(raw_act, dict):
            act_name = str(raw_act.get("type", "DoNothing"))
            src: dict[str, Any] = dict(raw_act.get("param", {}))
            if "custom_action" in raw_act:
                src["custom_action"] = raw_act["custom_action"]
            if "custom_action_param" in raw_act:
                src["custom_action_param"] = raw_act["custom_action_param"]
        else:
            act_name = str(raw_act)
            src = node

        if act_name == "DoNothing" and isinstance(node.get("wait_freezes"), dict):
            return {"type": "wait_freeze", **dict(node["wait_freezes"])}

        if act_name == "Click":
            out: dict[str, Any] = {"type": "click"}
            for key in ("target", "target_offset"):
                if key in src:
                    out[key] = src[key]
            return out

        if act_name == "Swipe":
            out = {"type": "swipe"}
            for key in ("begin", "end", "duration"):
                if key in src:
                    out[key] = src[key]
            return out

        if act_name == "ClickKey":
            out = {"type": "key"}
            if "key" in src:
                out["key"] = src["key"]
            return out

        if act_name == "InputText":
            return {"type": "type_text", "input_text": str(src.get("input_text", ""))}

        if act_name == "Scroll":
            out = {"type": "scroll"}
            for key in ("dx", "dy", "target"):
                if key in src:
                    out[key] = src[key]
            return out

        if act_name == "Custom":
            custom_name = str(src.get("custom_action", ""))
            custom_param = _parse_json_param(src.get("custom_action_param", {}))
            if custom_name == "PatchworkLiveEscape":
                return {"type": "live_escape", **custom_param}
            return {"type": "custom", "custom_action": custom_name, **custom_param}

        return {"type": "noop"}

    @classmethod
    def patchwork_to_maa_pipeline(cls, macro_dict: dict[str, Any]) -> dict[str, Any]:
        """Convert a Patchwork macro dictionary into a MaaFramework pipeline JSON dictionary."""
        maybe_nodes = macro_dict.get("nodes")
        raw_nodes: dict[str, Any] = maybe_nodes if isinstance(maybe_nodes, dict) else macro_dict
        pipeline: dict[str, Any] = {}
        for node_name, spec in raw_nodes.items():
            if not isinstance(spec, dict):
                continue
            maa_node: dict[str, Any] = {}

            match_spec = spec.get("match")
            if isinstance(match_spec, dict):
                maa_node.update(cls._patchwork_rec_to_maa_fields(match_spec))
            else:
                maa_node["recognition"] = "DirectHit"

            action_spec = spec.get("action")
            if isinstance(action_spec, dict):
                maa_node.update(cls._patchwork_action_to_maa_fields(action_spec))

            if "wait_freezes" in spec and "wait_freezes" not in maa_node:
                maa_node["wait_freezes"] = spec["wait_freezes"]

            for edge_key in ("next", "interrupt", "on_error"):
                edges = _as_str_list(spec.get(edge_key))
                if edges:
                    maa_node[edge_key] = edges

            for opt_key in _NODE_PASSTHROUGH_KEYS:
                if opt_key in spec:
                    maa_node[opt_key] = spec[opt_key]

            pipeline[str(node_name)] = maa_node
        return pipeline

    @classmethod
    def maa_to_patchwork_macro(cls, maa_pipeline: dict[str, Any]) -> dict[str, Any]:
        """Convert a MaaFramework pipeline JSON dictionary into a Patchwork macro dictionary."""
        nodes: dict[str, Any] = {}
        for node_name, raw_node in maa_pipeline.items():
            if not isinstance(raw_node, dict):
                continue
            pw_node: dict[str, Any] = {
                "match": cls._maa_rec_to_patchwork(raw_node),
                "action": cls._maa_action_to_patchwork(raw_node),
            }
            if isinstance(raw_node.get("wait_freezes"), dict) and pw_node["action"].get("type") != "wait_freeze":
                pw_node["wait_freezes"] = dict(raw_node["wait_freezes"])

            for edge_key in ("next", "interrupt", "on_error"):
                edges = _as_str_list(raw_node.get(edge_key))
                if edges:
                    pw_node[edge_key] = edges

            for opt_key in _NODE_PASSTHROUGH_KEYS:
                if opt_key in raw_node:
                    pw_node[opt_key] = raw_node[opt_key]

            nodes[str(node_name)] = pw_node
        return {"nodes": nodes}


__all__ = [
    "MAA_CTRL_OPTIONS",
    "MAA_WIN32_INPUT_FLAGS",
    "MAA_WIN32_SCREENCAP_FLAGS",
    "MaaBridgeConfig",
    "MaaControllerKind",
    "MaaFrameworkAdapter",
    "PatchworkDecisionRecognition",
    "PatchworkGroundingRecognition",
    "PatchworkLiveEscapeAction",
    "PipelineSchemaConverter",
    "bgr_ndarray_to_pil",
    "norm1000_to_pixel_rect",
    "register_patchwork_extensions",
    "resolve_input_flag",
    "resolve_screencap_flag",
]
