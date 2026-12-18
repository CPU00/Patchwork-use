"""Fast local <50 ms Reflex Loop engine for game automation.

Executes pure-local perception, interrupt preemption, multi-frame stability voting,
stuck detection, and event-driven state waits with zero LLM calls and zero backend
coupling.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import threading
import time
from typing import Any

import numpy as np
from PIL import Image

from patchwork_use.core.distiller import match_patch_ncc


def _clamp_1000(val: float | int) -> int:
    return max(0, min(1000, int(round(float(val)))))


def _crop_norm_rgb(
    img: Image.Image,
    roi_norm: tuple[int, int, int, int],
) -> Image.Image:
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w <= 0 or h <= 0:
        return rgb
    x1_n, y1_n, x2_n, y2_n = (
        _clamp_1000(roi_norm[0]),
        _clamp_1000(roi_norm[1]),
        _clamp_1000(roi_norm[2]),
        _clamp_1000(roi_norm[3]),
    )
    if x2_n < x1_n:
        x1_n, x2_n = x2_n, x1_n
    if y2_n < y1_n:
        y1_n, y2_n = y2_n, y1_n
    px1 = max(0, min(w - 1, int(round((x1_n / 1000.0) * w))))
    py1 = max(0, min(h - 1, int(round((y1_n / 1000.0) * h))))
    px2 = max(px1 + 1, min(w, int(round((x2_n / 1000.0) * w))))
    py2 = max(py1 + 1, min(h, int(round((y2_n / 1000.0) * h))))
    return rgb.crop((px1, py1, px2, py2))


def roi_mean_rgb(
    img: Image.Image,
    roi_norm: tuple[int, int, int, int],
) -> tuple[float, float, float]:
    """Compute the mean ``(R, G, B)`` values in ``0.0..255.0`` inside ``roi_norm``."""
    crop = _crop_norm_rgb(img, roi_norm)
    arr = np.asarray(crop, dtype=np.float32)
    if arr.size == 0:
        return (0.0, 0.0, 0.0)
    means = arr.reshape(-1, 3).mean(axis=0)
    return (float(means[0]), float(means[1]), float(means[2]))


def roi_mad(
    img_a: Image.Image,
    img_b: Image.Image,
    roi_norm: tuple[int, int, int, int] = (0, 0, 1000, 1000),
) -> float:
    """Compute Mean Absolute Difference (``0.0..255.0``) between two frames inside ``roi_norm``."""
    crop_a = _crop_norm_rgb(img_a, roi_norm)
    crop_b = _crop_norm_rgb(img_b, roi_norm)
    if crop_b.size != crop_a.size:
        crop_b = crop_b.resize(crop_a.size, Image.Resampling.BILINEAR)
    arr_a = np.asarray(crop_a, dtype=np.float32)
    arr_b = np.asarray(crop_b, dtype=np.float32)
    if arr_a.size == 0 or arr_b.size == 0:
        return 0.0
    return float(np.mean(np.abs(arr_a - arr_b)))


def template_ncc_score(
    img: Image.Image,
    template_img: Image.Image,
    roi_norm: tuple[int, int, int, int] | None = None,
) -> float:
    """Compute pure-NumPy NCC score for ``template_img`` inside ``img`` (optionally bounded by ``roi_norm``)."""
    try:
        _matched, score, _cx, _cy = match_patch_ncc(
            img,
            template_img,
            roi_norm=roi_norm,
            threshold=0.0,
        )
        return float(score)
    except Exception:  # noqa: BLE001
        return 0.0


class MultiFrameVoter:
    """Sliding-window majority voter that suppresses single-frame UI flicker."""

    def __init__(self, window: int = 3, min_votes: int = 2) -> None:
        self.window: int = max(1, int(window))
        self.min_votes: int = max(1, min(self.window, int(min_votes)))
        self._history: deque[str | None] = deque(maxlen=self.window)

    def vote(self, label: str | None) -> str | None:
        """Record ``label`` and return the winning non-None label once it reaches ``min_votes``."""
        self._history.append(label)
        counts: Counter[str] = Counter(lbl for lbl in self._history if lbl is not None)
        if not counts:
            return None
        best_label, best_count = counts.most_common(1)[0]
        if best_count >= self.min_votes:
            return best_label
        return None

    def reset(self) -> None:
        """Clear all recorded votes."""
        self._history.clear()


PredicateFn = Callable[
    [Image.Image | None, Image.Image | None, dict[str, Any], float],
    bool,
]
DetectorFn = Callable[
    [Image.Image | None, Image.Image | None, dict[str, Any]],
    bool,
]
PolicyFn = Callable[
    [Image.Image | None, Image.Image | None, dict[str, Any], int],
    tuple[str, dict[str, Any]] | dict[str, Any] | None,
]
SendInputFn = Callable[[str, dict[str, Any]], Any]


@dataclass(slots=True)
class ReflexCondition:
    """Composable local exit or readiness condition evaluated per reflex tick."""

    predicate: PredicateFn | None = None
    state_equals: dict[str, Any] | None = None
    roi_mad_below: float | None = None
    roi_mad_above: float | None = None
    roi_norm: tuple[int, int, int, int] = (0, 0, 1000, 1000)
    template_present: Image.Image | None = None
    template_threshold: float = 0.82
    template_roi_norm: tuple[int, int, int, int] | None = None

    def evaluate(
        self,
        frame_img: Image.Image | None,
        prev_frame_img: Image.Image | None,
        state: dict[str, Any],
        elapsed_s: float,
    ) -> bool:
        """Evaluate all configured sub-conditions with logical AND semantics."""
        has_any = False

        if self.predicate is not None:
            has_any = True
            if not bool(self.predicate(frame_img, prev_frame_img, state, elapsed_s)):
                return False

        if self.state_equals is not None:
            has_any = True
            for key, expected in self.state_equals.items():
                if state.get(key) != expected:
                    return False

        if self.roi_mad_below is not None:
            has_any = True
            if frame_img is None or prev_frame_img is None:
                return False
            if roi_mad(prev_frame_img, frame_img, self.roi_norm) >= self.roi_mad_below:
                return False

        if self.roi_mad_above is not None:
            has_any = True
            if frame_img is None or prev_frame_img is None:
                return False
            if roi_mad(prev_frame_img, frame_img, self.roi_norm) <= self.roi_mad_above:
                return False

        if self.template_present is not None:
            has_any = True
            if frame_img is None:
                return False
            score = template_ncc_score(
                frame_img,
                self.template_present,
                roi_norm=self.template_roi_norm,
            )
            if score < self.template_threshold:
                return False

        return has_any

    def __call__(
        self,
        frame_img: Image.Image | None,
        prev_frame_img: Image.Image | None,
        state: dict[str, Any],
        elapsed_s: float,
    ) -> bool:
        return self.evaluate(frame_img, prev_frame_img, state, elapsed_s)


@dataclass(slots=True)
class ReflexInterruptRule:
    """Explicit high-priority interrupt rule for modals, curtains, loading, or disconnects."""

    name: str
    priority: int
    detector: DetectorFn
    action_kind: str
    action_params: dict[str, Any] = field(default_factory=dict)
    cooldown_s: float = 0.5
    max_triggers: int = 10
    abort_on_trigger: bool = False


@dataclass(slots=True)
class ReflexLoopConfig:
    """Timing, stability, and stuck-detection parameters for ``ReflexLoopEngine``."""

    tick_interval_ms: float = 20.0
    max_duration_s: float = 60.0
    max_ticks: int = 5000
    stuck_mad_threshold: float = 0.5
    stuck_window_ticks: int = 40
    vote_window: int = 3
    vote_min: int = 2


@dataclass(slots=True)
class ReflexLoopResult:
    """Structured telemetry and outcome of a ``ReflexLoopEngine`` run."""

    ok: bool
    stop_reason: str
    ticks: int
    duration_ms: float
    p50_tick_ms: float
    p95_tick_ms: float
    interrupts_fired: list[dict[str, Any]]
    actions_sent: int
    final_state: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the reflex loop result into a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "stop_reason": self.stop_reason,
            "ticks": self.ticks,
            "duration_ms": self.duration_ms,
            "p50_tick_ms": self.p50_tick_ms,
            "p95_tick_ms": self.p95_tick_ms,
            "interrupts_fired": list(self.interrupts_fired),
            "actions_sent": self.actions_sent,
            "final_state": dict(self.final_state),
        }


def _extract_frame_image(frame: Any) -> Image.Image | None:
    if frame is None:
        return None
    if isinstance(frame, Image.Image):
        return frame
    maybe_img = getattr(frame, "image", None)
    if isinstance(maybe_img, Image.Image):
        return maybe_img
    return None


def _parse_policy_action(
    action: tuple[str, dict[str, Any]] | dict[str, Any] | None,
) -> tuple[str, dict[str, Any]] | None:
    if action is None:
        return None
    if isinstance(action, tuple) and len(action) == 2:
        kind, params = action
        if isinstance(kind, str) and kind.strip():
            return kind.strip(), dict(params) if isinstance(params, dict) else {}
        return None
    if isinstance(action, dict):
        kind_raw = action.get("action_kind") or action.get("kind")
        if not isinstance(kind_raw, str) or not kind_raw.strip():
            return None
        params_raw = action.get("action_params")
        if params_raw is None:
            params_raw = action.get("params")
        if isinstance(params_raw, dict):
            return kind_raw.strip(), dict(params_raw)
        extra = {
            k: v
            for k, v in action.items()
            if k not in ("action_kind", "kind", "action_params", "params")
        }
        return kind_raw.strip(), extra
    return None


class ReflexLoopEngine:
    """Pure-local <50 ms tick engine with priority interrupts, voting, and stuck detection."""

    def run(
        self,
        grab_frame_fn: Callable[[], Any],
        send_input_fn: SendInputFn | None,
        *,
        state_fn: Callable[[Image.Image | None], dict[str, Any]] | None = None,
        until_predicate: ReflexCondition | PredicateFn | None = None,
        policy_fn: PolicyFn | None = None,
        interrupts: Sequence[ReflexInterruptRule] = (),
        stop_event: threading.Event | None = None,
        config: ReflexLoopConfig | None = None,
    ) -> ReflexLoopResult:
        """Execute the local reflex loop until ``until_predicate``, interrupt abort, stuck, or budget."""
        cfg = config if config is not None else ReflexLoopConfig()
        sorted_rules = sorted(interrupts, key=lambda r: r.priority, reverse=True)
        trigger_counts: list[int] = [0] * len(sorted_rules)
        last_trigger_ts: list[float] = [-1e9] * len(sorted_rules)

        voter = MultiFrameVoter(window=cfg.vote_window, min_votes=cfg.vote_min)
        tick_latencies_ms: list[float] = []
        interrupts_fired: list[dict[str, Any]] = []
        actions_sent = 0
        ticks = 0
        consecutive_stuck = 0
        prev_img: Image.Image | None = None
        prev_state: dict[str, Any] | None = None
        final_state: dict[str, Any] = {}
        ok = False
        stop_reason = "max_ticks"

        loop_start = time.perf_counter()

        while True:
            if stop_event is not None and stop_event.is_set():
                ok = False
                stop_reason = "stop_event"
                break

            now_pre = time.perf_counter()
            elapsed_s = now_pre - loop_start
            if elapsed_s >= cfg.max_duration_s:
                ok = False
                stop_reason = "timeout"
                break
            if ticks >= cfg.max_ticks:
                ok = False
                stop_reason = "max_ticks"
                break

            tick_start = time.perf_counter()
            ticks += 1

            raw_frame = grab_frame_fn()
            frame_img = _extract_frame_image(raw_frame)
            state: dict[str, Any] = (
                dict(state_fn(frame_img)) if state_fn is not None else {}
            )
            final_state = state

            elapsed_tick_s = time.perf_counter() - loop_start
            if until_predicate is not None:
                if isinstance(until_predicate, ReflexCondition):
                    matched = until_predicate.evaluate(
                        frame_img, prev_img, state, elapsed_tick_s
                    )
                else:
                    matched = bool(
                        until_predicate(frame_img, prev_img, state, elapsed_tick_s)
                    )
                voted = voter.vote("ready" if matched else None)
                if voted == "ready":
                    tick_latencies_ms.append((time.perf_counter() - tick_start) * 1000.0)
                    ok = True
                    stop_reason = "condition_met"
                    break

            interrupt_fired_this_tick = False
            abort_reason: str | None = None
            now_int = time.perf_counter()
            for idx, rule in enumerate(sorted_rules):
                if trigger_counts[idx] >= rule.max_triggers:
                    continue
                if (now_int - last_trigger_ts[idx]) < rule.cooldown_s:
                    continue
                if bool(rule.detector(frame_img, prev_img, state)):
                    trigger_counts[idx] += 1
                    last_trigger_ts[idx] = now_int
                    interrupt_fired_this_tick = True
                    interrupts_fired.append(
                        {
                            "name": rule.name,
                            "priority": rule.priority,
                            "tick": ticks,
                            "elapsed_ms": round((now_int - loop_start) * 1000.0, 2),
                            "action_kind": rule.action_kind,
                            "action_params": dict(rule.action_params),
                            "aborted": rule.abort_on_trigger,
                        }
                    )
                    if rule.action_kind and send_input_fn is not None:
                        send_input_fn(rule.action_kind, dict(rule.action_params))
                        actions_sent += 1
                    if rule.abort_on_trigger:
                        abort_reason = f"interrupt_abort:{rule.name}"
                    break

            if abort_reason is not None:
                tick_latencies_ms.append((time.perf_counter() - tick_start) * 1000.0)
                ok = False
                stop_reason = abort_reason
                break

            if not interrupt_fired_this_tick and policy_fn is not None:
                raw_action = policy_fn(frame_img, prev_img, state, ticks)
                parsed_action = _parse_policy_action(raw_action)
                if parsed_action is not None and send_input_fn is not None:
                    kind, params = parsed_action
                    send_input_fn(kind, params)
                    actions_sent += 1

            if cfg.stuck_window_ticks > 0:
                state_changed = prev_state is not None and state != prev_state
                if interrupt_fired_this_tick or state_changed:
                    consecutive_stuck = 0
                elif prev_img is not None and frame_img is not None:
                    mad = roi_mad(prev_img, frame_img)
                    if mad < cfg.stuck_mad_threshold:
                        consecutive_stuck += 1
                    else:
                        consecutive_stuck = 0
                if consecutive_stuck >= cfg.stuck_window_ticks:
                    tick_latencies_ms.append((time.perf_counter() - tick_start) * 1000.0)
                    ok = False
                    stop_reason = "stuck"
                    break

            tick_elapsed_s = time.perf_counter() - tick_start
            tick_latencies_ms.append(tick_elapsed_s * 1000.0)
            prev_img = frame_img
            prev_state = dict(state)

            sleep_s = (cfg.tick_interval_ms / 1000.0) - tick_elapsed_s
            if sleep_s > 0.0:
                if stop_event is not None:
                    if stop_event.wait(sleep_s):
                        ok = False
                        stop_reason = "stop_event"
                        break
                else:
                    time.sleep(sleep_s)

        duration_ms = round((time.perf_counter() - loop_start) * 1000.0, 2)
        if tick_latencies_ms:
            arr = np.asarray(tick_latencies_ms, dtype=np.float64)
            p50_ms = round(float(np.percentile(arr, 50)), 3)
            p95_ms = round(float(np.percentile(arr, 95)), 3)
        else:
            p50_ms = 0.0
            p95_ms = 0.0

        return ReflexLoopResult(
            ok=ok,
            stop_reason=stop_reason,
            ticks=ticks,
            duration_ms=duration_ms,
            p50_tick_ms=p50_ms,
            p95_tick_ms=p95_ms,
            interrupts_fired=interrupts_fired,
            actions_sent=actions_sent,
            final_state=final_state,
        )

    def wait_for_state(
        self,
        grab_frame_fn: Callable[[], Any],
        send_input_fn: SendInputFn | None = None,
        *,
        ready_predicate: ReflexCondition | PredicateFn,
        state_fn: Callable[[Image.Image | None], dict[str, Any]] | None = None,
        interrupts: Sequence[ReflexInterruptRule] = (),
        timeout_s: float = 30.0,
        poll_interval_ms: float = 25.0,
        vote_window: int = 2,
        stop_event: threading.Event | None = None,
    ) -> ReflexLoopResult:
        """Event-driven state wait that replaces blind ``sleep(N)`` loops."""
        eff_window = max(1, int(vote_window))
        eff_interval = max(1.0, float(poll_interval_ms))
        est_ticks = max(100, int((max(0.1, float(timeout_s)) * 1000.0) / eff_interval) + 100)
        cfg = ReflexLoopConfig(
            tick_interval_ms=eff_interval,
            max_duration_s=max(0.0, float(timeout_s)),
            max_ticks=est_ticks,
            stuck_mad_threshold=0.0,
            stuck_window_ticks=0,
            vote_window=eff_window,
            vote_min=eff_window,
        )
        return self.run(
            grab_frame_fn,
            send_input_fn,
            state_fn=state_fn,
            until_predicate=ready_predicate,
            policy_fn=None,
            interrupts=interrupts,
            stop_event=stop_event,
            config=cfg,
        )


__all__ = [
    "DetectorFn",
    "MultiFrameVoter",
    "PolicyFn",
    "PredicateFn",
    "ReflexCondition",
    "ReflexInterruptRule",
    "ReflexLoopConfig",
    "ReflexLoopEngine",
    "ReflexLoopResult",
    "SendInputFn",
    "roi_mad",
    "roi_mean_rgb",
    "template_ncc_score",
]
