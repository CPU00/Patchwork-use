"""Adaptive perception routing and three-channel interruption control."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .frame_router import (
        AdaptiveFrameRouter,
        AdaptiveSamplingConfig,
        DecisionSink,
        FrameSink,
        RoutedFrameDecision,
        SamplingRegime,
    )
    from .interruption import (
        InteractionMode,
        InterruptionController,
        MODE_CAN_ACTUATE,
        StopCallback,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "AdaptiveFrameRouter": (".frame_router", "AdaptiveFrameRouter"),
    "AdaptiveSamplingConfig": (".frame_router", "AdaptiveSamplingConfig"),
    "DecisionSink": (".frame_router", "DecisionSink"),
    "FrameSink": (".frame_router", "FrameSink"),
    "RoutedFrameDecision": (".frame_router", "RoutedFrameDecision"),
    "SamplingRegime": (".frame_router", "SamplingRegime"),
    "InteractionMode": (".interruption", "InteractionMode"),
    "InterruptionController": (".interruption", "InterruptionController"),
    "MODE_CAN_ACTUATE": (".interruption", "MODE_CAN_ACTUATE"),
    "StopCallback": (".interruption", "StopCallback"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "AdaptiveFrameRouter",
    "AdaptiveSamplingConfig",
    "DecisionSink",
    "FrameSink",
    "InteractionMode",
    "InterruptionController",
    "MODE_CAN_ACTUATE",
    "RoutedFrameDecision",
    "SamplingRegime",
    "StopCallback",
]
