"""Native Windows UIA & clipboard Tier P2 capability pack with graceful dry-run fallback."""

from __future__ import annotations

import sys
import time
from typing import Any, Protocol, runtime_checkable

from ..adapters.base import SkillAdapter
from ..core.protocol import AdapterEvent, AdapterState, AdapterStatus


@runtime_checkable
class UiaProviderProtocol(Protocol):
    """Optional mockable UIA backend injected for deterministic testing or custom bridges."""

    def find_window(self, options: dict[str, Any]) -> dict[str, Any]: ...
    def inspect_ui(self, options: dict[str, Any]) -> dict[str, Any]: ...
    def invoke(self, options: dict[str, Any]) -> dict[str, Any]: ...
    def set_value(self, options: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class ClipboardProviderProtocol(Protocol):
    """Optional mockable clipboard backend."""

    def get_text(self) -> str: ...
    def set_text(self, text: str) -> None: ...


class DesktopUiaCapabilityAdapter(SkillAdapter):
    """Tier P2 Windows UIA & clipboard capability adapter with zero hard dep on ``pywinauto``.

    Capabilities:
    - ``desktop.find_window``
    - ``desktop.inspect_ui``
    - ``desktop.invoke``
    - ``desktop.set_value``
    - ``clipboard.get_set``
    """

    name: str = "desktop_uia_pack"

    def __init__(
        self,
        *,
        dry_run: bool = True,
        uia_provider: Any = None,
        clipboard_provider: Any = None,
        _force_missing_uia: bool = False,
    ) -> None:
        self._dry_run: bool = bool(dry_run)
        self._uia_provider: Any = uia_provider
        self._clipboard_provider: Any = clipboard_provider
        self._force_missing_uia: bool = bool(_force_missing_uia)

        self._sim_clipboard: str = ""
        self._state: AdapterState = "IDLE"
        self._active_task: str = ""
        self._last_nodes: list[str] = []
        self._events: list[AdapterEvent] = []
        self._logs: list[str] = []

    def _log(self, msg: str) -> None:
        self._logs.append(f"[{int(time.time() * 1000)}] {msg}")
        if len(self._logs) > 200:
            self._logs = self._logs[-200:]

    def _push_node(self, node_name: str) -> None:
        if node_name:
            self._last_nodes.append(node_name)
            self._last_nodes = self._last_nodes[-5:]

    def _emit_event(
        self,
        kind: str,
        *,
        task_name: str = "",
        node_name: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        self._events.append(
            AdapterEvent(
                timestamp_ms=int(time.time() * 1000),
                adapter=self.name,
                kind=kind,
                task_name=task_name or self._active_task,
                node_name=node_name,
                detail=dict(detail or {}),
            )
        )

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        self._dry_run = bool(dry_run)
        self._state = "IDLE"
        if self._dry_run:
            self._log("attach(dry_run=True)")
            return {
                "ok": True,
                "adapter": self.name,
                "dry_run": True,
                "backend": "simulated",
            }
        if self._uia_provider is not None:
            self._log("attach(dry_run=False, backend=injected_uia_provider)")
            return {
                "ok": True,
                "adapter": self.name,
                "dry_run": False,
                "backend": "injected_uia_provider",
            }
        desktop, err = self._load_pywinauto_desktop()
        if desktop is None:
            self._state = "ERROR"
            self._log(f"attach failed: {err}")
            return {
                "ok": False,
                "adapter": self.name,
                "dry_run": False,
                "reason": err,
            }
        self._log("attach(dry_run=False, backend=pywinauto_uia)")
        return {
            "ok": True,
            "adapter": self.name,
            "dry_run": False,
            "backend": "pywinauto_uia",
        }

    def capabilities(self) -> list[str]:
        return [
            "desktop.find_window",
            "desktop.inspect_ui",
            "desktop.invoke",
            "desktop.set_value",
            "clipboard.get_set",
        ]

    def list_skills(self) -> list[str]:
        return self.capabilities()

    def _load_pywinauto_desktop(self) -> tuple[Any, str]:
        if self._force_missing_uia:
            return None, "UIA_UNAVAILABLE:PYWINAUTO_NOT_INSTALLED"
        if sys.platform != "win32":
            return None, f"UIA_UNAVAILABLE:NON_WIN32:{sys.platform}"
        try:
            from pywinauto import Desktop  # type: ignore[import-not-found]
        except ImportError:
            return None, "UIA_UNAVAILABLE:PYWINAUTO_NOT_INSTALLED"
        try:
            return Desktop(backend="uia"), ""
        except Exception as exc:  # noqa: BLE001
            return None, f"UIA_UNAVAILABLE:{type(exc).__name__}:{exc}"

    def _find_window(self, options: dict[str, Any], eff_dry_run: bool) -> dict[str, Any]:
        title = str(options.get("title", ""))
        title_re = str(options.get("title_re", ""))
        class_name = str(options.get("class_name", ""))
        process_id = options.get("process_id")

        if eff_dry_run:
            return {
                "ok": True,
                "capability": "desktop.find_window",
                "simulated": True,
                "dry_run": True,
                "windows": [
                    {
                        "hwnd": 0x1001,
                        "title": title or title_re or "Simulated Desktop Window",
                        "class_name": class_name or "SimulatedWindowClass",
                        "pid": int(process_id) if process_id is not None else 0,
                    }
                ],
            }

        if self._uia_provider is not None:
            res = dict(self._uia_provider.find_window(dict(options)))
            res.setdefault("capability", "desktop.find_window")
            res.setdefault("dry_run", False)
            return res

        desktop, err = self._load_pywinauto_desktop()
        if desktop is None:
            return {
                "ok": False,
                "capability": "desktop.find_window",
                "reason": err,
                "dry_run": False,
            }

        query: dict[str, Any] = {}
        if title:
            query["title"] = title
        if title_re:
            query["title_re"] = title_re
        if class_name:
            query["class_name"] = class_name
        if process_id is not None:
            query["process"] = int(process_id)

        matched: list[dict[str, Any]] = []
        for win in desktop.windows(**query):
            try:
                matched.append(
                    {
                        "hwnd": int(win.handle),
                        "title": str(win.window_text()),
                        "class_name": str(win.class_name()),
                        "pid": int(win.process_id()),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        return {
            "ok": bool(matched),
            "capability": "desktop.find_window",
            "windows": matched,
            "dry_run": False,
            "reason": "" if matched else "WINDOW_NOT_FOUND",
        }

    def _inspect_ui(self, options: dict[str, Any], eff_dry_run: bool) -> dict[str, Any]:
        window_title = str(options.get("window_title", options.get("title", "")))
        max_depth = max(1, int(options.get("max_depth", 3)))

        if eff_dry_run:
            return {
                "ok": True,
                "capability": "desktop.inspect_ui",
                "simulated": True,
                "dry_run": True,
                "window_title": window_title or "Simulated Desktop Window",
                "max_depth": max_depth,
                "controls": [
                    {
                        "control_id": "btn_ok",
                        "control_type": "Button",
                        "name": "OK",
                        "rect": [100, 100, 180, 132],
                    },
                    {
                        "control_id": "input_search",
                        "control_type": "Edit",
                        "name": "Search",
                        "rect": [20, 40, 260, 72],
                    },
                ],
            }

        if self._uia_provider is not None:
            res = dict(self._uia_provider.inspect_ui(dict(options)))
            res.setdefault("capability", "desktop.inspect_ui")
            res.setdefault("dry_run", False)
            return res

        desktop, err = self._load_pywinauto_desktop()
        if desktop is None:
            return {
                "ok": False,
                "capability": "desktop.inspect_ui",
                "reason": err,
                "dry_run": False,
            }

        try:
            win = desktop.window(title=window_title) if window_title else desktop.top_window()
            controls: list[dict[str, Any]] = []
            for child in win.descendants()[:64]:
                rect = child.rectangle()
                controls.append(
                    {
                        "control_id": str(getattr(child.element_info, "automation_id", "")),
                        "control_type": str(getattr(child.element_info, "control_type", "")),
                        "name": str(child.window_text()),
                        "rect": [rect.left, rect.top, rect.right, rect.bottom],
                    }
                )
            return {
                "ok": True,
                "capability": "desktop.inspect_ui",
                "window_title": str(win.window_text()),
                "controls": controls,
                "dry_run": False,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "capability": "desktop.inspect_ui",
                "reason": f"UIA_INSPECT_ERROR:{type(exc).__name__}",
                "error": str(exc),
                "dry_run": False,
            }

    def _invoke_control(self, options: dict[str, Any], eff_dry_run: bool) -> dict[str, Any]:
        control_id = str(options.get("control_id", "")).strip()
        name = str(options.get("name", "")).strip()
        if not control_id and not name:
            return {
                "ok": False,
                "capability": "desktop.invoke",
                "reason": "MISSING_CONTROL_TARGET",
                "dry_run": eff_dry_run,
            }

        if eff_dry_run:
            return {
                "ok": True,
                "capability": "desktop.invoke",
                "simulated": True,
                "dry_run": True,
                "control_id": control_id,
                "name": name,
            }

        if self._uia_provider is not None:
            res = dict(self._uia_provider.invoke(dict(options)))
            res.setdefault("capability", "desktop.invoke")
            res.setdefault("dry_run", False)
            return res

        desktop, err = self._load_pywinauto_desktop()
        if desktop is None:
            return {
                "ok": False,
                "capability": "desktop.invoke",
                "reason": err,
                "dry_run": False,
            }

        try:
            window_title = str(options.get("window_title", ""))
            win = desktop.window(title=window_title) if window_title else desktop.top_window()
            ctrl = (
                win.child_window(auto_id=control_id)
                if control_id
                else win.child_window(title=name)
            )
            ctrl.invoke()
            return {
                "ok": True,
                "capability": "desktop.invoke",
                "control_id": control_id,
                "name": name,
                "dry_run": False,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "capability": "desktop.invoke",
                "reason": f"UIA_INVOKE_ERROR:{type(exc).__name__}",
                "error": str(exc),
                "dry_run": False,
            }

    def _set_value(self, options: dict[str, Any], eff_dry_run: bool) -> dict[str, Any]:
        control_id = str(options.get("control_id", "")).strip()
        name = str(options.get("name", "")).strip()
        if not control_id and not name:
            return {
                "ok": False,
                "capability": "desktop.set_value",
                "reason": "MISSING_CONTROL_TARGET",
                "dry_run": eff_dry_run,
            }
        if "value" not in options:
            return {
                "ok": False,
                "capability": "desktop.set_value",
                "reason": "MISSING_VALUE",
                "dry_run": eff_dry_run,
            }
        value = str(options["value"])

        if eff_dry_run:
            return {
                "ok": True,
                "capability": "desktop.set_value",
                "simulated": True,
                "dry_run": True,
                "control_id": control_id,
                "name": name,
                "value": value,
                "value_len": len(value),
            }

        if self._uia_provider is not None:
            res = dict(self._uia_provider.set_value(dict(options)))
            res.setdefault("capability", "desktop.set_value")
            res.setdefault("dry_run", False)
            return res

        desktop, err = self._load_pywinauto_desktop()
        if desktop is None:
            return {
                "ok": False,
                "capability": "desktop.set_value",
                "reason": err,
                "dry_run": False,
            }

        try:
            window_title = str(options.get("window_title", ""))
            win = desktop.window(title=window_title) if window_title else desktop.top_window()
            ctrl = (
                win.child_window(auto_id=control_id)
                if control_id
                else win.child_window(title=name)
            )
            ctrl.set_edit_text(value)
            return {
                "ok": True,
                "capability": "desktop.set_value",
                "control_id": control_id,
                "name": name,
                "value_len": len(value),
                "dry_run": False,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "capability": "desktop.set_value",
                "reason": f"UIA_SET_VALUE_ERROR:{type(exc).__name__}",
                "error": str(exc),
                "dry_run": False,
            }

    def _clipboard_get_set(self, options: dict[str, Any], eff_dry_run: bool) -> dict[str, Any]:
        action = str(options.get("action", "get")).strip().lower()
        if action not in ("get", "set"):
            return {
                "ok": False,
                "capability": "clipboard.get_set",
                "reason": f"INVALID_CLIPBOARD_ACTION:{action}",
                "dry_run": eff_dry_run,
            }

        if eff_dry_run:
            if action == "set":
                self._sim_clipboard = str(options.get("text", ""))
                return {
                    "ok": True,
                    "capability": "clipboard.get_set",
                    "action": "set",
                    "text": self._sim_clipboard,
                    "simulated": True,
                    "dry_run": True,
                }
            return {
                "ok": True,
                "capability": "clipboard.get_set",
                "action": "get",
                "text": self._sim_clipboard,
                "simulated": True,
                "dry_run": True,
            }

        if self._clipboard_provider is not None:
            if action == "set":
                text = str(options.get("text", ""))
                self._clipboard_provider.set_text(text)
                return {
                    "ok": True,
                    "capability": "clipboard.get_set",
                    "action": "set",
                    "text": text,
                    "dry_run": False,
                }
            return {
                "ok": True,
                "capability": "clipboard.get_set",
                "action": "get",
                "text": str(self._clipboard_provider.get_text()),
                "dry_run": False,
            }

        if self._force_missing_uia:
            return {
                "ok": False,
                "capability": "clipboard.get_set",
                "reason": "CLIPBOARD_UNAVAILABLE",
                "dry_run": False,
            }

        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            try:
                if action == "set":
                    text = str(options.get("text", ""))
                    root.clipboard_clear()
                    root.clipboard_append(text)
                    root.update()
                    return {
                        "ok": True,
                        "capability": "clipboard.get_set",
                        "action": "set",
                        "text": text,
                        "dry_run": False,
                    }
                try:
                    text = str(root.clipboard_get())
                except tk.TclError:
                    text = ""
                return {
                    "ok": True,
                    "capability": "clipboard.get_set",
                    "action": "get",
                    "text": text,
                    "dry_run": False,
                }
            finally:
                root.destroy()
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "capability": "clipboard.get_set",
                "reason": f"CLIPBOARD_UNAVAILABLE:{type(exc).__name__}",
                "error": str(exc),
                "dry_run": False,
            }

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(options or {})
        cap = skill_name.strip().lower()
        eff_dry_run = bool(self._dry_run or opts.get("dry_run", False))
        self._active_task = cap
        self._state = "RUNNING"
        self._push_node(cap)

        try:
            if cap == "desktop.find_window":
                res = self._find_window(opts, eff_dry_run)
            elif cap == "desktop.inspect_ui":
                res = self._inspect_ui(opts, eff_dry_run)
            elif cap == "desktop.invoke":
                res = self._invoke_control(opts, eff_dry_run)
            elif cap == "desktop.set_value":
                res = self._set_value(opts, eff_dry_run)
            elif cap == "clipboard.get_set":
                res = self._clipboard_get_set(opts, eff_dry_run)
            else:
                res = {
                    "ok": False,
                    "capability": cap,
                    "reason": f"CAPABILITY_NOT_SUPPORTED:{cap}:{self.name}",
                    "dry_run": eff_dry_run,
                }
        finally:
            self._state = "IDLE"

        self._emit_event(
            "capability_result",
            task_name=cap,
            node_name=cap,
            detail={"ok": bool(res.get("ok", False)), "dry_run": eff_dry_run},
        )
        return res

    def stop_skill(self) -> dict[str, Any]:
        self._state = "STOPPED"
        self._active_task = ""
        self._log("stop_skill()")
        return {"ok": True, "adapter": self.name, "state": self._state}

    def poll_events(self) -> list[AdapterEvent]:
        events = list(self._events)
        self._events.clear()
        return events

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._last_nodes[-1] if self._last_nodes else "",
            last_5_nodes=list(self._last_nodes),
            supports_background=True,
            pid=None,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        n = max(1, int(lines))
        return list(self._logs[-n:])


__all__ = [
    "ClipboardProviderProtocol",
    "DesktopUiaCapabilityAdapter",
    "UiaProviderProtocol",
]
