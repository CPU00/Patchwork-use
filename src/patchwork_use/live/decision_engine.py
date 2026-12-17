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
from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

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

        tmp_path = path.with_suffix(path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)

    return event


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
                client = genai.Client(
                    api_key=api_key,
                    http_options={"api_version": self.api_version},
                )
            self._clients[tier] = client
            return client

    def _call_decisions(
        self,
        *,
        input_payload: list[dict[str, Any]],
        questions: dict[str, Any],
        meta: dict[str, Any] | None = None,
    ) -> tuple[Any, KeyTier, str, float]:
        """Execute ``client.decisions.create`` with free-first -> automatic paid fallback."""
        fallback_reason = ""
        t0 = time.perf_counter()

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
                meta=meta,
            )
            return resp, "free", "", latency_ms
        except Exception as free_exc:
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
    "GeminiDecision2Engine",
    "VideoAuditReport",
    "default_usage_path",
    "is_quota_or_transient_error",
    "normalize_proxy_env",
    "record_v2_api_usage",
]
