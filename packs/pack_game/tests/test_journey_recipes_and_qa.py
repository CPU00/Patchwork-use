"""End-to-end golden fixture cases, QA wave recipe, and architecture compliance verifier tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from patchwork_pack_game import InMemoryMockBackend, create_game_bundle
from patchwork_use.runtime.evidence import EvidenceFusion
from patchwork_use.runtime.session import Session

FIXTURES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "golden_cases.json"


def _load_golden_cases() -> dict[str, dict[str, Any]]:
    raw = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
    return {str(c["id"]): dict(c) for c in raw["cases"]}


def _make_backend_from_setup(setup: dict[str, Any]) -> InMemoryMockBackend:
    return InMemoryMockBackend(
        initial_screen=str(setup.get("initial_screen", "title")),
        silent_noop_mode=bool(setup.get("silent_noop_mode", False)),
        visual_conflict_mode=bool(setup.get("visual_conflict_mode", False)),
        cold_restart_rollback_mode=bool(setup.get("cold_restart_rollback_mode", False)),
        curtain_ticks=int(setup.get("curtain_ticks", 0)),
    )


def _find_failed_verifiers(verification: dict[str, Any]) -> list[str]:
    checks = verification.get("checks") or []
    failed: list[str] = []
    for chk in checks:
        if isinstance(chk, dict) and not chk.get("ok", True):
            name = str(
                chk.get("target")
                or chk.get("verifier")
                or chk.get("name")
                or chk.get("assertion")
                or chk
            )
            failed.append(name)
    return failed


def test_golden_case_1_true_pass_quest_journey(tmp_path: Path) -> None:
    """true_pass_quest_journey passes, survives cold restart, and distills VerifiedSkill + Maa pipeline."""
    cases = _load_golden_cases()
    case = cases["true_pass_quest_journey"]
    backend = _make_backend_from_setup(case["setup"])
    pack, _bridge, ws = create_game_bundle(backend=backend, workdir=tmp_path / "case1")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        env = sess.recipe(str(case["recipe"]), dict(case["params"]))
        assert env.ok is True
        rv = env.data.get("return_value", {})
        assert rv.get("ok") is True

        dist = rv.get("distillation") or {}
        assert dist.get("ok") is True
        assert dist.get("skill_status") == "verified"
        assert dist.get("negative_gate_rejected") is True
        assert dist.get("positive_gate_passed") is True
        assert int(dist.get("maa_pipeline_nodes", 0)) >= 1
        assert Path(str(dist["skill_path"])).is_file()
        assert Path(str(dist["maa_pipeline_path"])).is_file()
        assert (ws / "skills").is_dir()


def test_golden_case_2_false_pass_silent_server_noop(tmp_path: Path) -> None:
    """false_pass_silent_server_noop is rejected by game.state_mutated."""
    cases = _load_golden_cases()
    case = cases["false_pass_silent_server_noop"]
    backend = _make_backend_from_setup(case["setup"])
    pack, _bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "case2")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        env = sess.recipe(str(case["recipe"]), dict(case["params"]))
        rv = env.data.get("return_value", {})
        assert rv.get("ok") is False
        failed = _find_failed_verifiers(rv.get("verification") or {})
        assert any("game.state_mutated" in f for f in failed), failed


def test_golden_case_3_popup_curtain_interrupt_recovery(tmp_path: Path) -> None:
    """popup_curtain_interrupt_recovery succeeds via game.dismiss_overlays."""
    cases = _load_golden_cases()
    case = cases["popup_curtain_interrupt_recovery"]
    backend = _make_backend_from_setup(case["setup"])
    pack, _bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "case3")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        env = sess.recipe(str(case["recipe"]), dict(case["params"]))
        assert env.ok is True
        rv = env.data.get("return_value", {})
        assert rv.get("ok") is True
        assert rv.get("stop_reason") == "condition_met"
        assert backend.screen == "lobby"
        assert len(rv.get("interrupts_fired") or []) >= int(case["expected"]["min_interrupts"])


def test_golden_case_4_visual_telemetry_conflict_detected(tmp_path: Path) -> None:
    """visual_telemetry_conflict_detected is caught by game.no_visual_telemetry_conflict."""
    cases = _load_golden_cases()
    case = cases["visual_telemetry_conflict_detected"]
    backend = _make_backend_from_setup(case["setup"])
    pack, bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "case4")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        ver_env = sess.verify(list(case["assertions"]))
        assert ver_env.ok is False
        fused = EvidenceFusion.fuse_world_attribute(
            sess.world_model,
            "game.state",
            bridge.profile.game_id,
            "screen",
        )
        assert fused.get("conflict") is True


def test_golden_case_5_cold_restart_rollback_detected(tmp_path: Path) -> None:
    """cold_restart_rollback_detected is caught by game.cold_restart_persisted."""
    cases = _load_golden_cases()
    case = cases["cold_restart_rollback_detected"]
    backend = _make_backend_from_setup(case["setup"])
    pack, _bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "case5")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        env = sess.recipe(str(case["recipe"]), dict(case["params"]))
        rv = env.data.get("return_value", {})
        assert rv.get("ok") is False
        failed = _find_failed_verifiers(rv.get("verification") or {})
        assert any("game.cold_restart_persisted" in f for f in failed), failed


def test_qa_wave_executes_multiple_journeys(tmp_path: Path) -> None:
    """game.qa_wave runs multiple journeys sequentially and aggregates distilled skills."""
    backend = InMemoryMockBackend(initial_screen="title")
    pack, _bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "qa_wave")

    journeys = [
        {
            "journey_id": "wave_j1",
            "title": "Quest Journey",
            "steps": [
                {"step_id": "enter", "action": "run_task", "params": {"task_name": "enter_lobby"}},
                {"step_id": "quest", "action": "run_task", "params": {"task_name": "complete_quest", "params": {"quest_id": "w1"}}},
            ],
            "expected_mutated_tables": ["quests", "wallet"],
            "verify_cold_restart": True,
            "distill_skill_id": "wave_skill_1",
        },
        {
            "journey_id": "wave_j2",
            "title": "Reward Claim Journey",
            "steps": [
                {"step_id": "enter2", "action": "run_task", "params": {"task_name": "enter_lobby"}},
                {"step_id": "claim", "action": "run_task", "params": {"task_name": "claim_reward", "params": {"gold": 120}}},
            ],
            "expected_mutated_tables": ["wallet", "inventory"],
            "verify_cold_restart": False,
            "distill_skill_id": "wave_skill_2",
        },
    ]

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        wave_env = sess.recipe("game.qa_wave", {"journeys": journeys})
        assert wave_env.ok is True
        rv = wave_env.data.get("return_value", {})
        assert rv.get("ok") is True
        assert rv.get("total") == 2
        assert rv.get("passed") == 2
        assert rv.get("failed") == 0
        assert rv.get("distilled_skills") == ["wave_skill_1", "wave_skill_2"]


def test_architecture_compliant_rejects_bypass_flags_with_architecture_bypass(tmp_path: Path) -> None:
    """game.architecture_compliant rejects manual screenshot loop and bypass click script with ARCHITECTURE_BYPASS."""
    backend = InMemoryMockBackend(initial_screen="lobby")
    pack, bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "arch")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        ok_env = sess.verify(["game.architecture_compliant"])
        assert ok_env.ok is True

        bridge.compliance_state["used_manual_screenshot_loop"] = True
        bad_loop = sess.verify(["game.architecture_compliant"])
        assert bad_loop.ok is False
        loop_checks = bad_loop.data.get("checks") or []
        assert any("ARCHITECTURE_BYPASS" in str(c) for c in loop_checks), loop_checks

        bridge.compliance_state["used_manual_screenshot_loop"] = False
        bridge.compliance_state["used_bypass_click_script"] = True
        bad_click = sess.verify(["game.architecture_compliant"])
        assert bad_click.ok is False
        click_checks = bad_click.data.get("checks") or []
        assert any("ARCHITECTURE_BYPASS" in str(c) for c in click_checks), click_checks
