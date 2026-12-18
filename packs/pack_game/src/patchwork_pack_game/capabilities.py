"""Tiered game domain capabilities (P0 backend tasks, P1 input, P2 reflex/grounding, commit point)."""

from __future__ import annotations

import json
from typing import Any

from PIL import Image
from patchwork_use.kernel.types import ChannelTier
from patchwork_use.skills.compiler import TrajectoryStep
from patchwork_use.skills.schema import ConditionSpec
from patchwork_use.spi.decorators import (
    CapabilityCallable,
    CapabilityContext,
    capability,
    commit_point,
)

from .pack import GamePackBridge
from .reflex import ReflexCondition, ReflexInterruptRule, ReflexLoopConfig


def _build_default_interrupts(dismiss_key: str = "escape") -> list[ReflexInterruptRule]:
    """Default priority interrupts: wait out black curtains, dismiss unexpected popups."""
    return [
        ReflexInterruptRule(
            name="curtain_wait",
            priority=100,
            detector=lambda _f, _p, st: st.get("screen") == "curtain",
            action_kind="",
            action_params={},
            cooldown_s=0.0,
            max_triggers=200,
            abort_on_trigger=False,
        ),
        ReflexInterruptRule(
            name="popup_dismiss",
            priority=80,
            detector=lambda _f, _p, st: st.get("screen") == "popup",
            action_kind="key",
            action_params={"key": dismiss_key},
            cooldown_s=0.05,
            max_triggers=20,
            abort_on_trigger=False,
        ),
    ]


