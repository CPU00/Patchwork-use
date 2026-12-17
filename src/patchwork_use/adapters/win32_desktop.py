"""Lightweight generic Windows desktop ``SkillAdapter`` (zero deps beyond Pillow + stdlib ``ctypes``).

Features:
- DPI-aware (``SetProcessDpiAwarenessContext(-4)``) Win32 HWND discovery by title substring or explicit HWND.
- In-memory client-area capture via ``PIL.ImageGrab``.
- Normalized ``0..1000`` click, drag, scroll, and Win32 virtual-key injection.
- Fail-closed ``dry_run=True`` by default so tests and dry-runs never touch the OS desktop.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import sys
import time
from typing import Any

from PIL import Image

from ..core.coords import CoordTransform, Normalized1000, query_virtual_desktop_bounds
from ..core.protocol import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterState,
    AdapterStatus,
    FramePacket,
)
from .base import SkillAdapter
from .input_win32 import Win32SendInputDriver


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _set_dpi_aware() -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:  # noqa: BLE001
        pass


def find_window_by_title(title_substring: str) -> int:
    """Return the first visible Win32 HWND whose title contains ``title_substring`` (case-insensitive)."""
    if sys.platform != "win32" or not title_substring.strip():
        return 0
    _set_dpi_aware()
    needle = title_substring.strip().casefold()
    found: list[int] = []
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if needle in buf.value.casefold():
            found.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(enum_proc_type(_cb), 0)
    return found[0] if found else 0


def get_hwnd_client_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return ``(left, top, width, height)`` in screen pixels for ``hwnd``'s client area."""
    if sys.platform != "win32" or not hwnd:
        return None
    _set_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    crect = _RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(crect)) or crect.right <= 0 or crect.bottom <= 0:
        return None
    pt = _POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return (int(pt.x), int(pt.y), int(crect.right), int(crect.bottom))


def capture_hwnd_image(hwnd: int) -> Image.Image | None:
    """Capture ``hwnd`` client area directly to an in-memory PIL Image (DPI-aware)."""
    if sys.platform != "win32" or not hwnd:
        return None
    from PIL import ImageGrab

    _set_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)
        time.sleep(0.15)
    rect = get_hwnd_client_rect(hwnd)
    if rect is None:
        return None
    left, top, width, height = rect
    bbox = (left, top, left + width, top + height)
    try:
        return ImageGrab.grab(bbox=bbox, all_screens=True)
    except Exception:  # noqa: BLE001
        return None


