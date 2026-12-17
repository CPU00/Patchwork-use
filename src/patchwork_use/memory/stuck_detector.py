"""Multi-signal stuck detector separating progress, normal wait, repetitive work, and true loops."""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from typing import Any, Literal

StuckClassification = Literal["PROGRESSING", "NORMAL_WAIT", "REPETITIVE_WORK", "STUCK_LOOP"]

_PASSIVE_ACTIONS: frozenset[str] = frozenset({"", "wait", "sleep", "noop", "idle", "poll"})


@dataclass(slots=True)
class ObservationSignal:
    """Single observation tick combining visual, UI-tree, action, and telemetry signals."""

    visual_cosine: float
    ui_tree_hash: str = ""
    action_signature: str = ""
    telemetry_delta_count: int = 0
    waiting_state: bool = False
    step_progress_changed: bool = False
    note: str = ""


@dataclass(slots=True)
class StuckVerdict:
    """Classification verdict produced by :class:`MultiSignalStuckDetector`."""

    classification: StuckClassification
    stuck: bool
    score: float
    reasons: list[str]
    window_size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "stuck": self.stuck,
            "score": round(self.score, 4),
            "reasons": list(self.reasons),
            "window_size": self.window_size,
        }


def _is_passive_action(signature: str) -> bool:
    return signature.strip().lower() in _PASSIVE_ACTIONS


class MultiSignalStuckDetector:
    """Sliding-window stuck detector fusing visual, UI-tree, action, and telemetry signals.

    Prevents false-positive stuck alarms during loading/compiling (``NORMAL_WAIT``) and
    visually similar batch processing (``REPETITIVE_WORK``), while reliably catching
    true ``STUCK_LOOP`` states.
    """

    def __init__(
        self,
        window_size: int = 4,
        visual_cosine_threshold: float = 0.96,
        min_repeat_actions: int = 3,
    ) -> None:
        if window_size < 1:
            raise ValueError("window_size must be >= 1")
        if min_repeat_actions < 1:
            raise ValueError("min_repeat_actions must be >= 1")
        self.window_size = int(window_size)
        self.visual_cosine_threshold = float(visual_cosine_threshold)
        self.min_repeat_actions = int(min_repeat_actions)
        self._window: deque[ObservationSignal] = deque(maxlen=self.window_size)

    def reset(self) -> None:
        """Clear all buffered observation signals."""
        self._window.clear()

    def observe(self, signal: ObservationSignal) -> StuckVerdict:
        """Record one :class:`ObservationSignal` and classify the current execution state."""
        self._window.append(signal)
        obs = list(self._window)
        n = len(obs)
        latest = obs[-1]

        # Inspect the trailing slice of length min_repeat_actions for genuine stuck loops.
        stuck_loop = False
        repeat_action = ""
        repeat_count = 0

        non_passive_actions = [
            s.action_signature.strip()
            for s in obs
            if not _is_passive_action(s.action_signature)
        ]
        if non_passive_actions:
            repeat_action, repeat_count = Counter(non_passive_actions).most_common(1)[0]

        if n >= self.min_repeat_actions:
            tail = obs[-self.min_repeat_actions :]
            tail_high_visual = all(s.visual_cosine >= self.visual_cosine_threshold for s in tail)
            tail_hashes = [s.ui_tree_hash for s in tail if s.ui_tree_hash]
            tail_ui_unchanged = len(set(tail_hashes)) <= 1
            tail_zero_telemetry = all(s.telemetry_delta_count <= 0 for s in tail)
            tail_no_step_progress = all(not s.step_progress_changed for s in tail)
            tail_active_actions = [
                s.action_signature.strip()
                for s in tail
                if not _is_passive_action(s.action_signature)
            ]
            tail_repeated_action = (
                len(tail_active_actions) >= self.min_repeat_actions
                and len(set(tail_active_actions)) == 1
            )
            if (
                tail_high_visual
                and tail_ui_unchanged
                and tail_zero_telemetry
                and tail_no_step_progress
                and tail_repeated_action
            ):
                stuck_loop = True
                repeat_action = tail_active_actions[0]
                repeat_count = len(tail_active_actions)

        if stuck_loop:
            tail = obs[-self.min_repeat_actions :]
            avg_cos = sum(s.visual_cosine for s in tail) / len(tail)
            score = min(1.0, max(0.85, 0.5 * avg_cos + 0.5))
            reasons = [
                f"high_visual_similarity>={self.visual_cosine_threshold:.2f}",
                "ui_tree_hash_unchanged",
                "zero_telemetry_delta",
                f"repeated_action:{repeat_action}x{repeat_count}",
            ]
            return StuckVerdict(
                classification="STUCK_LOOP",
                stuck=True,
                score=round(score, 4),
                reasons=reasons,
                window_size=n,
            )

        # Normal wait (e.g. compiling, downloading, loading spinner) without repeated failed actions.
        if latest.waiting_state:
            reasons = ["waiting_state_active"]
            if latest.visual_cosine >= self.visual_cosine_threshold:
                reasons.append("high_visual_similarity_expected_during_wait")
            if latest.note:
                reasons.append(f"note:{latest.note}")
            return StuckVerdict(
                classification="NORMAL_WAIT",
                stuck=False,
                score=0.1,
                reasons=reasons,
                window_size=n,
            )

        # Repetitive productive work: visually similar screen, but telemetry or step progress advances.
        latest_high_visual = latest.visual_cosine >= self.visual_cosine_threshold
        recent_telemetry_delta = sum(max(0, int(s.telemetry_delta_count)) for s in obs)
        any_step_progress = any(s.step_progress_changed for s in obs)
        if latest_high_visual and (
            latest.telemetry_delta_count > 0
            or latest.step_progress_changed
            or recent_telemetry_delta > 0
            or any_step_progress
        ):
            reasons = [f"high_visual_similarity>={self.visual_cosine_threshold:.2f}"]
            if latest.telemetry_delta_count > 0 or recent_telemetry_delta > 0:
                reasons.append(f"telemetry_delta_positive:{recent_telemetry_delta}")
            if latest.step_progress_changed or any_step_progress:
                reasons.append("step_progress_changed")
            return StuckVerdict(
                classification="REPETITIVE_WORK",
                stuck=False,
                score=0.25,
                reasons=reasons,
                window_size=n,
            )

        # Default: progressing normally.
        reasons = []
        if latest.visual_cosine < self.visual_cosine_threshold:
            reasons.append("visual_change_detected")
        all_hashes = [s.ui_tree_hash for s in obs if s.ui_tree_hash]
        if len(set(all_hashes)) > 1:
            reasons.append("ui_tree_changed")
        if latest.telemetry_delta_count > 0:
            reasons.append(f"telemetry_delta:{latest.telemetry_delta_count}")
        if latest.step_progress_changed:
            reasons.append("step_progress_changed")
        if not reasons:
            reasons.append("insufficient_repeat_evidence")

        # Mild suspicion score if high visual cosine is starting to accumulate without progress.
        score = 0.0
        if latest_high_visual and latest.telemetry_delta_count <= 0 and not latest.step_progress_changed:
            ratio = min(1.0, repeat_count / float(self.min_repeat_actions))
            score = round(0.45 * ratio, 4)

        return StuckVerdict(
            classification="PROGRESSING",
            stuck=False,
            score=score,
            reasons=reasons,
            window_size=n,
        )


__all__ = [
    "MultiSignalStuckDetector",
    "ObservationSignal",
    "StuckClassification",
    "StuckVerdict",
]
