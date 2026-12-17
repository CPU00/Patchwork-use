"""Adaptive multi-rate frame router with independent CV, ring-buffer recorder, and cloud sinks."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import threading
import time
from typing import Any, Literal

from ..core.protocol import FramePacket
from ..live.frame_pipeline import mad_frame_diff

SamplingRegime = Literal["idle", "browsing", "ui_change", "burst"]
FrameSink = Callable[[FramePacket], Any]
DecisionSink = Callable[[FramePacket, "RoutedFrameDecision"], Any]


@dataclass(slots=True)
class AdaptiveSamplingConfig:
    """Rate and sensitivity parameters for :class:`AdaptiveFrameRouter`."""

    idle_fps: float = 0.2
    browsing_fps: float = 1.0
    ui_change_fps: float = 3.0
    mad_change_threshold: float = 3.0
    ring_buffer_size: int = 30
    recorder_fps: float = 5.0
    browsing_mad_threshold: float = 0.5


@dataclass(slots=True)
class RoutedFrameDecision:
    """Per-frame routing decision across local CV, recorder ring buffer, and cloud VLM."""

    regime: SamplingRegime
    mad: float
    emit_local_cv: bool
    emit_recorder: bool
    emit_cloud: bool
    reason: str


class AdaptiveFrameRouter:
    """Fans out a single capture stream to 3 independent consumers at independent rates.

    Consumers:
    - ``local_cv_sink``: receives every frame at full capture rate.
    - ``recorder_sink``: bounded by ``recorder_fps`` and backed by an in-memory
      ``deque(maxlen=ring_buffer_size)`` for pre/post anomaly incident clips.
    - ``cloud_sink``: adaptive rate (``idle`` -> ``browsing`` -> ``ui_change``)
      plus immediate ``burst`` keyframes triggered via :meth:`trigger_burst`.
    """

    def __init__(
        self,
        config: AdaptiveSamplingConfig | None = None,
        *,
        local_cv_sink: FrameSink | None = None,
        recorder_sink: FrameSink | None = None,
        cloud_sink: FrameSink | None = None,
        on_decision: DecisionSink | None = None,
    ) -> None:
        self.config: AdaptiveSamplingConfig = (
            config if config is not None else AdaptiveSamplingConfig()
        )
        self._local_cv_sink = local_cv_sink
        self._recorder_sink = recorder_sink
        self._cloud_sink = cloud_sink
        self._on_decision = on_decision

        self._lock = threading.RLock()
        self._ring_buffer: deque[FramePacket] = deque(
            maxlen=max(1, int(self.config.ring_buffer_size))
        )
        self._pending_bursts: deque[str] = deque()
        self._browsing_active: bool = False

        self._last_frame: FramePacket | None = None
        self._last_recorder_emit_s: float | None = None
        self._last_cloud_emit_s: float | None = None
        self._current_regime: SamplingRegime = "idle"

        self._total_frames: int = 0
        self._local_cv_emitted: int = 0
        self._recorder_emitted: int = 0
        self._cloud_emitted: int = 0
        self._bursts_emitted: int = 0

    @property
    def current_regime(self) -> SamplingRegime:
        with self._lock:
            return self._current_regime

    def set_browsing(self, active: bool) -> None:
        """Hint whether the user or agent is actively browsing/navigating."""
        with self._lock:
            self._browsing_active = bool(active)

    def trigger_burst(self, reason: str = "manual") -> None:
        """Schedule an immediate ``burst`` keyframe on the next routed frame."""
        with self._lock:
            self._pending_bursts.append(reason.strip() or "manual")

    def snapshot_incident_ring(self) -> list[FramePacket]:
        """Return a shallow snapshot of frames currently retained in the incident ring buffer."""
        with self._lock:
            return list(self._ring_buffer)

    def reset(self) -> None:
        """Clear routing state, ring buffer, and pending bursts."""
        with self._lock:
            self._ring_buffer.clear()
            self._pending_bursts.clear()
            self._browsing_active = False
            self._last_frame = None
            self._last_recorder_emit_s = None
            self._last_cloud_emit_s = None
            self._current_regime = "idle"
            self._total_frames = 0
            self._local_cv_emitted = 0
            self._recorder_emitted = 0
            self._cloud_emitted = 0
            self._bursts_emitted = 0

    def stats(self) -> dict[str, Any]:
        """Return counters and current regime snapshot."""
        with self._lock:
            return {
                "total_frames": self._total_frames,
                "local_cv_emitted": self._local_cv_emitted,
                "recorder_emitted": self._recorder_emitted,
                "cloud_emitted": self._cloud_emitted,
                "bursts_emitted": self._bursts_emitted,
                "ring_buffer_len": len(self._ring_buffer),
                "ring_buffer_maxlen": self._ring_buffer.maxlen,
                "pending_bursts": len(self._pending_bursts),
                "current_regime": self._current_regime,
            }

    @staticmethod
    def _interval_for_fps(fps: float) -> float:
        if fps <= 0.0:
            return float("inf")
        return 1.0 / float(fps)

    def route(
        self,
        frame: FramePacket,
        *,
        now_s: float | None = None,
        user_active: bool = False,
    ) -> RoutedFrameDecision:
        """Evaluate ``frame`` and fan out to local CV, recorder, and cloud sinks."""
        if now_s is not None:
            t_s = float(now_s)
        elif frame.timestamp_ms > 0:
            t_s = frame.timestamp_ms / 1000.0
        else:
            t_s = time.monotonic()

        with self._lock:
            self._total_frames += 1

            # 1. Compute frame delta (MAD) against previous captured frame
            if self._last_frame is None:
                mad = 255.0
                is_first = True
            else:
                mad = mad_frame_diff(frame.image, self._last_frame.image)
                is_first = False
            self._last_frame = frame

            # 2. Local CV consumer always receives every frame at high rate
            emit_local_cv = True
            self._local_cv_emitted += 1

            # 3. Cloud adaptive regime + rate gate
            cfg = self.config
            eps = 1e-9
            emit_cloud = False
            regime: SamplingRegime
            reason: str

            if self._pending_bursts:
                burst_reason = self._pending_bursts.popleft()
                regime = "burst"
                emit_cloud = True
                reason = f"burst:{burst_reason}"
                self._bursts_emitted += 1
            elif is_first:
                regime = "ui_change"
                emit_cloud = True
                reason = "initial_frame"
            else:
                if mad >= cfg.mad_change_threshold:
                    regime = "ui_change"
                    target_fps = cfg.ui_change_fps
                elif user_active or self._browsing_active or mad >= cfg.browsing_mad_threshold:
                    regime = "browsing"
                    target_fps = cfg.browsing_fps
                else:
                    regime = "idle"
                    target_fps = cfg.idle_fps

                min_interval = self._interval_for_fps(target_fps)
                elapsed = (
                    float("inf")
                    if self._last_cloud_emit_s is None
                    else (t_s - self._last_cloud_emit_s)
                )
                if elapsed + eps >= min_interval:
                    emit_cloud = True
                    reason = f"{regime}_emit"
                else:
                    emit_cloud = False
                    reason = f"{regime}_throttled"

            if emit_cloud:
                self._last_cloud_emit_s = t_s
                self._cloud_emitted += 1

            self._current_regime = regime

            # 4. Recorder consumer bounded by recorder_fps (+ always retains burst keyframes)
            rec_interval = self._interval_for_fps(cfg.recorder_fps)
            rec_elapsed = (
                float("inf")
                if self._last_recorder_emit_s is None
                else (t_s - self._last_recorder_emit_s)
            )
            emit_recorder = (regime == "burst") or (rec_elapsed + eps >= rec_interval)
            if emit_recorder:
                self._last_recorder_emit_s = t_s
                self._ring_buffer.append(frame)
                self._recorder_emitted += 1

            decision = RoutedFrameDecision(
                regime=regime,
                mad=round(mad, 4),
                emit_local_cv=emit_local_cv,
                emit_recorder=emit_recorder,
                emit_cloud=emit_cloud,
                reason=reason,
            )

            cv_sink = self._local_cv_sink
            rec_sink = self._recorder_sink
            cloud_sink = self._cloud_sink
            decision_sink = self._on_decision

        # Fan out outside lock so downstream callbacks cannot deadlock router state.
        if emit_local_cv and cv_sink is not None:
            cv_sink(frame)
        if emit_recorder and rec_sink is not None:
            rec_sink(frame)
        if emit_cloud and cloud_sink is not None:
            cloud_sink(frame)
        if decision_sink is not None:
            decision_sink(frame, decision)

        return decision


__all__ = [
    "AdaptiveFrameRouter",
    "AdaptiveSamplingConfig",
    "DecisionSink",
    "FrameSink",
    "RoutedFrameDecision",
    "SamplingRegime",
]
