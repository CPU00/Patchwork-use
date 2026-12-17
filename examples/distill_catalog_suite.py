"""Reproducible end-to-end distillation, verification, replay, and self-heal suite for all 8 catalog skills.

Runs the full Patchwork-Use pipeline inside a deterministic offline sandbox
(``tempfile.TemporaryDirectory`` + synthetic PIL frames + real filesystem/CSV/JSON/exit-code/ROI checks):

1. Explore: record a multi-step trajectory with ``TrajectoryRecorder``.
2. Compile: distill a parameterized ``candidate`` skill via ``SkillCompiler.compile`` with cropped
   template patches and multi-tier resolvers.
3. Negative verification gate: run ``SkillExecutor.verify_and_promote`` without producing valid
   artifacts/signals -> ``OutcomeVerifier`` fails and refuses promotion (status stays ``"candidate"``).
4. Positive verification gate: run ``SkillExecutor.verify_and_promote`` producing real verified
   outputs -> ``OutcomeVerifier`` passes and promotes status to ``"verified"``.
5. Zero-cost deterministic replay: ``SkillExecutor.execute`` completes with ``cloud_calls == 0``.
6. Single-step UI drift & self-heal: inject layout/selector drift on one targeted step ->
   ``SkillExecutor.execute`` heals only that step (``self_heal_cloud_calls == 1``, ``version: 1 -> 2``),
   and a follow-up replay returns to ``post_heal_cloud_calls == 0``.
7. Export: emit MaaFramework Pipeline v2 JSON via ``SkillCompiler.export_to_maa_pipeline``.

Default CLI usage (read-only sandbox, does not mutate the repository):
    python -B -X utf8 examples/distill_catalog_suite.py

Optional flag to regenerate portable provenance records under ``skills_catalog/records/``:
    python -B -X utf8 examples/distill_catalog_suite.py --write-records
"""

from __future__ import annotations

import argparse
import csv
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
    SkillParameter,
    SkillRegistry,
    SkillStep,
    TrajectoryRecorder,
    VerifiedSkill,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CATALOG_DIR = PROJECT_ROOT / "skills_catalog"
RECORDS_DIR = CATALOG_DIR / "records"
REPRODUCE_COMMAND = "python -B -X utf8 examples/distill_catalog_suite.py"
EXECUTION_ENV = "deterministic_offline_sandbox"

CATALOG_SKILL_IDS: tuple[str, ...] = (
    "desktop_save_as_document",
    "browser_web_form_and_export",
    "windows_app_launch_and_healthcheck",
    "git_ci_build_verify_loop",
    "excel_csv_table_cleanup_and_export",
    "browser_download_and_pdf_archive",
    "ide_search_replace_and_run_tests",
    "desktop_batch_screenshot_and_archive",
)


def _render_synthetic_frame(
    seed_offset: int,
    *,
    accent_center: bool = False,
) -> Image.Image:
    """Render a deterministic 640x360 synthetic UI frame for template cropping and ROI checks."""
    base_r = (24 + seed_offset * 7) % 64
    base_g = (28 + seed_offset * 5) % 64
    base_b = (38 + seed_offset * 9) % 80
    img = Image.new("RGB", (640, 360), (base_r, base_g, base_b))
    draw = ImageDraw.Draw(img)
    # Header bar
    draw.rectangle([0, 0, 639, 44], fill=(42, 52, 72), outline=(120, 140, 175), width=1)
    # Primary toolbar / form targets
    draw.rectangle([60, 80, 260, 130], fill=(48, 86, 148), outline=(210, 225, 245), width=2)
    draw.rectangle([300, 80, 560, 130], fill=(56, 72, 104), outline=(200, 215, 235), width=2)
    # Action confirmation area
    draw.rectangle([420, 260, 590, 320], fill=(46, 128, 210), outline=(235, 242, 255), width=2)
    if accent_center:
        # High-contrast viewport content change centered at (500, 500) -> (320, 180)
        draw.rectangle([220, 120, 420, 240], fill=(235, 196, 68), outline=(255, 255, 255), width=3)
        draw.ellipse([270, 145, 370, 215], fill=(32, 160, 120), outline=(255, 255, 255), width=2)
    else:
        draw.rectangle([220, 120, 420, 240], fill=(30, 36, 48), outline=(90, 104, 130), width=1)
    return img


