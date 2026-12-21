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
import logging
import math
import sys
from dataclasses import dataclass, field
from typing import Any, Self

import numpy as np
from PIL import Image

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
ERR_COORDINATE_SPACE_MISMATCH = "ERR_COORDINATE_SPACE_MISMATCH"

_LOGGER = logging.getLogger(__name__)


def _clamp_1000(val: float) -> int:
    return max(0, min(1000, round(float(val))))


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
    def from_yx(cls, y_norm: float, x_norm: float) -> Normalized1000:
        """Single-point ``[y, x] -> (x, y)`` converter with ``0..1000`` clamping."""
        return cls(x_norm=_clamp_1000(x_norm), y_norm=_clamp_1000(y_norm))

    @classmethod
    def from_xy(cls, x_norm: float, y_norm: float) -> Normalized1000:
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


class CoordinateMismatchError(ValueError):
    """Raised when observed/target PNG dimensions, source_rect, DPI, or bounds mismatch."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = ERR_COORDINATE_SPACE_MISMATCH,
        expected: Any = None,
        actual: Any = None,
    ) -> None:
        super().__init__(message)
        self.reason: str = reason
        self.expected: Any = expected
        self.actual: Any = actual


@dataclass(frozen=True, slots=True)
class CoordinateSpace:
    """Physical DPI-bound coordinate contract binding captured PNG pixels to ``source_rect``."""

    png_width: int
    png_height: int
    source_rect: tuple[int, int, int, int]
    window_dpi: int = 96
    capture_generation: int | None = None
    hwnd: int = 0

    def __post_init__(self) -> None:
        pw = int(self.png_width)
        ph = int(self.png_height)
        if pw <= 0 or ph <= 0:
            raise ValueError(f"CoordinateSpace png dimensions must be positive, got ({pw}, {ph})")
        rect = tuple(int(v) for v in self.source_rect)
        if len(rect) != 4 or rect[2] <= 0 or rect[3] <= 0:
            raise ValueError(
                f"CoordinateSpace source_rect must be (left, top, width>0, height>0), got {self.source_rect!r}"
            )
        dpi = int(self.window_dpi)
        if dpi <= 0:
            raise ValueError(f"CoordinateSpace window_dpi must be positive, got {dpi}")
        object.__setattr__(self, "png_width", pw)
        object.__setattr__(self, "png_height", ph)
        object.__setattr__(self, "source_rect", rect)
        object.__setattr__(self, "window_dpi", dpi)
        object.__setattr__(self, "hwnd", int(self.hwnd))

    @property
    def source_left(self) -> int:
        return self.source_rect[0]

    @property
    def source_top(self) -> int:
        return self.source_rect[1]

    @property
    def source_width(self) -> int:
        return self.source_rect[2]

    @property
    def source_height(self) -> int:
        return self.source_rect[3]

    @property
    def dpi_scale(self) -> float:
        return float(self.window_dpi) / 96.0

    @property
    def is_scaled(self) -> bool:
        return (self.png_width, self.png_height) != (self.source_width, self.source_height)

    def image_point_to_screen(self, x_px: float, y_px: float) -> VirtualDesktopPx:
        """Map PNG pixel coordinates inside ``[0, png_width) x [0, png_height)`` to physical screen px."""
        if not (math.isfinite(x_px) and math.isfinite(y_px)):
            raise CoordinateMismatchError(
                f"Non-finite image coordinates ({x_px!r}, {y_px!r})",
                reason=f"{ERR_COORDINATE_SPACE_MISMATCH}:NON_FINITE",
            )
        if x_px < 0 or x_px >= self.png_width or y_px < 0 or y_px >= self.png_height:
            raise CoordinateMismatchError(
                f"Image coordinates ({x_px}, {y_px}) out of bounds for {self.png_width}x{self.png_height}",
                reason=f"{ERR_COORDINATE_SPACE_MISMATCH}:OUT_OF_BOUNDS",
                expected=(self.png_width, self.png_height),
                actual=(x_px, y_px),
            )
        sx = self.source_left + round((float(x_px) / float(self.png_width)) * float(self.source_width))
        sy = self.source_top + round((float(y_px) / float(self.png_height)) * float(self.source_height))
        return VirtualDesktopPx(x=sx, y=sy)

    def screen_point_to_image(self, screen_x: float, screen_y: float) -> tuple[float, float]:
        """Map physical screen pixel coordinates back to PNG pixel coordinates."""
        if not (math.isfinite(screen_x) and math.isfinite(screen_y)):
            raise CoordinateMismatchError(
                f"Non-finite screen coordinates ({screen_x!r}, {screen_y!r})",
                reason=f"{ERR_COORDINATE_SPACE_MISMATCH}:NON_FINITE",
            )
        ix = ((float(screen_x) - float(self.source_left)) * float(self.png_width)) / float(self.source_width)
        iy = ((float(screen_y) - float(self.source_top)) * float(self.png_height)) / float(self.source_height)
        return (ix, iy)

    def matches(
        self,
        other: CoordinateSpace,
        *,
        check_dpi: bool = True,
        tolerance_px: int = 0,
    ) -> bool:
        """Return True iff ``other`` matches PNG size, ``source_rect`` (within tolerance), and DPI."""
        ok, _ = validate_coordinate_space_match(
            self,
            other,
            tolerance_px=tolerance_px,
            check_dpi=check_dpi,
            raise_on_mismatch=False,
        )
        return ok

    def to_coord_transform(
        self,
        *,
        virtual_bounds: VirtualDesktopBounds | None = None,
        monitor_id: int = 0,
        monitor_origin: tuple[int, int] = (0, 0),
        window_hwnd: int | None = None,
    ) -> CoordTransform:
        """Construct a :class:`CoordTransform` bound to this physical ``CoordinateSpace``."""
        vb = virtual_bounds if virtual_bounds is not None else query_virtual_desktop_bounds()
        return CoordTransform(
            virtual_bounds=vb,
            monitor_id=monitor_id,
            monitor_origin=monitor_origin,
            dpi_scale=self.dpi_scale,
            window_hwnd=self.hwnd if window_hwnd is None else int(window_hwnd),
            window_rect=self.source_rect,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "png_width": self.png_width,
            "png_height": self.png_height,
            "source_rect": list(self.source_rect),
            "window_dpi": self.window_dpi,
            "dpi_scale": round(self.dpi_scale, 4),
            "capture_generation": self.capture_generation,
            "hwnd": self.hwnd,
        }


def validate_coordinate_space_match(
    expected: CoordinateSpace,
    actual: CoordinateSpace,
    *,
    tolerance_px: int = 0,
    check_dpi: bool = True,
    raise_on_mismatch: bool = False,
) -> tuple[bool, str]:
    """Verify two :class:`CoordinateSpace` bindings match in PNG size, source_rect, and window DPI."""
    tol = max(0, int(tolerance_px))
    if (expected.png_width, expected.png_height) != (actual.png_width, actual.png_height):
        msg = (
            f"PNG dimensions mismatch: expected {expected.png_width}x{expected.png_height}, "
            f"got {actual.png_width}x{actual.png_height}"
        )
        if raise_on_mismatch:
            raise CoordinateMismatchError(
                msg,
                reason=f"{ERR_COORDINATE_SPACE_MISMATCH}:PNG_DIMENSIONS",
                expected=(expected.png_width, expected.png_height),
                actual=(actual.png_width, actual.png_height),
            )
        return False, msg

    if any(abs(a - b) > tol for a, b in zip(expected.source_rect, actual.source_rect, strict=True)):
        msg = f"source_rect mismatch: expected {expected.source_rect}, got {actual.source_rect} (tol={tol})"
        if raise_on_mismatch:
            raise CoordinateMismatchError(
                msg,
                reason=f"{ERR_COORDINATE_SPACE_MISMATCH}:SOURCE_RECT",
                expected=expected.source_rect,
                actual=actual.source_rect,
            )
        return False, msg

    if check_dpi and expected.window_dpi != actual.window_dpi:
        msg = f"window_dpi mismatch: expected {expected.window_dpi}, got {actual.window_dpi}"
        if raise_on_mismatch:
            raise CoordinateMismatchError(
                msg,
                reason=f"{ERR_COORDINATE_SPACE_MISMATCH}:WINDOW_DPI",
                expected=expected.window_dpi,
                actual=actual.window_dpi,
            )
        return False, msg

    return True, ""


def reject_coordinate_mismatch(
    expected: CoordinateSpace,
    actual: CoordinateSpace,
    *,
    point_px: tuple[float, float] | None = None,
    tolerance_px: int = 0,
    check_dpi: bool = True,
) -> CoordinateSpace:
    """Fail closed with :class:`CoordinateMismatchError` on coordinate space or point bounds mismatch."""
    validate_coordinate_space_match(
        expected,
        actual,
        tolerance_px=tolerance_px,
        check_dpi=check_dpi,
        raise_on_mismatch=True,
    )
    if point_px is not None:
        actual.image_point_to_screen(point_px[0], point_px[1])
    return actual


class PhysicalDpiScope:
    """Scoped Win32 Per-Monitor V2 DPI-awareness guard with safe non-Windows fallback."""

    def __init__(self, *, _setter: Any = None) -> None:
        self._previous_ctx: Any = None
        self._active: bool = False
        self._setter = _setter

    @property
    def active(self) -> bool:
        return self._active

    @classmethod
    def enter(cls, *, _setter: Any = None) -> PhysicalDpiScope:
        scope = cls(_setter=_setter)
        return scope.__enter__()

    def __enter__(self) -> Self:
        setter = self._setter
        if setter is None and sys.platform == "win32":
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                fn = user32.SetThreadDpiAwarenessContext
                fn.argtypes = [ctypes.c_void_p]
                fn.restype = ctypes.c_void_p
                setter = fn
            except (OSError, AttributeError) as exc:
                _LOGGER.debug("SetThreadDpiAwarenessContext unavailable: %s", exc)
                setter = None
        if setter is not None:
            try:
                prev = setter(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
                if prev:
                    self._previous_ctx = prev
                    self._setter = setter
                    self._active = True
            except (OSError, ValueError, TypeError) as exc:
                _LOGGER.debug("PhysicalDpiScope enter failed: %s", exc)
        return self

    def close(self) -> None:
        if self._active and self._setter is not None and self._previous_ctx is not None:
            try:
                self._setter(self._previous_ctx)
            except (OSError, ValueError, TypeError) as exc:
                _LOGGER.debug("PhysicalDpiScope restore failed: %s", exc)
        self._active = False
        self._previous_ctx = None

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def get_window_dpi(hwnd: int = 0) -> int:
    """Query Win32 physical DPI for ``hwnd`` (or system DPI) with a safe ``96`` fallback."""
    if sys.platform != "win32":
        return 96
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if hwnd:
            dpi = int(user32.GetDpiForWindow(ctypes.c_void_p(hwnd)))
            if dpi > 0:
                return dpi
        sys_dpi = int(user32.GetDpiForSystem())
        if sys_dpi > 0:
            return sys_dpi
    except (OSError, AttributeError, ValueError, TypeError) as exc:
        _LOGGER.debug("get_window_dpi fallback to 96: %s", exc)
    return 96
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
    except (OSError, AttributeError, ValueError) as exc:
        _LOGGER.debug("GetSystemMetrics fallback to 1080p: %s", exc)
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
    except (OSError, AttributeError, ValueError) as exc:
        _LOGGER.debug("DwmGetWindowAttribute fallback to client rect: %s", exc)

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        crect = _RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(crect)) or crect.right <= 0 or crect.bottom <= 0:
            return None
        pt = _POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        return (int(pt.x), int(pt.y), int(crect.right), int(crect.bottom))
    except (OSError, AttributeError, ValueError) as exc:
        _LOGGER.debug("GetClientRect failed: %s", exc)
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
        cx = round((pt.x_norm / 1000.0) * cw)
        cy = round((pt.y_norm / 1000.0) * ch)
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
        lx = round((pt.x - ox) / scale)
        ly = round((pt.y - oy) / scale)
        return MonitorLocalPx(monitor_id=self.monitor_id, x=lx, y=ly, dpi_scale=scale)

    def monitor_to_virtual(self, pt: MonitorLocalPx) -> VirtualDesktopPx:
        """Convert DPI-scaled ``MonitorLocalPx`` into ``VirtualDesktopPx``."""
        ox, oy = self.monitor_origin
        scale = pt.dpi_scale if pt.dpi_scale > 0 else (self.dpi_scale if self.dpi_scale > 0 else 1.0)
        vx = round(ox + pt.x * scale)
        vy = round(oy + pt.y * scale)
        return VirtualDesktopPx(x=vx, y=vy)

    def anchor_to_window(self, anchor: RelativeAnchor) -> WindowClientPx:
        """Resolve a ``RelativeAnchor`` (in window client coordinates) into ``WindowClientPx``."""
        x1, y1, x2, y2 = anchor.anchor_box
        _, _, ww, wh = self.window_rect
        px = round(x1 + (x2 - x1) * anchor.dx_pct)
        py = round(y1 + (y2 - y1) * anchor.dy_pct)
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
    cx = round((xn / 1000.0) * (w - 1))
    cy = round((yn / 1000.0) * (h - 1))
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
    "DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2",
    "DWMWA_EXTENDED_FRAME_BOUNDS",
    "ERR_COORDINATE_SPACE_MISMATCH",
    "SM_CXVIRTUALSCREEN",
    "SM_CYVIRTUALSCREEN",
    "SM_XVIRTUALSCREEN",
    "SM_YVIRTUALSCREEN",
    "ContentViewportPx",
    "CoordTransform",
    "CoordinateMismatchError",
    "CoordinateSpace",
    "MonitorLocalPx",
    "Normalized1000",
    "PhysicalDpiScope",
    "RelativeAnchor",
    "VirtualDesktopBounds",
    "VirtualDesktopPx",
    "WindowClientPx",
    "detect_content_viewport",
    "get_window_dpi",
    "get_window_extended_bounds",
    "localized_roi_mad",
    "query_virtual_desktop_bounds",
    "reject_coordinate_mismatch",
    "validate_coordinate_space_match",
]