def build_capabilities(bridge: GamePackBridge) -> list[CapabilityCallable]:
    """Build all 10 capabilities declared in ``patchwork.plugin.json`` (plus fallback providers)."""
    caps: list[CapabilityCallable] = []

    @capability(
        "game.run_task",
        side_effect="local_write",
        resources=("game.state",),
        permissions=("game.task",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name=f"game_primary_{bridge.primary_backend.kind}",
        reliability=0.98,
        description="Execute a named automation task on the primary game backend.",
        params_schema={
            "type": "object",
            "properties": {
                "task_name": {"type": "string", "default": "enter_lobby"},
                "params": {"type": "object"},
                "timeout_s": {"type": "number", "default": 60.0},
            },
        },
    )
    def run_task_primary(
        ctx: CapabilityContext,
        task_name: str = "enter_lobby",
        params: dict[str, Any] | None = None,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "backend": bridge.primary_backend.name,
                "task_name": task_name,
                "params": dict(params or {}),
            }
        return bridge.call(
            "backend.run_task",
            {"task_name": task_name, "params": dict(params or {}), "timeout_s": float(timeout_s)},
        )

    caps.append(run_task_primary)

    # Register P1 fallback providers when fallback_backends are configured so ChannelRouter falls back automatically.
    for fb_idx, fb_backend in enumerate(bridge.fallback_backends):
        def _make_fallback_runner(index: int, adapter_id: str, backend_name: str) -> CapabilityCallable:
            @capability(
                "game.run_task",
                side_effect="local_write",
                resources=("game.state",),
                permissions=("game.task",),
                tier=int(ChannelTier.P1_STRUCTURED_UI),
                adapter_name=adapter_id,
                reliability=0.85,
                description=f"Fallback game.run_task provider routed to backend '{backend_name}'.",
                params_schema={
                    "type": "object",
                    "properties": {
                        "task_name": {"type": "string", "default": "enter_lobby"},
                        "params": {"type": "object"},
                        "timeout_s": {"type": "number", "default": 60.0},
                    },
                },
            )
            def _run_task_fallback(
                ctx: CapabilityContext,
                task_name: str = "enter_lobby",
                params: dict[str, Any] | None = None,
                timeout_s: float = 60.0,
            ) -> dict[str, Any]:
                if ctx.runtime_dry_run:
                    return {
                        "ok": True,
                        "dry_run": True,
                        "backend": backend_name,
                        "task_name": task_name,
                        "params": dict(params or {}),
                    }
                return bridge.call(
                    "backend.run_task",
                    {
                        "task_name": task_name,
                        "params": dict(params or {}),
                        "timeout_s": float(timeout_s),
                        "fallback_index": index,
                    },
                )

            return _run_task_fallback

        caps.append(
            _make_fallback_runner(
                fb_idx,
                f"game_fallback_{fb_idx}_{fb_backend.kind}",
                fb_backend.name,
            )
        )

    @capability(
        "game.stop_task",
        side_effect="local_write",
        resources=("game.state",),
        permissions=("game.task",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name=f"game_primary_{bridge.primary_backend.kind}",
        reliability=0.99,
        description="Idempotently stop any currently running backend task.",
        params_schema={"type": "object", "properties": {}},
    )
    def stop_task(ctx: CapabilityContext) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {"ok": True, "dry_run": True, "backend": bridge.primary_backend.name, "stopped": True}
        return bridge.call("backend.stop_task")

    caps.append(stop_task)

    @capability(
        "game.click_target",
        side_effect="local_write",
        resources=("desktop_input", "game.window"),
        permissions=("game.input",),
        tier=int(ChannelTier.P2_LOCAL_CV_OCR),
        adapter_name="game_l4_grounding",
        reliability=0.90,
        description=(
            "Locate a UI target via the Layer-4 multi-tier grounding ladder, click it, "
            "verify post-click ROI MAD change, promote confirmed anchors, and record the trajectory step."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "target_key": {"type": "string", "default": ""},
                "target_desc": {"type": "string", "default": ""},
                "x_norm": {"type": "integer"},
                "y_norm": {"type": "integer"},
                "button": {"type": "string", "default": "left"},
                "clicks": {"type": "integer", "default": 1},
                "allow_cloud": {"type": "boolean", "default": False},
            },
        },
    )
    def click_target(
        ctx: CapabilityContext,
        target_key: str = "",
        target_desc: str = "",
        x_norm: int | None = None,
        y_norm: int | None = None,
        button: str = "left",
        clicks: int = 1,
        allow_cloud: bool = False,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "target_key": target_key,
                "target_desc": target_desc,
                "x_norm": 500 if x_norm is None else int(x_norm),
                "y_norm": 500 if y_norm is None else int(y_norm),
                "tier": "dry_run",
            }

        before_frame = bridge.grab_and_buffer_frame()
        before_img = before_frame.image if before_frame is not None else Image.new("RGB", (64, 64), (0, 0, 0))
        fallback_norm = (
            (int(x_norm), int(y_norm))
            if x_norm is not None and y_norm is not None
            else (500, 500)
        )
        loc = bridge.grounding.locate(
            before_img,
            target_key=target_key,
            target_desc=target_desc or target_key,
            fallback_norm=fallback_norm,
            allow_cloud=allow_cloud,
        )
        if not loc.get("ok") or loc.get("x_norm") is None or loc.get("y_norm") is None:
            return {
                "ok": False,
                "target_key": target_key,
                "tier": loc.get("tier", "none"),
                "reason": loc.get("reason", "GROUNDING_FAILED"),
            }

        cx = int(loc["x_norm"])
        cy = int(loc["y_norm"])
        state_before = bridge.call("state.get")
        send_res = bridge.primary_backend.send_input(
            "click",
            {"x_norm": cx, "y_norm": cy, "button": button, "clicks": int(clicks)},
        )
        after_frame = bridge.grab_and_buffer_frame()
        after_img = after_frame.image if after_frame is not None else before_img
        state_after = bridge.call("state.get")
        state_changed = state_after.get("screen") != state_before.get("screen")

        promoted = False
        if bridge.grounding.config.auto_promote_anchor and target_key.strip():
            promoted = bridge.grounding.confirm_and_promote(
                target_key,
                before_img,
                after_img,
                cx,
                cy,
                target_desc=target_desc,
                verified_by_state=state_changed,
            )

        bridge.recorder.record(
            action="click",
            target_id=target_key or f"click_{cx}_{cy}",
            target_desc=target_desc or target_key,
            x_norm=cx,
            y_norm=cy,
            params={"button": button, "clicks": int(clicks)},
            frame_before=before_img,
            frame_after=after_img,
            used_cloud_grounding=loc.get("tier") in ("robotics_er2", "robotics_er2_zoom", "capability_router"),
        )
        return {
            "ok": bool(send_res.get("ok", True)),
            "target_key": target_key,
            "x_norm": cx,
            "y_norm": cy,
            "tier": str(loc.get("tier", "direct")),
            "promoted": promoted,
            "screen": state_after.get("screen"),
            "input_result": send_res,
        }

    caps.append(click_target)

    @capability(
        "game.send_key",
        side_effect="local_write",
        resources=("desktop_input", "game.window"),
        permissions=("game.input",),
        tier=int(ChannelTier.P1_STRUCTURED_UI),
        adapter_name=f"game_input_{bridge.primary_backend.kind}",
        reliability=0.96,
        description="Send a deterministic hotkey or scancode key press to the game backend.",
        params_schema={
            "type": "object",
            "properties": {
                "key": {"type": "string", "default": "escape"},
                "hold_ms": {"type": "integer", "default": 60},
            },
        },
    )
    def send_key(
        ctx: CapabilityContext,
        key: str = "escape",
        hold_ms: int = 60,
    ) -> dict[str, Any]:
        resolved_key = bridge.profile.hotkeys.get(key, key)
        if ctx.runtime_dry_run:
            return {"ok": True, "dry_run": True, "key": resolved_key, "hold_ms": int(hold_ms)}
        res = bridge.primary_backend.send_input("key", {"key": resolved_key, "hold_ms": int(hold_ms)})
        bridge.recorder.record(
            action="key",
            target_id=resolved_key,
            target_desc=f"key:{resolved_key}",
            params={"key": resolved_key, "hold_ms": int(hold_ms)},
        )
        return res

    caps.append(send_key)

    @capability(
        "game.input_sequence",
        side_effect="local_write",
        resources=("desktop_input", "game.window"),
        permissions=("game.input",),
        tier=int(ChannelTier.P1_STRUCTURED_UI),
        adapter_name=f"game_input_{bridge.primary_backend.kind}",
        reliability=0.95,
        description="Execute a deterministic micro-batch of input actions in sequence.",
        params_schema={
            "type": "object",
            "properties": {
                "steps": {"type": "array", "items": {"type": "object"}},
            },
        },
    )
    def input_sequence(
        ctx: CapabilityContext,
        steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        seq = list(steps or [])
        if ctx.runtime_dry_run:
            return {"ok": True, "dry_run": True, "step_count": len(seq)}
        res = bridge.primary_backend.send_input("sequence", {"steps": seq})
        bridge.recorder.record(
            action="sequence",
            target_id=f"seq_{len(seq)}",
            target_desc=f"input_sequence({len(seq)})",
            params={"steps": seq},
        )
        return res

    caps.append(input_sequence)

    @capability(
        "game.wait_state",
        side_effect="read_only",
        resources=("game.window", "game.state"),
        permissions=("game.read",),
        tier=int(ChannelTier.P2_LOCAL_CV_OCR),
        adapter_name="game_reflex_wait",
        reliability=0.97,
        description="Event-driven local wait until a target screen/state stabilizes, preempting curtains/popups.",
        params_schema={
            "type": "object",
            "properties": {
                "expected_screen": {"type": "string"},
                "state_equals": {"type": "object"},
                "dismiss_overlays": {"type": "boolean", "default": True},
                "timeout_s": {"type": "number", "default": 10.0},
                "poll_interval_ms": {"type": "number", "default": 5.0},
                "vote_window": {"type": "integer", "default": 2},
            },
        },
    )
    def wait_state(
        ctx: CapabilityContext,
        expected_screen: str | None = None,
        state_equals: dict[str, Any] | None = None,
        dismiss_overlays: bool = True,
        timeout_s: float = 10.0,
        poll_interval_ms: float = 5.0,
        vote_window: int = 2,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "expected_screen": expected_screen,
                "stop_reason": "dry_run",
            }
        expected_map = dict(state_equals or {})
        if expected_screen:
            expected_map["screen"] = expected_screen
        if not expected_map:
            cond = ReflexCondition(predicate=lambda _f, _p, _s, _t: True)
        else:
            cond = ReflexCondition(state_equals=expected_map)

        dismiss_key = bridge.profile.hotkeys.get("dismiss", "escape")
        interrupts = _build_default_interrupts(dismiss_key) if dismiss_overlays else []

        def _state_fn(_img: Image.Image | None) -> dict[str, Any]:
            st = bridge.call("state.get")
            return {
                "screen": st.get("screen"),
                "gold": st.get("gold"),
                "stamina": st.get("stamina"),
                "stage_clears": st.get("stage_clears"),
            }

        res = bridge.reflex_engine.wait_for_state(
            bridge.grab_and_buffer_frame,
            bridge.primary_backend.send_input,
            ready_predicate=cond,
            state_fn=_state_fn,
            interrupts=interrupts,
            timeout_s=float(timeout_s),
            poll_interval_ms=float(poll_interval_ms),
            vote_window=int(vote_window),
        )
        return res.to_dict()

    caps.append(wait_state)

    @capability(
        "game.reflex_run",
        side_effect="local_write",
        resources=("desktop_input", "game.window", "game.state"),
        permissions=("game.input",),
        tier=int(ChannelTier.P2_LOCAL_CV_OCR),
        adapter_name="game_reflex_loop",
        reliability=0.95,
        description="Execute a fast local <50 ms reflex loop with interrupt preemption and stuck detection.",
        params_schema={
            "type": "object",
            "properties": {
                "expected_screen": {"type": "string"},
                "state_equals": {"type": "object"},
                "target_stage_clears": {"type": "integer"},
                "policy_task": {"type": "string"},
                "policy_key": {"type": "string"},
                "dismiss_overlays": {"type": "boolean", "default": True},
                "tick_interval_ms": {"type": "number", "default": 5.0},
                "max_duration_s": {"type": "number", "default": 15.0},
                "max_ticks": {"type": "integer", "default": 120},
                "stuck_window_ticks": {"type": "integer", "default": 40},
                "vote_window": {"type": "integer", "default": 2},
                "vote_min": {"type": "integer", "default": 2},
            },
        },
    )
    def reflex_run(
        ctx: CapabilityContext,
        expected_screen: str | None = None,
        state_equals: dict[str, Any] | None = None,
        target_stage_clears: int | None = None,
        policy_task: str = "",
        policy_key: str = "",
        dismiss_overlays: bool = True,
        tick_interval_ms: float = 5.0,
        max_duration_s: float = 15.0,
        max_ticks: int = 120,
        stuck_window_ticks: int = 40,
        vote_window: int = 2,
        vote_min: int = 2,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "ticks": 0,
                "stop_reason": "dry_run",
                "p95_tick_ms": 0.0,
            }

        expected_map = dict(state_equals or {})
        if expected_screen:
            expected_map["screen"] = expected_screen

        def _predicate(
            _f: Image.Image | None,
            _p: Image.Image | None,
            st: dict[str, Any],
            _elapsed: float,
        ) -> bool:
            if target_stage_clears is not None:
                if int(st.get("stage_clears", 0)) < int(target_stage_clears):
                    return False
            for k, v in expected_map.items():
                if st.get(k) != v:
                    return False
            return target_stage_clears is not None or bool(expected_map)

        def _state_fn(_img: Image.Image | None) -> dict[str, Any]:
            st = bridge.call("state.get")
            return {
                "screen": st.get("screen"),
                "gold": st.get("gold"),
                "stamina": st.get("stamina"),
                "stage_clears": st.get("stage_clears"),
            }

        def _send_dispatch(kind: str, action_params: dict[str, Any]) -> Any:
            if kind == "task":
                return bridge.call("backend.run_task", action_params)
            return bridge.primary_backend.send_input(kind, action_params)

        def _policy(
            _f: Image.Image | None,
            _p: Image.Image | None,
            st: dict[str, Any],
            _tick: int,
        ) -> tuple[str, dict[str, Any]] | None:
            if policy_task:
                if st.get("screen") == "reward":
                    return ("key", {"key": bridge.profile.hotkeys.get("dismiss", "escape")})
                return ("task", {"task_name": policy_task, "params": {}})
            if policy_key:
                return ("key", {"key": bridge.profile.hotkeys.get(policy_key, policy_key)})
            return None

        dismiss_key = bridge.profile.hotkeys.get("dismiss", "escape")
        interrupts = _build_default_interrupts(dismiss_key) if dismiss_overlays else []
        cfg = ReflexLoopConfig(
            tick_interval_ms=float(tick_interval_ms),
            max_duration_s=float(max_duration_s),
            max_ticks=int(max_ticks),
            stuck_window_ticks=int(stuck_window_ticks),
            vote_window=int(vote_window),
            vote_min=int(vote_min),
        )
        res = bridge.reflex_engine.run(
            bridge.grab_and_buffer_frame,
            _send_dispatch,
            state_fn=_state_fn,
            until_predicate=ReflexCondition(predicate=_predicate),
            policy_fn=_policy if (policy_task or policy_key) else None,
            interrupts=interrupts,
            config=cfg,
        )
        return res.to_dict()

    caps.append(reflex_run)

    @capability(
        "game.observe_telemetry",
        side_effect="read_only",
        resources=("game.state",),
        permissions=("game.read",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="game_telemetry_oracle",
        reliability=1.0,
        description="Capture or diff 4-signal telemetry (SQLite/state, logs, health, cold-restart).",
        params_schema={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["snapshot", "diff", "cold_restart_capture", "cold_restart_trigger", "cold_restart_verify"],
                    "default": "snapshot",
                },
                "tables": {"type": "array", "items": {"type": "string"}},
            },
        },
    )
    def observe_telemetry(
        ctx: CapabilityContext,
        mode: str = "snapshot",
        tables: list[str] | None = None,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {"ok": True, "dry_run": True, "mode": mode, "clean": True, "mutated_tables": []}
        if mode == "diff":
            return bridge.call("telemetry.diff")
        if mode == "cold_restart_capture":
            return bridge.call("cold_restart.capture")
        if mode == "cold_restart_trigger":
            return bridge.call("cold_restart.trigger")
        if mode == "cold_restart_verify":
            return bridge.call("cold_restart.verify", {"tables": list(tables or [])})
        return bridge.call("telemetry.snapshot")

    caps.append(observe_telemetry)

    @capability(
        "game.distill_skill",
        side_effect="local_write",
        resources=("game.state",),
        permissions=("game.distill",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="game_skill_compiler",
        reliability=0.99,
        description=(
            "Inline-compile recorded trajectory into a VerifiedSkill, run negative/positive OutcomeVerifier "
            "gates, save to SkillRegistry, and export a MaaFramework pipeline JSON."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "skill_id": {"type": "string", "default": "game_skill_01"},
                "name": {"type": "string", "default": "Distilled Game Skill"},
                "expected_mutated_tables": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "clear_recorder": {"type": "boolean", "default": False},
            },
        },
    )
    def distill_skill(
        ctx: CapabilityContext,
        skill_id: str = "game_skill_01",
        name: str = "Distilled Game Skill",
        expected_mutated_tables: list[str] | None = None,
        tags: list[str] | None = None,
        clear_recorder: bool = False,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "skill_id": skill_id,
                "status": "candidate",
                "maa_pipeline_nodes": 0,
            }

        recorded_steps: list[TrajectoryStep] = bridge.recorder.steps
        if not recorded_steps:
            recorded_steps = [
                TrajectoryStep(
                    step_id="step_01",
                    action="run_task",
                    target_id="default_noop",
                    target_desc="default_recorded_step",
                    params={},
                )
            ]

        mutated = list(bridge.last_telemetry_diff.get("mutated_tables") or [])
        target_tables = list(expected_mutated_tables or mutated)
        postconditions: list[ConditionSpec] = []
        if target_tables:
            postconditions.append(
                ConditionSpec(kind="db_table_changed", params={"tables": target_tables})
            )

        assets_dir = bridge.workdir / "skill_assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        skill = bridge.compiler.compile(
            skill_id=skill_id,
            name=name,
            steps=recorded_steps,
            postconditions=postconditions,
            assets_dir=assets_dir,
            app_scope=f"game:{bridge.profile.game_id}",
            description=f"Distilled from {bridge.profile.display_name} ({len(recorded_steps)} steps)",
            tags=list(tags or [bridge.profile.game_id, "distilled"]),
        )

        # Negative + Positive OutcomeVerifier verification gate
        negative_report = bridge.verifier.verify_all(
            postconditions,
            context={"db_changed_tables": []},
        )
        positive_report = bridge.verifier.verify_all(
            postconditions,
            context={"db_changed_tables": mutated},
        )
        negative_rejected = (not negative_report.ok) if postconditions else True
        verified = positive_report.ok and negative_rejected
        if verified:
            skill.status = "verified"

        saved_path = bridge.skill_registry.save(skill)
        maa_pipeline = bridge.compiler.export_to_maa_pipeline(skill)
        maa_path = bridge.workdir / "skills" / f"{skill_id}.maa_pipeline.json"
        maa_path.write_text(json.dumps(maa_pipeline, ensure_ascii=False, indent=2), encoding="utf-8")

        bridge.compliance_state["skill_distilled"] = True
        if clear_recorder:
            bridge.recorder.clear()

        return {
            "ok": verified,
            "skill_id": skill.skill_id,
            "skill_status": skill.status,
            "status": skill.status,
            "steps_compiled": len(skill.steps),
            "negative_gate_rejected": negative_rejected,
            "positive_gate_passed": positive_report.ok,
            "skill_path": str(saved_path),
            "maa_pipeline_path": str(maa_path),
            "maa_pipeline_nodes": len(maa_pipeline),
        }

    caps.append(distill_skill)

    @commit_point(
        reason="Destructive game save/account mutation requires explicit confirmation",
        requires_report=True,
    )
    @capability(
        "game.commit_destructive",
        side_effect="external_write",
        resources=("game.state",),
        permissions=("game.destructive",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="game_destructive_gate",
        reliability=1.0,
        description="Execute a gated destructive save/account mutation (requires confirm_commit=True).",
        params_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "default": "reset_save"},
                "reason": {"type": "string", "default": ""},
            },
        },
    )
    def commit_destructive(
        ctx: CapabilityContext,
        action: str = "reset_save",
        reason: str = "",
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {"ok": True, "dry_run": True, "action": action, "reason": reason}
        return bridge.call("destructive.reset", {"action": action, "reason": reason})

    caps.append(commit_destructive)

    return caps


__all__ = [
    "build_capabilities",
]
