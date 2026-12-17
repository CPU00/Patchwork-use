"""Typed multi-space coordinate transforms, DWM window bounds, letterboxing, and localized ROI MAD.

Coordinate spaces:
1. ``VirtualDesktopPx``: physical pixels across the full Win32 virtual desktop (supports negative origins).
2. ``MonitorLocalPx``: monitor-local logical pixels paired with ``monitor_id`` and ``dpi_scale``.
3. ``WindowClientPx``: physical pixels relative to a window's client-area top-left ``(0, 0)``.
4. ``ContentViewportPx``: physical pixels relative to the active content viewport (letterbox-stripped).
5. ``Normalized1000``: ``0..1000`` normalized ``(x_norm, y_norm)`` with single-point ``from_yx`` converter.
6. ``RelativeAnchor``: relative offset ``(dx_pct, dy_pct)`` inside a reference bounding box.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import sys

import numpy as np
from PIL import Image

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
DWMWA_EXTENDED_FRAME_BOUNDS = 9


def _clamp_1000(val: float | int) -> int:
    return max(0, min(1000, int(round(float(val)))))


@dataclass(frozen=True, slots=True)
class VirtualDesktopPx:
    """Physical pixel coordinates in the Win32 virtual desktop (may be negative on secondary monitors)."""

    x: int
    y: int


@dataclass(frozen=True, slots=True)
class MonitorLocalPx:
    """Monitor-local logical pixel coordinates with DPI scale factor."""

    monitor_id: int
    x: int
    y: int
    dpi_scale: float = 1.0


@dataclass(frozen=True, slots=True)
class WindowClientPx:
    """Physical pixel coordinates relative to a window's client-area origin."""

    hwnd: int
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class ContentViewportPx:
    """Physical pixel coordinates relative to the active (letterbox-stripped) content viewport."""

    x: int
    y: int
    content_rect: tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class Normalized1000:
    """Normalized ``0..1000`` coordinates in ``(x_norm, y_norm)`` order."""

    x_norm: int
    y_norm: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "x_norm", _clamp_1000(self.x_norm))
        object.__setattr__(self, "y_norm", _clamp_1000(self.y_norm))

    @classmethod
    def from_yx(cls, y_norm: float | int, x_norm: float | int) -> Normalized1000:
        """Single-point ``[y, x] -> (x, y)`` converter with ``0..1000`` clamping."""
        return cls(x_norm=_clamp_1000(x_norm), y_norm=_clamp_1000(y_norm))

    @classmethod
    def from_xy(cls, x_norm: float | int, y_norm: float | int) -> Normalized1000:
        """Construct from ``(x, y)`` with ``0..1000`` clamping."""
        return cls(x_norm=_clamp_1000(x_norm), y_norm=_clamp_1000(y_norm))


@dataclass(frozen=True, slots=True)
class RelativeAnchor:
    """Relative point ``(dx_pct, dy_pct)`` inside ``anchor_box = (x1, y1, x2, y2)``."""

    anchor_box: tuple[int, int, int, int]
    dx_pct: float = 0.5
    dy_pct: float = 0.5


@dataclass(frozen=True, slots=True)
class VirtualDesktopBounds:
    """Bounding rectangle of the virtual desktop in physical screen pixels."""

    left: int
    top: int
    width: int
    height: int


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def query_virtual_desktop_bounds() -> VirtualDesktopBounds:
    """Query Win32 virtual desktop bounds via ``GetSystemMetrics`` with a safe 1080p fallback."""
    if sys.platform != "win32":
        return VirtualDesktopBounds(0, 0, 1920, 1080)
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if width > 0 and height > 0:
            return VirtualDesktopBounds(left=left, top=top, width=width, height=height)
    except Exception:  # noqa: BLE001
        pass
    return VirtualDesktopBounds(0, 0, 1920, 1080)


def get_window_extended_bounds(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return ``(left, top, width, height)`` via ``DwmGetWindowAttribute`` with client-rect fallback."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        rect = _RECT()
        hr = int(
            dwmapi.DwmGetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(DWMWA_EXTENDED_FRAME_BOUNDS),
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
        )
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if hr == 0 and width > 0 and height > 0:
            return (int(rect.left), int(rect.top), width, height)
    except Exception:  # noqa: BLE001
        pass

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        crect = _RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(crect)) or crect.right <= 0 or crect.bottom <= 0:
            return None
        pt = _POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        return (int(pt.x), int(pt.y), int(crect.right), int(crect.bottom))
    except Exception:  # noqa: BLE001
        return None


