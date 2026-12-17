"""Tests for v0.3.0 Verified Skill schema, OutcomeVerifier, SkillCompiler, SkillExecutor, and SkillRegistry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
import pytest

from patchwork_use.macros.engine import MacroGraph
from patchwork_use.skills import (
    ConditionSpec,
    OutcomeVerifier,
    ResolverSpec,
    SkillCompiler,
    SkillExecutor,
    SkillRegistry,
    SkillStep,
    TargetBinding,
    TrajectoryRecorder,
    VerifiedSkill,
    render_params,
)


def _make_sample_frame(color: tuple[int, int, int] = (30, 40, 50), accent: tuple[int, int, int] = (220, 180, 40)) -> Image.Image:
    img = Image.new("RGB", (200, 120), color=color)
    draw = ImageDraw.Draw(img)
    draw.rectangle((80, 40, 120, 80), fill=accent)
    return img


def test_render_params_and_schema_roundtrip(tmp_path: Path) -> None:
    nested = {
        "path": "${output_path}",
        "label": "export:${output_path}:v1",
        "count": "${row_limit}",
        "items": ["${output_path}", "${unknown_keep}"],
    }
    rendered = render_params(nested, {"output_path": "reports/q1.csv", "row_limit": 42})
    assert rendered["path"] == "reports/q1.csv"
    assert rendered["label"] == "export:reports/q1.csv:v1"
    assert rendered["count"] == 42
    assert rendered["items"] == ["reports/q1.csv", "${unknown_keep}"]

    skill = VerifiedSkill(
        skill_id="export_report",
        name="Export Monthly Report",
        description="Exports CSV report",
        app_scope="desktop",
        tags=["csv", "finance"],
        steps=[
            SkillStep(
                step_id="click_export",
                action="click",
                target=TargetBinding(
                    target_id="export_btn",
                    description="Export button",
                    resolvers=[ResolverSpec(type="uia", params={"name": "Export"})],
                ),
                wait_freeze_ms=250,
            )
        ],
        postconditions=[ConditionSpec(kind="file_exists", params={"path": "${output_path}"})],
    )
    out_file = tmp_path / "export_report.skill.json"
    out_file.write_text(skill.to_json(), encoding="utf-8")
    loaded = VerifiedSkill.from_json_file(out_file)
    assert loaded.to_dict() == skill.to_dict()


def test_compiler_parameterizes_crops_templates_and_emits_candidate_only(tmp_path: Path) -> None:
    assets_dir = tmp_path / "assets"
    recorder = TrajectoryRecorder()
    frame = _make_sample_frame()

    recorder.record(
        "click",
        step_id="open_dialog",
        target_id="btn_export",
        target_desc="Export CSV button",
        x_norm=500,
        y_norm=500,
        frame_before=frame,
        uia_name="Export CSV",
        dom_selector="#export-csv",
        ocr_text="Export CSV",
        used_cloud_grounding=True,
    )
    recorder.record(
        "type_text",
        step_id="enter_path",
        target_id="input_path",
        target_desc="Output file path box",
        params={"text": "/tmp/out.csv"},
        uia_name="File name",
    )

    compiler = SkillCompiler()
    skill = compiler.compile(
        "csv_export",
        "CSV Export",
        recorder.steps,
        parameter_map={"/tmp/out.csv": "output_path"},
        postconditions=[
            ConditionSpec(kind="file_exists", params={"path": "/tmp/out.csv"}),
            ConditionSpec(
                kind="csv_columns",
                params={"path": "/tmp/out.csv", "expected_columns": ["id", "amount"], "min_rows": 1},
            ),
        ],
        assets_dir=assets_dir,
        app_scope="desktop",
        tags=["export", "csv"],
    )

    # Always candidate before replay verification
    assert skill.status == "candidate"
    assert skill.version == 1
    assert [p.name for p in skill.parameters] == ["output_path"]
    assert skill.steps[1].params["text"] == "${output_path}"
    assert skill.postconditions[0].params["path"] == "${output_path}"
    assert skill.postconditions[1].params["path"] == "${output_path}"

    # Multi-tier resolver ordering: uia -> dom -> template -> ocr -> vision_grounding
    first_target = skill.steps[0].target
    assert first_target is not None
    assert [r.type for r in first_target.resolvers] == [
        "uia",
        "dom",
        "template",
        "ocr",
        "vision_grounding",
    ]
    tpl_resolver = first_target.resolvers[2]
    tpl_path = Path(str(tpl_resolver.params["template_path"]))
    assert tpl_path.is_file()


def test_outcome_verifier_all_nine_condition_kinds(tmp_path: Path) -> None:
    verifier = OutcomeVerifier()

    csv_file = tmp_path / "data.csv"
    csv_file.write_text("id,name,amount\n1,alpha,10.5\n2,beta,20.0\n", encoding="utf-8")

    json_file = tmp_path / "summary.json"
    json_file.write_text(json.dumps({"status": "ok", "rows": 2}), encoding="utf-8")

    before = _make_sample_frame(color=(20, 20, 20), accent=(40, 40, 40))
    after = _make_sample_frame(color=(20, 20, 20), accent=(240, 240, 240))

    conditions = [
        ConditionSpec(kind="file_exists", params={"path": "${csv_path}"}),
        ConditionSpec(kind="file_nonempty", params={"path": "${csv_path}", "min_bytes": 10}),
        ConditionSpec(kind="json_valid", params={"path": "${json_path}", "required_keys": ["status", "rows"]}),
        ConditionSpec(
            kind="csv_columns",
            params={"path": "${csv_path}", "expected_columns": ["id", "amount"], "min_rows": 2},
        ),
        ConditionSpec(kind="window_title_contains", params={"substring": "Ledger"}),
        ConditionSpec(kind="dom_selector_visible", params={"selector": "#toast-success"}),
        ConditionSpec(kind="db_table_changed", params={"table": "exports"}),
        ConditionSpec(kind="roi_mad_above", params={"x_norm": 500, "y_norm": 500, "threshold": 5.0}),
        ConditionSpec(kind="process_exit_zero", params={}),
    ]
    report = verifier.verify_all(
        conditions,
        params={"csv_path": str(csv_file), "json_path": str(json_file)},
        context={
            "window_title": "Quarterly Ledger - App",
            "visible_selectors": lambda sel: sel == "#toast-success",
            "db_changed_tables": {"exports", "audit_log"},
            "frame_before": before,
            "frame_after": after,
            "exit_code": 0,
        },
    )
    assert report.ok is True
    assert len(report.checks) == 9
    assert all(c.ok for c in report.checks)

    # Negative check: bool False must NOT pass process_exit_zero, and identical frames must fail roi_mad_above
    neg_report = verifier.verify_all(
        [
            ConditionSpec(kind="process_exit_zero", params={}),
            ConditionSpec(kind="roi_mad_above", params={"x_norm": 500, "y_norm": 500, "threshold": 5.0}),
            ConditionSpec(kind="json_valid", params={"path": str(json_file), "required_keys": ["missing_key"]}),
        ],
        context={"exit_code": False, "frame_before": before, "frame_after": before},
    )
    assert neg_report.ok is False
    assert all(not c.ok for c in neg_report.checks)


def test_two_phase_promotion_blocks_failed_postconditions_and_promotes_on_pass(tmp_path: Path) -> None:
    registry = SkillRegistry(tmp_path / "skills_store")
    out_csv = tmp_path / "report.csv"

    skill = VerifiedSkill(
        skill_id="export_verified",
        name="Export Verified CSV",
        status="candidate",
        steps=[
            SkillStep(
                step_id="step_write",
                action="click",
                target=TargetBinding(
                    target_id="btn_save",
                    resolvers=[ResolverSpec(type="uia", params={"name": "Save"})],
                ),
                params={"output_path": "${output_path}"},
            )
        ],
        postconditions=[
            ConditionSpec(kind="file_exists", params={"path": "${output_path}"}),
            ConditionSpec(
                kind="csv_columns",
                params={"path": "${output_path}", "expected_columns": ["id", "total"], "min_rows": 1},
            ),
        ],
    )

    def resolver_ok(_step: SkillStep, resolver: ResolverSpec, _ctx: dict[str, Any]) -> dict[str, Any] | None:
        if resolver.type == "uia" and resolver.params.get("name") == "Save":
            return {"x_norm": 400, "y_norm": 300}
        return None

    # 1. Step succeeds, but does NOT produce the file -> MUST NOT promote
    exec_fail = SkillExecutor(
        resolver_fn=resolver_ok,
        step_runner=lambda _s, _t, _c: True,
    )
    res_fail = exec_fail.verify_and_promote(skill, registry, params={"output_path": str(out_csv)})
    assert res_fail.ok is False
    assert skill.status == "candidate"
    assert res_fail.verification is not None
    assert res_fail.verification.ok is False

    # 2. Step writes valid CSV -> promotes candidate -> verified with 0 cloud calls
    def runner_writes_csv(step: SkillStep, _target: dict[str, Any] | None, _ctx: dict[str, Any]) -> bool:
        Path(str(step.params["output_path"])).write_text("id,total\n1,99.5\n", encoding="utf-8")
        return True

    exec_pass = SkillExecutor(
        resolver_fn=resolver_ok,
        step_runner=runner_writes_csv,
    )
    res_pass = exec_pass.verify_and_promote(skill, registry, params={"output_path": str(out_csv)})
    assert res_pass.ok is True
    assert res_pass.cloud_calls == 0
    assert skill.status == "verified"
    assert skill.stats.last_verified_ms > 0

    # 3. $0 deterministic replay on verified skill
    reloaded = registry.get("export_verified")
    assert reloaded is not None
    assert reloaded.status == "verified"
    replay = exec_pass.execute(reloaded, params={"output_path": str(out_csv)})
    assert replay.ok is True
    assert replay.cloud_calls == 0
    assert reloaded.stats.cloud_calls_saved >= 1


def test_single_step_self_healing_on_ui_drift(tmp_path: Path) -> None:
    registry = SkillRegistry(tmp_path / "registry")
    out_file = tmp_path / "healed_out.json"

    skill = VerifiedSkill(
        skill_id="multi_step_drift",
        name="Multi-step Drift Flow",
        version=1,
        status="verified",
        steps=[
            SkillStep(
                step_id="step_01",
                action="click",
                target=TargetBinding(
                    target_id="menu",
                    resolvers=[ResolverSpec(type="uia", params={"name": "File"})],
                ),
            ),
            SkillStep(
                step_id="step_02",
                action="click",
                target=TargetBinding(
                    target_id="export_btn",
                    description="Export button",
                    resolvers=[
                        ResolverSpec(type="uia", params={"name": "Old Export Button"}),
                        ResolverSpec(type="vision_grounding", params={"description": "Export button"}),
                    ],
                ),
            ),
            SkillStep(
                step_id="step_03",
                action="click",
                target=TargetBinding(
                    target_id="confirm_btn",
                    resolvers=[ResolverSpec(type="uia", params={"name": "Confirm"})],
                ),
                params={"output_path": "${output_path}"},
            ),
        ],
        postconditions=[
            ConditionSpec(kind="json_valid", params={"path": "${output_path}", "required_keys": ["ok"]}),
        ],
    )
    registry.save(skill)

    # Current UI has drifted: "Old Export Button" renamed to "Export Data v2"
    live_uia_names = {"File", "Export Data v2", "Confirm"}
    cloud_invocations: list[str] = []

    def resolver_fn(_step: SkillStep, resolver: ResolverSpec, _ctx: dict[str, Any]) -> dict[str, Any] | None:
        if resolver.type == "uia" and resolver.params.get("name") in live_uia_names:
            return {"uia_name": resolver.params["name"], "x_norm": 500, "y_norm": 500}
        return None

    def cloud_grounding_fn(step: SkillStep, _ctx: dict[str, Any]) -> dict[str, Any] | None:
        cloud_invocations.append(step.step_id)
        if step.step_id == "step_02":
            return {"uia_name": "Export Data v2", "x_norm": 520, "y_norm": 510}
        return None

    def step_runner(step: SkillStep, _target: dict[str, Any] | None, _ctx: dict[str, Any]) -> bool:
        if step.step_id == "step_03":
            Path(str(step.params["output_path"])).write_text(json.dumps({"ok": True}), encoding="utf-8")
        return True

    executor = SkillExecutor(
        resolver_fn=resolver_fn,
        cloud_grounding_fn=cloud_grounding_fn,
        step_runner=step_runner,
    )

    # Run 1: UI drift hits ONLY step_02 -> 1 cloud call, version bumps 1 -> 2, persisted to registry
    res1 = executor.execute(skill, params={"output_path": str(out_file)}, registry=registry)
    assert res1.ok is True
    assert res1.cloud_calls == 1
    assert cloud_invocations == ["step_02"]
    assert res1.self_healed_steps == ["step_02"]
    assert res1.version == 2
    assert skill.version == 2

    # Run 2: Reloaded healed skill executes with 0 cloud calls!
    healed = registry.get("multi_step_drift")
    assert healed is not None
    assert healed.version == 2
    res2 = executor.execute(healed, params={"output_path": str(out_file)}, registry=registry)
    assert res2.ok is True
    assert res2.cloud_calls == 0
    assert res2.self_healed_steps == []
    assert len(cloud_invocations) == 1


def test_exports_to_macro_graph_and_maa_pipeline(tmp_path: Path) -> None:
    tpl_path = tmp_path / "btn.png"
    _make_sample_frame().save(tpl_path, format="PNG")

    skill = VerifiedSkill(
        skill_id="exportable_flow",
        name="Exportable Flow",
        steps=[
            SkillStep(
                step_id="find_button",
                action="click",
                target=TargetBinding(
                    target_id="btn",
                    resolvers=[
                        ResolverSpec(type="template", params={"template_path": str(tpl_path), "threshold": 0.85}),
                        ResolverSpec(type="ocr", params={"expected": "${btn_label}"}),
                    ],
                ),
                wait_freeze_ms=300,
                interrupt_handlers=["dismiss_popup"],
            ),
            SkillStep(
                step_id="type_query",
                action="type_text",
                params={"text": "${query_text}"},
            ),
        ],
    )

    compiler = SkillCompiler()
    macro_dict = compiler.export_to_macro_graph_dict(
        skill,
        params={"btn_label": "Search", "query_text": "hello world"},
    )
    assert macro_dict["entry"] == "find_button"
    assert macro_dict["interrupt"] == ["dismiss_popup"]
    assert macro_dict["nodes"]["find_button"]["next_nodes"] == ["type_query"]
    assert macro_dict["nodes"]["type_query"]["action"]["params"]["text"] == "hello world"

    # Must be directly loadable by MacroGraph.from_dict
    graph = MacroGraph.from_dict(macro_dict)
    assert graph.entry == "find_button"
    assert set(graph.nodes.keys()) == {"find_button", "type_query"}
    assert graph.nodes["find_button"].wait_freeze is not None
    assert graph.nodes["find_button"].wait_freeze.duration_ms == 300

    # Export to MaaFramework pipeline JSON
    maa_pipeline = compiler.export_to_maa_pipeline(
        skill,
        params={"btn_label": "Search", "query_text": "hello world"},
    )
    assert set(maa_pipeline.keys()) == {"find_button", "type_query"}
    assert maa_pipeline["find_button"]["recognition"] == "Or"
    assert maa_pipeline["find_button"]["action"] == "Click"
    assert maa_pipeline["find_button"]["next"] == ["type_query"]
    assert maa_pipeline["find_button"]["interrupt"] == ["dismiss_popup"]
    assert maa_pipeline["find_button"]["wait_freezes"] == {"time": 300}
    assert maa_pipeline["type_query"]["action"] == "InputText"
    assert maa_pipeline["type_query"]["input_text"] == "hello world"


def test_skill_registry_persistence_search_and_readonly_catalog(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)

    catalog_skill = VerifiedSkill(
        skill_id="bundled_browser_login",
        name="Bundled Browser Login",
        description="Sign in to portal",
        app_scope="browser",
        status="verified",
        tags=["web", "auth"],
    )
    catalog_file = catalog_dir / "bundled_browser_login.skill.json"
    original_bytes = catalog_skill.to_json().encode("utf-8")
    catalog_file.write_bytes(original_bytes)

    registry = SkillRegistry(store_dir)
    loaded = registry.load_catalog_dir(catalog_dir)
    assert len(loaded) == 1
    assert (store_dir / "skills_index.db").is_file()

    desktop_skill = VerifiedSkill(
        skill_id="desktop_invoice_export",
        name="Desktop Invoice Export",
        description="Export quarterly invoice CSV",
        app_scope="desktop",
        status="candidate",
        tags=["finance", "csv"],
    )
    saved_path = registry.save(desktop_skill)
    assert saved_path == store_dir / "desktop_invoice_export.skill.json"
    assert saved_path.is_file()

    assert len(registry.list_skills()) == 2
    assert [s.skill_id for s in registry.list_skills(status="verified")] == ["bundled_browser_login"]
    assert [s.skill_id for s in registry.list_skills(app_scope="desktop")] == ["desktop_invoice_export"]
    assert [s.skill_id for s in registry.search("invoice")] == ["desktop_invoice_export"]
    assert [s.skill_id for s in registry.search("auth")] == ["bundled_browser_login"]

    # Catalog directory remains untouched
    assert catalog_file.read_bytes() == original_bytes
    with pytest.raises(ValueError):
        SkillCompiler().export_to_macro_graph_dict(desktop_skill)
