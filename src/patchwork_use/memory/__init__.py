"""4-Layer Memory facade and multi-signal stuck detector."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .store import EpisodeOutcome, EpisodicEntry, MemoryManager, SemanticRule
    from .stuck_detector import (
        MultiSignalStuckDetector,
        ObservationSignal,
        StuckClassification,
        StuckVerdict,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "EpisodeOutcome": (".store", "EpisodeOutcome"),
    "EpisodicEntry": (".store", "EpisodicEntry"),
    "MemoryManager": (".store", "MemoryManager"),
    "SemanticRule": (".store", "SemanticRule"),
    "MultiSignalStuckDetector": (".stuck_detector", "MultiSignalStuckDetector"),
    "ObservationSignal": (".stuck_detector", "ObservationSignal"),
    "StuckClassification": (".stuck_detector", "StuckClassification"),
    "StuckVerdict": (".stuck_detector", "StuckVerdict"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "EpisodeOutcome",
    "EpisodicEntry",
    "MemoryManager",
    "MultiSignalStuckDetector",
    "ObservationSignal",
    "SemanticRule",
    "StuckClassification",
    "StuckVerdict",
]
