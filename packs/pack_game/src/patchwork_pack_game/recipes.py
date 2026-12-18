"""Parameterized domain recipes runnable inside Session.recipe() or Code Mode."""

from __future__ import annotations

from typing import Any

from patchwork_use.spi.pack import RecipeCallable, recipe

from .profile import JourneySpec

_ACTION_TO_CAPABILITY: dict[str, str] = {
    "run_task": "game.run_task",
    "click_target": "game.click_target",
    "send_key": "game.send_key",
    "input_sequence": "game.input_sequence",
    "wait_state": "game.wait_state",
    "reflex_run": "game.reflex_run",
}


def _run_single_journey(pw: Any, spec: JourneySpec) -> dict[str, Any]:
    """Execute one declarative ``JourneySpec`` with 4-signal verification and inline distillation."""
    pw.act("game.observe_telemetry", {"mode": "snapshot"})

    step_results: list[dict[str, Any]] = []
    steps_ok = True
    for step in spec.steps:
        cap_name = _ACTION_TO_CAPABILITY.get(step.action, "game.run_task")
        act_kwargs: dict[str, Any] = {}
        if step.expect:
            act_kwargs["expect"] = dict(step.expect)
        try:
            res = pw.act(cap_name, dict(step.params), **act_kwargs)
            res_dict = dict(res) if isinstance(res, dict) else {"value": res}
            ok_step = bool(res_dict.get("ok", True))
            step_results.append(
                {
                    "step_id": step.step_id,
                    "action": step.action,
                    "capability": cap_name,
                    "ok": ok_step,
                    "result": res_dict,
                }
            )
            if not ok_step and not step.optional:
                steps_ok = False
                break
        except Exception as exc:  # noqa: BLE001
            step_results.append(
                {
                    "step_id": step.step_id,
                    "action": step.action,
                    "capability": cap_name,
                    "ok": False,
                    "error": str(exc),
                }
            )
            if not step.optional:
                steps_ok = False
                break

    tel_diff = pw.act("game.observe_telemetry", {"mode": "diff"})
    tel_diff_dict = dict(tel_diff) if isinstance(tel_diff, dict) else {}

    assertions: list[str] = ["game.telemetry_clean"]
    if spec.expected_mutated_tables:
        assertions.append(f"game.state_mutated(tables={spec.expected_mutated_tables!r})")
    if spec.verify_cold_restart:
        pw.act("game.observe_telemetry", {"mode": "cold_restart_capture"})
        pw.act("game.observe_telemetry", {"mode": "cold_restart_trigger"})
        if spec.expected_mutated_tables:
            assertions.append(
                f"game.cold_restart_persisted(tables={spec.expected_mutated_tables!r})"
            )
        else:
            assertions.append("game.cold_restart_persisted")
    assertions.append("game.no_visual_telemetry_conflict")

    ver = pw.verify(assertions)
    ver_dict = dict(ver) if isinstance(ver, dict) else {"ok": bool(ver)}
    ver_ok = bool(ver_dict.get("ok", False))

    distillation: dict[str, Any] | None = None
    if spec.distill_skill_id and steps_ok and ver_ok:
        dist_res = pw.act(
            "game.distill_skill",
            {
                "skill_id": spec.distill_skill_id,
                "name": spec.title or spec.journey_id,
                "expected_mutated_tables": list(spec.expected_mutated_tables),
                "tags": list(spec.tags or [spec.journey_id]),
            },
        )
        distillation = dict(dist_res) if isinstance(dist_res, dict) else {"ok": False}

    require_distilled = bool(spec.distill_skill_id and steps_ok and ver_ok)
    arch_ver = pw.verify(
        [f"game.architecture_compliant(require_skill_distilled={require_distilled!r})"]
    )
    arch_dict = dict(arch_ver) if isinstance(arch_ver, dict) else {"ok": bool(arch_ver)}
    arch_ok = bool(arch_dict.get("ok", False))

    distill_ok = True if distillation is None else bool(distillation.get("ok", False))
    overall_ok = steps_ok and ver_ok and distill_ok and arch_ok

    return {
        "ok": overall_ok,
        "journey_id": spec.journey_id,
        "title": spec.title,
        "steps_executed": len(step_results),
        "step_results": step_results,
        "telemetry_diff": tel_diff_dict,
        "verification": ver_dict,
        "distillation": distillation,
        "architecture_verification": arch_dict,
    }