def click_window_norm1000(
    hwnd: int,
    x_norm: float,
    y_norm: float,
    *,
    button: str = "left",
    clicks: int = 1,
) -> dict[str, Any]:
    """Click a normalized ``0..1000`` point inside ``hwnd``'s client area on Windows."""
    if sys.platform != "win32" or not hwnd:
        return {"ok": False, "reason": "WIN32_HWND_UNAVAILABLE", "hwnd": hwnd}
    rect = get_hwnd_client_rect(hwnd)
    if rect is None:
        return {"ok": False, "reason": "CLIENT_RECT_UNAVAILABLE", "hwnd": hwnd}
    left, top, width, height = rect
    xn = max(0.0, min(1000.0, float(x_norm)))
    yn = max(0.0, min(1000.0, float(y_norm)))
    screen_x = int(round(left + width * xn / 1000.0))
    screen_y = int(round(top + height * yn / 1000.0))

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetCursorPos(screen_x, screen_y)
    btn = button.strip().lower()
    down_flag, up_flag = (0x0008, 0x0010) if btn == "right" else (0x0002, 0x0004)
    for _ in range(max(1, int(clicks))):
        user32.mouse_event(down_flag, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(up_flag, 0, 0, 0, 0)
        time.sleep(0.03)
    return {
        "ok": True,
        "hwnd": hwnd,
        "x_norm": xn,
        "y_norm": yn,
        "screen_x": screen_x,
        "screen_y": screen_y,
        "button": btn,
        "clicks": max(1, int(clicks)),
    }


def send_vk_key(hwnd: int, vk_code: int, *, hold_ms: int = 80) -> dict[str, Any]:
    """Send a Win32 virtual key press/release on Windows."""
    if sys.platform != "win32":
        return {"ok": False, "reason": "WIN32_ONLY", "vk_code": vk_code}
    if vk_code <= 0:
        return {"ok": False, "reason": "INVALID_VK_CODE", "vk_code": vk_code}
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    if hwnd:
        try:
            user32.SetForegroundWindow(hwnd)
        except Exception:  # noqa: BLE001
            pass
    scan = user32.MapVirtualKeyW(int(vk_code), 0)
    user32.keybd_event(int(vk_code), scan, 0, 0)
    time.sleep(max(0.01, min(3.0, hold_ms / 1000.0)))
    user32.keybd_event(int(vk_code), scan, 0x0002, 0)
    return {"ok": True, "hwnd": hwnd, "vk_code": int(vk_code), "hold_ms": int(hold_ms)}


@dataclass(slots=True)
class Win32DesktopConfig:
    """Configuration for :class:`Win32DesktopAdapter`."""

    window_title: str = ""
    hwnd: int = 0
    dry_run: bool = True
    fallback_size: tuple[int, int] = (1280, 720)


class Win32DesktopAdapter(SkillAdapter):
    """Generic Windows desktop ``SkillAdapter`` with fail-closed ``dry_run=True`` default."""

    name = "win32_desktop"

    def __init__(
        self,
        config: Win32DesktopConfig | None = None,
        *,
        window_title: str = "",
        hwnd: int = 0,
        dry_run: bool = True,
    ) -> None:
        if config is not None:
            self.cfg = config
        else:
            self.cfg = Win32DesktopConfig(window_title=window_title, hwnd=hwnd, dry_run=dry_run)
        self._dry_run: bool = bool(self.cfg.dry_run)
        self._hwnd: int = int(self.cfg.hwnd)
        self._state: AdapterState = "IDLE"
        self._active_task: str = ""
        self._last_nodes: list[str] = []
        self._events: list[AdapterEvent] = []
        self._logs: list[str] = []
        self.input_driver: Win32SendInputDriver = Win32SendInputDriver(dry_run=self._dry_run)

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        self._dry_run = bool(dry_run)
        self.input_driver.dry_run = self._dry_run
        self._state = "IDLE"
        if self._dry_run:
            self._logs.append("attach(dry_run=True)")
            return {"ok": True, "adapter": self.name, "dry_run": True, "hwnd": self._hwnd}

        if not self._hwnd and self.cfg.window_title:
            self._hwnd = find_window_by_title(self.cfg.window_title)
        if not self._hwnd:
            self._state = "ERROR"
            return {
                "ok": False,
                "adapter": self.name,
                "dry_run": False,
                "reason": f"WINDOW_NOT_FOUND:{self.cfg.window_title}",
            }
        self._logs.append(f"attach(dry_run=False, hwnd={self._hwnd})")
        return {"ok": True, "adapter": self.name, "dry_run": False, "hwnd": self._hwnd}

    def list_skills(self) -> list[str]:
        return ["focus_window", "capture_screen", "dismiss_dialog"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        self._active_task = skill_name
        self._state = "RUNNING"
        self._last_nodes.append(skill_name)
        self._logs.append(f"run_skill:{skill_name}")
        self._events.append(
            AdapterEvent(
                timestamp_ms=int(time.time() * 1000),
                adapter=self.name,
                kind="task_started",
                task_name=skill_name,
                node_name=skill_name,
                detail={"dry_run": self._dry_run, "options": dict(options or {})},
            )
        )
        return {"ok": True, "skill": skill_name, "dry_run": self._dry_run}

    def stop_skill(self) -> dict[str, Any]:
        prev = self._active_task
        self._active_task = ""
        self._state = "STOPPED"
        self._logs.append(f"stop_skill:{prev}")
        return {"ok": True, "stopped_task": prev, "dry_run": self._dry_run}

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "adapter": self.name,
            "dry_run": self._dry_run,
            "timeout_s": timeout_s,
            "exit_nodes": list(exit_nodes or []),
        }

    def grab_frame_som(self) -> FramePacket | None:
        ts_ms = int(time.time() * 1000)
        if self._dry_run or not self._hwnd:
            w, h = self.cfg.fallback_size
            img = Image.new("RGB", (w, h), (20, 24, 32))
            return FramePacket(
                image=img,
                timestamp_ms=ts_ms,
                source_label=f"{self.name}:dry_run",
                width=w,
                height=h,
                som_boxes=[],
            )
        img = capture_hwnd_image(self._hwnd)
        if img is None:
            return None
        return FramePacket(
            image=img,
            timestamp_ms=ts_ms,
            source_label=f"{self.name}:hwnd={self._hwnd}",
            width=img.width,
            height=img.height,
            som_boxes=[],
        )

    def _build_transform(self) -> CoordTransform:
        rect = get_hwnd_client_rect(self._hwnd) if (not self._dry_run and self._hwnd) else None
        if rect is None:
            w, h = self.cfg.fallback_size
            rect = (0, 0, max(1, int(w)), max(1, int(h)))
        return CoordTransform(
            virtual_bounds=query_virtual_desktop_bounds(),
            window_hwnd=self._hwnd,
            window_rect=rect,
        )

    def send_input(self, action: ActionSpec) -> ActionResult:
        self.input_driver.dry_run = self._dry_run
        kind = str(action.kind)
        params = action.params

        if self._dry_run:
            self._logs.append(f"dry_run_input:{kind}")

        tx = self._build_transform()

        if kind == "click":
            xn = float(params.get("x_norm", 500))
            yn = float(params.get("y_norm", 500))
            res = self.input_driver.click_norm(
                xn,
                yn,
                transform=tx,
                button=str(params.get("button", "left")),
                clicks=int(params.get("clicks", 1)),
            )
            detail = dict(params) if self._dry_run else res
            return ActionResult(
                ok=bool(res.get("ok")),
                kind=kind,
                detail=detail,
                dry_run=self._dry_run,
            )

        if kind == "key":
            raw_vk = params.get("vk_code")
            if isinstance(raw_vk, int) and raw_vk > 0:
                key_arg: str | int = raw_vk
            else:
                key_arg = str(params.get("vk_name") or params.get("key") or "ESC")
            res = self.input_driver.key_scancode(
                key_arg,
                hold_ms=int(params.get("hold_ms", 80)),
            )
            detail = dict(params) if self._dry_run else res
            return ActionResult(
                ok=bool(res.get("ok")),
                kind=kind,
                detail=detail,
                dry_run=self._dry_run,
            )

        if kind == "drag":
            p1 = tx.norm_to_virtual(
                Normalized1000.from_xy(
                    float(params.get("x1_norm", params.get("x1", 500))),
                    float(params.get("y1_norm", params.get("y1", 500))),
                )
            )
            p2 = tx.norm_to_virtual(
                Normalized1000.from_xy(
                    float(params.get("x2_norm", params.get("x2", 500))),
                    float(params.get("y2_norm", params.get("y2", 500))),
                )
            )
            res = self.input_driver.drag_bezier(
                p1.x,
                p1.y,
                p2.x,
                p2.y,
                duration_ms=int(params.get("duration_ms", 250)),
                steps=int(params.get("steps", 16)),
                button=str(params.get("button", "left")),
            )
            detail = dict(params) if self._dry_run else res
            return ActionResult(
                ok=bool(res.get("ok")),
                kind=kind,
                detail=detail,
                dry_run=self._dry_run,
            )

        if kind == "scroll":
            delta = int(params.get("delta", 0))
            sx: int | None = None
            sy: int | None = None
            if "x_norm" in params and "y_norm" in params:
                pt = tx.norm_to_virtual(
                    Normalized1000.from_xy(float(params["x_norm"]), float(params["y_norm"]))
                )
                sx, sy = pt.x, pt.y
            res = self.input_driver.scroll(delta, x=sx, y=sy)
            detail = dict(params) if self._dry_run else res
            return ActionResult(
                ok=bool(res.get("ok")),
                kind=kind,
                detail=detail,
                dry_run=self._dry_run,
            )

        if kind == "relative_move":
            res = self.input_driver.relative_move_steps(
                int(params.get("dx", 0)),
                int(params.get("dy", 0)),
                steps=int(params.get("steps", 8)),
                step_delay_ms=int(params.get("step_delay_ms", 8)),
            )
            detail = dict(params) if self._dry_run else res
            return ActionResult(
                ok=bool(res.get("ok")),
                kind=kind,
                detail=detail,
                dry_run=self._dry_run,
            )

        if kind == "type_text":
            text = str(params.get("text", ""))
            res = self.input_driver.type_unicode(
                text,
                char_delay_ms=int(params.get("char_delay_ms", 5)),
            )
            detail = dict(params) if self._dry_run else res
            return ActionResult(
                ok=bool(res.get("ok")),
                kind=kind,
                detail=detail,
                dry_run=self._dry_run,
            )

        if kind == "key_chord":
            raw_keys = params.get("keys")
            keys_seq = list(raw_keys) if isinstance(raw_keys, (list, tuple)) else []
            res = self.input_driver.key_chord(
                keys_seq,
                hold_ms=int(params.get("hold_ms", 60)),
            )
            detail = dict(params) if self._dry_run else res
            return ActionResult(
                ok=bool(res.get("ok")),
                kind=kind,
                detail=detail,
                dry_run=self._dry_run,
            )

        if self._dry_run:
            return ActionResult(ok=True, kind=kind, detail=dict(params), dry_run=True)

        return ActionResult(
            ok=False,
            kind=kind,
            detail={"reason": f"UNSUPPORTED_WIN32_ACTION:{kind}"},
            dry_run=False,
        )

    def poll_events(self) -> list[AdapterEvent]:
        out = list(self._events)
        self._events.clear()
        return out

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._last_nodes[-1] if self._last_nodes else "",
            last_5_nodes=list(self._last_nodes[-5:]),
            supports_background=False,
            pid=None,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        return list(self._logs[-max(1, int(lines)) :])


__all__ = [
    "Win32DesktopAdapter",
    "Win32DesktopConfig",
    "capture_hwnd_image",
    "click_window_norm1000",
    "find_window_by_title",
    "get_hwnd_client_rect",
    "send_vk_key",
]