def detect_content_viewport(
    image: Image.Image,
    black_threshold: int = 12,
) -> tuple[int, int, int, int]:
    """Strip solid black letterbox/pillarbox bars and return ``(left, top, width, height)``."""
    rgb = image.convert("RGB")
    w, h = rgb.size
    if w <= 0 or h <= 0:
        return (0, 0, max(0, w), max(0, h))

    arr = np.asarray(rgb, dtype=np.uint8)
    mask = np.max(arr, axis=2) > int(black_threshold)
    row_has_content = np.any(mask, axis=1)
    col_has_content = np.any(mask, axis=0)

    if not np.any(row_has_content) or not np.any(col_has_content):
        return (0, 0, w, h)

    rows = np.flatnonzero(row_has_content)
    cols = np.flatnonzero(col_has_content)
    top = int(rows[0])
    bottom = int(rows[-1]) + 1
    left = int(cols[0])
    right = int(cols[-1]) + 1
    return (left, top, max(1, right - left), max(1, bottom - top))


@dataclass(slots=True)
class CoordTransform:
    """Pure coordinate converter across all 6 coordinate spaces."""

    virtual_bounds: VirtualDesktopBounds = field(
        default_factory=lambda: VirtualDesktopBounds(0, 0, 1920, 1080)
    )
    monitor_id: int = 0
    monitor_origin: tuple[int, int] = (0, 0)
    dpi_scale: float = 1.0
    window_hwnd: int = 0
    window_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    content_rect: tuple[int, int, int, int] | None = None

    def effective_content_rect(self) -> tuple[int, int, int, int]:
        """Return ``(left, top, width, height)`` of content viewport inside the window client area."""
        if self.content_rect is not None:
            cl, ct, cw, ch = self.content_rect
            return (int(cl), int(ct), max(1, int(cw)), max(1, int(ch)))
        _, _, ww, wh = self.window_rect
        return (0, 0, max(1, int(ww)), max(1, int(wh)))

    def norm_to_content(self, pt: Normalized1000) -> ContentViewportPx:
        """Convert ``Normalized1000`` into ``ContentViewportPx``."""
        crect = self.effective_content_rect()
        _, _, cw, ch = crect
        cx = int(round((pt.x_norm / 1000.0) * cw))
        cy = int(round((pt.y_norm / 1000.0) * ch))
        return ContentViewportPx(x=cx, y=cy, content_rect=crect)

    def content_to_norm(self, pt: ContentViewportPx) -> Normalized1000:
        """Convert ``ContentViewportPx`` into ``Normalized1000``."""
        _, _, cw, ch = pt.content_rect
        xn = (pt.x / max(1, cw)) * 1000.0
        yn = (pt.y / max(1, ch)) * 1000.0
        return Normalized1000.from_xy(xn, yn)

    def content_to_window(self, pt: ContentViewportPx) -> WindowClientPx:
        """Convert ``ContentViewportPx`` into ``WindowClientPx``."""
        cl, ct, _, _ = pt.content_rect
        _, _, ww, wh = self.window_rect
        return WindowClientPx(
            hwnd=self.window_hwnd,
            x=int(cl + pt.x),
            y=int(ct + pt.y),
            width=max(1, int(ww)),
            height=max(1, int(wh)),
        )

    def window_to_content(self, pt: WindowClientPx) -> ContentViewportPx:
        """Convert ``WindowClientPx`` into ``ContentViewportPx``."""
        crect = self.effective_content_rect()
        cl, ct, _, _ = crect
        return ContentViewportPx(x=int(pt.x - cl), y=int(pt.y - ct), content_rect=crect)

    def window_to_virtual(self, pt: WindowClientPx) -> VirtualDesktopPx:
        """Convert ``WindowClientPx`` into ``VirtualDesktopPx``."""
        wl, wt, _, _ = self.window_rect
        return VirtualDesktopPx(x=int(wl + pt.x), y=int(wt + pt.y))

    def virtual_to_window(self, pt: VirtualDesktopPx) -> WindowClientPx:
        """Convert ``VirtualDesktopPx`` into ``WindowClientPx``."""
        wl, wt, ww, wh = self.window_rect
        return WindowClientPx(
            hwnd=self.window_hwnd,
            x=int(pt.x - wl),
            y=int(pt.y - wt),
            width=max(1, int(ww)),
            height=max(1, int(wh)),
        )

    def virtual_to_monitor(self, pt: VirtualDesktopPx) -> MonitorLocalPx:
        """Convert ``VirtualDesktopPx`` into DPI-scaled ``MonitorLocalPx``."""
        ox, oy = self.monitor_origin
        scale = self.dpi_scale if self.dpi_scale > 0 else 1.0
        lx = int(round((pt.x - ox) / scale))
        ly = int(round((pt.y - oy) / scale))
        return MonitorLocalPx(monitor_id=self.monitor_id, x=lx, y=ly, dpi_scale=scale)

    def monitor_to_virtual(self, pt: MonitorLocalPx) -> VirtualDesktopPx:
        """Convert DPI-scaled ``MonitorLocalPx`` into ``VirtualDesktopPx``."""
        ox, oy = self.monitor_origin
        scale = pt.dpi_scale if pt.dpi_scale > 0 else (self.dpi_scale if self.dpi_scale > 0 else 1.0)
        vx = int(round(ox + pt.x * scale))
        vy = int(round(oy + pt.y * scale))
        return VirtualDesktopPx(x=vx, y=vy)

    def anchor_to_window(self, anchor: RelativeAnchor) -> WindowClientPx:
        """Resolve a ``RelativeAnchor`` (in window client coordinates) into ``WindowClientPx``."""
        x1, y1, x2, y2 = anchor.anchor_box
        _, _, ww, wh = self.window_rect
        px = int(round(x1 + (x2 - x1) * anchor.dx_pct))
        py = int(round(y1 + (y2 - y1) * anchor.dy_pct))
        return WindowClientPx(
            hwnd=self.window_hwnd,
            x=px,
            y=py,
            width=max(1, int(ww)),
            height=max(1, int(wh)),
        )

    def anchor_to_norm(self, anchor: RelativeAnchor) -> Normalized1000:
        """Resolve a ``RelativeAnchor`` -> ``WindowClientPx`` -> ``Normalized1000``."""
        wpt = self.anchor_to_window(anchor)
        return self.window_to_norm(wpt)

    def anchor_to_virtual(self, anchor: RelativeAnchor) -> VirtualDesktopPx:
        """Resolve a ``RelativeAnchor`` -> ``WindowClientPx`` -> ``VirtualDesktopPx``."""
        return self.window_to_virtual(self.anchor_to_window(anchor))

    def norm_to_window(self, pt: Normalized1000) -> WindowClientPx:
        """Convert ``Normalized1000`` -> ``ContentViewportPx`` -> ``WindowClientPx``."""
        return self.content_to_window(self.norm_to_content(pt))

    def window_to_norm(self, pt: WindowClientPx) -> Normalized1000:
        """Convert ``WindowClientPx`` -> ``ContentViewportPx`` -> ``Normalized1000``."""
        return self.content_to_norm(self.window_to_content(pt))

    def norm_to_virtual(self, pt: Normalized1000) -> VirtualDesktopPx:
        """Convert ``Normalized1000`` -> ``VirtualDesktopPx``."""
        return self.window_to_virtual(self.norm_to_window(pt))

    def virtual_to_norm(self, pt: VirtualDesktopPx) -> Normalized1000:
        """Convert ``VirtualDesktopPx`` -> ``Normalized1000``."""
        return self.window_to_norm(self.virtual_to_window(pt))

    def norm_to_monitor(self, pt: Normalized1000) -> MonitorLocalPx:
        """Convert ``Normalized1000`` -> ``MonitorLocalPx``."""
        return self.virtual_to_monitor(self.norm_to_virtual(pt))

    def monitor_to_norm(self, pt: MonitorLocalPx) -> Normalized1000:
        """Convert ``MonitorLocalPx`` -> ``Normalized1000``."""
        return self.virtual_to_norm(self.monitor_to_virtual(pt))


