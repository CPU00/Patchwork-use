"""Passive, latest-only HUD evidence. No callbacks into the game or network."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import Any, Literal, Protocol


class Frame(Protocol):
    """Structural subset of pack_game.TimestampedFrame. Use Unix wall-clock ns."""

    frame_id: int
    timestamp_ns: int
    source: str
    image: Any


@dataclass
class Sample:
    frame_id: int
    timestamp_ns: int
    image: Any
    source: str


@dataclass(frozen=True)
class Signal:
    kind: Literal["ready_marker", "blocker", "unknown"]
    detail: str = ""


class TemplateProbe:
    """Match two host-calibrated states of the SAME small, fixed UI region.

    An absent positive match is not a blocker. Distances are pixel errors, not probabilities.
    """

    def __init__(
        self,
        size: tuple[int, int],
        roi: tuple[int, int, int, int],
        ready: Any,
        blocked: Any,
        *,
        max_error: float = 6,
        min_gap: float = 12,
    ):
        x, y, right, bottom = roi
        if not (0 <= x < right <= size[0] and 0 <= y < bottom <= size[1]):
            raise ValueError("ROI outside viewport")
        if ready.size != (right - x, bottom - y) or blocked.size != ready.size:
            raise ValueError("reference crops must match ROI dimensions")
        if not (0 <= max_error <= 255 and 0 < min_gap <= 255):
            raise ValueError("invalid distance thresholds")
        self.size, self.roi = size, roi
        self.refs = ready.convert("RGB"), blocked.convert("RGB")
        self.max_error, self.min_gap = max_error, min_gap

    def __call__(self, image: Any) -> Signal:
        from PIL import ImageChops, ImageStat

        if image.size != self.size:
            return Signal("unknown", "viewport_changed")
        crop = image.crop(self.roi).convert("RGB")
        a, b = (sum(ImageStat.Stat(ImageChops.difference(crop, ref)).mean) / 3 for ref in self.refs)
        detail = f"ready_mae={a:.2f},blocker_mae={b:.2f}"
        if min(a, b) > self.max_error or abs(a - b) < self.min_gap:
            return Signal("unknown", detail)
        return Signal("ready_marker" if a < b else "blocker", detail)


class ScreenEvidence:
    """One stream per game window. Inference happens on the producer side, never on read."""

    def __init__(self, source: str, *, ttl_ms: int = 400):
        if not source or type(ttl_ms) is not int or ttl_ms <= 0:
            raise ValueError("a source and positive ttl_ms are required")
        self.source = source
        self._ttl_ns = ttl_ms * 1_000_000
        self._lock = Lock()
        self._latest: tuple[int, int, Signal] | None = None
        self._previous_ns: int | None = None

    def push(self, frame: Frame, signal: Signal) -> bool:
        """Accept only strictly newer frames. An error must be published as unknown."""
        if frame.source != self.source or signal.kind not in ("ready_marker", "blocker", "unknown"):
            raise ValueError("wrong stream or detector result")
        with self._lock:
            prev = self._latest
            if prev and (frame.frame_id <= prev[0] or frame.timestamp_ns <= prev[1]):
                return False
            self._previous_ns = prev[1] if prev and prev[2].kind == signal.kind else None
            self._latest = frame.frame_id, frame.timestamp_ns, signal
            return True

    def read(self, now_ns: int) -> dict[str, Any]:
        with self._lock:
            point, previous_ns = self._latest, self._previous_ns
        result: dict[str, Any] = {"source": self.source, "kind": "unknown"}
        if point is None:
            return {**result, "reason": "missing_frame"}
        frame_id, captured, signal = point
        age = now_ns - captured
        result.update(frame_id=frame_id, timestamp_ns=captured, age_ms=age / 1e6)
        if not 0 <= age <= self._ttl_ns:
            return {**result, "reason": "clock_mismatch" if age < 0 else "expired"}
        if signal.kind == "unknown":
            return {**result, "reason": "unrecognized", "detail": signal.detail}
        if signal.kind == "ready_marker" and (previous_ns is None or now_ns - previous_ns > self._ttl_ns):
            return {**result, "reason": "awaiting_second_frame"}
        return {**result, "kind": signal.kind, "reason": "observed", "detail": signal.detail}
