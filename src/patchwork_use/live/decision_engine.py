"""Gemini Decision 2 (``gemini-decision-2``) real-time frame router and MP4 clip QA auditor.

Features:
- Uses ``google-genai >= 3.1.0`` ``v1beta`` ``client.decisions.create(...)`` API.
- Always attempts ``tier="free"`` first and automatically falls back to ``tier="paid"``
  ONLY on exception (429 / TPM / quota / API error).
- Keeps persistent ``genai.Client`` instances per tier for warm HTTP/2 keep-alive.
- Records every API call to ``api_usage_v2.json`` via thread-safe ``record_v2_api_usage``.
- Never logs or prints raw API keys.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import random
import threading
import time
from typing import Any, Literal

from ..core.config import (
    ApiKeyResolver,
    KeyTier,
    default_work_home,
    normalize_proxy_env,
    resolve_api_key,
)
from ..core.grounding import is_quota_or_transient_error
from .video_recorder import TimeSlicePacket

_USAGE_LOCK = threading.Lock()

NEGATIVE_AUDIT_QUESTIONS: frozenset[str] = frozenset(
    {
        "transient_error_toast",
        "void_fall_or_oob",
        "black_screen_freeze",
        "loading_stuck",
        "missing_texture_or_art",
        "ui_unresponsive_or_stuck",
        "red_dot_unresolved",
        "server_desync_or_rubberband",
        "render_artifact_or_flicker",
    }
)

DEFAULT_SCREEN_STATES: dict[str, str] = {
    "3d_world": "Active primary interactive canvas or 3D viewport with HUD/controls visible.",
    "loading": "Loading screen, progress bar, spinner, or transition splash.",
    "dialogue": "Modal dialogue, notification prompt, or subtitle sequence.",
    "combat": "Active high-frequency real-time interaction or action viewport.",
    "menu_ui": "Inventory, mail, settings, dashboard, form, or full-screen menu.",
    "popup_error": "Error dialog, network disconnect, crash notice, or warning toast.",
    "black_or_blank": "Completely black, white, frozen blank, or unrendered screen.",
    "login_title": "Title screen, login prompt, server selection, or start button.",
    "other": "Any other application screen not covered above.",
}

DEFAULT_ACTIVITY_STATES: dict[str, str] = {
    "3d_exploration": "Primary interactive navigation, viewport movement, or object interaction.",
    "combat": "High-frequency real-time action or continuous input loop.",
    "dialogue_cutscene": "Guided dialogue, walkthrough modal, or scripted playback.",
    "menu_management": "Settings, inventory, mail, forms, dashboard, or UI menus.",
    "loading_transition": "Mostly loading screens or view transitions.",
    "login_boot": "Boot sequence, title screen, or login prompt.",
    "error_or_stuck": "Dominated by error dialogs, freezes, or blank screens.",
}


def default_usage_path() -> Path:
    return default_work_home() / "api_usage_v2.json"


def record_v2_api_usage(
    usage_path: Path,
    *,
    model: str,
    tier_used: str,
    fallback_reason: str = "",
    ok: bool = True,
    latency_ms: float = 0.0,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Thread-safely record one v2 API call into ``usage_path`` (JSON)."""
    path = Path(usage_path)
    event: dict[str, Any] = {
        "ts": round(time.time(), 3),
        "model": model,
        "tier_used": tier_used,
        "fallback_reason": fallback_reason,
        "ok": bool(ok),
        "latency_ms": round(float(latency_ms), 2),
        "meta": dict(meta) if meta is not None else {},
    }

    with _USAGE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any]
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                data = loaded if isinstance(loaded, dict) else {}
            except (OSError, json.JSONDecodeError):
                data = {}
        else:
            data = {}

        data.setdefault("total_calls", 0)
        data.setdefault("ok_calls", 0)
        data.setdefault("failed_calls", 0)
        data.setdefault("by_model", {})
        data.setdefault("by_tier", {})
        data.setdefault("events", [])

        data["total_calls"] = int(data["total_calls"]) + 1
        if ok:
            data["ok_calls"] = int(data["ok_calls"]) + 1
        else:
            data["failed_calls"] = int(data["failed_calls"]) + 1

        by_model = data["by_model"]
        if isinstance(by_model, dict):
            by_model[model] = int(by_model.get(model, 0)) + 1

        by_tier = data["by_tier"]
        if isinstance(by_tier, dict):
            by_tier[tier_used] = int(by_tier.get(tier_used, 0)) + 1

        events = data["events"]
        if isinstance(events, list):
            events.append(event)
            if len(events) > 2000:
                del events[:-2000]

        tmp_path = path.with_suffix(f"{path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        last_perm_err: PermissionError | None = None
        for attempt in range(4):
            try:
                os.replace(tmp_path, path)
                last_perm_err = None
                break
            except PermissionError as exc:
                last_perm_err = exc
                if attempt < 3:
                    time.sleep(0.02 * (attempt + 1))
        if last_perm_err is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise last_perm_err

    return event


VALID_MEDIA_RESOLUTIONS: frozenset[str] = frozenset({"low", "medium", "high", "ultra_high"})
TIE_FALLBACK_KEY: str = "tie_indistinguishable"
ShiftMode = Literal["none", "reverse_2", "circular_full"]
ComparisonAggregator = Literal["plackett_luce", "bws"]


def make_text_part(text: str) -> dict[str, Any]:
    """Build a standard Decisions API ``text`` content block."""
    return {"type": "text", "text": str(text)}


def make_image_part(
    data_or_path: bytes | str | Path,
    *,
    mime_type: str = "image/jpeg",
    resolution: str | None = None,
) -> dict[str, Any]:
    """Build a standard Decisions API ``image`` content block with optional ``resolution``.

    ``data_or_path`` may be raw image bytes, a base64-encoded string, or a filesystem ``Path``.
    """
    if resolution is not None and resolution not in VALID_MEDIA_RESOLUTIONS:
        raise ValueError(
            f"Unsupported image resolution {resolution!r}; expected one of {sorted(VALID_MEDIA_RESOLUTIONS)}"
        )
    if isinstance(data_or_path, Path):
        raw = data_or_path.read_bytes()
        b64 = base64.b64encode(raw).decode("ascii")
    elif isinstance(data_or_path, bytes):
        b64 = base64.b64encode(data_or_path).decode("ascii")
    elif isinstance(data_or_path, str):
        b64 = data_or_path
    else:
        raise TypeError(f"Unsupported image input type: {type(data_or_path).__name__}")
    part: dict[str, Any] = {"type": "image", "mime_type": mime_type, "data": b64}
    if resolution is not None:
        part["resolution"] = resolution
    return part


def _validate_input_payload(input_payload: Sequence[dict[str, Any]]) -> None:
    """Reject invalid Decisions API media-resolution combinations before making a network call."""
    for idx, block in enumerate(input_payload):
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type", ""))
        res = block.get("resolution")
        if res is None:
            continue
        if res not in VALID_MEDIA_RESOLUTIONS:
            raise ValueError(
                f"Block {idx} ({btype}) has invalid resolution {res!r}; "
                f"expected one of {sorted(VALID_MEDIA_RESOLUTIONS)}"
            )
        if btype == "audio":
            raise ValueError(f"Block {idx}: audio content does not support 'resolution'")
        if res == "ultra_high" and btype != "image":
            raise ValueError(
                f"Block {idx} ({btype}): resolution='ultra_high' is image-only on gemini-decision-2"
            )


def _extract_usage(response: Any) -> dict[str, int]:
    """Extract normalized token usage counters from a Decisions API response."""
    raw_usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    if raw_usage is None:
        return {"image_tokens": 0, "text_tokens": 0, "total_input_tokens": 0, "total_output_tokens": 0}
    if isinstance(raw_usage, dict):
        modalities = raw_usage.get("input_tokens_by_modality") or []
        total_in = int(raw_usage.get("total_input_tokens") or 0)
        total_out = int(raw_usage.get("total_output_tokens") or 0)
    else:
        modalities = getattr(raw_usage, "input_tokens_by_modality", None) or []
        total_in = int(getattr(raw_usage, "total_input_tokens", 0) or 0)
        total_out = int(getattr(raw_usage, "total_output_tokens", 0) or 0)
    img_tok = 0
    txt_tok = 0
    for item in modalities:
        if isinstance(item, dict):
            mod = str(item.get("modality", ""))
            toks = int(item.get("tokens") or 0)
        else:
            mod = str(getattr(item, "modality", ""))
            toks = int(getattr(item, "tokens", 0) or 0)
        if mod == "image":
            img_tok += toks
        elif mod == "text":
            txt_tok += toks
    if total_in == 0 and (img_tok or txt_tok):
        total_in = img_tok + txt_tok
    return {
        "image_tokens": img_tok,
        "text_tokens": txt_tok,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
    }


def _serialize_answer(raw: Any) -> dict[str, Any]:
    """Normalize a ``NoulAnswer`` / ``ChoiceAnswer`` / ``ScoreAnswer`` or dict to plain JSON dict."""
    if isinstance(raw, dict):
        out: dict[str, Any] = dict(raw)
        if "noul" in out and out["noul"] is not None:
            out["noul"] = float(out["noul"])
        if "score" in out and out["score"] is not None:
            out["score"] = float(out["score"])
        if "confidence" in out and out["confidence"] is not None:
            out["confidence"] = float(out["confidence"])
        if isinstance(out.get("legend"), dict):
            out["legend"] = {str(k): str(v) for k, v in out["legend"].items()}
        if isinstance(out.get("probabilities"), dict):
            out["probabilities"] = {str(k): float(v) for k, v in out["probabilities"].items()}
        return out

    ans_type = getattr(raw, "type", None)
    if ans_type is None:
        if hasattr(raw, "noul"):
            ans_type = "noul"
        elif hasattr(raw, "choice"):
            ans_type = "choice"
        elif hasattr(raw, "score"):
            ans_type = "score"
        else:
            ans_type = "unknown"

    result: dict[str, Any] = {"type": str(ans_type)}
    conf = getattr(raw, "confidence", None)
    if conf is not None:
        result["confidence"] = float(conf)

    if hasattr(raw, "noul") and getattr(raw, "noul") is not None:
        result["noul"] = float(getattr(raw, "noul"))
    if hasattr(raw, "choice") and getattr(raw, "choice") is not None:
        result["choice"] = str(getattr(raw, "choice"))
    if hasattr(raw, "score") and getattr(raw, "score") is not None:
        result["score"] = float(getattr(raw, "score"))
    legend = getattr(raw, "legend", None)
    if isinstance(legend, dict):
        result["legend"] = {str(k): str(v) for k, v in legend.items()}
    probs = getattr(raw, "probabilities", None)
    if isinstance(probs, dict):
        result["probabilities"] = {str(k): float(v) for k, v in probs.items()}
    return result


def _extract_answers_map(response: Any) -> dict[str, dict[str, Any]]:
    raw_answers = response.get("answers", {}) if isinstance(response, dict) else getattr(response, "answers", None)
    if not isinstance(raw_answers, dict):
        return {}
    return {str(k): _serialize_answer(v) for k, v in raw_answers.items()}


def _normalize_extra_questions(extra_questions: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize ``extra_questions`` so plain ``str`` values become valid ``noul`` binary questions."""
    if not extra_questions:
        return {}
    normalized: dict[str, Any] = {}
    for k, v in extra_questions.items():
        if isinstance(v, str):
            normalized[str(k)] = {"type": "noul", "instructions": v}
        else:
            normalized[str(k)] = v
    return normalized


def _build_frame_questions(
    extra_questions: dict[str, Any] | None = None,
    *,
    screen_states: dict[str, str] | None = None,
) -> dict[str, Any]:
    criteria = dict(screen_states) if screen_states is not None else dict(DEFAULT_SCREEN_STATES)
    questions: dict[str, Any] = {
        "screen_state": {
            "type": "choice",
            "instructions": "Classify the primary application screen state shown in this frame.",
            "criteria": criteria,
        },
        "in_3d_world": {
            "type": "noul",
            "instructions": "Is the application currently in its primary interactive viewport with normal HUD/controls?",
        },
        "is_loading": {
            "type": "noul",
            "instructions": "Is the application currently showing a loading screen, spinner, or view transition?",
        },
        "has_error_popup": {
            "type": "noul",
            "instructions": "Is there any error popup, disconnect dialog, exception code, or red error toast visible?",
        },
        "has_red_dot": {
            "type": "noul",
            "instructions": "Are there unread notification badges or action indicators visible on UI buttons?",
        },
        "in_combat": {
            "type": "noul",
            "instructions": "Is a high-frequency real-time interaction or active action sequence running right now?",
        },
        "is_dialogue": {
            "type": "noul",
            "instructions": "Is a dialogue box, modal prompt, or interactive choice overlay currently active?",
        },
        "visual_quality": {
            "type": "score",
            "instructions": "Rate overall visual rendering integrity and UI clarity of this frame from 1 to 5.",
            "criteria": [
                "1: Broken rendering, black screen, severe artifacting, or fatal error dialog",
                "2: Major missing assets, clipped/overlapping UI, or frozen transition",
                "3: Usable but minor visual glitches, pop-in, or cluttered overlays",
                "4: Clean rendering and legible UI with minor imperfections",
                "5: Crisp, completely intact rendering and responsive UI",
            ],
        },
    }
    if extra_questions:
        questions.update(_normalize_extra_questions(extra_questions))
    return questions


def _build_video_audit_questions(
    stage_goal: str = "",
    extra_questions: dict[str, Any] | None = None,
    *,
    activity_states: dict[str, str] | None = None,
) -> dict[str, Any]:
    goal_clause = f" Stage goal: {stage_goal}" if stage_goal.strip() else ""
    criteria = dict(activity_states) if activity_states is not None else dict(DEFAULT_ACTIVITY_STATES)
    questions: dict[str, Any] = {
        "transient_error_toast": {
            "type": "noul",
            "instructions": "Did any error toast, network warning, failure banner, or exception popup appear at any point in the clip?",
        },
        "void_fall_or_oob": {
            "type": "noul",
            "instructions": "Did the viewport clip out of bounds, lose geometry, or enter an empty unrendered void?",
        },
        "black_screen_freeze": {
            "type": "noul",
            "instructions": "Did the video suffer a prolonged black screen or completely frozen frame sequence?",
        },
        "loading_stuck": {
            "type": "noul",
            "instructions": "Was the application stuck on a loading screen or infinite spinner without completing?",
        },
        "missing_texture_or_art": {
            "type": "noul",
            "instructions": "Were there missing textures (magenta/checkerboard/white placeholders), broken icons, or missing UI assets?",
        },
        "ui_unresponsive_or_stuck": {
            "type": "noul",
            "instructions": "Did clicks or inputs appear to have no effect, leaving a menu or modal stuck?",
        },
        "red_dot_unresolved": {
            "type": "noul",
            "instructions": "Did a notification badge or claimable indicator remain unresolved despite interaction?",
        },
        "server_desync_or_rubberband": {
            "type": "noul",
            "instructions": "Was there visible state desync, snap-back, stale counters, or backend synchronization failure?",
        },
        "render_artifact_or_flicker": {
            "type": "noul",
            "instructions": "Were there severe rendering artifacts, Z-fighting, flickering geometry, or corrupted visuals?",
        },
        "stage_goal_progressed": {
            "type": "noul",
            "instructions": f"Did the workflow make meaningful forward progress during this clip?{goal_clause}",
        },
        "screen_primary_category": {
            "type": "choice",
            "instructions": "What was the dominant screen category across this video clip?",
            "criteria": criteria,
        },
        "visual_integrity_score": {
            "type": "score",
            "instructions": "Rate overall visual & functional QA integrity of this recorded clip from 1 to 5.",
            "criteria": [
                "1: Critical defect (crash, black freeze, fatal error dialog)",
                "2: Major defect (stuck loading, unresponsive UI, severe missing assets/desync)",
                "3: Moderate defect (transient error toast, minor glitches, or stalled progress)",
                "4: Good quality with only minor cosmetic imperfections",
                "5: Flawless execution, clean rendering, and clear forward progress",
            ],
        },
    }
    if extra_questions:
        questions.update(_normalize_extra_questions(extra_questions))
    return questions


@dataclass(slots=True)
class ScoreDistributionStats:
    """Rich distribution statistics extracted from a Decision 2 ``score`` answer."""

    expected_raw: float
    expected_mapped: float | None
    std_dev: float
    spread_confidence: float
    max_level_prob: float
    tail_prob: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "expected_raw": round(self.expected_raw, 4),
            "expected_mapped": round(self.expected_mapped, 4) if self.expected_mapped is not None else None,
            "std_dev": round(self.std_dev, 4),
            "spread_confidence": round(self.spread_confidence, 4),
            "max_level_prob": round(self.max_level_prob, 4),
            "tail_prob": round(self.tail_prob, 4) if self.tail_prob is not None else None,
        }


def summarize_score_answer(
    ans: dict[str, Any],
    *,
    level_values: Sequence[float] | None = None,
    tail_threshold: int | None = None,
) -> ScoreDistributionStats:
    """Compute expectation, spread, native clustering confidence, and tail mass from a ``score`` answer."""
    raw_probs = ans.get("probabilities") or {}
    parsed: dict[int, float] = {}
    for k, v in raw_probs.items():
        try:
            parsed[int(k)] = float(v)
        except (TypeError, ValueError):
            continue
    spread_conf = float(ans.get("confidence", 0.0) or 0.0)
    if not parsed:
        raw_score = float(ans.get("score", 0.0) or 0.0)
        return ScoreDistributionStats(
            expected_raw=raw_score,
            expected_mapped=None,
            std_dev=0.0,
            spread_confidence=spread_conf,
            max_level_prob=0.0,
            tail_prob=None,
        )
    keys = sorted(parsed.keys())
    e_raw = sum(k * parsed[k] for k in keys)
    var_raw = sum(((k - e_raw) ** 2) * parsed[k] for k in keys)
    max_p = max(parsed.values())
    e_mapped: float | None = None
    if level_values is not None and max(keys) < len(level_values) and min(keys) >= 0:
        e_mapped = sum(float(level_values[k]) * parsed[k] for k in keys)
    tail_p: float | None = None
    if tail_threshold is not None:
        tail_p = sum(parsed[k] for k in keys if k >= tail_threshold)
    return ScoreDistributionStats(
        expected_raw=e_raw,
        expected_mapped=e_mapped,
        std_dev=math.sqrt(max(0.0, var_raw)),
        spread_confidence=spread_conf,
        max_level_prob=max_p,
        tail_prob=tail_p,
    )


@dataclass(slots=True)
class GateRoutingResult:
    """Result of asymmetric 3-zone routing over calibrated ``noul`` hard gates."""

    action: Literal["auto_reject", "escalate_gray", "pass"]
    rejected_gates: list[str]
    gray_gates: list[str]
    skipped_gates: list[str]
    escalation_reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "rejected_gates": list(self.rejected_gates),
            "gray_gates": list(self.gray_gates),
            "skipped_gates": list(self.skipped_gates),
            "escalation_reasons": list(self.escalation_reasons),
        }


def route_noul_gates(
    answers: dict[str, dict[str, Any]],
    gates: Sequence[str],
    *,
    reject_threshold: float = 0.25,
    pass_threshold: float = 0.70,
    skip_gates: Sequence[str] = (),
    escalate_on_low_score_conf: dict[str, float] | None = None,
) -> GateRoutingResult:
    """Route an item into ``auto_reject``, ``escalate_gray``, or ``pass`` using asymmetric thresholds.

    - Skipped gates (e.g. occluded/turned views) never trigger ``auto_reject`` and are logged in ``skipped_gates``.
    - If ``escalate_on_low_score_conf`` maps ``score_question_id -> min_confidence``, any passing item
      with a spread-aware ``confidence`` below that floor is escalated to ``escalate_gray``.
    """
    skip_set = {str(g) for g in skip_gates}
    rejected: list[str] = []
    gray: list[str] = []
    skipped: list[str] = []
    reasons: list[str] = []

    for g in gates:
        if g in skip_set:
            skipped.append(g)
            reasons.append(f"skipped:{g}")
            continue
        ans = answers.get(g)
        if not ans or "noul" not in ans:
            gray.append(g)
            reasons.append(f"missing:{g}")
            continue
        p = float(ans["noul"])
        if p < reject_threshold:
            rejected.append(g)
        elif p < pass_threshold:
            gray.append(g)

    if rejected:
        return GateRoutingResult(
            action="auto_reject",
            rejected_gates=rejected,
            gray_gates=gray,
            skipped_gates=skipped,
            escalation_reasons=reasons,
        )

    if escalate_on_low_score_conf:
        for qid, min_conf in escalate_on_low_score_conf.items():
            s_ans = answers.get(qid)
            if isinstance(s_ans, dict) and s_ans.get("confidence") is not None:
                conf = float(s_ans["confidence"])
                if conf < float(min_conf):
                    reasons.append(f"low_score_conf:{qid}={conf:.3f}<{float(min_conf):.3f}")

    if gray or skipped or any(r.startswith("low_score_conf:") for r in reasons):
        return GateRoutingResult(
            action="escalate_gray",
            rejected_gates=[],
            gray_gates=gray,
            skipped_gates=skipped,
            escalation_reasons=reasons,
        )

    return GateRoutingResult(
        action="pass",
        rejected_gates=[],
        gray_gates=[],
        skipped_gates=[],
        escalation_reasons=[],
    )


def fit_plackett_luce(
    items: Sequence[str],
    matches: Sequence[tuple[dict[str, float], dict[str, float]]],
    *,
    regularization: float = 0.05,
    max_iters: int = 120,
) -> dict[str, float]:
    """Fit centered log-strength ratings via MM updates over soft ``(best_probs, worst_probs)`` tuples."""
    unique_items = list(dict.fromkeys(str(x) for x in items))
    n = len(unique_items)
    if n == 0:
        return {}
    if n == 1:
        return {unique_items[0]: 0.0}

    idx = {name: i for i, name in enumerate(unique_items)}
    w_tot = [0.0] * n
    pair_n: dict[tuple[int, int], float] = {}
    for best_probs, worst_probs in matches:
        keys = [k for k in set(best_probs) | set(worst_probs) if k in idx]
        for a in keys:
            for b in keys:
                if a == b:
                    continue
                weight = float(best_probs.get(a, 0.0)) + float(worst_probs.get(b, 0.0))
                if weight <= 0.0:
                    continue
                ia, ib = idx[a], idx[b]
                w_tot[ia] += weight
                pk = (min(ia, ib), max(ia, ib))
                pair_n[pk] = pair_n.get(pk, 0.0) + weight

    reg = max(1e-6, float(regularization))
    strengths = [1.0] * n
    for _ in range(max(1, int(max_iters))):
        updated = [0.0] * n
        for i in range(n):
            denom = reg / (strengths[i] + 1.0)
            for j in range(n):
                if i == j:
                    continue
                nij = pair_n.get((min(i, j), max(i, j)), 0.0)
                if nij > 0.0:
                    denom += nij / (strengths[i] + strengths[j])
            updated[i] = (w_tot[i] + reg) / max(denom, 1e-12)
        log_mean = sum(math.log(max(x, 1e-12)) for x in updated) / n
        scale = math.exp(-log_mean)
        strengths = [x * scale for x in updated]

    return {unique_items[i]: round(math.log(max(strengths[i], 1e-12)), 4) for i in range(n)}


@dataclass(slots=True)
class DecisionResult:
    """Generic result returned by :meth:`GeminiDecision2Engine.evaluate_decision`."""

    ok: bool
    tier_used: str
    fallback_reason: str
    latency_ms: float
    answers: dict[str, dict[str, Any]]
    usage: dict[str, int]
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tier_used": self.tier_used,
            "fallback_reason": self.fallback_reason,
            "latency_ms": round(self.latency_ms, 2),
            "answers": dict(self.answers),
            "usage": dict(self.usage),
            "error": self.error,
        }


@dataclass(slots=True)
class CandidateComparisonResult:
    """Position-debiased multi-candidate comparison result from :meth:`GeminiDecision2Engine.compare_candidates`."""

    ok: bool
    shift_mode: str
    passes_completed: int
    tier_used: str
    total_latency_ms: float
    total_input_tokens: int
    ranking: list[dict[str, Any]]
    scores_by_question: dict[str, dict[str, float]]
    position_bias_diagnostics: dict[str, dict[str, float]]
    tie_rate: dict[str, float]
    order_flip_rate: dict[str, float]
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "shift_mode": self.shift_mode,
            "passes_completed": self.passes_completed,
            "tier_used": self.tier_used,
            "total_latency_ms": round(self.total_latency_ms, 2),
            "total_input_tokens": self.total_input_tokens,
            "ranking": list(self.ranking),
            "scores_by_question": dict(self.scores_by_question),
            "position_bias_diagnostics": dict(self.position_bias_diagnostics),
            "tie_rate": dict(self.tie_rate),
            "order_flip_rate": dict(self.order_flip_rate),
            "error": self.error,
        }


@dataclass(slots=True)
class EscalatedDecisionResult:
    """Two-pass decision result pairing a fast Pass 1 with optional high-resolution Pass 2 escalation."""

    pass1: DecisionResult
    pass2: DecisionResult | None
    final: DecisionResult
    routing: GateRoutingResult
    escalated: bool
    escalate_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pass1": self.pass1.to_dict(),
            "pass2": self.pass2.to_dict() if self.pass2 is not None else None,
            "final": self.final.to_dict(),
            "routing": self.routing.to_dict(),
            "escalated": self.escalated,
            "escalate_reason": self.escalate_reason,
        }


@dataclass(slots=True)
class SwissComparisonResult:
    """Global Plackett-Luce ranking across overlapping multi-round Swiss comparison groups."""

    ok: bool
    rounds_completed: int
    total_matches: int
    total_calls: int
    total_latency_ms: float
    total_input_tokens: int
    ranking: list[dict[str, Any]]
    plackett_luce: dict[str, float]
    matches: list[dict[str, Any]]
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "rounds_completed": self.rounds_completed,
            "total_matches": self.total_matches,
            "total_calls": self.total_calls,
            "total_latency_ms": round(self.total_latency_ms, 2),
            "total_input_tokens": self.total_input_tokens,
            "ranking": list(self.ranking),
            "plackett_luce": dict(self.plackett_luce),
            "matches": list(self.matches),
            "error": self.error,
        }


@dataclass(slots=True)
class VideoAuditReport:
    """Structured result of auditing one recorded MP4 ``TimeSlicePacket`` with Gemini Decision 2."""

    segment_id: str
    stage_id: str
    clip_path: str
    tier_used: str
    fallback_reason: str
    latency_ms: float
    answers: dict[str, dict[str, Any]]
    anomalies: list[dict[str, Any]]
    visual_score: float
    passed: bool
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "stage_id": self.stage_id,
            "clip_path": self.clip_path,
            "tier_used": self.tier_used,
            "fallback_reason": self.fallback_reason,
            "latency_ms": round(self.latency_ms, 2),
            "answers": dict(self.answers),
            "anomalies": list(self.anomalies),
            "visual_score": self.visual_score,
            "passed": self.passed,
            "error": self.error,
        }


class GeminiDecision2Engine:
    """Persistent-client Gemini Decision 2 wrapper with free-first -> paid fallback."""

    def __init__(
        self,
        *,
        env_file: Path | None = None,
        usage_path: Path | None = None,
        model: str = "gemini-decision-2",
        api_version: str = "v1beta",
        client_factory: Callable[[KeyTier], Any] | None = None,
        api_key_resolver: ApiKeyResolver | None = None,
        default_proxy: str | None = None,
        screen_states: dict[str, str] | None = None,
        activity_states: dict[str, str] | None = None,
        budget_controller: Any | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self.env_file = env_file
        self.usage_path = Path(usage_path) if usage_path is not None else default_usage_path()
        self.model = model
        self.api_version = api_version
        self._client_factory = client_factory
        self._api_key_resolver: ApiKeyResolver = (
            api_key_resolver if api_key_resolver is not None else resolve_api_key
        )
        self._default_proxy = default_proxy
        self._screen_states = dict(screen_states) if screen_states is not None else None
        self._activity_states = dict(activity_states) if activity_states is not None else None
        self.budget_controller: Any | None = budget_controller
        self.timeout_s: float | None = float(timeout_s) if timeout_s is not None else None
        self._clients: dict[KeyTier, Any] = {}
        self._client_lock = threading.Lock()

    def _get_client(self, tier: KeyTier) -> Any:
        with self._client_lock:
            existing = self._clients.get(tier)
            if existing is not None:
                return existing

            normalize_proxy_env(self._default_proxy)
            if self._client_factory is not None:
                client = self._client_factory(tier)
            else:
                from google import genai  # type: ignore[import-not-found]

                api_key, _source = self._api_key_resolver(tier, self.env_file)
                http_opts: Any = {"api_version": self.api_version}
                if self.timeout_s is not None and self.timeout_s > 0:
                    http_opts["timeout"] = int(round(self.timeout_s * 1000.0))
                client = genai.Client(
                    api_key=api_key,
                    http_options=http_opts,
                )
            self._clients[tier] = client
            return client

    def _call_decisions(
        self,
        *,
        input_payload: list[dict[str, Any]],
        questions: dict[str, Any],
        meta: dict[str, Any] | None = None,
        free_only: bool = False,
        max_retries: int = 0,
        retry_backoff_s: float = 1.0,
    ) -> tuple[Any, KeyTier, str, float]:
        """Execute ``client.decisions.create`` with free-first -> optional paid fallback.

        When ``free_only=True``, the paid key/client is NEVER accessed or invoked; transient
        errors are retried strictly on the free tier up to ``max_retries``.
        """
        _validate_input_payload(input_payload)
        fallback_reason = ""
        t0 = time.perf_counter()
        attempts_allowed = max(1, int(max_retries) + 1)

        last_free_exc: Exception | None = None
        for attempt in range(attempts_allowed):
            try:
                free_client = self._get_client("free")
                resp = free_client.decisions.create(
                    model=self.model,
                    input=input_payload,
                    questions=questions,
                )
                latency_ms = (time.perf_counter() - t0) * 1000.0
                record_v2_api_usage(
                    self.usage_path,
                    model=self.model,
                    tier_used="free",
                    fallback_reason="",
                    ok=True,
                    latency_ms=latency_ms,
                    meta={**(meta or {}), "attempts": attempt + 1} if meta is not None else {"attempts": attempt + 1},
                )
                return resp, "free", "", latency_ms
            except Exception as free_exc:
                last_free_exc = free_exc
                fallback_reason = f"{type(free_exc).__name__}: {str(free_exc)[:200]}"
                if not is_quota_or_transient_error(free_exc):
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    record_v2_api_usage(
                        self.usage_path,
                        model=self.model,
                        tier_used="free",
                        fallback_reason="",
                        ok=False,
                        latency_ms=latency_ms,
                        meta=meta,
                    )
                    raise
                if attempt + 1 < attempts_allowed:
                    delay = min(20.0, retry_backoff_s * (1.5 ** attempt) + random.uniform(0.0, 0.25))
                    time.sleep(delay)

        if free_only:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            record_v2_api_usage(
                self.usage_path,
                model=self.model,
                tier_used="free",
                fallback_reason=f"{fallback_reason} | free_only=True",
                ok=False,
                latency_ms=latency_ms,
                meta=meta,
            )
            assert last_free_exc is not None
            raise last_free_exc

        if self.budget_controller is not None:
            auth = self.budget_controller.authorize_call(
                self.model,
                preferred_tier="paid",
            )
            if not auth.allowed:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                record_v2_api_usage(
                    self.usage_path,
                    model=self.model,
                    tier_used="paid",
                    fallback_reason=f"{fallback_reason} | budget_denied={auth.reason}",
                    ok=False,
                    latency_ms=latency_ms,
                    meta=meta,
                )
                raise RuntimeError(f"Budget denied paid fallback for {self.model}: {auth.reason}")

        t1 = time.perf_counter()
        try:
            paid_client = self._get_client("paid")
            resp = paid_client.decisions.create(
                model=self.model,
                input=input_payload,
                questions=questions,
            )
            latency_ms = (time.perf_counter() - t1) * 1000.0
            record_v2_api_usage(
                self.usage_path,
                model=self.model,
                tier_used="paid",
                fallback_reason=fallback_reason,
                ok=True,
                latency_ms=latency_ms,
                meta=meta,
            )
            return resp, "paid", fallback_reason, latency_ms
        except Exception as paid_exc:
            latency_ms = (time.perf_counter() - t1) * 1000.0
            record_v2_api_usage(
                self.usage_path,
                model=self.model,
                tier_used="paid",
                fallback_reason=f"{fallback_reason} | paid_err={type(paid_exc).__name__}",
                ok=False,
                latency_ms=latency_ms,
                meta=meta,
            )
            raise

    def evaluate_decision(
        self,
        input_parts: Sequence[dict[str, Any]],
        questions: dict[str, Any],
        *,
        free_only: bool = False,
        max_retries: int = 2,
        retry_backoff_s: float = 1.0,
        meta: dict[str, Any] | None = None,
    ) -> DecisionResult:
        """General-purpose multimodal Decisions API entrypoint (zero hardcoded domain questions)."""
        payload = list(input_parts)
        norm_qs = _normalize_extra_questions(questions)
        if not norm_qs:
            return DecisionResult(
                ok=False,
                tier_used="none",
                fallback_reason="",
                latency_ms=0.0,
                answers={},
                usage=_extract_usage({}),
                error="ValueError: At least one decision question is required.",
            )
        try:
            resp, tier_used, fallback_reason, latency_ms = self._call_decisions(
                input_payload=payload,
                questions=norm_qs,
                meta=meta or {"op": "evaluate_decision", "n_parts": len(payload), "n_questions": len(norm_qs)},
                free_only=free_only,
                max_retries=max_retries,
                retry_backoff_s=retry_backoff_s,
            )
            return DecisionResult(
                ok=True,
                tier_used=tier_used,
                fallback_reason=fallback_reason,
                latency_ms=round(latency_ms, 2),
                answers=_extract_answers_map(resp),
                usage=_extract_usage(resp),
                error="",
            )
        except Exception as exc:
            return DecisionResult(
                ok=False,
                tier_used="free" if free_only else ("paid" if is_quota_or_transient_error(exc) else "free"),
                fallback_reason="",
                latency_ms=0.0,
                answers={},
                usage=_extract_usage({}),
                error=f"{type(exc).__name__}: {exc}",
            )

    def evaluate_against_reference(
        self,
        reference_parts: Sequence[dict[str, Any]] | dict[str, Any],
        candidate_parts: Sequence[dict[str, Any]] | dict[str, Any],
        questions: dict[str, Any],
        *,
        reference_label: str = "REFERENCE:",
        candidate_label: str = "CANDIDATE:",
        preamble: str = "",
        free_only: bool = False,
        max_retries: int = 2,
        meta: dict[str, Any] | None = None,
    ) -> DecisionResult:
        """Evaluate a candidate against a labeled reference block (e.g. golden frame or anchor)."""
        ref_seq = [reference_parts] if isinstance(reference_parts, dict) else list(reference_parts)
        cand_seq = [candidate_parts] if isinstance(candidate_parts, dict) else list(candidate_parts)
        parts: list[dict[str, Any]] = []
        if preamble.strip():
            parts.append(make_text_part(preamble.strip()))
        parts.append(make_text_part(reference_label))
        parts.extend(ref_seq)
        parts.append(make_text_part(candidate_label))
        parts.extend(cand_seq)
        return self.evaluate_decision(
            parts,
            questions,
            free_only=free_only,
            max_retries=max_retries,
            meta=meta or {"op": "evaluate_against_reference", "n_questions": len(questions)},
        )

    def compare_candidates(
        self,
        candidates: Sequence[tuple[str, Sequence[dict[str, Any]] | dict[str, Any]]],
        *,
        questions: dict[str, str] | None = None,
        context: str = "",
        shift_mode: ShiftMode = "reverse_2",
        include_tie_fallback: bool = True,
        aggregator: ComparisonAggregator = "plackett_luce",
        free_only: bool = False,
        max_retries: int = 2,
        meta: dict[str, Any] | None = None,
    ) -> CandidateComparisonResult:
        """Compare 2+ candidates with circular-shift position-bias debiasing and soft ranking.

        Empirically, ``shift_mode="reverse_2"`` applies a cyclic half-shift ``[0, K // 2]`` for
        ``K >= 4`` (pairing edge-favored slots directly against middle slots), cutting residual
        position bias dramatically at ``2x`` call cost, while ``"circular_full"`` runs all ``K``
        cyclic rotations for maximal symmetry.
        """
        cands = list(candidates)
        k = len(cands)
        if k < 2:
            return CandidateComparisonResult(
                ok=False,
                shift_mode=shift_mode,
                passes_completed=0,
                tier_used="none",
                total_latency_ms=0.0,
                total_input_tokens=0,
                ranking=[],
                scores_by_question={},
                position_bias_diagnostics={},
                tie_rate={},
                order_flip_rate={},
                error="ValueError: compare_candidates requires at least 2 candidates.",
            )

        slot_labels = [f"CARD_{chr(ord('A') + i)}" for i in range(k)] if k <= 26 else [f"CARD_{i + 1}" for i in range(k)]
        ctx_clause = f" ({context.strip()})" if context.strip() else ""
        q_instructions = (
            dict(questions)
            if questions is not None
            else {
                "best_overall": (
                    f"Compare the {k} labeled candidates{ctx_clause} strictly independent of presentation order. "
                    "Select the SINGLE BEST overall candidate."
                ),
                "worst_overall": (
                    f"Compare the {k} labeled candidates{ctx_clause} strictly independent of presentation order. "
                    "Select the SINGLE WORST overall candidate."
                ),
            }
        )
        criteria = {lbl: f"Candidate shown as {lbl}." for lbl in slot_labels}
        if include_tie_fallback:
            criteria[TIE_FALLBACK_KEY] = "Two or more top/bottom candidates are practically tied and indistinguishable."

        req_questions: dict[str, Any] = {
            qid: {
                "type": "choice",
                "instructions": (
                    f"{instr} Choose {TIE_FALLBACK_KEY} if too close to call."
                    if include_tie_fallback and TIE_FALLBACK_KEY not in instr
                    else instr
                ),
                "criteria": dict(criteria),
            }
            for qid, instr in q_instructions.items()
        }

        orders: list[list[int]]
        if shift_mode == "none":
            orders = [list(range(k))]
        elif shift_mode == "circular_full":
            orders = [[(i + s) % k for i in range(k)] for s in range(k)]
        elif shift_mode == "reverse_2":
            if k >= 4:
                half = k // 2
                orders = [list(range(k)), [(i + half) % k for i in range(k)]]
            else:
                orders = [list(range(k)), list(reversed(range(k)))]
        else:
            raise ValueError(f"Unsupported shift_mode {shift_mode!r}; expected 'none', 'reverse_2', or 'circular_full'")

        cand_ids = [str(cid) for cid, _ in cands]
        prob_acc: dict[str, dict[str, float]] = {qid: {cid: 0.0 for cid in cand_ids} for qid in req_questions}
        slot_acc: dict[str, dict[str, float]] = {qid: {lbl: 0.0 for lbl in slot_labels} for qid in req_questions}
        tie_acc: dict[str, float] = {qid: 0.0 for qid in req_questions}
        winners_by_q: dict[str, set[str]] = {qid: set() for qid in req_questions}
        total_ms = 0.0
        total_tokens = 0
        last_tier = "free"

        for pass_idx, order in enumerate(orders):
            parts: list[dict[str, Any]] = [
                make_text_part(
                    f"Evaluate the {k} labeled candidates{ctx_clause} strictly independently of slot order."
                )
            ]
            slot_to_cid: dict[str, str] = {}
            for lbl, src_idx in zip(slot_labels, order):
                cid, raw_parts = cands[src_idx]
                slot_to_cid[lbl] = str(cid)
                parts.append(make_text_part(f"=== {lbl} ==="))
                if isinstance(raw_parts, dict):
                    parts.append(raw_parts)
                else:
                    parts.extend(list(raw_parts))

            res = self.evaluate_decision(
                parts,
                req_questions,
                free_only=free_only,
                max_retries=max_retries,
                meta={**(meta or {}), "op": "compare_candidates", "shift_mode": shift_mode, "pass_idx": pass_idx},
            )
            if not res.ok:
                return CandidateComparisonResult(
                    ok=False,
                    shift_mode=shift_mode,
                    passes_completed=pass_idx,
                    tier_used=res.tier_used,
                    total_latency_ms=round(total_ms, 2),
                    total_input_tokens=total_tokens,
                    ranking=[],
                    scores_by_question={},
                    position_bias_diagnostics={},
                    tie_rate={},
                    order_flip_rate={},
                    error=res.error,
                )
            total_ms += res.latency_ms
            total_tokens += res.usage.get("total_input_tokens", 0)
            last_tier = res.tier_used

            for qid in req_questions:
                probs = res.answers.get(qid, {}).get("probabilities") or {}
                tie_acc[qid] += float(probs.get(TIE_FALLBACK_KEY, 0.0))
                for lbl, cid in slot_to_cid.items():
                    pv = float(probs.get(lbl, 0.0))
                    prob_acc[qid][cid] += pv
                    slot_acc[qid][lbl] += pv
                top_slot = max(slot_labels, key=lambda l: float(probs.get(l, 0.0)))
                winners_by_q[qid].add(slot_to_cid[top_slot])

        n_passes = float(len(orders))
        scores_by_q = {
            qid: {cid: round(prob_acc[qid][cid] / n_passes, 4) for cid in cand_ids}
            for qid in req_questions
        }
        pos_diag = {
            qid: {lbl: round(slot_acc[qid][lbl] / n_passes, 4) for lbl in slot_labels}
            for qid in req_questions
        }
        tie_rate = {qid: round(tie_acc[qid] / n_passes, 4) for qid in req_questions}
        flip_rate = {
            qid: 1.0 if len(winners_by_q[qid]) > 1 else 0.0
            for qid in req_questions
        }

        best_key = "best_overall" if "best_overall" in scores_by_q else next(iter(scores_by_q))
        worst_key = "worst_overall" if "worst_overall" in scores_by_q else None
        best_probs = scores_by_q[best_key]
        worst_probs = scores_by_q[worst_key] if worst_key is not None else {cid: 0.0 for cid in cand_ids}

        pl_scores = fit_plackett_luce(cand_ids, [(best_probs, worst_probs)]) if aggregator == "plackett_luce" else {}
        ranking: list[dict[str, Any]] = []
        for cid in cand_ids:
            bws = round(best_probs[cid] - worst_probs[cid], 4)
            entry: dict[str, Any] = {
                "candidate_id": cid,
                "p_best": best_probs[cid],
                "p_worst": worst_probs[cid],
                "bws": bws,
                "score": pl_scores[cid] if aggregator == "plackett_luce" else bws,
            }
            ranking.append(entry)
        ranking.sort(key=lambda x: float(x["score"]), reverse=True)

        return CandidateComparisonResult(
            ok=True,
            shift_mode=shift_mode,
            passes_completed=len(orders),
            tier_used=last_tier,
            total_latency_ms=round(total_ms, 2),
            total_input_tokens=total_tokens,
            ranking=ranking,
            scores_by_question=scores_by_q,
            position_bias_diagnostics=pos_diag,
            tie_rate=tie_rate,
            order_flip_rate=flip_rate,
            error="",
        )

    def evaluate_with_escalation(
        self,
        pass1_parts: Sequence[dict[str, Any]],
        questions: dict[str, Any],
        *,
        escalate_parts_builder: Callable[[], Sequence[dict[str, Any]]] | None,
        gates: Sequence[str],
        reject_threshold: float = 0.25,
        pass_threshold: float = 0.70,
        skip_gates: Sequence[str] = (),
        escalate_on_low_score_conf: dict[str, float] | None = None,
        extra_escalate_predicate: Callable[[DecisionResult, GateRoutingResult], str | bool] | None = None,
        free_only: bool = False,
        max_retries: int = 2,
        retry_backoff_s: float = 1.0,
        meta: dict[str, Any] | None = None,
    ) -> EscalatedDecisionResult:
        """Run Pass 1 (e.g. 900px ``high``) and auto-escalate gray/small-subject items to Pass 2 (e.g. ``ultra_high``)."""
        p1 = self.evaluate_decision(
            pass1_parts,
            questions,
            free_only=free_only,
            max_retries=max_retries,
            retry_backoff_s=retry_backoff_s,
            meta={**(meta or {}), "op": "evaluate_with_escalation", "pass": 1},
        )
        routing = route_noul_gates(
            p1.answers,
            gates,
            reject_threshold=reject_threshold,
            pass_threshold=pass_threshold,
            skip_gates=skip_gates,
            escalate_on_low_score_conf=escalate_on_low_score_conf,
        )
        if not p1.ok or escalate_parts_builder is None:
            return EscalatedDecisionResult(
                pass1=p1,
                pass2=None,
                final=p1,
                routing=routing,
                escalated=False,
                escalate_reason="",
            )

        reasons: list[str] = []
        if routing.action == "escalate_gray":
            reasons.append("routing_escalate_gray")
        if extra_escalate_predicate is not None:
            extra = extra_escalate_predicate(p1, routing)
            if isinstance(extra, str) and extra.strip():
                reasons.append(extra.strip())
            elif extra is True:
                reasons.append("extra_predicate")

        if not reasons:
            return EscalatedDecisionResult(
                pass1=p1,
                pass2=None,
                final=p1,
                routing=routing,
                escalated=False,
                escalate_reason="",
            )

        esc_reason = ";".join(reasons)
        pass2_parts = escalate_parts_builder()
        p2 = self.evaluate_decision(
            pass2_parts,
            questions,
            free_only=free_only,
            max_retries=max_retries,
            retry_backoff_s=retry_backoff_s,
            meta={**(meta or {}), "op": "evaluate_with_escalation", "pass": 2, "escalate_reason": esc_reason},
        )
        if p2.ok:
            routing2 = route_noul_gates(
                p2.answers,
                gates,
                reject_threshold=reject_threshold,
                pass_threshold=pass_threshold,
                skip_gates=skip_gates,
                escalate_on_low_score_conf=escalate_on_low_score_conf,
            )
            return EscalatedDecisionResult(
                pass1=p1,
                pass2=p2,
                final=p2,
                routing=routing2,
                escalated=True,
                escalate_reason=esc_reason,
            )
        return EscalatedDecisionResult(
            pass1=p1,
            pass2=p2,
            final=p1,
            routing=routing,
            escalated=True,
            escalate_reason=f"{esc_reason} (pass2_failed)",
        )

    def evaluate_decision_batch(
        self,
        items: Sequence[dict[str, Any]],
        *,
        max_workers: int = 6,
        free_only: bool = False,
        max_retries: int = 2,
        retry_backoff_s: float = 1.0,
        checkpoint_path: Path | None = None,
        resume: bool = True,
        progress_callback: Callable[[int, int, str, DecisionResult], None] | None = None,
    ) -> dict[str, DecisionResult]:
        """Run many independent ``evaluate_decision`` items concurrently with JSONL crash-resume checkpointing.

        Each entry in ``items`` must contain ``item_id``, ``input_parts`` (either a sequence of content
        blocks or a zero-arg lazy builder callable), and ``questions`` (plus optional ``meta``).
        """
        results: dict[str, DecisionResult] = {}
        ckpt_file = Path(checkpoint_path) if checkpoint_path is not None else None
        if ckpt_file is not None and resume and ckpt_file.is_file():
            for raw_line in ckpt_file.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("ok") and rec.get("item_id"):
                    iid = str(rec["item_id"])
                    results[iid] = DecisionResult(
                        ok=bool(rec.get("ok", False)),
                        tier_used=str(rec.get("tier_used", "free")),
                        fallback_reason=str(rec.get("fallback_reason", "")),
                        latency_ms=float(rec.get("latency_ms", 0.0)),
                        answers=dict(rec.get("answers") or {}),
                        usage=dict(rec.get("usage") or _extract_usage({})),
                        error=str(rec.get("error", "")),
                    )

        pending = [it for it in items if str(it["item_id"]) not in results]
        total = len(items)
        done_count = len(results)
        if not pending:
            return results

        if ckpt_file is not None:
            ckpt_file.parent.mkdir(parents=True, exist_ok=True)
        write_lock = threading.Lock()

        def _run_one(item: dict[str, Any]) -> tuple[str, DecisionResult]:
            iid = str(item["item_id"])
            raw_parts: Any = item["input_parts"]
            parts: Any = raw_parts() if callable(raw_parts) else raw_parts
            res = self.evaluate_decision(
                parts,
                item["questions"],
                free_only=free_only,
                max_retries=max_retries,
                retry_backoff_s=retry_backoff_s,
                meta={**(item.get("meta") or {}), "op": "evaluate_decision_batch", "item_id": iid},
            )
            return iid, res

        workers = max(1, min(int(max_workers), len(pending)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_one, it) for it in pending]
            for fut in as_completed(futs):
                iid, res = fut.result()
                results[iid] = res
                done_count += 1
                if ckpt_file is not None:
                    row = {"item_id": iid, **res.to_dict()}
                    with write_lock:
                        with ckpt_file.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                            fh.flush()
                if progress_callback is not None:
                    progress_callback(done_count, total, iid, res)

        return results

    def run_swiss_comparison(
        self,
        candidates: Sequence[tuple[str, Sequence[dict[str, Any]] | dict[str, Any]]],
        *,
        questions: dict[str, str] | None = None,
        context: str = "",
        rounds: int = 2,
        group_size: int = 4,
        shift_mode: ShiftMode = "reverse_2",
        include_tie_fallback: bool = True,
        seed_scores: dict[str, float] | None = None,
        free_only: bool = False,
        max_retries: int = 2,
        meta: dict[str, Any] | None = None,
    ) -> SwissComparisonResult:
        """Rank ``N`` candidates via overlapping multi-round Swiss groups and global Plackett-Luce fitting."""
        cands = [(str(cid), parts) for cid, parts in candidates]
        n = len(cands)
        if n < 2:
            return SwissComparisonResult(
                ok=False,
                rounds_completed=0,
                total_matches=0,
                total_calls=0,
                total_latency_ms=0.0,
                total_input_tokens=0,
                ranking=[],
                plackett_luce={},
                matches=[],
                error="ValueError: run_swiss_comparison requires at least 2 candidates.",
            )

        gsize = max(2, min(int(group_size), n))
        cand_map = {cid: parts for cid, parts in cands}
        cand_ids = [cid for cid, _ in cands]

        if seed_scores is not None:
            current_order = sorted(cand_ids, key=lambda cid: float(seed_scores.get(cid, 0.0)), reverse=True)
        else:
            current_order = list(cand_ids)

        soft_matches: list[tuple[dict[str, float], dict[str, float]]] = []
        match_logs: list[dict[str, Any]] = []
        p_best_acc: dict[str, list[float]] = {cid: [] for cid in cand_ids}
        p_worst_acc: dict[str, list[float]] = {cid: [] for cid in cand_ids}
        pair_counts: dict[tuple[str, str], int] = {}
        seen_groups: set[tuple[str, ...]] = set()
        total_calls = 0
        total_ms = 0.0
        total_tokens = 0
        effective_rounds = 1 if n <= gsize else max(1, int(rounds))
        rounds_completed = 0

        def _pair_key(a: str, b: str) -> tuple[str, str]:
            return (a, b) if a < b else (b, a)

        def _partition_round(order: list[str], round_idx: int) -> list[list[str]]:
            if len(order) <= gsize:
                return [list(order)]
            if round_idx == 0:
                groups: list[list[str]] = []
                for start in range(0, len(order), gsize):
                    chunk = order[start : start + gsize]
                    if len(chunk) < gsize and len(order) >= gsize:
                        # Overlap with immediately preceding ranked items to keep full group size.
                        needed = gsize - len(chunk)
                        pad = [x for x in order[max(0, start - needed) : start] if x not in chunk]
                        chunk = pad + chunk
                    groups.append(chunk)
                return groups

            # Round >= 1: greedy Swiss pairing minimizing repeated opponent pairs & identical groups.
            remaining = list(order)
            groups = []
            while remaining:
                seed = remaining.pop(0)
                group = [seed]
                while len(group) < gsize and remaining:
                    best_idx = 0
                    best_cost = (10**9, 10**9)
                    seed_rank = order.index(seed)
                    for idx_rem, cand_id in enumerate(remaining):
                        rematch = sum(pair_counts.get(_pair_key(m, cand_id), 0) for m in group)
                        rank_dist = abs(order.index(cand_id) - seed_rank)
                        cost = (rematch, rank_dist)
                        if cost < best_cost:
                            best_cost = cost
                            best_idx = idx_rem
                    group.append(remaining.pop(best_idx))
                if len(group) < gsize:
                    # Pad from closest ranked candidates not already in group, minimizing rematches.
                    pool_pad = [c for c in order if c not in group]
                    pool_pad.sort(
                        key=lambda c: (
                            sum(pair_counts.get(_pair_key(m, c), 0) for m in group),
                            abs(order.index(c) - order.index(group[0])),
                        )
                    )
                    group.extend(pool_pad[: gsize - len(group)])
                key_sorted = tuple(sorted(group))
                if key_sorted in seen_groups and len(order) > gsize:
                    # Swap last member with least-paired outside candidate to avoid exact duplicate group.
                    outside = [c for c in order if c not in group]
                    if outside:
                        outside.sort(key=lambda c: sum(pair_counts.get(_pair_key(m, c), 0) for m in group[:-1]))
                        group[-1] = outside[0]
                groups.append(group)
            return groups

        for r_idx in range(effective_rounds):
            groups = _partition_round(current_order, r_idx)
            for g_idx, grp in enumerate(groups):
                seen_groups.add(tuple(sorted(grp)))
                for i in range(len(grp)):
                    for j in range(i + 1, len(grp)):
                        pk = _pair_key(grp[i], grp[j])
                        pair_counts[pk] = pair_counts.get(pk, 0) + 1

                grp_cands = [(cid, cand_map[cid]) for cid in grp]
                res = self.compare_candidates(
                    grp_cands,
                    questions=questions,
                    context=context,
                    shift_mode=shift_mode,
                    include_tie_fallback=include_tie_fallback,
                    aggregator="bws",
                    free_only=free_only,
                    max_retries=max_retries,
                    meta={**(meta or {}), "op": "run_swiss_comparison", "round": r_idx, "group": g_idx},
                )
                if not res.ok:
                    return SwissComparisonResult(
                        ok=False,
                        rounds_completed=rounds_completed,
                        total_matches=len(match_logs),
                        total_calls=total_calls,
                        total_latency_ms=round(total_ms, 2),
                        total_input_tokens=total_tokens,
                        ranking=[],
                        plackett_luce={},
                        matches=match_logs,
                        error=res.error,
                    )
                total_calls += res.passes_completed
                total_ms += res.total_latency_ms
                total_tokens += res.total_input_tokens

                best_key = "best_overall" if "best_overall" in res.scores_by_question else next(iter(res.scores_by_question))
                worst_key = "worst_overall" if "worst_overall" in res.scores_by_question else None
                bp = res.scores_by_question[best_key]
                wp = res.scores_by_question[worst_key] if worst_key is not None else {cid: 0.0 for cid in grp}
                soft_matches.append((bp, wp))
                for cid in grp:
                    p_best_acc[cid].append(float(bp.get(cid, 0.0)))
                    p_worst_acc[cid].append(float(wp.get(cid, 0.0)))
                match_logs.append(
                    {
                        "round": r_idx,
                        "group": g_idx,
                        "candidates": list(grp),
                        "p_best": dict(bp),
                        "p_worst": dict(wp),
                        "tie_rate": dict(res.tie_rate),
                        "order_flip_rate": dict(res.order_flip_rate),
                    }
                )
            rounds_completed = r_idx + 1
            pl_mid = fit_plackett_luce(cand_ids, soft_matches)
            current_order = sorted(cand_ids, key=lambda cid: pl_mid.get(cid, 0.0), reverse=True)

        pl_final = fit_plackett_luce(cand_ids, soft_matches)
        ranking: list[dict[str, Any]] = []
        for cid in cand_ids:
            mpb = sum(p_best_acc[cid]) / len(p_best_acc[cid]) if p_best_acc[cid] else 0.0
            mpw = sum(p_worst_acc[cid]) / len(p_worst_acc[cid]) if p_worst_acc[cid] else 0.0
            ranking.append(
                {
                    "candidate_id": cid,
                    "pl_score": pl_final[cid],
                    "mean_p_best": round(mpb, 4),
                    "mean_p_worst": round(mpw, 4),
                    "mean_bws": round(mpb - mpw, 4),
                    "matches_played": len(p_best_acc[cid]),
                }
            )
        ranking.sort(key=lambda r: (float(r["pl_score"]), float(r["mean_bws"])), reverse=True)

        return SwissComparisonResult(
            ok=True,
            rounds_completed=rounds_completed,
            total_matches=len(match_logs),
            total_calls=total_calls,
            total_latency_ms=round(total_ms, 2),
            total_input_tokens=total_tokens,
            ranking=ranking,
            plackett_luce=pl_final,
            matches=match_logs,
            error="",
        )

    def classify_frame(
        self,
        jpeg_bytes: bytes,
        *,
        context: str = "",
        extra_questions: dict[str, Any] | None = None,
        screen_states: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fast real-time frame state router using ``gemini-decision-2``."""
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        prompt_text = (
            f"Real-time application frame classification. Context: {context.strip()}"
            if context.strip()
            else "Real-time application frame classification."
        )
        input_payload: list[dict[str, Any]] = [
            {"type": "image", "data": b64, "mime_type": "image/jpeg"},
            {"type": "text", "text": prompt_text},
        ]
        eff_states = screen_states if screen_states is not None else self._screen_states
        questions = _build_frame_questions(extra_questions, screen_states=eff_states)

        try:
            resp, tier_used, fallback_reason, latency_ms = self._call_decisions(
                input_payload=input_payload,
                questions=questions,
                meta={"op": "classify_frame", "jpeg_bytes": len(jpeg_bytes)},
            )
            answers = _extract_answers_map(resp)
            screen_state = str(answers.get("screen_state", {}).get("choice", "other"))
            visual_quality = float(answers.get("visual_quality", {}).get("score", 0.0))
            flags = {
                k: float(answers.get(k, {}).get("noul", 0.0))
                for k in (
                    "in_3d_world",
                    "is_loading",
                    "has_error_popup",
                    "has_red_dot",
                    "in_combat",
                    "is_dialogue",
                )
            }
            return {
                "ok": True,
                "tier_used": tier_used,
                "fallback_reason": fallback_reason,
                "latency_ms": round(latency_ms, 2),
                "screen_state": screen_state,
                "visual_quality": visual_quality,
                "flags": flags,
                "answers": answers,
                "error": "",
            }
        except Exception as exc:
            return {
                "ok": False,
                "tier_used": "paid" if is_quota_or_transient_error(exc) else "free",
                "fallback_reason": "",
                "latency_ms": 0.0,
                "screen_state": "other",
                "visual_quality": 0.0,
                "flags": {},
                "answers": {},
                "error": f"{type(exc).__name__}: {exc}",
            }

    def audit_video_clip(
        self,
        packet: TimeSlicePacket,
        *,
        stage_goal: str = "",
        extra_questions: dict[str, Any] | None = None,
        anomaly_threshold: float = 0.55,
        check_red_dot: bool = False,
        activity_states: dict[str, str] | None = None,
        action_outcomes: Sequence[dict[str, Any]] | None = None,
        require_goal_progress: bool = False,
    ) -> VideoAuditReport:
        """Audit an entire MP4 ``TimeSlicePacket`` + telemetry in a single Decision 2 call."""
        clip_path = Path(packet.clip_path)
        if not clip_path.is_file():
            return VideoAuditReport(
                segment_id=packet.segment_id,
                stage_id=packet.stage_id,
                clip_path=str(clip_path),
                tier_used="none",
                fallback_reason="",
                latency_ms=0.0,
                answers={},
                anomalies=[],
                visual_score=0.0,
                passed=False,
                error=f"Clip file not found: {clip_path}",
            )

        clip_bytes = clip_path.read_bytes()
        b64 = base64.b64encode(clip_bytes).decode("ascii")
        summary_blob = {
            "zone": packet.zone,
            "stage_id": packet.stage_id,
            "stage_goal": stage_goal,
            "duration_s": round(packet.duration_s, 2),
            "frame_count": packet.frame_count,
            "obs_summary": packet.obs_summary,
            "db_changed_tables": packet.db_changed_tables,
            "actions_log": packet.actions_log[-20:],
        }
        if action_outcomes is not None:
            summary_blob["action_outcomes"] = [dict(a) for a in action_outcomes[-20:]]
        input_payload: list[dict[str, Any]] = [
            {"type": "video", "data": b64, "mime_type": "video/mp4"},
            {
                "type": "text",
                "text": (
                    "Application QA video slice audit. Evaluate visual integrity, client/backend "
                    "anomalies, and stage progress using both the video and telemetry JSON:\n"
                    + json.dumps(summary_blob, ensure_ascii=False)
                ),
            },
        ]
        eff_acts = activity_states if activity_states is not None else self._activity_states
        questions = _build_video_audit_questions(
            stage_goal=stage_goal,
            extra_questions=extra_questions,
            activity_states=eff_acts,
        )

        try:
            resp, tier_used, fallback_reason, latency_ms = self._call_decisions(
                input_payload=input_payload,
                questions=questions,
                meta={
                    "op": "audit_video_clip",
                    "segment_id": packet.segment_id,
                    "zone": packet.zone,
                    "stage_id": packet.stage_id,
                    "clip_bytes": len(clip_bytes),
                },
            )
            answers = _extract_answers_map(resp)

            anomalies: list[dict[str, Any]] = []
            for q_name in sorted(NEGATIVE_AUDIT_QUESTIONS):
                if q_name == "red_dot_unresolved" and not check_red_dot:
                    continue
                ans = answers.get(q_name)
                if not ans or "noul" not in ans:
                    continue
                yes_prob = float(ans["noul"])
                if yes_prob >= anomaly_threshold:
                    anomalies.append(
                        {
                            "question": q_name,
                            "probability": round(yes_prob, 4),
                            "confidence": round(float(ans.get("confidence", max(yes_prob, 1.0 - yes_prob))), 4),
                        }
                    )

            vis_ans = answers.get("visual_integrity_score", {})
            raw_vscore = float(vis_ans.get("score", 0.0))
            legend = vis_ans.get("legend")
            if isinstance(legend, dict) and "0" in legend and raw_vscore <= 4.0:
                visual_score = round(raw_vscore + 1.0, 4)
            else:
                visual_score = round(raw_vscore, 4)
            passed = (len(anomalies) == 0) and (visual_score >= 1.5)

            if action_outcomes and all(not bool(a.get("ok", False)) for a in action_outcomes):
                passed = False
                anomalies.append(
                    {
                        "question": "action_execution_failed",
                        "probability": 1.0,
                        "confidence": 1.0,
                    }
                )

            if require_goal_progress:
                goal_ans = answers.get("stage_goal_achieved") or answers.get("stage_goal_progressed")
                if goal_ans and "noul" in goal_ans:
                    goal_prob = float(goal_ans["noul"])
                    if goal_prob < 0.35:
                        passed = False
                        anomalies.append(
                            {
                                "question": "goal_not_achieved",
                                "probability": round(1.0 - goal_prob, 4),
                                "confidence": round(
                                    float(goal_ans.get("confidence", max(goal_prob, 1.0 - goal_prob))),
                                    4,
                                ),
                            }
                        )

            return VideoAuditReport(
                segment_id=packet.segment_id,
                stage_id=packet.stage_id,
                clip_path=str(clip_path),
                tier_used=tier_used,
                fallback_reason=fallback_reason,
                latency_ms=round(latency_ms, 2),
                answers=answers,
                anomalies=anomalies,
                visual_score=visual_score,
                passed=passed,
                error="",
            )
        except Exception as exc:
            return VideoAuditReport(
                segment_id=packet.segment_id,
                stage_id=packet.stage_id,
                clip_path=str(clip_path),
                tier_used="paid" if is_quota_or_transient_error(exc) else "free",
                fallback_reason="",
                latency_ms=0.0,
                answers={},
                anomalies=[],
                visual_score=0.0,
                passed=False,
                error=f"{type(exc).__name__}: {exc}",
            )


__all__ = [
    "DEFAULT_ACTIVITY_STATES",
    "DEFAULT_SCREEN_STATES",
    "NEGATIVE_AUDIT_QUESTIONS",
    "TIE_FALLBACK_KEY",
    "VALID_MEDIA_RESOLUTIONS",
    "CandidateComparisonResult",
    "ComparisonAggregator",
    "DecisionResult",
    "EscalatedDecisionResult",
    "GateRoutingResult",
    "GeminiDecision2Engine",
    "ScoreDistributionStats",
    "ShiftMode",
    "SwissComparisonResult",
    "VideoAuditReport",
    "default_usage_path",
    "fit_plackett_luce",
    "is_quota_or_transient_error",
    "make_image_part",
    "make_text_part",
    "normalize_proxy_env",
    "record_v2_api_usage",
    "route_noul_gates",
    "summarize_score_answer",
]
