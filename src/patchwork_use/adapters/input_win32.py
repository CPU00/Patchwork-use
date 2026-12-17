"""Win32 ``SendInput`` Hardware Abstraction Layer (HAL) with Bezier drag, UTF-16 Unicode typing,
exception-safe modifier chords, UIPI elevation diagnostics, and Tier S3 background window messages.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import ctypes
import math
import struct
import sys
import time
from typing import Any

from ..core.coords import (
    CoordTransform,
    Normalized1000,
    VirtualDesktopBounds,
    query_virtual_desktop_bounds,
)
from ..core.input_guard import resolve_vk_code

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

WHEEL_DELTA = 120

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

EXTENDED_VK_CODES: frozenset[int] = frozenset(
    {
        0x21,  # VK_PRIOR (PageUp)
        0x22,  # VK_NEXT (PageDown)
        0x23,  # VK_END
        0x24,  # VK_HOME
        0x25,  # VK_LEFT
        0x26,  # VK_UP
        0x27,  # VK_RIGHT
        0x28,  # VK_DOWN
        0x2C,  # VK_SNAPSHOT (PrintScreen)
        0x2D,  # VK_INSERT
        0x2E,  # VK_DELETE
        0x5B,  # VK_LWIN
        0x5C,  # VK_RWIN
        0x5D,  # VK_APPS
        0x6F,  # VK_DIVIDE
        0x90,  # VK_NUMLOCK
        0xA3,  # VK_RCONTROL
        0xA5,  # VK_RMENU
    }
)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", INPUT_UNION),
    ]


def virtual_desktop_to_abs65535(
    x: int,
    y: int,
    bounds: VirtualDesktopBounds,
) -> tuple[int, int]:
    """Normalize a virtual-desktop physical pixel ``(x, y)`` into Win32 ``0..65535`` space.

    Handles negative multi-monitor origins (e.g. ``bounds.left == -1920``).
    """
    span_x = max(1, int(bounds.width) - 1)
    span_y = max(1, int(bounds.height) - 1)
    ax = int(round(((float(x) - float(bounds.left)) * 65535.0) / float(span_x)))
    ay = int(round(((float(y) - float(bounds.top)) * 65535.0) / float(span_y)))
    return (max(0, min(65535, ax)), max(0, min(65535, ay)))


def cubic_bezier_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    steps: int = 16,
) -> list[tuple[float, float]]:
    """Generate a smooth cubic Bezier trajectory from ``p0`` to ``p1`` with ``steps + 1`` points."""
    n = max(1, int(steps))
    x0, y0 = float(p0[0]), float(p0[1])
    x3, y3 = float(p1[0]), float(p1[1])
    dx = x3 - x0
    dy = y3 - y0
    dist = math.hypot(dx, dy)
    # Deterministic gentle arc perpendicular to the chord
    if dist > 1e-6:
        nx, ny = -dy / dist, dx / dist
        arc = min(36.0, dist * 0.12)
    else:
        nx, ny, arc = 0.0, 0.0, 0.0

    c1x = x0 + dx * 0.30 + nx * arc
    c1y = y0 + dy * 0.30 + ny * arc
    c2x = x0 + dx * 0.70 - nx * (arc * 0.5)
    c2y = y0 + dy * 0.70 - ny * (arc * 0.5)

    pts: list[tuple[float, float]] = []
    for i in range(n + 1):
        t = i / float(n)
        u = 1.0 - t
        bx = (u**3) * x0 + 3.0 * (u**2) * t * c1x + 3.0 * u * (t**2) * c2x + (t**3) * x3
        by = (u**3) * y0 + 3.0 * (u**2) * t * c1y + 3.0 * u * (t**2) * c2y + (t**3) * y3
        pts.append((bx, by))
    return pts


def _query_token_elevation(process_handle: Any) -> bool | None:
    if sys.platform != "win32":
        return False
    token_query = 0x0008
    token_elevation_class = 20
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    token = ctypes.c_void_p()
    if not advapi32.OpenProcessToken(process_handle, token_query, ctypes.byref(token)):
        return None
    try:
        elevation = ctypes.c_uint32(0)
        ret_len = ctypes.c_uint32(0)
        ok = advapi32.GetTokenInformation(
            token,
            token_elevation_class,
            ctypes.byref(elevation),
            ctypes.sizeof(elevation),
            ctypes.byref(ret_len),
        )
        if not ok:
            return None
        return bool(elevation.value != 0)
    finally:
        kernel32.CloseHandle(token)


def is_process_elevated() -> bool:
    """Return True if the current process is running with elevated (Administrator) privileges."""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        res = _query_token_elevation(kernel32.GetCurrentProcess())
        return bool(res)
    except Exception:  # noqa: BLE001
        return False


def _is_hwnd_process_elevated(hwnd: int) -> tuple[bool | None, int]:
    """Return ``(target_elevated_or_none, pid)`` for ``hwnd``."""
    if sys.platform != "win32" or not hwnd:
        return (False, 0)
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        pid = ctypes.c_uint32(0)
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        if pid.value == 0:
            return (None, 0)
        process_query_limited = 0x1000
        hproc = kernel32.OpenProcess(process_query_limited, False, pid.value)
        if not hproc:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) when an unelevated process probes an elevated target
            if err == 5:
                return (True, int(pid.value))
            return (None, int(pid.value))
        try:
            elev = _query_token_elevation(hproc)
            return (elev, int(pid.value))
        finally:
            kernel32.CloseHandle(hproc)
    except Exception:  # noqa: BLE001
        return (None, 0)


def check_uipi_compatibility(hwnd: int) -> dict[str, Any]:
    """Check whether UIPI blocks ``SendInput`` from the current process to ``hwnd``."""
    current_elevated = is_process_elevated()
    if not hwnd:
        return {
            "ok": True,
            "reason": "NO_HWND",
            "hwnd": hwnd,
            "current_elevated": current_elevated,
            "target_elevated": None,
        }
    target_elevated, pid = _is_hwnd_process_elevated(hwnd)
    if target_elevated is True and not current_elevated:
        return {
            "ok": False,
            "reason": "ERR_UIPI_ELEVATION_MISMATCH",
            "hwnd": hwnd,
            "pid": pid,
            "current_elevated": False,
            "target_elevated": True,
        }
    return {
        "ok": True,
        "reason": "OK",
        "hwnd": hwnd,
        "pid": pid,
        "current_elevated": current_elevated,
        "target_elevated": target_elevated,
    }


def _button_flags(button: str) -> tuple[int, int]:
    btn = button.strip().lower()
    if btn == "right":
        return (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)
    if btn == "middle":
        return (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)
    return (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)


def _button_window_messages(button: str) -> tuple[int, int, int]:
    btn = button.strip().lower()
    if btn == "right":
        return (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON)
    if btn == "middle":
        return (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON)
    return (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON)


def _make_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _map_vk_to_scancode(vk_code: int) -> int:
    if sys.platform != "win32" or vk_code <= 0:
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return int(user32.MapVirtualKeyW(int(vk_code), 0)) & 0xFFFF
    except Exception:  # noqa: BLE001
        return 0


def _serialize_input_packet(pkt: INPUT) -> dict[str, Any]:
    if pkt.type == INPUT_MOUSE:
        return {
            "type": "mouse",
            "dx": int(pkt.mi.dx),
            "dy": int(pkt.mi.dy),
            "mouseData": int(pkt.mi.mouseData),
            "dwFlags": int(pkt.mi.dwFlags),
        }
    if pkt.type == INPUT_KEYBOARD:
        return {
            "type": "keyboard",
            "wVk": int(pkt.ki.wVk),
            "wScan": int(pkt.ki.wScan),
            "dwFlags": int(pkt.ki.dwFlags),
        }
    return {"type": "hardware", "uMsg": int(pkt.hi.uMsg)}


class Win32SendInputDriver:
    """Win32 ``SendInput`` HAL driver with ``dry_run=True`` default and structured packet logs."""

    def __init__(
        self,
        *,
        dry_run: bool = True,
        virtual_bounds: VirtualDesktopBounds | None = None,
        send_input_fn: Callable[[list[INPUT]], int] | None = None,
    ) -> None:
        self.dry_run: bool = bool(dry_run)
        self._virtual_bounds: VirtualDesktopBounds | None = virtual_bounds
        self._send_input_fn = send_input_fn
        self.recorded_events: list[dict[str, Any]] = []

    def _bounds(self) -> VirtualDesktopBounds:
        if self._virtual_bounds is not None:
            return self._virtual_bounds
        return query_virtual_desktop_bounds()

    def _sleep_ms(self, ms: float) -> None:
        if self.dry_run or ms <= 0:
            return
        time.sleep(ms / 1000.0)

    def _dispatch_inputs(self, inputs: list[INPUT], *, op: str, detail: dict[str, Any]) -> int:
        serialized = [_serialize_input_packet(p) for p in inputs]
        entry: dict[str, Any] = {
            "ts_ms": int(time.time() * 1000),
            "op": op,
            "dry_run": self.dry_run,
            "packet_count": len(inputs),
            "packets": serialized,
            **detail,
        }
        self.recorded_events.append(entry)

        if self._send_input_fn is not None:
            return int(self._send_input_fn(inputs))
        if self.dry_run or sys.platform != "win32" or not inputs:
            return len(inputs)

        arr_type = INPUT * len(inputs)
        arr = arr_type(*inputs)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return int(user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(INPUT)))

    def _mouse_abs_move_packet(self, x: int, y: int) -> tuple[INPUT, int, int]:
        bounds = self._bounds()
        ax, ay = virtual_desktop_to_abs65535(x, y, bounds)
        pkt = INPUT(
            type=INPUT_MOUSE,
            u=INPUT_UNION(
                mi=MOUSEINPUT(
                    dx=ax,
                    dy=ay,
                    mouseData=0,
                    dwFlags=(
                        MOUSEEVENTF_MOVE
                        | MOUSEEVENTF_ABSOLUTE
                        | MOUSEEVENTF_VIRTUALDESK
                        | MOUSEEVENTF_MOVE_NOCOALESCE
                    ),
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )
        return pkt, ax, ay

    def _mouse_button_packet(self, flags: int, mouse_data: int = 0) -> INPUT:
        return INPUT(
            type=INPUT_MOUSE,
            u=INPUT_UNION(
                mi=MOUSEINPUT(
                    dx=0,
                    dy=0,
                    mouseData=mouse_data & 0xFFFFFFFF,
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )

    def _key_packet(self, vk_code: int, scancode: int, *, key_up: bool) -> INPUT:
        flags = KEYEVENTF_SCANCODE if scancode > 0 else 0
        if vk_code in EXTENDED_VK_CODES:
            flags |= KEYEVENTF_EXTENDEDKEY
        if key_up:
            flags |= KEYEVENTF_KEYUP
        return INPUT(
            type=INPUT_KEYBOARD,
            u=INPUT_UNION(
                ki=KEYBDINPUT(
                    wVk=0 if scancode > 0 else (vk_code & 0xFFFF),
                    wScan=scancode & 0xFFFF,
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )

    def click_abs(
        self,
        x: int,
        y: int,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Move cursor to virtual-desktop pixel ``(x, y)`` and perform ``clicks`` clicks."""
        down_flag, up_flag = _button_flags(button)
        move_pkt, ax, ay = self._mouse_abs_move_packet(int(x), int(y))
        packets: list[INPUT] = [move_pkt]
        count = max(1, int(clicks))
        for _ in range(count):
            packets.append(self._mouse_button_packet(down_flag))
            packets.append(self._mouse_button_packet(up_flag))
        sent = self._dispatch_inputs(
            packets,
            op="click_abs",
            detail={"x": int(x), "y": int(y), "abs_x": ax, "abs_y": ay, "button": button, "clicks": count},
        )
        return {
            "ok": sent == len(packets),
            "x": int(x),
            "y": int(y),
            "abs_x": ax,
            "abs_y": ay,
            "button": button,
            "clicks": count,
            "dry_run": self.dry_run,
        }

    def click_norm(
        self,
        x_norm: int | float,
        y_norm: int | float,
        *,
        transform: CoordTransform | None = None,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Click a normalized ``0..1000`` point projected through ``transform``."""
        norm = Normalized1000.from_xy(x_norm, y_norm)
        tx = transform if transform is not None else CoordTransform(virtual_bounds=self._bounds())
        vpt = tx.norm_to_virtual(norm)
        res = self.click_abs(vpt.x, vpt.y, button=button, clicks=clicks)
        res["x_norm"] = norm.x_norm
        res["y_norm"] = norm.y_norm
        return res

    def drag_bezier(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 250,
        steps: int = 16,
        button: str = "left",
    ) -> dict[str, Any]:
        """Drag smoothly from ``(x1, y1)`` to ``(x2, y2)`` along a cubic Bezier curve."""
        down_flag, up_flag = _button_flags(button)
        pts = cubic_bezier_points((float(x1), float(y1)), (float(x2), float(y2)), steps=steps)
        step_ms = max(0.0, float(duration_ms) / max(1, len(pts) - 1))

        start_move, _, _ = self._mouse_abs_move_packet(int(round(pts[0][0])), int(round(pts[0][1])))
        self._dispatch_inputs(
            [start_move, self._mouse_button_packet(down_flag)],
            op="drag_bezier_down",
            detail={"x": int(x1), "y": int(y1), "button": button},
        )
        try:
            for px, py in pts[1:]:
                self._sleep_ms(step_ms)
                mv, _, _ = self._mouse_abs_move_packet(int(round(px)), int(round(py)))
                self._dispatch_inputs(
                    [mv],
                    op="drag_bezier_move",
                    detail={"x": int(round(px)), "y": int(round(py))},
                )
        finally:
            end_move, _, _ = self._mouse_abs_move_packet(int(x2), int(y2))
            self._dispatch_inputs(
                [end_move, self._mouse_button_packet(up_flag)],
                op="drag_bezier_up",
                detail={"x": int(x2), "y": int(y2), "button": button},
            )
        return {
            "ok": True,
            "x1": int(x1),
            "y1": int(y1),
            "x2": int(x2),
            "y2": int(y2),
            "steps": len(pts) - 1,
            "duration_ms": int(duration_ms),
            "button": button,
            "dry_run": self.dry_run,
        }

    def relative_move_steps(
        self,
        dx: int,
        dy: int,
        *,
        steps: int = 8,
        step_delay_ms: int = 8,
    ) -> dict[str, Any]:
        """Inject relative mouse motion ``(dx, dy)`` split across ``steps`` increments."""
        n = max(1, int(steps))
        rem_x = int(dx)
        rem_y = int(dy)
        moved_x = 0
        moved_y = 0
        for i in range(n):
            left = n - i
            sx = int(round(rem_x / float(left)))
            sy = int(round(rem_y / float(left)))
            rem_x -= sx
            rem_y -= sy
            moved_x += sx
            moved_y += sy
            pkt = INPUT(
                type=INPUT_MOUSE,
                u=INPUT_UNION(
                    mi=MOUSEINPUT(
                        dx=sx,
                        dy=sy,
                        mouseData=0,
                        dwFlags=MOUSEEVENTF_MOVE,
                        time=0,
                        dwExtraInfo=0,
                    )
                ),
            )
            self._dispatch_inputs(
                [pkt],
                op="relative_move_step",
                detail={"step": i, "dx": sx, "dy": sy},
            )
            if i + 1 < n:
                self._sleep_ms(step_delay_ms)
        return {"ok": True, "dx": moved_x, "dy": moved_y, "steps": n, "dry_run": self.dry_run}

    def key_scancode(
        self,
        vk_name_or_code: str | int,
        *,
        hold_ms: int = 60,
    ) -> dict[str, Any]:
        """Press and release a single key using hardware scancode + extended-key flags."""
        canonical, vk_code = resolve_vk_code(vk_name_or_code)
        if vk_code <= 0:
            return {"ok": False, "reason": "INVALID_VK_CODE", "key": canonical, "vk_code": vk_code}
        scancode = _map_vk_to_scancode(vk_code)
        down_pkt = self._key_packet(vk_code, scancode, key_up=False)
        up_pkt = self._key_packet(vk_code, scancode, key_up=True)
        self._dispatch_inputs(
            [down_pkt],
            op="key_down",
            detail={"key": canonical, "vk_code": vk_code, "scancode": scancode},
        )
        try:
            self._sleep_ms(max(0, int(hold_ms)))
        finally:
            self._dispatch_inputs(
                [up_pkt],
                op="key_up",
                detail={"key": canonical, "vk_code": vk_code, "scancode": scancode},
            )
        return {
            "ok": True,
            "key": canonical,
            "vk_code": vk_code,
            "scancode": scancode,
            "hold_ms": int(hold_ms),
            "dry_run": self.dry_run,
        }

    def key_chord(
        self,
        keys: Sequence[str | int],
        *,
        hold_ms: int = 60,
    ) -> dict[str, Any]:
        """Press a key chord in order and ALWAYS release pressed keys in reverse order in ``finally``."""
        resolved: list[tuple[str, int, int]] = []
        for item in keys:
            canonical, vk_code = resolve_vk_code(item)
            if vk_code <= 0:
                return {"ok": False, "reason": f"INVALID_VK_CODE:{item}", "keys": list(keys)}
            resolved.append((canonical, vk_code, _map_vk_to_scancode(vk_code)))

        if not resolved:
            return {"ok": False, "reason": "EMPTY_KEY_CHORD", "keys": []}

        pressed: list[tuple[str, int, int]] = []
        try:
            for canonical, vk_code, scancode in resolved:
                down_pkt = self._key_packet(vk_code, scancode, key_up=False)
                # Record as pressed BEFORE dispatch completes if partially applied?
                # No: append once dispatch succeeds; if dispatch raises mid-chord, all previously
                # pressed modifiers are guaranteed to be released in reverse order.
                self._dispatch_inputs(
                    [down_pkt],
                    op="key_chord_down",
                    detail={"key": canonical, "vk_code": vk_code, "scancode": scancode},
                )
                pressed.append((canonical, vk_code, scancode))
            self._sleep_ms(max(0, int(hold_ms)))
        finally:
            for canonical, vk_code, scancode in reversed(pressed):
                up_pkt = self._key_packet(vk_code, scancode, key_up=True)
                self._dispatch_inputs(
                    [up_pkt],
                    op="key_chord_up",
                    detail={"key": canonical, "vk_code": vk_code, "scancode": scancode},
                )

        return {
            "ok": True,
            "keys": [c for c, _, _ in resolved],
            "hold_ms": int(hold_ms),
            "dry_run": self.dry_run,
        }

    def type_unicode(
        self,
        text: str,
        *,
        char_delay_ms: int = 5,
    ) -> dict[str, Any]:
        """Type arbitrary Unicode text (CJK, emoji, symbols) via UTF-16 ``KEYEVENTF_UNICODE``."""
        utf16_bytes = text.encode("utf-16-le")
        code_unit_count = len(utf16_bytes) // 2
        units = struct.unpack(f"<{code_unit_count}H", utf16_bytes) if code_unit_count else ()
        for idx, unit in enumerate(units):
            down = INPUT(
                type=INPUT_KEYBOARD,
                u=INPUT_UNION(
                    ki=KEYBDINPUT(
                        wVk=0,
                        wScan=int(unit),
                        dwFlags=KEYEVENTF_UNICODE,
                        time=0,
                        dwExtraInfo=0,
                    )
                ),
            )
            up = INPUT(
                type=INPUT_KEYBOARD,
                u=INPUT_UNION(
                    ki=KEYBDINPUT(
                        wVk=0,
                        wScan=int(unit),
                        dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                        time=0,
                        dwExtraInfo=0,
                    )
                ),
            )
            self._dispatch_inputs(
                [down, up],
                op="type_unicode_unit",
                detail={"code_unit": int(unit), "index": idx},
            )
            if idx + 1 < code_unit_count:
                self._sleep_ms(char_delay_ms)
        return {
            "ok": True,
            "text_len": len(text),
            "utf16_units": code_unit_count,
            "dry_run": self.dry_run,
        }

    def scroll(
        self,
        delta: int,
        *,
        x: int | None = None,
        y: int | None = None,
    ) -> dict[str, Any]:
        """Inject vertical mouse wheel scroll (optionally moving to ``(x, y)`` first)."""
        packets: list[INPUT] = []
        if x is not None and y is not None:
            mv, _, _ = self._mouse_abs_move_packet(int(x), int(y))
            packets.append(mv)
        wheel_data = int(delta) * WHEEL_DELTA if abs(int(delta)) < 30 else int(delta)
        packets.append(self._mouse_button_packet(MOUSEEVENTF_WHEEL, mouse_data=wheel_data))
        sent = self._dispatch_inputs(
            packets,
            op="scroll",
            detail={"delta": int(delta), "wheel_data": wheel_data, "x": x, "y": y},
        )
        return {
            "ok": sent == len(packets),
            "delta": int(delta),
            "wheel_data": wheel_data,
            "x": x,
            "y": y,
            "dry_run": self.dry_run,
        }

    def post_message_click(
        self,
        hwnd: int,
        client_x: int,
        client_y: int,
        button: str = "left",
    ) -> dict[str, Any]:
        """Tier S3 background click using ``PostMessageW`` without stealing foreground focus."""
        down_msg, up_msg, wparam_down = _button_window_messages(button)
        lparam = _make_lparam(client_x, client_y)
        self.recorded_events.append(
            {
                "ts_ms": int(time.time() * 1000),
                "op": "post_message_click",
                "dry_run": self.dry_run,
                "hwnd": int(hwnd),
                "client_x": int(client_x),
                "client_y": int(client_y),
                "button": button,
                "messages": [WM_MOUSEMOVE, down_msg, up_msg],
                "lparam": lparam,
            }
        )
        if not self.dry_run and sys.platform == "win32" and hwnd:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lparam)
            user32.PostMessageW(hwnd, down_msg, wparam_down, lparam)
            user32.PostMessageW(hwnd, up_msg, 0, lparam)
        return {
            "ok": bool(hwnd > 0 or self.dry_run),
            "hwnd": int(hwnd),
            "client_x": int(client_x),
            "client_y": int(client_y),
            "button": button,
            "lparam": lparam,
            "dry_run": self.dry_run,
        }

    def send_message_click(
        self,
        hwnd: int,
        client_x: int,
        client_y: int,
        button: str = "left",
    ) -> dict[str, Any]:
        """Tier S3 synchronous background click using ``SendMessageW``."""
        down_msg, up_msg, wparam_down = _button_window_messages(button)
        lparam = _make_lparam(client_x, client_y)
        self.recorded_events.append(
            {
                "ts_ms": int(time.time() * 1000),
                "op": "send_message_click",
                "dry_run": self.dry_run,
                "hwnd": int(hwnd),
                "client_x": int(client_x),
                "client_y": int(client_y),
                "button": button,
                "messages": [WM_MOUSEMOVE, down_msg, up_msg],
                "lparam": lparam,
            }
        )
        if not self.dry_run and sys.platform == "win32" and hwnd:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SendMessageW(hwnd, WM_MOUSEMOVE, 0, lparam)
            user32.SendMessageW(hwnd, down_msg, wparam_down, lparam)
            user32.SendMessageW(hwnd, up_msg, 0, lparam)
        return {
            "ok": bool(hwnd > 0 or self.dry_run),
            "hwnd": int(hwnd),
            "client_x": int(client_x),
            "client_y": int(client_y),
            "button": button,
            "lparam": lparam,
            "dry_run": self.dry_run,
        }


__all__ = [
    "EXTENDED_VK_CODES",
    "HARDWAREINPUT",
    "INPUT",
    "INPUT_HARDWARE",
    "INPUT_KEYBOARD",
    "INPUT_MOUSE",
    "INPUT_UNION",
    "KEYBDINPUT",
    "KEYEVENTF_EXTENDEDKEY",
    "KEYEVENTF_KEYUP",
    "KEYEVENTF_SCANCODE",
    "KEYEVENTF_UNICODE",
    "MOUSEEVENTF_ABSOLUTE",
    "MOUSEEVENTF_LEFTDOWN",
    "MOUSEEVENTF_LEFTUP",
    "MOUSEEVENTF_MIDDLEDOWN",
    "MOUSEEVENTF_MIDDLEUP",
    "MOUSEEVENTF_MOVE",
    "MOUSEEVENTF_MOVE_NOCOALESCE",
    "MOUSEEVENTF_RIGHTDOWN",
    "MOUSEEVENTF_RIGHTUP",
    "MOUSEEVENTF_VIRTUALDESK",
    "MOUSEEVENTF_WHEEL",
    "MOUSEINPUT",
    "WHEEL_DELTA",
    "Win32SendInputDriver",
    "check_uipi_compatibility",
    "cubic_bezier_points",
    "is_process_elevated",
    "virtual_desktop_to_abs65535",
]
