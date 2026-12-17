"""Phase-scoped minimal tool declarations and strict system prompts for Gemini 4 Live."""

from __future__ import annotations

from typing import Any, Literal

PromptMode = Literal["MODE_MAA", "MODE_LIVE", "MODE_REPAIR", "MODE_HUMAN"]

_ANTI_VERBALIZE_RULE = (
    "CRITICAL PROTOCOL RULE: NEVER speak tool names, function call syntax, parameter names, "
    "or raw JSON aloud in your audio/text response. Invoke tools strictly through native "
    "function calling. Keep any spoken acknowledgement under 8 words."
)

SYSTEM_PROMPT = (
    "You are the visual supervisor for a computer-use automation harness. "
    "Stay completely silent during normal application progress, loading, or automated routines. "
    "Only speak briefly (<= 8 words) or call a NON_BLOCKING tool when you see an error dialog, "
    "freeze/soft-lock, visual corruption, or when explicitly prompted to explore or report. "
    + _ANTI_VERBALIZE_RULE
)


def build_system_prompt(
    mode: PromptMode = "MODE_LIVE",
    *,
    zone: str = "desktop_app",
    available_skills: list[str] | None = None,
) -> str:
    """Return a concise phase-scoped system prompt tailored to the Arbitrator mode."""
    skills_str = ", ".join(available_skills[:12]) if available_skills else "none"
    if mode == "MODE_MAA":
        return (
            f"You are supervising deterministic automation for target '{zone}' in MODE_MAA. "
            "You do NOT control mouse or keyboard in this mode. Stay completely silent during "
            "normal progress. Only call report_visual_anomaly, query_truth_snapshot, or "
            "request_takeover when you observe an error popup, crash, soft-lock, or UI desync. "
            + _ANTI_VERBALIZE_RULE
        )
    if mode == "MODE_LIVE":
        return (
            f"You are actively exploring and verifying target '{zone}' in MODE_LIVE. "
            "Prefer Set-of-Mark box IDs (e.g. B1, B2) with click_target; use inspect_roi_hd "
            "to read small text before clicking; delegate repetitive routines to "
            f"run_deterministic_skill (available: {skills_str}) and real-time loops to invoke_autofight. "
            "If you confirm a backend/protocol bug or unrecoverable soft-lock, call emit_incident_bundle. "
            + _ANTI_VERBALIZE_RULE
        )
    if mode == "MODE_REPAIR":
        return (
            f"Target '{zone}' is frozen in MODE_REPAIR while an external repair agent fixes the "
            "incident. Do not emit actions or call tools; remain silent until resumed. "
            + _ANTI_VERBALIZE_RULE
        )
    return (
        f"Target '{zone}' is locked in MODE_HUMAN. Remain completely silent until human control ends. "
        + _ANTI_VERBALIZE_RULE
    )


def _tool_report_visual_anomaly() -> dict[str, Any]:
    return {
        "name": "report_visual_anomaly",
        "description": "Report a visual or functional defect observed on screen.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "severity": {"type": "STRING", "description": "LOW, MEDIUM, or HIGH"},
                "symptom": {"type": "STRING"},
                "expected": {"type": "STRING"},
                "needs_takeover": {"type": "BOOLEAN"},
            },
            "required": ["severity", "symptom"],
        },
    }


def _tool_query_truth_snapshot() -> dict[str, Any]:
    return {
        "name": "query_truth_snapshot",
        "description": "Fetch recent client, backend, and automation telemetry summary.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {"window_lines": {"type": "INTEGER"}},
        },
    }


def _tool_request_takeover() -> dict[str, Any]:
    return {
        "name": "request_takeover",
        "description": "Request switching from MODE_MAA into MODE_LIVE for interactive recovery or exploration.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING"},
            },
            "required": ["reason"],
        },
    }