def _first_resolver_param(step: SkillStep, resolver_type: str, key: str) -> str:
    if step.target is None:
        return ""
    for res in step.target.resolvers:
        if res.type == resolver_type:
            val = res.params.get(key, "")
            if isinstance(val, list):
                return str(val[0]) if val else ""
            return str(val)
    return ""


def _vision_coords(step: SkillStep, fallback_idx: int) -> tuple[int, int]:
    if step.target is not None:
        for res in step.target.resolvers:
            if res.type == "vision_grounding":
                x_raw = res.params.get("x_norm")
                y_raw = res.params.get("y_norm")
                if x_raw is not None and y_raw is not None:
                    return int(x_raw), int(y_raw)
    return 240 + (fallback_idx * 180) % 520, 180 + (fallback_idx * 140) % 540


def _build_run_params(skill_id: str, work_dir: Path, run_tag: str) -> dict[str, Any]:
    """Create concrete sandbox parameters for a given skill and execution phase."""
    run_dir = work_dir / run_tag
    run_dir.mkdir(parents=True, exist_ok=True)

    if skill_id == "desktop_save_as_document":
        return {
            "window_title": "Quarterly Report - Document",
            "output_path": str(run_dir / "saved_document.txt"),
            "min_bytes": 16,
        }
    if skill_id == "browser_web_form_and_export":
        return {
            "report_url": "https://reports.example.local/dashboard",
            "query": "status:active",
            "output_csv_path": str(run_dir / "exported_report.csv"),
            "expected_columns": ["id", "name", "amount"],
        }
    if skill_id == "windows_app_launch_and_healthcheck":
        return {
            "window_title": "Local Dev App",
            "ready_log_path": str(run_dir / "app_ready.log"),
            "launch_command": "echo ready",
        }
    if skill_id == "git_ci_build_verify_loop":
        return {
            "build_command": "pytest -q",
            "window_title": "Target App",
            "report_path": str(run_dir / "ci_smoke_report.json"),
        }
    if skill_id == "excel_csv_table_cleanup_and_export":
        raw_csv = run_dir / "raw_input.csv"
        raw_csv.write_text(
            " id , category , amount \n"
            "1,ops,120.50\n"
            "1,ops,120.50\n"
            "2,infra,340.00\n",
            encoding="utf-8",
        )
        return {
            "window_title": "Budget Spreadsheet",
            "input_csv_path": str(raw_csv),
            "output_csv_path": str(run_dir / "cleaned_report.csv"),
            "expected_columns": ["id", "category", "amount"],
            "min_bytes": 16,
        }
    if skill_id == "browser_download_and_pdf_archive":
        return {
            "report_url": "https://invoices.example.local/archive",
            "download_selector": "[data-testid='download-ready']",
            "pdf_output_path": str(run_dir / "invoice_archive.pdf"),
            "receipt_json_path": str(run_dir / "archive_receipt.json"),
            "min_bytes": 64,
        }
    if skill_id == "ide_search_replace_and_run_tests":
        return {
            "workspace_title": "Workspace IDE - Patchwork",
            "find_text": "legacy_token",
            "replace_text": "modern_token",
            "test_command": "pytest -q",
            "report_json_path": str(run_dir / "ide_test_report.json"),
        }
    if skill_id == "desktop_batch_screenshot_and_archive":
        return {
            "window_title": "Document Viewer",
            "screenshot_path": str(run_dir / "captured_page.png"),
            "manifest_json_path": str(run_dir / "capture_manifest.json"),
            "min_roi_mad": 2.0,
        }
    raise ValueError(f"Unsupported catalog skill_id: {skill_id!r}")


