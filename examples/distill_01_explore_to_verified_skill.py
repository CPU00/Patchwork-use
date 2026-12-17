"""Runnable Example 01: Full Explore -> Distill -> Verify -> Zero-Cost Replay -> Self-Heal loop.

Demonstrates:
1. AI explores a novel synthetic 2-step UI using simulated cloud grounding (cloud_calls = 2),
   recording a TrajectoryRecorder trace.
2. SkillCompiler.compile(...) distills a parameterized candidate skill (${output_path}) with
   cropped template patches, multi-tier resolvers, and real file_exists/file_nonempty postconditions.
3. Negative check: replay when output file is NOT written -> verify_and_promote REFUSES to promote
   (status stays "candidate").
4. Positive check: replay writes real temp file -> OutcomeVerifier passes -> status="verified".
5. Zero-cost deterministic replay -> cloud_calls == 0 (<10ms).
6. Simulated UI layout drift on step 2 -> SkillExecutor self-heals ONLY step 2 (cloud_calls == 1,
   version 1 -> 2), then replays again with cloud_calls == 0.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from PIL import Image, ImageDraw

from patchwork_use.skills import (
    ConditionSpec,
    ResolverSpec,
    SkillCompiler,
    SkillExecutor,
    SkillRegistry,
    SkillStep,
    TrajectoryRecorder,
)


def _render_synthetic_ui(*, export_btn_box: tuple[int, int, int, int]) -> Image.Image:
    """Render a deterministic synthetic 2-step desktop dialog frame."""
    img = Image.new("RGB", (640, 360), (24, 28, 38))
    draw = ImageDraw.Draw(img)
    # Step 1 target: Filename input box
    draw.rectangle([80, 110, 460, 150], fill=(38, 46, 64), outline=(180, 195, 220), width=2)
    # Step 2 target: Export button (position can drift)
    draw.rectangle(list(export_btn_box), fill=(46, 120, 210), outline=(235, 242, 255), width=2)
    return img


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pw_distill_01_") as tmp_dir_str:
        work_dir = Path(tmp_dir_str)
        assets_dir = work_dir / "templates"
        registry_dir = work_dir / "registry"
        explore_output = work_dir / "explore_draft.txt"

        # 1. Exploration phase (simulated cloud grounding: 2 cloud calls)
        cloud_calls_explore = 0
        frame_initial = _render_synthetic_ui(export_btn_box=(440, 240, 580, 290))
        frame_after_type = _render_synthetic_ui(export_btn_box=(440, 240, 580, 290))

        recorder = TrajectoryRecorder()
        cloud_calls_explore += 1
        recorder.record(
            "type_text",
            step_id="fill_output_path",
            target_id="filename_edit",
            target_desc="Document output path input field",
            x_norm=420,
            y_norm=360,
            params={"text": str(explore_output)},
            frame_before=frame_initial,
            frame_after=frame_after_type,
            uia_name="OutputPathEdit",
            ocr_text="Output Path",
            used_cloud_grounding=True,
        )
        cloud_calls_explore += 1
        recorder.record(
            "click",
            step_id="click_export",
            target_id="export_button",
            target_desc="Export document confirmation button",
            x_norm=797,
            y_norm=736,
            params={"button": "left"},
            frame_before=frame_after_type,
            frame_after=frame_after_type,
            uia_name="ExportButton_v1",
            ocr_text="Export",
            used_cloud_grounding=True,
        )

        # 2. Compile into parameterized candidate VerifiedSkill with template patches
        compiler = SkillCompiler()
        skill = compiler.compile(
            skill_id="synthetic_export_document",
            name="Synthetic Export Document",
            steps=recorder.steps,
            parameter_map={str(explore_output): "output_path"},
            postconditions=[
                ConditionSpec(kind="file_exists", params={"path": str(explore_output)}),
                ConditionSpec(kind="file_nonempty", params={"path": str(explore_output), "min_bytes": 8}),
            ],
            assets_dir=assets_dir,
            app_scope="desktop",
            description="Distilled 2-step document export workflow.",
            tags=["desktop", "distilled", "export"],
        )
        assert skill.status == "candidate"
        template_files = sorted(p.name for p in assets_dir.glob("*.png"))

        registry = SkillRegistry(registry_dir)
        registry.save(skill)

        # Simulated UI state controlling whether deterministic resolvers match
        ui_state: dict[str, Any] = {
            "write_file": False,
            "layout_drifted": False,
            "active_uia_names": {"OutputPathEdit", "ExportButton_v1"},
            "active_export_x_norm": 797,
            "active_export_y_norm": 736,
        }

        def _resolver_fn(
            step: SkillStep,
            resolver: ResolverSpec,
            _ctx: dict[str, Any],
        ) -> dict[str, Any] | None:
            if resolver.type == "uia":
                name = str(resolver.params.get("name", ""))
                if name in ui_state["active_uia_names"]:
                    return {"resolver": "uia", "name": name}
                return None
            if resolver.type == "template":
                if step.step_id == "click_export" and ui_state["layout_drifted"]:
                    if int(resolver.params.get("x_norm", -1)) != int(ui_state["active_export_x_norm"]):
                        return None
                tpl = Path(str(resolver.params.get("template_path", "")))
                if tpl.is_file():
                    return {"resolver": "template", "template_path": str(tpl)}
                return None
            if resolver.type == "ocr":
                if step.step_id == "click_export" and ui_state["layout_drifted"]:
                    if str(resolver.params.get("expected", "")) != "Save & Export":
                        return None
                return {"resolver": "ocr", "expected": resolver.params.get("expected")}
            if resolver.type == "direct":
                return {"resolver": "direct", **dict(resolver.params)}
            return None

        def _step_runner(
            step: SkillStep,
            _target: dict[str, Any] | None,
            ctx: dict[str, Any],
        ) -> bool:
            if step.step_id == "fill_output_path":
                ctx["typed_path"] = str(step.params.get("text", ""))
                return True
            if step.step_id == "click_export":
                out_str = str(ctx.get("typed_path", ""))
                if ui_state["write_file"] and out_str:
                    out_p = Path(out_str)
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    out_p.write_text("distilled-document-payload\n", encoding="utf-8")
                return True
            return True

        def _cloud_grounding_fn(
            step: SkillStep,
            _ctx: dict[str, Any],
        ) -> dict[str, Any] | None:
            if step.step_id == "click_export":
                return {
                    "uia_name": "ExportButton_v2",
                    "ocr_text": "Save & Export",
                    "x_norm": int(ui_state["active_export_x_norm"]),
                    "y_norm": int(ui_state["active_export_y_norm"]),
                }
            return None

        executor = SkillExecutor(
            step_runner=_step_runner,
            resolver_fn=_resolver_fn,
            cloud_grounding_fn=_cloud_grounding_fn,
        )

        # 3. Negative check: output file is NOT written -> MUST NOT promote
        neg_out = work_dir / "negative_not_written.txt"
        ui_state["write_file"] = False
        neg_res = executor.verify_and_promote(
            skill,
            registry=registry,
            params={"output_path": str(neg_out)},
        )
        negative_check_status = skill.status

        # 4. Positive check: output file IS written -> OutcomeVerifier passes -> promoted to verified
        pos_out = work_dir / "positive_verified.txt"
        ui_state["write_file"] = True
        pos_res = executor.verify_and_promote(
            skill,
            registry=registry,
            params={"output_path": str(pos_out)},
        )
        promoted_status = skill.status

        # 5. Zero-cost deterministic replay (cloud_calls == 0)
        replay_out = work_dir / "replay_zero_cost.txt"
        replay_res = executor.execute(
            skill,
            params={"output_path": str(replay_out)},
            registry=registry,
        )

        # 6. Simulated UI layout drift on step 2 -> single-step self-healing (cloud_calls == 1, v1 -> v2)
        ui_state["layout_drifted"] = True
        ui_state["active_uia_names"] = {"OutputPathEdit", "ExportButton_v2"}
        ui_state["active_export_x_norm"] = 220
        ui_state["active_export_y_norm"] = 810

        healed_out = work_dir / "healed_v2.txt"
        heal_res = executor.execute(
            skill,
            params={"output_path": str(healed_out)},
            registry=registry,
        )

        # 7. Post-heal deterministic replay -> back to cloud_calls == 0!
        post_heal_out = work_dir / "post_heal_zero_cost.txt"
        post_heal_res = executor.execute(
            skill,
            params={"output_path": str(post_heal_out)},
            registry=registry,
        )

        ok = bool(
            cloud_calls_explore == 2
            and len(template_files) == 2
            and not neg_res.ok
            and negative_check_status == "candidate"
            and pos_res.ok
            and promoted_status == "verified"
            and replay_res.ok
            and replay_res.cloud_calls == 0
            and heal_res.ok
            and heal_res.cloud_calls == 1
            and heal_res.self_healed_steps == ["click_export"]
            and skill.version == 2
            and post_heal_res.ok
            and post_heal_res.cloud_calls == 0
        )

        summary = {
            "ok": ok,
            "example": "distill_01_explore_to_verified_skill",
            "skill_id": skill.skill_id,
            "cloud_calls_explore": cloud_calls_explore,
            "template_patches_created": len(template_files),
            "negative_check_ok": neg_res.ok,
            "negative_check_status": negative_check_status,
            "positive_check_ok": pos_res.ok,
            "promoted_status": promoted_status,
            "cloud_calls_replay": replay_res.cloud_calls,
            "replay_latency_ms": round(replay_res.latency_ms, 3),
            "self_heal_cloud_calls": heal_res.cloud_calls,
            "self_healed_steps": heal_res.self_healed_steps,
            "self_healed_version": skill.version,
            "post_heal_cloud_calls": post_heal_res.cloud_calls,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