def localized_roi_mad(
    before: Image.Image,
    after: Image.Image,
    x_norm: int,
    y_norm: int,
    radius_px: int = 48,
) -> float:
    """Compute Mean Absolute Difference (0..255) inside a local ROI around ``(x_norm, y_norm)``."""
    img_a = before.convert("RGB")
    img_b = after.convert("RGB")
    if img_b.size != img_a.size:
        img_b = img_b.resize(img_a.size, Image.Resampling.BILINEAR)

    w, h = img_a.size
    if w <= 0 or h <= 0:
        return 0.0

    xn = _clamp_1000(x_norm)
    yn = _clamp_1000(y_norm)
    cx = int(round((xn / 1000.0) * (w - 1)))
    cy = int(round((yn / 1000.0) * (h - 1)))
    r = max(1, int(radius_px))

    left = max(0, cx - r)
    top = max(0, cy - r)
    right = min(w, cx + r)
    bottom = min(h, cy + r)
    if right <= left:
        right = min(w, left + 1)
    if bottom <= top:
        bottom = min(h, top + 1)

    crop_a = np.asarray(img_a.crop((left, top, right, bottom)), dtype=np.float32)
    crop_b = np.asarray(img_b.crop((left, top, right, bottom)), dtype=np.float32)
    return float(np.mean(np.abs(crop_a - crop_b)))


__all__ = [
    "DWMWA_EXTENDED_FRAME_BOUNDS",
    "SM_CXVIRTUALSCREEN",
    "SM_CYVIRTUALSCREEN",
    "SM_XVIRTUALSCREEN",
    "SM_YVIRTUALSCREEN",
    "ContentViewportPx",
    "CoordTransform",
    "MonitorLocalPx",
    "Normalized1000",
    "RelativeAnchor",
    "VirtualDesktopBounds",
    "VirtualDesktopPx",
    "WindowClientPx",
    "detect_content_viewport",
    "get_window_extended_bounds",
    "localized_roi_mad",
    "query_virtual_desktop_bounds",
]
