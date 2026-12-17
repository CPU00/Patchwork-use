"""End-to-end tests for Mini-RPG Black-Box SPI Player + White-Box ?mode=ro Oracle pilot."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

from PIL import Image

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from patchwork_use import PatchworkRuntime, StepSpec  # noqa: E402
from patchwork_use.core.distiller import match_patch_ncc  # noqa: E402

from benchmarks.game_oracle_pilot.client import (  # noqa: E402
    VIEWPORT_HEIGHT,
    VIEWPORT_WIDTH,
    ArenaViewportClient,
    BlackBoxPlayerView,
)
from benchmarks.game_oracle_pilot.contract_skills import ContractSkillRunner  # noqa: E402
from benchmarks.game_oracle_pilot.oracle import GameOracle  # noqa: E402
from benchmarks.game_oracle_pilot.run_ablation import run_ablation  # noqa: E402
from benchmarks.game_oracle_pilot.server import MiniRpgServer, ServerConfig  # noqa: E402


def test_player_blackbox_vs_oracle_ro_isolation_and_reconcile(tmp_path: Path) -> None:
    arena_db = tmp_path / "arena.db"
    trace_file = tmp_path / "arena.trace.ndjson"

    with MiniRpgServer(
        arena_db,
        trace_path=trace_file,
        config=ServerConfig(scenario="CLEAN_BASELINE"),
    ) as srv:
        with GameOracle(arena_db, trace_path=trace_file, oracle_runtime_db=tmp_path / "oracle_rt.db") as oracle:
            oracle.record_baseline()
            assert oracle.verify_read_only_isolation() is True

            client = ArenaViewportClient(srv.base_url)
            client.login()

            with PatchworkRuntime(
                db_path=tmp_path / "player_rt.db",
                dry_run=False,
                incident_root=tmp_path / "inc",
                enable_cross_process_lease=False,
            ) as player_rt:
                pv = client.attach_to_runtime(player_rt)
                assert isinstance(pv, BlackBoxPlayerView)
                assert not hasattr(pv, "db_path")
                assert not hasattr(pv, "scenario")

                player_obs = player_rt.observe()["observers"]
                assert "client_viewport" in player_obs
                assert "server_sqlite_ro" not in player_obs

                oracle_obs = oracle.runtime.observe()["observers"]
                assert "server_sqlite_ro" in oracle_obs
                assert oracle_obs["server_sqlite_ro"]["mode"] == "ro"
                assert oracle_obs["server_sqlite_ro"]["ok"] is True

                frame = pv.grab_frame()
                assert frame.size == (VIEWPORT_WIDTH, VIEWPORT_HEIGHT)

                # Verify @capability .verify promotes execution_mode to "verified" on success
                dec_pre = player_rt.execute("game.complete_prereq", {"op_id": "op_pre_1"})
                assert dec_pre.ok is True
                assert dec_pre.execution_mode == "verified"

                # Verify @capability .reconcile prevents duplicate claim on crash-resume
                dec_claim = player_rt.execute("game.claim_reward", {"op_id": "op_claim_1"})
                assert dec_claim.ok is True
                assert dec_claim.execution_mode == "verified"

                player_rt.submit_task(
                    goal="Claim quest reward idempotently",
                    steps=[
                        StepSpec(
                            step_id="s_claim",
                            action="game.claim_reward",
                            params={"op_id": "op_claim_1"},
                            side_effect="external_write",
                            operation_id="op_claim_1",
                        )
                    ],
                    task_id="task_reconcile_claim",
                    run_now=False,
                )
                player_rt.task_engine.simulate_mid_step_crash(
                    "task_reconcile_claim",
                    "s_claim",
                    crash_status="RUNNING",
                )
                resumed = player_rt.resume_task("task_reconcile_claim")
                assert resumed.status == "SUCCEEDED"
                assert resumed.steps[0].reconcile_outcome == "ALREADY_DONE"

                snap = oracle.read_authoritative_snapshot()
                assert snap["player"]["quest_reward_claims"] == 1
                assert snap["player"]["gold"] == 250


def test_ncc_drift_self_heal_and_zero_explore_replay(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skill_store"
    runner = ContractSkillRunner(skill_dir)

    # 1. Cold bootstrap on v1.0 layout
    with MiniRpgServer(tmp_path / "v10.db", config=ServerConfig(scenario="CLEAN_BASELINE")) as srv:
        client = ArenaViewportClient(srv.base_url)
        client.login()
        with PatchworkRuntime(
            db_path=tmp_path / "rt10.db",
            dry_run=False,
            incident_root=tmp_path / "inc10",
            enable_cross_process_lease=False,
        ) as rt:
            pv = client.attach_to_runtime(rt)
            for btn in ("complete_prereq", "claim_reward", "buy_sword", "talk_sage"):
                tr = runner.run_skill_click(btn, pv, rt)
                assert tr.ok is True
                assert tr.mode == "explore_distill"
                assert tr.exploration_calls == 1

    # 2. v1.1 UI drift (+60 px X, +24 px Y on claim_reward and buy_sword):
    #    localized v1.0 ROI strictly misses, then 1-step full-frame NCC heals cleanly.
    with MiniRpgServer(tmp_path / "v11_a.db", config=ServerConfig(scenario="NON_BUG_UI_DRIFT")) as srv:
        client = ArenaViewportClient(srv.base_url)
        client.login()
        with PatchworkRuntime(
            db_path=tmp_path / "rt11_a.db",
            dry_run=False,
            incident_root=tmp_path / "inc11_a",
            enable_cross_process_lease=False,
        ) as rt:
            pv = client.attach_to_runtime(rt)
            claim_skill = runner.get_skill("claim_reward")
            v1_roi = tuple(claim_skill.actions[0]["roi_norm"])
            with Image.open(claim_skill.actions[0]["patch_path"]) as patch_im:
                missed_local, _, _, _ = match_patch_ncc(
                    pv.grab_frame(),
                    patch_im,
                    roi_norm=(int(v1_roi[0]), int(v1_roi[1]), int(v1_roi[2]), int(v1_roi[3])),
                    threshold=0.82,
                )
                assert missed_local is False

            tr_pre = runner.run_skill_click("complete_prereq", pv, rt)
            tr_claim = runner.run_skill_click("claim_reward", pv, rt)
            tr_buy = runner.run_skill_click("buy_sword", pv, rt)
            tr_talk = runner.run_skill_click("talk_sage", pv, rt)
            assert tr_pre.mode == "ncc_replay" and tr_pre.exploration_calls == 0
            assert tr_claim.mode == "ncc_self_heal" and tr_claim.drift_heals == 1 and tr_claim.ncc_score >= 0.90
            assert tr_buy.mode == "ncc_self_heal" and tr_buy.drift_heals == 1 and tr_buy.ncc_score >= 0.90
            assert tr_talk.mode == "ncc_replay" and tr_talk.exploration_calls == 0
            assert runner.get_skill("claim_reward").game_build == "v1.1"

    # 3. Post-heal v1.1 replay runs at 0 exploration calls and 0 drift heals
    with MiniRpgServer(tmp_path / "v11_b.db", config=ServerConfig(scenario="NON_BUG_UI_DRIFT")) as srv:
        client = ArenaViewportClient(srv.base_url)
        client.login()
        with PatchworkRuntime(
            db_path=tmp_path / "rt11_b.db",
            dry_run=False,
            incident_root=tmp_path / "inc11_b",
            enable_cross_process_lease=False,
        ) as rt:
            pv = client.attach_to_runtime(rt)
            for btn in ("complete_prereq", "claim_reward", "buy_sword", "talk_sage"):
                tr = runner.run_skill_click(btn, pv, rt)
                assert tr.ok is True
                assert tr.mode == "ncc_replay"
                assert tr.exploration_calls == 0
                assert tr.drift_heals == 0


def test_ablation_end_to_end_group_c_dominates_and_matches_committed_json() -> None:
    report = run_ablation(write_json=False)
    assert report["target_release"] == "v0.1.4"
    assert report["episode_count"] == 8

    g_a = report["groups"]["A"]
    g_b = report["groups"]["B"]
    g_c = report["groups"]["C"]

    # Group C strictly dominates A & B on confirmed true-bug recall and zero false positives
    assert g_c["confirmed_true_bug_recall_pct"] == 100.0
    assert g_c["reproduction_rate_pct"] == 100.0
    assert g_b["confirmed_true_bug_recall_pct"] == 0.0
    assert g_a["confirmed_true_bug_recall_pct"] == 0.0
    assert g_c["confirmed_true_bug_recall_pct"] > g_b["confirmed_true_bug_recall_pct"]
    assert g_c["confirmed_true_bug_recall_pct"] > g_a["confirmed_true_bug_recall_pct"]

    assert g_c["false_positive_bug_rate_pct"] == 0.0
    assert g_b["false_positive_bug_rate_pct"] == 25.0
    assert g_a["false_positive_bug_rate_pct"] == 100.0
    assert g_c["false_positive_bug_rate_pct"] < g_b["false_positive_bug_rate_pct"] < g_a["false_positive_bug_rate_pct"]

    # Contract skills + NCC drift self-heal metrics
    assert g_a["task_completion_rate_pct"] == 33.3
    assert g_b["task_completion_rate_pct"] == 100.0
    assert g_c["task_completion_rate_pct"] == 100.0
    assert g_a["ui_drift_self_heal_rate_pct"] == 0.0
    assert g_b["ui_drift_self_heal_rate_pct"] == 100.0
    assert g_c["ui_drift_self_heal_rate_pct"] == 100.0
    assert g_c["replay_exploration_calls"] == 0
    assert g_c["skill_reuse_step_savings_pct"] == 45.2

    # Verify committed JSON parity & strict anonymization
    json_path = _REPO_ROOT / "benchmarks" / "game_oracle_pilot" / "ablation_results.json"
    assert json_path.is_file()
    raw_text = json_path.read_text(encoding="utf-8")
    leak_pat = re.compile(r"(?:[A-Za-z]:\\(?:Users|Work)\\|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,})", re.IGNORECASE)
    assert leak_pat.findall(raw_text) == []

    committed = json.loads(raw_text)
    assert committed["target_release"] == "v0.1.4"
    assert committed["groups"] == report["groups"]