def build_recipes() -> list[RecipeCallable]:
    """Build all 4 domain recipes declared in ``patchwork.plugin.json``."""

    @recipe(
        "game.dismiss_overlays",
        description="Clear transient popups/modals and wait out curtains until a target screen stabilizes.",
        params_schema={
            "type": "object",
            "properties": {
                "target_screen": {"type": "string", "default": "lobby"},
                "timeout_s": {"type": "number", "default": 10.0},
                "poll_interval_ms": {"type": "number", "default": 5.0},
                "vote_window": {"type": "integer", "default": 2},
            },
        },
    )
    def dismiss_overlays(pw: Any, params: dict[str, Any]) -> dict[str, Any]:
        target_screen = str(params.get("target_screen", "lobby"))
        timeout_s = float(params.get("timeout_s", 10.0))
        poll_interval_ms = float(params.get("poll_interval_ms", 5.0))
        vote_window = int(params.get("vote_window", 2))
        res = pw.act(
            "game.wait_state",
            {
                "expected_screen": target_screen,
                "dismiss_overlays": True,
                "timeout_s": timeout_s,
                "poll_interval_ms": poll_interval_ms,
                "vote_window": vote_window,
            },
        )
        return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

    @recipe(
        "game.execute_journey",
        description=(
            "Execute a declarative JourneySpec with pre/post 4-signal telemetry diff, "
            "cold-restart verification, EvidenceFusion conflict check, inline skill distillation, "
            "and 5-layer architecture compliance verification."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "journey": {"type": "object"},
            },
        },
    )
    def execute_journey(pw: Any, params: dict[str, Any]) -> dict[str, Any]:
        raw = params.get("journey")
        if isinstance(raw, JourneySpec):
            spec = raw
        elif isinstance(raw, dict):
            spec = JourneySpec.from_dict(raw)
        else:
            spec = JourneySpec.from_dict(params)
        return _run_single_journey(pw, spec)

    @recipe(
        "game.farming_loop",
        description="Run a fast local <50 ms farming reflex loop until target stage clears are reached.",
        params_schema={
            "type": "object",
            "properties": {
                "target_stage_clears": {"type": "integer", "default": 3},
                "policy_task": {"type": "string", "default": "clear_stage"},
                "tick_interval_ms": {"type": "number", "default": 2.0},
                "max_duration_s": {"type": "number", "default": 10.0},
                "max_ticks": {"type": "integer", "default": 100},
            },
        },
    )
    def farming_loop(pw: Any, params: dict[str, Any]) -> dict[str, Any]:
        pw.act("game.observe_telemetry", {"mode": "snapshot"})
        target_clears = int(params.get("target_stage_clears", 3))
        policy_task = str(params.get("policy_task", "clear_stage"))
        reflex_res = pw.act(
            "game.reflex_run",
            {
                "target_stage_clears": target_clears,
                "policy_task": policy_task,
                "dismiss_overlays": True,
                "tick_interval_ms": float(params.get("tick_interval_ms", 2.0)),
                "max_duration_s": float(params.get("max_duration_s", 10.0)),
                "max_ticks": int(params.get("max_ticks", 100)),
                "vote_window": 1,
                "vote_min": 1,
            },
        )
        diff = pw.act("game.observe_telemetry", {"mode": "diff"})
        ver = pw.verify(["game.telemetry_clean", "game.state_mutated(tables=['stage_clears', 'wallet'])"])
        reflex_dict = dict(reflex_res) if isinstance(reflex_res, dict) else {}
        ver_dict = dict(ver) if isinstance(ver, dict) else {"ok": bool(ver)}
        return {
            "ok": bool(reflex_dict.get("ok", False)) and bool(ver_dict.get("ok", False)),
            "reflex": reflex_dict,
            "telemetry_diff": dict(diff) if isinstance(diff, dict) else {},
            "verification": ver_dict,
        }

    @recipe(
        "game.qa_wave",
        description="Execute a multi-journey QA wave with per-journey inline distillation and aggregated reporting.",
        params_schema={
            "type": "object",
            "properties": {
                "journeys": {"type": "array", "items": {"type": "object"}},
                "stop_on_failure": {"type": "boolean", "default": False},
            },
        },
    )
    def qa_wave(pw: Any, params: dict[str, Any]) -> dict[str, Any]:
        raw_journeys = params.get("journeys")
        stop_on_failure = bool(params.get("stop_on_failure", False))
        reports: list[dict[str, Any]] = []
        distilled_skills: list[str] = []

        if isinstance(raw_journeys, (list, tuple)):
            for item in raw_journeys:
                spec = item if isinstance(item, JourneySpec) else JourneySpec.from_dict(dict(item))
                rep = _run_single_journey(pw, spec)
                reports.append(rep)
                dist = rep.get("distillation")
                if isinstance(dist, dict) and dist.get("ok") and dist.get("skill_id"):
                    distilled_skills.append(str(dist["skill_id"]))
                if stop_on_failure and not rep.get("ok", False):
                    break

        passed = sum(1 for r in reports if r.get("ok", False))
        failed = len(reports) - passed
        return {
            "ok": failed == 0 and len(reports) > 0,
            "total": len(reports),
            "passed": passed,
            "failed": failed,
            "distilled_skills": distilled_skills,
            "reports": reports,
        }

    return [
        dismiss_overlays,
        execute_journey,
        farming_loop,
        qa_wave,
    ]


__all__ = [
    "build_recipes",
]