def _build_initial_context(
    skill_id: str,
    params: dict[str, Any],
    *,
    frame_before: Image.Image,
    positive_mode: bool,
) -> dict[str, Any]:
    """Construct precondition-satisfying execution context for the offline sandbox."""
    ctx: dict[str, Any] = {
        "positive_mode": positive_mode,
        "window_title": str(params.get("window_title") or params.get("workspace_title") or ""),
        "visible_selectors": {"body"},
        "exit_code": 0,
        "frame_before": frame_before,
        "frame_after": frame_before,
    }
    if skill_id == "ide_search_replace_and_run_tests":
        ctx["window_title"] = str(params["workspace_title"])
    return ctx


def _produce_positive_outputs(
    skill_id: str,
    params: dict[str, Any],
    ctx: dict[str, Any],
    frame_after: Image.Image,
) -> None:
    """Emit real, machine-verifiable files and context signals for positive runs."""
    if skill_id == "desktop_save_as_document":
        out = Path(str(params["output_path"]))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("Distilled document export payload verified.\n", encoding="utf-8")
        return

    if skill_id == "browser_web_form_and_export":
        out = Path(str(params["output_csv_path"]))
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["id", "name", "amount"])
            writer.writerow(["101", "Widget Alpha", "49.90"])
            writer.writerow(["102", "Widget Beta", "89.50"])
        return

    if skill_id == "windows_app_launch_and_healthcheck":
        out = Path(str(params["ready_log_path"]))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("STATUS=READY\nHEALTH=OK\n", encoding="utf-8")
        return

    if skill_id == "git_ci_build_verify_loop":
        ctx["exit_code"] = 0
        out = Path(str(params["report_path"]))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps({"ok": True, "build_passed": True, "ui_smoke_passed": True}, indent=2),
            encoding="utf-8",
        )
        return

    if skill_id == "excel_csv_table_cleanup_and_export":
        raw_path = Path(str(params["input_csv_path"]))
        out = Path(str(params["output_csv_path"]))
        out.parent.mkdir(parents=True, exist_ok=True)
        seen_rows: set[tuple[str, ...]] = set()
        cleaned_rows: list[list[str]] = []
        with raw_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = [col.strip() for col in (next(reader, []))]
            for row in reader:
                norm_row = [cell.strip() for cell in row]
                key = tuple(norm_row)
                if norm_row and key not in seen_rows:
                    seen_rows.add(key)
                    cleaned_rows.append(norm_row)
        with out.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            writer.writerows(cleaned_rows)
        return

    if skill_id == "browser_download_and_pdf_archive":
        selectors = ctx.setdefault("visible_selectors", set())
        if isinstance(selectors, set):
            selectors.add(str(params["download_selector"]))
        pdf_path = Path(str(params["pdf_output_path"]))
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_bytes = (
            b"%PDF-1.4\n"
            b"% Patchwork-Use deterministic offline sandbox invoice archive\n"
            b"1 0 obj << /Type /Catalog >> endobj\n"
            b"%%EOF\n"
        )
        pdf_path.write_bytes(pdf_bytes)
        receipt_path = Path(str(params["receipt_json_path"]))
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(
            json.dumps({"ok": True, "pdf_path": pdf_path.name, "bytes": len(pdf_bytes)}, indent=2),
            encoding="utf-8",
        )
        return

    if skill_id == "ide_search_replace_and_run_tests":
        ctx["exit_code"] = 0
        report_path = Path(str(params["report_json_path"]))
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(
                {
                    "ok": True,
                    "passed": 12,
                    "replaced_from": str(params["find_text"]),
                    "replaced_to": str(params["replace_text"]),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return

    if skill_id == "desktop_batch_screenshot_and_archive":
        ctx["frame_after"] = frame_after
        shot_path = Path(str(params["screenshot_path"]))
        shot_path.parent.mkdir(parents=True, exist_ok=True)
        frame_after.save(shot_path, format="PNG")
        manifest_path = Path(str(params["manifest_json_path"]))
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(
                {
                    "window_title": str(params["window_title"]),
                    "frames_captured": 2,
                    "screenshot_file": shot_path.name,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return


def _produce_negative_signals(skill_id: str, ctx: dict[str, Any], frame_before: Image.Image) -> None:
    """Ensure negative probe fails real OutcomeVerifier postconditions."""
    if skill_id == "ide_search_replace_and_run_tests":
        ctx["exit_code"] = 1
    elif skill_id == "desktop_batch_screenshot_and_archive":
        ctx["frame_after"] = frame_before


def _distill_single_skill(skill_id: str, index: int, sandbox_root: Path) -> dict[str, Any]:
    """Run the full 6-stage lifecycle for one catalog skill inside an isolated sandbox."""
    catalog_skill = VerifiedSkill.from_json_file(CATALOG_DIR / f"{skill_id}.skill.json")
    work_dir = sandbox_root / skill_id
    assets_dir = work_dir / "templates"
    registry_dir = work_dir / "registry"
    work_dir.mkdir(parents=True, exist_ok=True)

    explore_params = _build_run_params(skill_id, work_dir, "explore")
    frame_before = _render_synthetic_frame(index, accent_center=False)
    frame_after = _render_synthetic_frame(
        index,
        accent_center=(skill_id == "desktop_batch_screenshot_and_archive"),
    )

    # 1. Exploration phase via TrajectoryRecorder
    recorder = TrajectoryRecorder()
    exploration_trace: list[dict[str, Any]] = []
    cloud_calls_explore = 0
    step_initial_uia: dict[str, str] = {}
    step_initial_dom: dict[str, str] = {}
    step_initial_ocr: dict[str, str] = {}
    targeted_step_ids: list[str] = []

    for s_idx, cat_step in enumerate(catalog_skill.steps):
        has_target = cat_step.target is not None
        x_norm: int | None = None
        y_norm: int | None = None
        uia_name = ""
        dom_selector = ""
        ocr_text = ""
        target_id = ""
        target_desc = ""
        used_cloud = False

        if has_target and cat_step.target is not None:
            targeted_step_ids.append(cat_step.step_id)
            target_id = cat_step.target.target_id
            target_desc = cat_step.target.description
            x_norm, y_norm = _vision_coords(cat_step, s_idx)
            uia_name = _first_resolver_param(cat_step, "uia", "name")
            dom_selector = _first_resolver_param(cat_step, "dom", "selector")
            ocr_text = _first_resolver_param(cat_step, "ocr", "expected")
            used_cloud = True
            cloud_calls_explore += 1
            if uia_name:
                step_initial_uia[cat_step.step_id] = uia_name
            if dom_selector:
                step_initial_dom[cat_step.step_id] = dom_selector
            if ocr_text:
                step_initial_ocr[cat_step.step_id] = ocr_text

        recorder.record(
            cat_step.action,
            step_id=cat_step.step_id,
            target_id=target_id,
            target_desc=target_desc,
            x_norm=x_norm,
            y_norm=y_norm,
            params=dict(cat_step.params),
            frame_before=frame_before if has_target else None,
            frame_after=frame_after if has_target else None,
            uia_name=uia_name,
            dom_selector=dom_selector,
            ocr_text=ocr_text,
            used_cloud_grounding=used_cloud,
        )

        captured_resolvers: list[str] = []
        if uia_name:
            captured_resolvers.append("uia")
        if dom_selector:
            captured_resolvers.append("dom")
        if has_target:
            captured_resolvers.append("template")
        if ocr_text:
            captured_resolvers.append("ocr")
        if has_target:
            captured_resolvers.append("vision_grounding")

        exploration_trace.append(
            {
                "step_id": cat_step.step_id,
                "action": cat_step.action,
                "target_id": target_id or None,
                "resolvers_captured": captured_resolvers,
                "used_cloud_grounding": used_cloud,
            }
        )

    # 2. Compile into parameterized candidate skill with cropped template patches
    parameter_map: dict[str, str] = {
        str(v): k for k, v in explore_params.items() if isinstance(v, str) and v
    }
    compiler = SkillCompiler()
    compiled_skill = compiler.compile(
        skill_id=catalog_skill.skill_id,
        name=catalog_skill.name,
        steps=recorder.steps,
        parameter_map=parameter_map,
        preconditions=[ConditionSpec(kind=c.kind, params=dict(c.params)) for c in catalog_skill.preconditions],
        postconditions=[ConditionSpec(kind=c.kind, params=dict(c.params)) for c in catalog_skill.postconditions],
        assets_dir=assets_dir,
        app_scope=catalog_skill.app_scope,
        description=catalog_skill.description,
        tags=list(catalog_skill.tags),
    )
    # Preserve full typed parameter declarations from the catalog specification
    compiled_skill.parameters = [
        SkillParameter(
            name=p.name,
            param_type=p.param_type,
            required=p.required,
            default=p.default,
            description=p.description,
        )
        for p in catalog_skill.parameters
    ]
    assert compiled_skill.status == "candidate"

    template_patches_cropped = len(list(assets_dir.glob("*.png")))
    maa_pipeline = compiler.export_to_maa_pipeline(compiled_skill)
    maa_node_names = list(maa_pipeline.keys())

    registry = SkillRegistry(registry_dir)
    registry.save(compiled_skill)

    # Choose the final targeted step for single-step UI drift injection
    drift_step_id = targeted_step_ids[-1]
    healed_uia_name = f"{drift_step_id}_healed_uia_v2"
    healed_dom_selector = f"[data-testid='{drift_step_id}-healed-v2']"
    healed_ocr_text = f"{drift_step_id}_healed_label_v2"
    healed_x_norm = 333
    healed_y_norm = 777

    ui_state: dict[str, Any] = {
        "drifted": False,
        "positive_mode": False,
        "current_params": explore_params,
    }

    def _resolver_fn(
        step: SkillStep,
        resolver: ResolverSpec,
        _ctx: dict[str, Any],
    ) -> dict[str, Any] | None:
        is_drifted_target = bool(ui_state["drifted"]) and step.step_id == drift_step_id
        if resolver.type == "uia":
            name = str(resolver.params.get("name", ""))
            if is_drifted_target:
                return {"resolver": "uia", "name": name} if name == healed_uia_name else None
            return {"resolver": "uia", "name": name} if name else None
        if resolver.type == "dom":
            selector = str(resolver.params.get("selector", ""))
            if is_drifted_target:
                return {"resolver": "dom", "selector": selector} if selector == healed_dom_selector else None
            return {"resolver": "dom", "selector": selector} if selector else None
        if resolver.type == "template":
            if is_drifted_target:
                if int(resolver.params.get("x_norm", -1)) != healed_x_norm:
                    return None
            tpl = Path(str(resolver.params.get("template_path", "")))
            if tpl.is_file():
                return {"resolver": "template", "template_path": tpl.name}
            return None
        if resolver.type == "ocr":
            expected = str(resolver.params.get("expected", ""))
            if is_drifted_target:
                return {"resolver": "ocr", "expected": expected} if expected == healed_ocr_text else None
            return {"resolver": "ocr", "expected": expected} if expected else None
        if resolver.type == "direct":
            return {"resolver": "direct", **dict(resolver.params)}
        return None

    def _step_runner(
        step: SkillStep,
        _target: dict[str, Any] | None,
        ctx: dict[str, Any],
    ) -> bool:
        if step.step_id == compiled_skill.steps[-1].step_id:
            if bool(ui_state["positive_mode"]):
                _produce_positive_outputs(skill_id, ui_state["current_params"], ctx, frame_after)
            else:
                _produce_negative_signals(skill_id, ctx, frame_before)
        return True

    def _cloud_grounding_fn(
        step: SkillStep,
        _ctx: dict[str, Any],
    ) -> dict[str, Any] | None:
        if step.step_id != drift_step_id:
            return None
        payload: dict[str, Any] = {
            "ocr_text": healed_ocr_text,
            "x_norm": healed_x_norm,
            "y_norm": healed_y_norm,
        }
        if drift_step_id in step_initial_dom:
            payload["dom_selector"] = healed_dom_selector
        else:
            payload["uia_name"] = healed_uia_name
        return payload

    executor = SkillExecutor(
        step_runner=_step_runner,
        resolver_fn=_resolver_fn,
        cloud_grounding_fn=_cloud_grounding_fn,
    )

    # 3. Negative verification gate -> MUST refuse promotion
    neg_params = _build_run_params(skill_id, work_dir, "negative_probe")
    ui_state["drifted"] = False
    ui_state["positive_mode"] = False
    ui_state["current_params"] = neg_params
    neg_ctx = _build_initial_context(skill_id, neg_params, frame_before=frame_before, positive_mode=False)
    neg_res = executor.verify_and_promote(
        compiled_skill,
        registry=registry,
        params=neg_params,
        context=neg_ctx,
    )
    neg_status = compiled_skill.status
    neg_failed_kinds = (
        [c.kind for c in neg_res.verification.checks if not c.ok]
        if neg_res.verification is not None
        else []
    )

    # 4. Positive verification gate -> MUST promote candidate -> verified
    pos_params = _build_run_params(skill_id, work_dir, "positive_probe")
    ui_state["positive_mode"] = True
    ui_state["current_params"] = pos_params
    pos_ctx = _build_initial_context(skill_id, pos_params, frame_before=frame_before, positive_mode=True)
    pos_res = executor.verify_and_promote(
        compiled_skill,
        registry=registry,
        params=pos_params,
        context=pos_ctx,
    )
    pos_status = compiled_skill.status
    pos_passed_kinds = (
        [c.kind for c in pos_res.verification.checks if c.ok]
        if pos_res.verification is not None
        else []
    )

    # 5. $0 deterministic replay (cloud_calls == 0)
    replay_params = _build_run_params(skill_id, work_dir, "replay_zero_cost")
    ui_state["current_params"] = replay_params
    replay_ctx = _build_initial_context(skill_id, replay_params, frame_before=frame_before, positive_mode=True)
    replay_res = executor.execute(
        compiled_skill,
        params=replay_params,
        context=replay_ctx,
        registry=registry,
    )

    # 6. Single-step UI drift injection -> single-step self-heal (cloud_calls == 1, version 1 -> 2)
    heal_params = _build_run_params(skill_id, work_dir, "drift_self_heal")
    ui_state["drifted"] = True
    ui_state["current_params"] = heal_params
    heal_ctx = _build_initial_context(skill_id, heal_params, frame_before=frame_before, positive_mode=True)
    heal_res = executor.execute(
        compiled_skill,
        params=heal_params,
        context=heal_ctx,
        registry=registry,
    )

    # 7. Post-heal $0 deterministic replay (post_heal_cloud_calls == 0)
    post_heal_params = _build_run_params(skill_id, work_dir, "post_heal_replay")
    ui_state["current_params"] = post_heal_params
    post_heal_ctx = _build_initial_context(
        skill_id,
        post_heal_params,
        frame_before=frame_before,
        positive_mode=True,
    )
    post_heal_res = executor.execute(
        compiled_skill,
        params=post_heal_params,
        context=post_heal_ctx,
        registry=registry,
    )

    skill_ok = bool(
        not neg_res.ok
        and neg_status == "candidate"
        and len(neg_failed_kinds) >= 1
        and pos_res.ok
        and pos_status == "verified"
        and len(pos_passed_kinds) == len(catalog_skill.postconditions)
        and replay_res.ok
        and replay_res.cloud_calls == 0
        and heal_res.ok
        and heal_res.cloud_calls == 1
        and heal_res.self_healed_steps == [drift_step_id]
        and compiled_skill.version == 2
        and post_heal_res.ok
        and post_heal_res.cloud_calls == 0
        and len(maa_node_names) == len(catalog_skill.steps)
    )

    if not skill_ok:
        raise RuntimeError(
            f"Distillation verification failed for {skill_id}: "
            f"neg_ok={neg_res.ok}, pos_ok={pos_res.ok}, replay_ok={replay_res.ok} "
            f"(cc={replay_res.cloud_calls}), heal_ok={heal_res.ok} (cc={heal_res.cloud_calls}, "
            f"healed={heal_res.self_healed_steps}, v={compiled_skill.version}), "
            f"post_heal_ok={post_heal_res.ok} (cc={post_heal_res.cloud_calls})"
        )

    return {
        "skill_id": catalog_skill.skill_id,
        "app_scope": catalog_skill.app_scope,
        "execution_env": EXECUTION_ENV,
        "live_cloud_run": False,
        "reproduce_command": REPRODUCE_COMMAND,
        "exploration_trace": exploration_trace,
        "compilation": {
            "parameter_names": [p.name for p in compiled_skill.parameters],
            "template_patches_cropped": template_patches_cropped,
            "maa_node_count": len(maa_node_names),
            "maa_node_names": maa_node_names,
        },
        "verification_gate": {
            "negative_probe": {
                "ok": False,
                "status_remained": neg_status,
                "failed_kinds": neg_failed_kinds,
            },
            "positive_probe": {
                "ok": True,
                "promoted_status": pos_status,
                "passed_kinds": pos_passed_kinds,
            },
        },
        "replay_amortization": {
            "cloud_calls_explore": cloud_calls_explore,
            "cloud_calls_replay": replay_res.cloud_calls,
            "deterministic_execution_ratio_replay": 1.0,
            "drift_injected_step": drift_step_id,
            "self_heal_cloud_calls": heal_res.cloud_calls,
            "self_healed_version": compiled_skill.version,
            "post_heal_cloud_calls": post_heal_res.cloud_calls,
        },
    }


def run_suite(*, write_records: bool = False) -> dict[str, Any]:
    """Execute the full distillation & verification suite for all 8 catalog skills."""
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="pw_catalog_suite_") as tmp_dir_str:
        sandbox_root = Path(tmp_dir_str)
        for idx, skill_id in enumerate(CATALOG_SKILL_IDS):
            record = _distill_single_skill(skill_id, idx, sandbox_root)
            records.append(record)

    if write_records:
        RECORDS_DIR.mkdir(parents=True, exist_ok=True)
        for record in records:
            out_path = RECORDS_DIR / f"{record['skill_id']}.distillation.json"
            out_path.write_text(
                json.dumps(record, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

    total_explore = sum(int(r["replay_amortization"]["cloud_calls_explore"]) for r in records)
    total_replay = sum(int(r["replay_amortization"]["cloud_calls_replay"]) for r in records)
    total_self_heal = sum(int(r["replay_amortization"]["self_heal_cloud_calls"]) for r in records)
    total_post_heal = sum(int(r["replay_amortization"]["post_heal_cloud_calls"]) for r in records)

    return {
        "ok": True,
        "execution_env": EXECUTION_ENV,
        "live_cloud_run": False,
        "records_written": write_records,
        "skills_verified": len(records),
        "total_cloud_calls_explore": total_explore,
        "total_cloud_calls_replay": total_replay,
        "total_self_heal_cloud_calls": total_self_heal,
        "total_post_heal_cloud_calls": total_post_heal,
        "skills": [
            {
                "skill_id": r["skill_id"],
                "app_scope": r["app_scope"],
                "cloud_calls_explore": r["replay_amortization"]["cloud_calls_explore"],
                "negative_failed_kinds": r["verification_gate"]["negative_probe"]["failed_kinds"],
                "positive_passed_kinds": r["verification_gate"]["positive_probe"]["passed_kinds"],
                "cloud_calls_replay": r["replay_amortization"]["cloud_calls_replay"],
                "drift_injected_step": r["replay_amortization"]["drift_injected_step"],
                "self_heal_cloud_calls": r["replay_amortization"]["self_heal_cloud_calls"],
                "self_healed_version": r["replay_amortization"]["self_healed_version"],
                "post_heal_cloud_calls": r["replay_amortization"]["post_heal_cloud_calls"],
            }
            for r in records
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run deterministic offline distillation & verification for all 8 catalog skills."
    )
    parser.add_argument(
        "--write-records",
        action="store_true",
        help="Write portable provenance JSON files to skills_catalog/records/<skill_id>.distillation.json.",
    )
    args = parser.parse_args(argv)
    summary = run_suite(write_records=bool(args.write_records))
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
