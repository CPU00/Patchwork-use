"""Validation tests for v0.3.0 bundled skills_catalog/, MCP/CLI wiring, and runnable distillation examples."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

from patchwork_use.agents.mcp_server import PatchworkMcpServer, default_skills_catalog_dir
from patchwork_use.cli import main as cli_main
from patchwork_use.skills import SkillCompiler, VerifiedSkill

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CATALOG_DIR = PROJECT_ROOT / "skills_catalog"

EXPECTED_CATALOG_SKILLS: tuple[str, ...] = (
    "desktop_save_as_document",
    "browser_web_form_and_export",
    "windows_app_launch_and_healthcheck",
    "git_ci_build_verify_loop",
    "excel_csv_table_cleanup_and_export",
    "browser_download_and_pdf_archive",
    "ide_search_replace_and_run_tests",
    "desktop_batch_screenshot_and_archive",
)

HOST_PATH_LEAK_RE = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/|/tmp/|AppData[/\\]Local[/\\]Temp)")


def _run_example_script(script_rel: str) -> dict[str, Any]:
    script_path = PROJECT_ROOT / script_rel
    assert script_path.is_file(), f"Missing example script: {script_path}"

    env = dict(os.environ)
    src_dir = str(PROJECT_ROOT / "src")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(script_path)],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Example failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert isinstance(parsed, dict)
    return parsed


def test_default_skills_catalog_dir_exists() -> None:
    resolved = default_skills_catalog_dir()
    assert resolved.is_dir()
    assert resolved.resolve() == CATALOG_DIR.resolve()
    assert (CATALOG_DIR / "README.md").is_file()


@pytest.mark.parametrize("skill_id", EXPECTED_CATALOG_SKILLS)
def test_catalog_skill_and_paired_maa_pipeline(skill_id: str) -> None:
    skill_path = CATALOG_DIR / f"{skill_id}.skill.json"
    maa_path = CATALOG_DIR / f"{skill_id}.maa.json"
    assert skill_path.is_file(), f"Missing skill file: {skill_path}"
    assert maa_path.is_file(), f"Missing MAA pipeline file: {maa_path}"

    skill = VerifiedSkill.from_json_file(skill_path)
    assert skill.skill_id == skill_id
    assert skill.status == "verified"
    assert len(skill.parameters) >= 2
    assert len(skill.preconditions) >= 1
    assert len(skill.steps) >= 2
    assert len(skill.postconditions) >= 2

    # At least one step must carry a multi-tier TargetBinding with deterministic + VLM fallback
    targeted_steps = [s for s in skill.steps if s.target is not None]
    assert len(targeted_steps) >= 1
    for step in targeted_steps:
        assert step.target is not None
        resolver_types = [r.type for r in step.target.resolvers]
        assert len(resolver_types) >= 3
        assert resolver_types[-1] == "vision_grounding"

    # Paired .maa.json must parse as valid JSON matching SkillCompiler.export_to_maa_pipeline
    maa_disk = json.loads(maa_path.read_text(encoding="utf-8"))
    compiler = SkillCompiler()
    maa_exported = compiler.export_to_maa_pipeline(skill)
    assert maa_disk == maa_exported
    assert len(maa_disk) == len(skill.steps)
    for node_body in maa_disk.values():
        assert isinstance(node_body, dict)
        assert "recognition" in node_body
        assert "action" in node_body


def test_distill_01_explore_to_verified_skill_example() -> None:
    payload = _run_example_script("examples/distill_01_explore_to_verified_skill.py")
    assert payload["ok"] is True
    assert payload["cloud_calls_explore"] == 2
    assert payload["template_patches_created"] == 2
    assert payload["negative_check_ok"] is False
    assert payload["negative_check_status"] == "candidate"
    assert payload["positive_check_ok"] is True
    assert payload["promoted_status"] == "verified"
    assert payload["cloud_calls_replay"] == 0
    assert payload["self_heal_cloud_calls"] == 1
    assert payload["self_healed_version"] == 2
    assert payload["post_heal_cloud_calls"] == 0


def test_distill_02_web_form_and_csv_export_example() -> None:
    payload = _run_example_script("examples/distill_02_web_form_and_csv_export.py")
    assert payload["ok"] is True
    assert payload["som_box_count"] == 2
    assert payload["skill_status"] == "verified"
    assert payload["cloud_calls_replay"] == 0
    assert payload["csv_columns_verified"] == ["id", "name", "amount"]
    assert payload["maa_pipeline_valid"] is True
    assert len(payload["maa_pipeline_nodes"]) == 3


def test_distill_03_mcp_agent_skill_workflow_example() -> None:
    payload = _run_example_script("examples/distill_03_mcp_agent_skill_workflow.py")
    assert payload["ok"] is True
    assert payload["catalog_skills_found"] >= 8
    assert payload["executed_skill_id"] == "desktop_save_as_document"
    assert payload["skill_run_ok"] is True
    assert payload["skill_run_cloud_calls"] == 0
    assert payload["verification_ok"] is True


@pytest.mark.parametrize("skill_id", EXPECTED_CATALOG_SKILLS)
def test_catalog_distillation_provenance_record(skill_id: str) -> None:
    record_path = CATALOG_DIR / "records" / f"{skill_id}.distillation.json"
    assert record_path.is_file(), f"Missing provenance record: {record_path}"

    raw_text = record_path.read_text(encoding="utf-8")
    assert HOST_PATH_LEAK_RE.search(raw_text) is None, f"Host path leak found in {record_path}"

    rec = json.loads(raw_text)
    assert rec["skill_id"] == skill_id
    assert rec["execution_env"] == "deterministic_offline_sandbox"
    assert rec["live_cloud_run"] is False
    assert rec["reproduce_command"] == "python -B -X utf8 examples/distill_catalog_suite.py"
    assert isinstance(rec["exploration_trace"], list)
    assert len(rec["exploration_trace"]) >= 2

    comp = rec["compilation"]
    assert len(comp["parameter_names"]) >= 2
    assert comp["template_patches_cropped"] >= 1
    assert comp["maa_node_count"] == len(comp["maa_node_names"])
    assert comp["maa_node_count"] >= 2

    gate = rec["verification_gate"]
    assert gate["negative_probe"]["ok"] is False
    assert gate["negative_probe"]["status_remained"] == "candidate"
    assert len(gate["negative_probe"]["failed_kinds"]) >= 1
    assert gate["positive_probe"]["ok"] is True
    assert gate["positive_probe"]["promoted_status"] == "verified"
    assert len(gate["positive_probe"]["passed_kinds"]) >= 2

    amort = rec["replay_amortization"]
    assert amort["cloud_calls_explore"] >= 2
    assert amort["cloud_calls_replay"] == 0
    assert amort["deterministic_execution_ratio_replay"] == 1.0
    assert isinstance(amort["drift_injected_step"], str) and amort["drift_injected_step"]
    assert amort["self_heal_cloud_calls"] == 1
    assert amort["self_healed_version"] == 2
    assert amort["post_heal_cloud_calls"] == 0


def test_distillation_log_mentions_all_catalog_skills() -> None:
    log_path = CATALOG_DIR / "DISTILLATION-LOG.md"
    assert log_path.is_file(), f"Missing distillation log: {log_path}"
    content = log_path.read_text(encoding="utf-8")
    assert "deterministic_offline_sandbox" in content
    for skill_id in EXPECTED_CATALOG_SKILLS:
        assert skill_id in content, f"DISTILLATION-LOG.md missing {skill_id}"


def test_distill_catalog_suite_example() -> None:
    payload = _run_example_script("examples/distill_catalog_suite.py")
    assert payload["ok"] is True
    assert payload["execution_env"] == "deterministic_offline_sandbox"
    assert payload["live_cloud_run"] is False
    assert payload["records_written"] is False
    assert payload["skills_verified"] == len(EXPECTED_CATALOG_SKILLS)
    assert payload["total_cloud_calls_replay"] == 0
    assert payload["total_self_heal_cloud_calls"] == len(EXPECTED_CATALOG_SKILLS)
    assert payload["total_post_heal_cloud_calls"] == 0
    listed_ids = {item["skill_id"] for item in payload["skills"]}
    assert listed_ids == set(EXPECTED_CATALOG_SKILLS)


def test_cli_skill_list_and_export_maa_for_bundled_catalog(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # patchwork-use skill list
    assert cli_main(["skill", "list"]) == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["ok"] is True
    listed_ids = {s["skill_id"] for s in list_out["skills"]}
    for expected_id in EXPECTED_CATALOG_SKILLS:
        assert expected_id in listed_ids

    # patchwork-use skill export-maa desktop_save_as_document (positional skill_id)
    out_file = tmp_path / "desktop_save_as_document.maa.json"
    assert cli_main(["skill", "export-maa", "desktop_save_as_document", "--output", str(out_file)]) == 0
    exp_out = json.loads(capsys.readouterr().out)
    assert exp_out["ok"] is True
    assert exp_out["skill_id"] == "desktop_save_as_document"
    assert out_file.is_file()

    expected_maa = json.loads((CATALOG_DIR / "desktop_save_as_document.maa.json").read_text(encoding="utf-8"))
    assert exp_out["pipeline"] == expected_maa
    assert json.loads(out_file.read_text(encoding="utf-8")) == expected_maa


def test_mcp_server_default_provider_exposes_catalog_skills(tmp_path: Path) -> None:
    with PatchworkMcpServer(incident_root=tmp_path / "incidents", dry_run=True) as server:
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "skill.list", "arguments": {}},
            }
        )
        assert resp is not None
        sc = resp["result"]["structuredContent"]
        assert sc["ok"] is True
        ids = {s["skill_id"] for s in sc["skills"]}
        for expected_id in EXPECTED_CATALOG_SKILLS:
            assert expected_id in ids