def _tool_click_target() -> dict[str, Any]:
    return {
        "name": "click_target",
        "description": (
            "Click a UI target by Set-of-Mark box_id (preferred, e.g. 'B1'), OCR label, "
            "or fallback normalized coordinates (x_norm, y_norm in 0..1000)."
        ),
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "box_id": {"type": "STRING", "description": "Set-of-Mark box ID like B1"},
                "label": {"type": "STRING", "description": "Visible button text label"},
                "x_norm": {"type": "INTEGER", "description": "Fallback X (0..1000)"},
                "y_norm": {"type": "INTEGER", "description": "Fallback Y (0..1000)"},
                "button": {"type": "STRING"},
                "clicks": {"type": "INTEGER"},
            },
        },
    }


def _tool_inspect_roi_hd() -> dict[str, Any]:
    return {
        "name": "inspect_roi_hd",
        "description": "Crop a normalized (0..1000) region of the current frame at high resolution to inspect small text or icons.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "x1_norm": {"type": "INTEGER"},
                "y1_norm": {"type": "INTEGER"},
                "x2_norm": {"type": "INTEGER"},
                "y2_norm": {"type": "INTEGER"},
                "reason": {"type": "STRING"},
            },
            "required": ["x1_norm", "y1_norm", "x2_norm", "y2_norm"],
        },
    }


def _tool_key_or_camera() -> dict[str, Any]:
    return {
        "name": "key_or_camera",
        "description": "Send a keyboard press, drag, scroll, or relative pointer move in MODE_LIVE.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "key, drag, scroll, or relative_move"},
                "vk_name": {"type": "STRING"},
                "hold_ms": {"type": "INTEGER"},
                "dx": {"type": "INTEGER"},
                "dy": {"type": "INTEGER"},
                "delta": {"type": "INTEGER"},
                "x1_norm": {"type": "INTEGER", "description": "Drag start X (0..1000)"},
                "y1_norm": {"type": "INTEGER", "description": "Drag start Y (0..1000)"},
                "x2_norm": {"type": "INTEGER", "description": "Drag end X (0..1000)"},
                "y2_norm": {"type": "INTEGER", "description": "Drag end Y (0..1000)"},
                "duration_ms": {"type": "INTEGER", "description": "Drag duration in milliseconds"},
            },
            "required": ["action"],
        },
    }


def _tool_run_deterministic_skill() -> dict[str, Any]:
    return {
        "name": "run_deterministic_skill",
        "description": "Delegate a known repetitive task/skill to the deterministic automation adapter.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "skill_name": {"type": "STRING"},
                "options_json": {"type": "STRING", "description": "Optional JSON-encoded skill options"},
            },
            "required": ["skill_name"],
        },
    }


def _tool_invoke_autofight() -> dict[str, Any]:
    return {
        "name": "invoke_autofight",
        "description": "Temporarily borrow a deterministic real-time skill loop and return to MODE_LIVE.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "timeout_s": {"type": "NUMBER"},
            },
        },
    }


def _tool_emit_incident_bundle() -> dict[str, Any]:
    return {
        "name": "emit_incident_bundle",
        "description": "Freeze input and emit a v2 correlated incident bundle for external repair.",
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "symptom": {"type": "STRING"},
                "expected": {"type": "STRING"},
            },
            "required": ["symptom"],
        },
    }


def build_tool_declarations(mode: PromptMode = "MODE_LIVE") -> list[dict[str, Any]]:
    """Return phase-scoped minimal NON_BLOCKING tool declarations for ``mode``.

    - ``MODE_MAA``: 3 read/report/takeover tools
    - ``MODE_LIVE``: 6 active exploration/delegation/incident tools
    - ``MODE_REPAIR`` / ``MODE_HUMAN``: 0 tools
    """
    if mode == "MODE_MAA":
        return [
            _tool_report_visual_anomaly(),
            _tool_query_truth_snapshot(),
            _tool_request_takeover(),
        ]
    if mode == "MODE_LIVE":
        return [
            _tool_click_target(),
            _tool_inspect_roi_hd(),
            _tool_key_or_camera(),
            _tool_run_deterministic_skill(),
            _tool_invoke_autofight(),
            _tool_emit_incident_bundle(),
        ]
    return []


__all__ = [
    "PromptMode",
    "SYSTEM_PROMPT",
    "build_system_prompt",
    "build_tool_declarations",
]
