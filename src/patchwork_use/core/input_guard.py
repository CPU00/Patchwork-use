"""Strict single-token input mutex, DryRun backend, KillSwitch, and UnattendedGuard."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
import ctypes
from dataclasses import dataclass, field
import inspect
import logging
import math
from pathlib import Path
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Literal

from .config import ExecutionMode, default_work_home
from .protocol import ActionSpec

if TYPE_CHECKING:
    from ..adapters.base import SkillAdapter

InputOwner = Literal["NONE", "MAA", "LIVE", "HUMAN"]

VK_NAME_TO_CODE: dict[str, int] = {
    "BACKSPACE": 0x08,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "SHIFT": 0x10,
    "CTRL": 0x11,
    "CONTROL": 0x11,
    "ALT": 0x12,
    "MENU": 0x12,
    "PAUSE": 0x13,
    "CAPSLOCK": 0x14,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "SPACE": 0x20,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "END": 0x23,
    "HOME": 0x24,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "DEL": 0x2E,
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
}


def resolve_vk_code(vk_name: str | int) -> tuple[str, int]:
    """Map a key name or integer into ``(canonical_name, win32_vk_code)``."""
    if isinstance(vk_name, int):
        return (f"VK_{vk_name}", vk_name)
    cleaned = str(vk_name).strip().upper()
    if not cleaned:
        return ("ESC", 0x1B)
    if cleaned in VK_NAME_TO_CODE:
        return (cleaned, VK_NAME_TO_CODE[cleaned])
    if len(cleaned) == 1 and ("A" <= cleaned <= "Z" or "0" <= cleaned <= "9"):
        return (cleaned, ord(cleaned))
    if cleaned.startswith("0X"):
        try:
            code = int(cleaned, 16)
            return (cleaned, code)
        except ValueError:
            pass
    if cleaned.isdigit():
        return (f"VK_{cleaned}", int(cleaned))
    return (cleaned, 0)


class InputPermissionError(PermissionError):
    """Raised when a caller attempts to emit input without holding the input token."""


@dataclass(slots=True)
class InputMutex:
    """Thread-safe mutex enforcing at most one actor controls foreground input at any time."""

    owner: InputOwner = "NONE"
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    def acquire(self, requester: InputOwner) -> None:
        with self._lock:
            if self.owner == "HUMAN" and requester != "HUMAN":
                raise InputPermissionError("Control is locked by HUMAN kill-switch; explicit resume required.")
            if self.owner not in ("NONE", requester):
                raise InputPermissionError(
                    f"Input mutex currently owned by {self.owner}; cannot grant to {requester}."
                )
            self.owner = requester

    def release(self, holder: InputOwner) -> None:
        with self._lock:
            if self.owner == holder:
                self.owner = "NONE"

    def force_human_takeover(self) -> None:
        with self._lock:
            self.owner = "HUMAN"

    def resume_from_human(self) -> None:
        with self._lock:
            if self.owner == "HUMAN":
                self.owner = "NONE"

    def require(self, expected: InputOwner) -> None:
        with self._lock:
            if self.owner != expected:
                raise InputPermissionError(
                    f"INPUT_LOCKED_BY_MODE: expected owner={expected}, actual owner={self.owner}"
                )


@dataclass(slots=True)
class InputEventRecord:
    timestamp_ms: int
    kind: str
    payload: dict[str, Any]


class InputBackend(ABC):
    """Abstract foreground input backend."""

    @abstractmethod
    def click_norm(
        self,
        x_norm: int,
        y_norm: int,
        *,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def key_action(self, vk_name: str, *, hold_ms: int = 80) -> dict[str, Any]: ...

    @abstractmethod
    def drag_norm(
        self,
        x1_norm: int,
        y1_norm: int,
        x2_norm: int,
        y2_norm: int,
        *,
        duration_ms: int = 250,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def scroll(self, delta: int) -> dict[str, Any]: ...

    def relative_move(self, dx: int, dy: int) -> dict[str, Any]:
        return {"ok": False, "reason": "RELATIVE_MOVE_NOT_SUPPORTED", "dx": dx, "dy": dy}


class DryRunInputBackend(InputBackend):
    """Default safe backend: validates coordinates and records actions without OS injection."""

    def __init__(self, width: int = 1280, height: int = 720) -> None:
        self.width = width
        self.height = height
        self.records: list[InputEventRecord] = []

    def _to_px(self, x_norm: int, y_norm: int) -> tuple[int, int]:
        xn = max(0, min(1000, int(x_norm)))
        yn = max(0, min(1000, int(y_norm)))
        return int(self.width * xn / 1000), int(self.height * yn / 1000)

    def _rec(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        rec = InputEventRecord(timestamp_ms=int(time.time() * 1000), kind=kind, payload=payload)
        self.records.append(rec)
        return {"ok": True, "dry_run": True, "kind": kind, **payload}

    def click_norm(
        self,
        x_norm: int,
        y_norm: int,
        *,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        x_px, y_px = self._to_px(x_norm, y_norm)
        return self._rec(
            "click_norm",
            {
                "x_norm": x_norm,
                "y_norm": y_norm,
                "x_px": x_px,
                "y_px": y_px,
                "button": button,
                "clicks": clicks,
            },
        )

    def key_action(self, vk_name: str, *, hold_ms: int = 80) -> dict[str, Any]:
        return self._rec(
            "key_action",
            {"vk_name": vk_name.upper(), "hold_ms": max(10, min(3000, int(hold_ms)))},
        )

    def drag_norm(
        self,
        x1_norm: int,
        y1_norm: int,
        x2_norm: int,
        y2_norm: int,
        *,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        x1, y1 = self._to_px(x1_norm, y1_norm)
        x2, y2 = self._to_px(x2_norm, y2_norm)
        return self._rec(
            "drag_norm",
            {"x1_px": x1, "y1_px": y1, "x2_px": x2, "y2_px": y2, "duration_ms": duration_ms},
        )

    def scroll(self, delta: int) -> dict[str, Any]:
        return self._rec("scroll", {"delta": int(delta)})

    def relative_move(self, dx: int, dy: int) -> dict[str, Any]:
        return self._rec("relative_move", {"dx": int(dx), "dy": int(dy)})


class AdapterInputBackend(InputBackend):
    """Live input backend forwarding normalized actions into ``SkillAdapter.send_input()``."""

    def __init__(
        self,
        adapter: SkillAdapter,
        *,
        frame_size_provider: Callable[[], tuple[int, int] | None] | None = None,
        default_width: int = 1600,
        default_height: int = 900,
    ) -> None:
        self.adapter = adapter
        self.frame_size_provider = frame_size_provider
        self.default_width = max(1, int(default_width))
        self.default_height = max(1, int(default_height))
        self.records: list[InputEventRecord] = []

    def _resolve_size(self) -> tuple[int, int]:
        if self.frame_size_provider is not None:
            try:
                sz = self.frame_size_provider()
                if sz is not None and sz[0] > 0 and sz[1] > 0:
                    return (int(sz[0]), int(sz[1]))
            except Exception:  # noqa: BLE001
                pass
        return (self.default_width, self.default_height)

    def _to_px(self, x_norm: int, y_norm: int) -> tuple[int, int, int, int]:
        w, h = self._resolve_size()
        xn = max(0, min(1000, int(x_norm)))
        yn = max(0, min(1000, int(y_norm)))
        x_px = int(round(w * xn / 1000.0))
        y_px = int(round(h * yn / 1000.0))
        return x_px, y_px, w, h

    def _dispatch(self, spec: ActionSpec, extra: dict[str, Any]) -> dict[str, Any]:
        res = self.adapter.send_input(spec)
        payload = {
            "ok": bool(res.ok),
            "dry_run": bool(res.dry_run),
            "kind": spec.kind,
            "adapter": self.adapter.name,
            **extra,
            "adapter_detail": dict(res.detail),
        }
        self.records.append(
            InputEventRecord(
                timestamp_ms=int(time.time() * 1000),
                kind=spec.kind,
                payload=payload,
            )
        )
        return payload

    def click_norm(
        self,
        x_norm: int,
        y_norm: int,
        *,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        xn = max(0, min(1000, int(x_norm)))
        yn = max(0, min(1000, int(y_norm)))
        x_px, y_px, w, h = self._to_px(xn, yn)
        params = {
            "x": x_px,
            "y": y_px,
            "x_px": x_px,
            "y_px": y_px,
            "x_norm": xn,
            "y_norm": yn,
            "width": w,
            "height": h,
            "button": str(button),
            "clicks": max(1, int(clicks)),
        }
        return self._dispatch(ActionSpec(kind="click", params=params), params)

    def key_action(self, vk_name: str, *, hold_ms: int = 80) -> dict[str, Any]:
        canonical, vk_code = resolve_vk_code(vk_name)
        clamped_hold = max(10, min(3000, int(hold_ms)))
        params = {
            "vk_name": canonical,
            "vk_code": vk_code,
            "keycode": vk_code,
            "key": canonical,
            "hold_ms": clamped_hold,
        }
        return self._dispatch(ActionSpec(kind="key", params=params), params)

    def drag_norm(
        self,
        x1_norm: int,
        y1_norm: int,
        x2_norm: int,
        y2_norm: int,
        *,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        x1n = max(0, min(1000, int(x1_norm)))
        y1n = max(0, min(1000, int(y1_norm)))
        x2n = max(0, min(1000, int(x2_norm)))
        y2n = max(0, min(1000, int(y2_norm)))
        x1_px, y1_px, w, h = self._to_px(x1n, y1n)
        x2_px, y2_px, _, _ = self._to_px(x2n, y2n)
        clamped_dur = max(20, min(5000, int(duration_ms)))
        params = {
            "x1": x1_px,
            "y1": y1_px,
            "x2": x2_px,
            "y2": y2_px,
            "x1_px": x1_px,
            "y1_px": y1_px,
            "x2_px": x2_px,
            "y2_px": y2_px,
            "x1_norm": x1n,
            "y1_norm": y1n,
            "x2_norm": x2n,
            "y2_norm": y2n,
            "width": w,
            "height": h,
            "duration_ms": clamped_dur,
        }
        return self._dispatch(ActionSpec(kind="drag", params=params), params)

    def scroll(self, delta: int) -> dict[str, Any]:
        params = {"delta": int(delta)}
        return self._dispatch(ActionSpec(kind="scroll", params=params), params)

    def relative_move(self, dx: int, dy: int) -> dict[str, Any]:
        params = {"dx": int(dx), "dy": int(dy)}
        return self._dispatch(ActionSpec(kind="relative_move", params=params), params)


@dataclass(slots=True)
class KillSwitchMonitor:
    """Physical human-override detector (Esc x2 within 600ms or mouse delta > 80px)."""

    double_esc_window_ms: int = 600
    mouse_override_px: float = 80.0
    triggered: bool = False
    trigger_reason: str = ""
    _last_esc_ms: int | None = field(default=None, init=False)
    _last_synthetic_pos: tuple[float, float] | None = field(default=None, init=False)

    def note_synthetic_cursor(self, x_px: float, y_px: float) -> None:
        self._last_synthetic_pos = (x_px, y_px)

    def on_key_esc(self, now_ms: int | None = None) -> bool:
        ts = int(time.time() * 1000) if now_ms is None else now_ms
        if self._last_esc_ms is not None and (ts - self._last_esc_ms) <= self.double_esc_window_ms:
            self.triggered = True
            self.trigger_reason = "DOUBLE_ESC"
            return True
        self._last_esc_ms = ts
        return False

    def on_physical_mouse(self, x_px: float, y_px: float) -> bool:
        if self._last_synthetic_pos is None:
            self._last_synthetic_pos = (x_px, y_px)
            return False
        dist = math.hypot(x_px - self._last_synthetic_pos[0], y_px - self._last_synthetic_pos[1])
        if dist > self.mouse_override_px:
            self.triggered = True
            self.trigger_reason = f"PHYSICAL_MOUSE_DELTA({dist:.1f}px)"
            return True
        return False

    def reset(self) -> None:
        self.triggered = False
        self.trigger_reason = ""
        self._last_esc_ms = None


@dataclass(slots=True)
class UnattendedGuard:
    """Execution-mode-aware safety guard for unattended VDD vs human-present runs.

    - In ``unattended_vdd`` mode: physical mouse deltas are ignored (no false triggers from
      virtual-display cursor resets or remote desktop reconnects); enforces ``STOP`` sentinel
      file, ``Esc x2``, and budget/step/stagnation/crash watchdogs.
    - In ``human_present`` mode: additionally enforces physical mouse delta override.
    """

    execution_mode: ExecutionMode = "unattended_vdd"
    stop_sentinel_path: Path = field(default_factory=lambda: default_work_home() / "STOP")
    kill_switch: KillSwitchMonitor = field(default_factory=KillSwitchMonitor)
    max_consecutive_crashes: int = 3
    _consecutive_crashes: int = field(default=0, init=False)

    @property
    def triggered(self) -> bool:
        if self.check_stop_sentinel():
            return True
        return self.kill_switch.triggered

    @property
    def trigger_reason(self) -> str:
        if self.stop_sentinel_path.exists():
            return f"STOP_SENTINEL({self.stop_sentinel_path.name})"
        return self.kill_switch.trigger_reason

    def check_stop_sentinel(self) -> bool:
        if self.stop_sentinel_path.exists():
            self.kill_switch.triggered = True
            self.kill_switch.trigger_reason = f"STOP_SENTINEL({self.stop_sentinel_path.name})"
            return True
        return False

    def on_key_esc(self, now_ms: int | None = None) -> bool:
        return self.kill_switch.on_key_esc(now_ms=now_ms)

    def on_physical_mouse(self, x_px: float, y_px: float) -> bool:
        if self.execution_mode == "unattended_vdd":
            return False
        return self.kill_switch.on_physical_mouse(x_px, y_px)

    def note_synthetic_cursor(self, x_px: float, y_px: float) -> None:
        self.kill_switch.note_synthetic_cursor(x_px, y_px)

    def note_process_health(self, *, alive: bool) -> str | None:
        if alive:
            self._consecutive_crashes = 0
            return None
        self._consecutive_crashes += 1
        if self._consecutive_crashes >= self.max_consecutive_crashes:
            reason = f"CRASH_WATCHDOG({self._consecutive_crashes}x)"
            self.kill_switch.triggered = True
            self.kill_switch.trigger_reason = reason
            return reason
        return None

    def check_watchdogs(
        self,
        *,
        live_steps: int,
        max_live_steps: int,
        session_usd: float,
        max_session_usd: float,
        process_alive: bool = True,
    ) -> tuple[bool, str]:
        if self.check_stop_sentinel():
            return False, self.trigger_reason
        if self.kill_switch.triggered:
            return False, self.kill_switch.trigger_reason or "KILL_SWITCH"
        crash_reason = self.note_process_health(alive=process_alive)
        if crash_reason:
            return False, crash_reason
        if session_usd >= max_session_usd:
            return False, f"BUDGET_CAP(${session_usd:.4f}>=${max_session_usd:.2f})"
        if live_steps >= max_live_steps:
            return False, f"MAX_STEPS({live_steps}>={max_live_steps})"
        return True, "OK"

    def reset(self) -> None:
        self._consecutive_crashes = 0
        self.kill_switch.reset()


_LOGGER = logging.getLogger(__name__)
VK_ESCAPE: int = 0x1B


class _Win32Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _default_win32_esc_down() -> bool:
    if sys.platform != "win32":
        return False
    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll is not None else None
    if user32 is None:
        return False
    try:
        return bool(int(user32.GetAsyncKeyState(VK_ESCAPE)) & 0x8000)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _default_win32_cursor_pos() -> tuple[float, float] | None:
    if sys.platform != "win32":
        return None
    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll is not None else None
    if user32 is None:
        return None
    pt = _Win32Point()
    try:
        if user32.GetCursorPos(ctypes.byref(pt)):
            return (float(pt.x), float(pt.y))
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    return None


def _invoke_trigger_callback(cb: Callable[..., Any], reason: str) -> None:
    try:
        sig = inspect.signature(cb)
        params = list(sig.parameters.values())
        accepts_arg = any(
            p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            for p in params
        )
    except (TypeError, ValueError):
        accepts_arg = True
    try:
        if accepts_arg:
            cb(reason)
        else:
            cb()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("KillSwitchPoller callback failed")


class KillSwitchPoller:
    """Background daemon thread polling OS Esc x2, cursor overrides, and STOP sentinel.

    On ``win32``, polls ``GetAsyncKeyState(0x1B)`` with rising-edge detection and
    ``GetCursorPos`` at ``poll_interval_s`` (default ``0.03`` s), feeding
    :class:`KillSwitchMonitor` and :class:`UnattendedGuard`. On non-Windows or
    headless environments, acts as a clean no-op key/mouse reader while still
    monitoring ``UnattendedGuard.check_stop_sentinel()``.
    """

    def __init__(
        self,
        *,
        guard: UnattendedGuard | None = None,
        kill_switch: KillSwitchMonitor | None = None,
        execution_mode: ExecutionMode | None = None,
        on_trigger: Callable[..., Any] | Sequence[Callable[..., Any]] | None = None,
        poll_interval_s: float = 0.03,
        esc_reader: Callable[[], bool] | None = None,
        cursor_reader: Callable[[], tuple[float, float] | None] | None = None,
    ) -> None:
        if guard is not None:
            self.guard = guard
        elif kill_switch is not None:
            self.guard = UnattendedGuard(
                execution_mode=execution_mode if execution_mode is not None else "unattended_vdd",
                kill_switch=kill_switch,
            )
        else:
            self.guard = UnattendedGuard(
                execution_mode=execution_mode if execution_mode is not None else "unattended_vdd",
            )
        if execution_mode is not None:
            self.guard.execution_mode = execution_mode
        self.kill_switch: KillSwitchMonitor = self.guard.kill_switch
        self.poll_interval_s: float = max(0.005, float(poll_interval_s))
        self._esc_reader: Callable[[], bool] = (
            esc_reader if esc_reader is not None else _default_win32_esc_down
        )
        self._cursor_reader: Callable[[], tuple[float, float] | None] = (
            cursor_reader if cursor_reader is not None else _default_win32_cursor_pos
        )
        self._callbacks: list[Callable[..., Any]] = []
        if on_trigger is not None:
            if callable(on_trigger):
                self._callbacks.append(on_trigger)
            else:
                self._callbacks.extend(cb for cb in on_trigger if callable(cb))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._prev_esc_down: bool = False
        self._fired: bool = False

    def add_callback(self, callback: Callable[..., Any]) -> None:
        """Register an ``on_trigger`` callback invoked immediately upon kill-switch trip."""
        if not callable(callback):
            return
        with self._lock:
            self._callbacks.append(callback)

    @property
    def is_running(self) -> bool:
        """Return ``True`` while the background poller thread is alive."""
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def reset(self) -> None:
        """Reset trigger latch, Esc edge state, and underlying guard state."""
        with self._lock:
            self._fired = False
            self._prev_esc_down = False
            self.guard.reset()

    def poll_once(self) -> bool:
        """Execute a single synchronous poll tick; returns ``True`` if triggered."""
        self.guard.check_stop_sentinel()

        try:
            esc_down = bool(self._esc_reader())
        except Exception:  # noqa: BLE001
            esc_down = False
        if esc_down and not self._prev_esc_down:
            self.guard.on_key_esc()
        self._prev_esc_down = esc_down

        if self.guard.execution_mode == "human_present":
            try:
                pos = self._cursor_reader()
            except Exception:  # noqa: BLE001
                pos = None
            if pos is not None and len(pos) >= 2:
                self.guard.on_physical_mouse(float(pos[0]), float(pos[1]))

        callbacks_to_run: list[Callable[..., Any]] = []
        reason = ""
        with self._lock:
            triggered = self.guard.triggered
            if triggered and not self._fired:
                self._fired = True
                reason = self.guard.trigger_reason or "KILL_SWITCH"
                callbacks_to_run = list(self._callbacks)

        for cb in callbacks_to_run:
            _invoke_trigger_callback(cb, reason)
        return self.guard.triggered

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self.poll_once()
            if self._stop_event.wait(self.poll_interval_s):
                break

    def start(self) -> None:
        """Start the background daemon polling thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._run_loop,
                name="patchwork-kill-switch-poller",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self, timeout_s: float = 1.0) -> None:
        """Signal the background polling thread to exit and wait up to ``timeout_s``."""
        with self._lock:
            thread = self._thread
            self._stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout_s)))
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def __enter__(self) -> KillSwitchPoller:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()


__all__ = [
    "AdapterInputBackend",
    "DryRunInputBackend",
    "InputBackend",
    "InputEventRecord",
    "InputMutex",
    "InputOwner",
    "InputPermissionError",
    "KillSwitchMonitor",
    "KillSwitchPoller",
    "UnattendedGuard",
    "VK_NAME_TO_CODE",
    "resolve_vk_code",
]
