"""Timestamped frame capture primitives, thread-safe ring buffer, and OS-safe capture sources."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import importlib
import sys
import threading
import time
from typing import Any, Protocol, runtime_checkable

from PIL import Image


@dataclass(slots=True)
class TimestampedFrame:
    """Single captured RGB frame with monotonic/wall nanosecond timestamp and metadata."""

    frame_id: int
    timestamp_ns: int
    width: int
    height: int
    image: Image.Image
    source: str = "capture"
    metadata: dict[str, Any] = field(default_factory=dict)


class FrameRingBuffer:
    """Thread-safe fixed-capacity ring buffer of :class:`TimestampedFrame` instances."""

    def __init__(self, capacity: int = 30) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be >= 1")
        self._capacity: int = int(capacity)
        self._buf: deque[TimestampedFrame] = deque(maxlen=self._capacity)
        self._lock = threading.Lock()
        self._total_pushed: int = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    def __len__(self) -> int:
        with self._lock:
            return len(self._buf)

    def push(self, frame: TimestampedFrame) -> TimestampedFrame:
        with self._lock:
            self._buf.append(frame)
            self._total_pushed += 1
        return frame

    def latest(self) -> TimestampedFrame | None:
        with self._lock:
            return self._buf[-1] if self._buf else None

    def recent(self, n: int = 5) -> list[TimestampedFrame]:
        count = max(0, int(n))
        if count == 0:
            return []
        with self._lock:
            if not self._buf:
                return []
            items = list(self._buf)
            return items[-count:]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            buffered = len(self._buf)
            latest_id = self._buf[-1].frame_id if self._buf else None
            fps_est = 0.0
            if buffered >= 2:
                dt_ns = self._buf[-1].timestamp_ns - self._buf[0].timestamp_ns
                if dt_ns > 0:
                    fps_est = round(((buffered - 1) * 1e9) / float(dt_ns), 2)
            return {
                "capacity": self._capacity,
                "buffered": buffered,
                "total_pushed": self._total_pushed,
                "latest_frame_id": latest_id,
                "fps_estimate": fps_est,
            }

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()


@runtime_checkable
class FrameSourceProtocol(Protocol):
    """Structural contract for frame capture providers."""

    def grab(self) -> TimestampedFrame | None: ...

    def resolution(self) -> tuple[int, int]: ...

    def close(self) -> None: ...


class SyntheticFrameSource:
    """Deterministic PIL frame source for offline tests and simulations."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        frames: Sequence[Image.Image] | Callable[[int], Image.Image] | None = None,
        *,
        source: str = "synthetic",
    ) -> None:
        self._width: int = max(1, int(width))
        self._height: int = max(1, int(height))
        self._frames_seq: list[Image.Image] | None = None
        self._frame_gen: Callable[[int], Image.Image] | None = None
        if callable(frames):
            self._frame_gen = frames
        elif frames is not None:
            self._frames_seq = [img.convert("RGB") for img in frames]
        self._source: str = source
        self._seq: int = 0
        self._closed: bool = False

    def grab(self) -> TimestampedFrame | None:
        if self._closed:
            return None
        idx = self._seq
        self._seq += 1
        if self._frame_gen is not None:
            img = self._frame_gen(idx).convert("RGB")
        elif self._frames_seq:
            img = self._frames_seq[idx % len(self._frames_seq)].copy()
        else:
            r = (24 + (idx * 17) % 180) & 0xFF
            g = (32 + (idx * 29) % 180) & 0xFF
            b = (44 + (idx * 43) % 180) & 0xFF
            img = Image.new("RGB", (self._width, self._height), color=(r, g, b))
        return TimestampedFrame(
            frame_id=self._seq,
            timestamp_ns=time.time_ns(),
            width=img.width,
            height=img.height,
            image=img,
            source=self._source,
            metadata={"frame_index": idx},
        )

    def resolution(self) -> tuple[int, int]:
        return (self._width, self._height)

    def close(self) -> None:
        self._closed = True


class Win32WindowCaptureSource:
    """Lazy Win32 PrintWindow / mss capture source that safely no-ops on non-Windows or missing HWND."""

    def __init__(
        self,
        window_title: str = "",
        process_name: str = "",
        hwnd: int = 0,
        target_size: tuple[int, int] = (1920, 1080),
    ) -> None:
        self.window_title: str = window_title
        self.process_name: str = process_name
        self._hwnd: int = int(hwnd)
        self._target_size: tuple[int, int] = (max(1, int(target_size[0])), max(1, int(target_size[1])))
        self._seq: int = 0
        self._closed: bool = False
        self._mss_inst: Any = None

    def _resolve_hwnd(self) -> int:
        if self._hwnd > 0:
            return self._hwnd
        if sys.platform != "win32" or not self.window_title:
            return 0
        try:
            import ctypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            found = int(user32.FindWindowW(None, self.window_title))
            if found > 0:
                self._hwnd = found
            return found
        except Exception:  # noqa: BLE001
            return 0

    def _get_window_rect(self, hwnd: int) -> tuple[int, int, int, int] | None:
        if sys.platform != "win32" or hwnd <= 0:
            return None
        try:
            import ctypes

            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            rect = _RECT()
            if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
                return None
            width = int(rect.right - rect.left)
            height = int(rect.bottom - rect.top)
            if width <= 0 or height <= 0:
                return None
            return (int(rect.left), int(rect.top), width, height)
        except Exception:  # noqa: BLE001
            return None

    def _capture_via_mss(self, rect: tuple[int, int, int, int]) -> Image.Image | None:
        try:
            if self._mss_inst is None:
                mss_mod = importlib.import_module("mss")
                self._mss_inst = mss_mod.mss()
            left, top, width, height = rect
            raw = self._mss_inst.grab({"left": left, "top": top, "width": width, "height": height})
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        except Exception:  # noqa: BLE001
            return None

    def grab(self) -> TimestampedFrame | None:
        if self._closed or sys.platform != "win32":
            return None
        hwnd = self._resolve_hwnd()
        if hwnd <= 0:
            return None
        rect = self._get_window_rect(hwnd)
        if rect is None:
            return None
        img = self._capture_via_mss(rect)
        if img is None:
            return None
        self._seq += 1
        return TimestampedFrame(
            frame_id=self._seq,
            timestamp_ns=time.time_ns(),
            width=img.width,
            height=img.height,
            image=img,
            source="win32_window",
            metadata={
                "hwnd": hwnd,
                "window_title": self.window_title,
                "process_name": self.process_name,
                "rect": list(rect),
            },
        )

    def resolution(self) -> tuple[int, int]:
        hwnd = self._resolve_hwnd()
        rect = self._get_window_rect(hwnd) if hwnd > 0 else None
        if rect is not None:
            return (rect[2], rect[3])
        return self._target_size

    def close(self) -> None:
        self._closed = True
        if self._mss_inst is not None:
            try:
                self._mss_inst.close()
            except Exception:  # noqa: BLE001
                pass
            self._mss_inst = None


__all__ = [
    "FrameRingBuffer",
    "FrameSourceProtocol",
    "SyntheticFrameSource",
    "TimestampedFrame",
    "Win32WindowCaptureSource",
]
