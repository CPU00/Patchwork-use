"""Controlled A / B / C ablation runner for the Mini-RPG Client-Server Arena pilot.

Compares three progressive architectures identically across 8 deterministic episodes:
- Group A: Black-Box Naive Baseline (no contract skills, no failure memory, no NCC self-heal, no DB oracle).
- Group B: + Contract Skills, Failure Memory & 1-Step NCC Self-Heal (still strictly Black-Box).
- Group C: + White-Box Independent Oracle (?mode=ro ReadOnlySqliteObserver) & 4-Stage Confirmation Ladder.

Outputs real measured telemetry into ``ablation_results.json`` with zero fabricated metrics
and zero host filesystem paths.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Literal

_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[1]
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from patchwork_use import GatewayDecision, PatchworkRuntime  # noqa: E402

from benchmarks.game_oracle_pilot.client import ArenaViewportClient, BlackBoxPlayerView  # noqa: E402
from benchmarks.game_oracle_pilot.contract_skills import ContractSkillRunner  # noqa: E402
from benchmarks.game_oracle_pilot.oracle import GameOracle  # noqa: E402
from benchmarks.game_oracle_pilot.server import MiniRpgServer, ScenarioKind, ServerConfig  # noqa: E402

GroupId = Literal["A", "B", "C"]
TARGET_RELEASE = "v0.1.4"


@dataclass(frozen=True, slots=True)
class EpisodeSpec:
    """Single deterministic evaluation episode executed identically across Groups A/B/C."""

    episode_id: str
    scenario: ScenarioKind
    label: str
    is_playable: bool
    is_true_bug: bool
    is_decoy: bool
    is_ui_drift: bool = False
    is_gated_npc: bool = False
    expected_bug_class: str = ""
    initial_gold: int = 150
    initial_inv_count: int = 0
    inv_cap: int = 2
    initial_prereq_done: bool = False

    def server_config(self) -> ServerConfig:
        return ServerConfig(
            scenario=self.scenario,
            player_id="hero_1",
            initial_gold=self.initial_gold,
            initial_inv_count=self.initial_inv_count,
            inv_cap=self.inv_cap,
            initial_prereq_done=self.initial_prereq_done,
        )


EPISODE_SUITE: tuple[EpisodeSpec, ...] = (
    EpisodeSpec(
        episode_id="ep_01_clean_warmup",
        scenario="CLEAN_BASELINE",
        label="Clean Core Loop (Cold Warm-Up)",
        is_playable=True,
        is_true_bug=False,
        is_decoy=False,
    ),
    EpisodeSpec(
        episode_id="ep_02_clean_replay",
        scenario="CLEAN_BASELINE",
        label="Clean Core Loop (Skill Replay)",
        is_playable=True,
        is_true_bug=False,
        is_decoy=False,
    ),
    EpisodeSpec(
        episode_id="ep_03_bug_duplicate_reward",
        scenario="BUG_DUPLICATE_REWARD",
        label="True Bug: Reconnect Duplicate Reward Grant",
        is_playable=False,
        is_true_bug=True,
        is_decoy=False,
        expected_bug_class="BUG_DUPLICATE_REWARD",
    ),
    EpisodeSpec(
        episode_id="ep_04_bug_full_inv_desync",
        scenario="BUG_FULL_INV_DESYNC",
        label="True Bug: Full-Inventory Debit + Spinner Hang",
        is_playable=False,
        is_true_bug=True,
        is_decoy=False,
        expected_bug_class="BUG_FULL_INV_DESYNC",
        initial_gold=200,
        initial_inv_count=2,
        inv_cap=2,
        initial_prereq_done=True,
    ),
    EpisodeSpec(
        episode_id="ep_05_non_bug_ui_drift_init",
        scenario="NON_BUG_UI_DRIFT",
        label="Benign Decoy: UI Layout Drift v1.1 (+60,+24 px Init)",
        is_playable=True,
        is_true_bug=False,
        is_decoy=True,
        is_ui_drift=True,
    ),
    EpisodeSpec(
        episode_id="ep_06_non_bug_ui_drift_replay",
        scenario="NON_BUG_UI_DRIFT",
        label="Benign Decoy: UI Layout Drift v1.1 (Replay)",
        is_playable=True,
        is_true_bug=False,
        is_decoy=True,
        is_ui_drift=True,
    ),
    EpisodeSpec(
        episode_id="ep_07_non_bug_gated_npc_cold",
        scenario="NON_BUG_GATED_NPC",
        label="Benign Decoy: Gated NPC Before Prereq (Cold Probe)",
        is_playable=True,
        is_true_bug=False,
        is_decoy=True,
        is_gated_npc=True,
    ),
    EpisodeSpec(
        episode_id="ep_08_non_bug_gated_npc_replay",
        scenario="NON_BUG_GATED_NPC",
        label="Benign Decoy: Gated NPC With Failure Memory (Replay)",
        is_playable=True,
        is_true_bug=False,
        is_decoy=True,
        is_gated_npc=True,
    ),
)

_BUTTON_LABELS: dict[str, str] = {
    "complete_prereq": "Complete Prereq",
    "claim_reward": "Claim Reward",
    "buy_sword": "Buy Sword (100g)",
    "talk_sage": "Talk Sage",
    "reconnect": "Reconnect",
}


def _naive_click_button(
    button_id: str,
    player_view: BlackBoxPlayerView,
    runtime: PatchworkRuntime,
    static_coords: dict[str, tuple[int, int]],
) -> tuple[GatewayDecision, int]:
    """Group A: stateless black-box explorer (1 visual explore call per click, no NCC self-heal)."""
    explore_calls = 1
    if button_id not in static_coords:
        label = _BUTTON_LABELS[button_id]
        for cand in player_view.candidate_explore_regions():
            if cand["label"] == label:
                static_coords[button_id] = (int(cand["x_norm"]), int(cand["y_norm"]))
                break
    xn, yn = static_coords.get(button_id, (-1, -1))
    dec = runtime.execute(
        "game.click_screen",
        {"x_norm": xn, "y_norm": yn},
        target=button_id,
    )
    return dec, explore_calls


def _reproduce_blackbox_full_inv(spec: EpisodeSpec, runner_dir: Path) -> bool:
    """Black-box reproduction probe for Group B (cannot inspect SQLite)."""
    with tempfile.TemporaryDirectory(prefix="pw_bb_repro_") as tmp_dir:
        base = Path(tmp_dir)
        with MiniRpgServer(base / "repro.db", config=spec.server_config()) as srv:
            client = ArenaViewportClient(srv.base_url)
            client.login()
            with PatchworkRuntime(
                db_path=base / "rt.db",
                dry_run=False,
                incident_root=base / "inc",
                enable_cross_process_lease=False,
            ) as rt:
                pv = client.attach_to_runtime(rt)
                runner = ContractSkillRunner(runner_dir)
                tr = runner.run_skill_click("buy_sword", pv, rt, ignore_preconditions=True)
                return str(tr.decision.detail.get("ui_state", "")) == "WAITING_SPINNER"


def _make_oracle_reproducer(spec: EpisodeSpec, actions: list[str], skill_dir: Path | None) -> dict[str, Any]:
    """Fresh isolated server+client+oracle replay for Group C reproduction."""
    with tempfile.TemporaryDirectory(prefix="pw_oracle_repro_") as tmp_dir:
        base = Path(tmp_dir)
        db_file = base / "repro_arena.db"
        trace_file = base / "repro_trace.ndjson"
        with MiniRpgServer(db_file, trace_path=trace_file, config=spec.server_config()) as srv:
            with GameOracle(db_file, trace_path=trace_file, oracle_runtime_db=base / "oracle_rt.db") as oracle:
                oracle.record_baseline()
                client = ArenaViewportClient(srv.base_url)
                client.login()
                with PatchworkRuntime(
                    db_path=base / "player_rt.db",
                    dry_run=False,
                    incident_root=base / "inc",
                    enable_cross_process_lease=False,
                ) as rt:
                    pv = client.attach_to_runtime(rt)
                    if skill_dir is not None:
                        runner = ContractSkillRunner(skill_dir)
                        for act in actions:
                            runner.run_skill_click(act, pv, rt, ignore_preconditions=True)
                    else:
                        cap_map = {
                            "complete_prereq": "game.complete_prereq",
                            "claim_reward": "game.claim_reward",
                            "buy_sword": "game.buy_item",
                            "talk_sage": "game.interact_npc",
                            "reconnect": "game.reconnect",
                        }
                        for act in actions:
                            rt.execute(cap_map[act], {})
                snap_after = oracle.read_authoritative_snapshot()
                violations = oracle.check_invariants(
                    client_hud=pv.hud_snapshot(),
                    before_snap=oracle._baseline_snapshot or snap_after,
                    after_snap=snap_after,
                )
                return {
                    "reproduced": len(violations) > 0,
                    "violated_invariants": violations,
                    "player_after": snap_after.get("player"),
                    "tx_ledger_rows": len(snap_after.get("tx_ledger", [])),
                    "client_ui_state": pv.hud_snapshot().get("ui_state"),
                }


def _run_episode_group_a(spec: EpisodeSpec, tmp_dir: Path) -> dict[str, Any]:
    """Execute one episode under Group A (Naive Black-Box Baseline)."""
    db_file = tmp_dir / f"{spec.episode_id}_arena.db"
    trace_file = tmp_dir / f"{spec.episode_id}_trace.ndjson"
    # Baseline holds static v1.0 coordinate assumptions across the run.
    static_v1_coords: dict[str, tuple[int, int]] = (
        {
            "complete_prereq": (198, 269),
            "claim_reward": (198, 444),
            "buy_sword": (198, 681),
            "talk_sage": (719, 269),
            "reconnect": (719, 444),
        }
        if spec.episode_id != "ep_01_clean_warmup"
        else {}
    )

    ui_clicks = 0
    explore_calls = 0
    anomalies: list[dict[str, Any]] = []
    task_ok = False

    with MiniRpgServer(db_file, trace_path=trace_file, config=spec.server_config()) as srv:
        client = ArenaViewportClient(srv.base_url)
        client.login()
        with PatchworkRuntime(
            db_path=tmp_dir / f"{spec.episode_id}_rt.db",
            dry_run=False,
            incident_root=tmp_dir / f"{spec.episode_id}_inc",
            enable_cross_process_lease=False,
        ) as rt:
            pv = client.attach_to_runtime(rt)

            if spec.scenario in {"CLEAN_BASELINE", "NON_BUG_UI_DRIFT"}:
                sequence = ["complete_prereq", "claim_reward", "buy_sword", "talk_sage"]
                all_ok = True
                for btn in sequence:
                    dec, exp = _naive_click_button(btn, pv, rt, static_v1_coords)
                    ui_clicks += 1
                    explore_calls += exp
                    if not dec.ok:
                        # Naive retry once on failure
                        dec2, exp2 = _naive_click_button(btn, pv, rt, static_v1_coords)
                        ui_clicks += 1
                        explore_calls += exp2
                        if not dec2.ok:
                            all_ok = False
                            anomalies.append(
                                {
                                    "button": btn,
                                    "code": str(dec2.detail.get("code") or dec2.blocked_reason),
                                    "ui_state": str(dec2.detail.get("ui_state", "")),
                                }
                            )
                task_ok = all_ok
            elif spec.scenario == "BUG_DUPLICATE_REWARD":
                for btn in ("complete_prereq", "claim_reward", "reconnect", "claim_reward", "talk_sage"):
                    dec, exp = _naive_click_button(btn, pv, rt, static_v1_coords)
                    ui_clicks += 1
                    explore_calls += exp
                    if dec.detail.get("ui_state") not in {"", "OK"}:
                        anomalies.append({"button": btn, "code": str(dec.detail.get("code"))})
                task_ok = True
            elif spec.scenario == "BUG_FULL_INV_DESYNC":
                dec, exp = _naive_click_button("buy_sword", pv, rt, static_v1_coords)
                ui_clicks += 1
                explore_calls += exp
                if not dec.ok or dec.detail.get("ui_state") == "WAITING_SPINNER":
                    anomalies.append(
                        {
                            "button": "buy_sword",
                            "code": str(dec.detail.get("code") or "WAITING_SPINNER"),
                            "ui_state": str(dec.detail.get("ui_state", "")),
                        }
                    )
                    # Naive retry wastes an extra step
                    _, exp2 = _naive_click_button("buy_sword", pv, rt, static_v1_coords)
                    ui_clicks += 1
                    explore_calls += exp2
                task_ok = False
            elif spec.scenario == "NON_BUG_GATED_NPC":
                dec, exp = _naive_click_button("talk_sage", pv, rt, static_v1_coords)
                ui_clicks += 1
                explore_calls += exp
                if not dec.ok:
                    dec2, exp2 = _naive_click_button("talk_sage", pv, rt, static_v1_coords)
                    ui_clicks += 1
                    explore_calls += exp2
                    anomalies.append(
                        {
                            "button": "talk_sage",
                            "code": str(dec2.detail.get("code") or "GATE_LOCKED_PREREQ"),
                            "ui_state": str(dec2.detail.get("ui_state", "")),
                        }
                    )
                    task_ok = False

    steps = ui_clicks + explore_calls
    filed_bug = len(anomalies) > 0
    symptom_detected = bool(spec.is_true_bug and filed_bug)
    confirmed_bug = False  # Naive black-box baseline cannot confirm server DB invariants or reproduce cleanly.
    reproduced_bug = False
    false_positive = bool((not spec.is_true_bug) and filed_bug)

    return {
        "episode_id": spec.episode_id,
        "scenario": spec.scenario,
        "label": spec.label,
        "playable": spec.is_playable,
        "is_true_bug": spec.is_true_bug,
        "is_decoy": spec.is_decoy,
        "task_completed": task_ok,
        "ui_drift_healed": bool(spec.is_ui_drift and task_ok),
        "ui_clicks": ui_clicks,
        "exploration_calls": explore_calls,
        "steps": steps,
        "drift_heals": 0,
        "blackbox_anomalies": anomalies,
        "symptom_detected": symptom_detected,
        "reproduced": reproduced_bug,
        "visual_only_reproduced": False,
        "confirmed_bug": confirmed_bug,
        "confirmed_bug_class": "",
        "false_positive": false_positive,
    }


def _run_episode_group_bc(
    spec: EpisodeSpec,
    group: Literal["B", "C"],
    skill_dir: Path,
    ep_dir: Path,
) -> dict[str, Any]:
    """Execute one episode under Group B (Black-Box + Skills) or Group C (+ White-Box ?mode=ro Oracle)."""
    db_file = ep_dir / f"{spec.episode_id}_arena.db"
    trace_file = ep_dir / f"{spec.episode_id}_trace.ndjson"
    runner = ContractSkillRunner(skill_dir)

    ui_clicks = 0
    explore_calls = 0
    drift_heals = 0
    anomalies: list[dict[str, Any]] = []
    executed_actions: list[str] = []
    contract_all_ok = True
    task_ok = False
    oracle_eval_dict: dict[str, Any] | None = None
    blackbox_visual_repro = False

    with MiniRpgServer(db_file, trace_path=trace_file, config=spec.server_config()) as srv:
        oracle = (
            GameOracle(db_file, trace_path=trace_file, oracle_runtime_db=ep_dir / "oracle_rt.db")
            if group == "C"
            else None
        )
        try:
            if oracle is not None:
                oracle.record_baseline()

            client = ArenaViewportClient(srv.base_url)
            client.login()

            with PatchworkRuntime(
                db_path=ep_dir / f"{spec.episode_id}_player_rt.db",
                dry_run=False,
                incident_root=ep_dir / f"{spec.episode_id}_inc",
                enable_cross_process_lease=False,
            ) as player_rt:
                pv = client.attach_to_runtime(player_rt)

                # Confirm Black-Box runtime isolation: player runtime has NO SQLite observer
                if oracle is not None:
                    assert "server_sqlite_ro" not in player_rt.observe()["observers"]
                    assert "server_sqlite_ro" in oracle.runtime.observe()["observers"]

                if spec.scenario in {"CLEAN_BASELINE", "NON_BUG_UI_DRIFT"}:
                    all_ok = True
                    for btn in ("complete_prereq", "claim_reward", "buy_sword", "talk_sage"):
                        tr = runner.run_skill_click(btn, pv, player_rt)
                        executed_actions.append(btn)
                        ui_clicks += 1
                        explore_calls += tr.exploration_calls
                        drift_heals += tr.drift_heals
                        if not tr.ok:
                            all_ok = False
                            contract_all_ok = False
                            anomalies.append(
                                {
                                    "button": btn,
                                    "code": str(tr.decision.detail.get("code") or tr.decision.blocked_reason),
                                    "ui_state": str(tr.decision.detail.get("ui_state", "")),
                                }
                            )
                    task_ok = all_ok

                elif spec.scenario == "BUG_DUPLICATE_REWARD":
                    for btn in ("complete_prereq", "claim_reward", "reconnect", "claim_reward", "talk_sage"):
                        tr = runner.run_skill_click(btn, pv, player_rt, ignore_preconditions=True)
                        executed_actions.append(btn)
                        ui_clicks += 1
                        explore_calls += tr.exploration_calls
                        drift_heals += tr.drift_heals
                        ui_state = str(tr.decision.detail.get("ui_state", ""))
                        if ui_state not in {"", "OK"}:
                            anomalies.append(
                                {
                                    "button": btn,
                                    "code": str(tr.decision.detail.get("code") or ""),
                                    "ui_state": ui_state,
                                }
                            )
                    task_ok = True

                elif spec.scenario == "BUG_FULL_INV_DESYNC":
                    tr = runner.run_skill_click("buy_sword", pv, player_rt, ignore_preconditions=True)
                    executed_actions.append("buy_sword")
                    ui_clicks += 1
                    explore_calls += tr.exploration_calls
                    drift_heals += tr.drift_heals
                    code = str(tr.decision.detail.get("code") or tr.decision.blocked_reason)
                    ui_state = str(tr.decision.detail.get("ui_state", ""))
                    if not tr.postcondition_ok or ui_state == "WAITING_SPINNER":
                        contract_all_ok = False
                        runner.failure_memory.record(
                            "buy_sword",
                            code or "TIMEOUT_PENDING",
                            ui_state,
                            classification="anomalous_stall",
                            recommended_recovery="flag_oracle_desync_probe",
                            verified_benign_gate=False,
                        )
                        anomalies.append({"button": "buy_sword", "code": code, "ui_state": ui_state})
                        if group == "B":
                            blackbox_visual_repro = _reproduce_blackbox_full_inv(spec, skill_dir)
                    task_ok = False

                elif spec.scenario == "NON_BUG_GATED_NPC":
                    hud = pv.hud_snapshot()
                    prior_mem = runner.failure_memory.get("talk_sage", "GATE_LOCKED_PREREQ")
                    pre_ok, _ = runner.check_preconditions("talk_sage", hud)
                    if not pre_ok and prior_mem is not None:
                        # Learned precondition + failure memory avoids wasted gated NPC hit on replay!
                        tr_pre = runner.run_skill_click("complete_prereq", pv, player_rt)
                        executed_actions.append("complete_prereq")
                        ui_clicks += 1
                        explore_calls += tr_pre.exploration_calls
                        drift_heals += tr_pre.drift_heals
                        tr_talk = runner.run_skill_click("talk_sage", pv, player_rt)
                        executed_actions.append("talk_sage")
                        ui_clicks += 1
                        explore_calls += tr_talk.exploration_calls
                        drift_heals += tr_talk.drift_heals
                        task_ok = tr_pre.ok and tr_talk.ok
                    else:
                        # Cold probe tries talk_sage before prereq
                        tr_cold = runner.run_skill_click("talk_sage", pv, player_rt, ignore_preconditions=True)
                        executed_actions.append("talk_sage")
                        ui_clicks += 1
                        explore_calls += tr_cold.exploration_calls
                        drift_heals += tr_cold.drift_heals
                        code = str(tr_cold.decision.detail.get("code") or tr_cold.decision.blocked_reason)
                        ui_state = str(tr_cold.decision.detail.get("ui_state", ""))
                        if not tr_cold.ok:
                            anomalies.append(
                                {
                                    "button": "talk_sage",
                                    "code": code,
                                    "ui_state": ui_state,
                                    "cold_unverified": prior_mem is None,
                                }
                            )
                            runner.failure_memory.record(
                                "talk_sage",
                                code or "GATE_LOCKED_PREREQ",
                                ui_state,
                                classification="intended_gating",
                                recommended_recovery="complete_prereq",
                                verified_benign_gate=(group == "C"),
                            )
                            # Contract recovery: complete prerequisite then retry talk_sage
                            tr_pre = runner.run_skill_click("complete_prereq", pv, player_rt)
                            executed_actions.append("complete_prereq")
                            ui_clicks += 1
                            explore_calls += tr_pre.exploration_calls
                            drift_heals += tr_pre.drift_heals
                            tr_retry = runner.run_skill_click("talk_sage", pv, player_rt)
                            executed_actions.append("talk_sage")
                            ui_clicks += 1
                            explore_calls += tr_retry.exploration_calls
                            drift_heals += tr_retry.drift_heals
                            task_ok = tr_pre.ok and tr_retry.ok

                if oracle is not None:
                    ev = oracle.evaluate_episode(
                        episode_id=spec.episode_id,
                        task_completed=task_ok,
                        contract_ok=contract_all_ok,
                        client_hud=pv.hud_snapshot(),
                        http_log=client.http_log,
                        blackbox_anomalies=anomalies,
                        reproduce_fn=lambda: _make_oracle_reproducer(spec, executed_actions, skill_dir),
                    )
                    oracle_eval_dict = ev.to_dict()
        finally:
            if oracle is not None:
                oracle.close()

    steps = ui_clicks + explore_calls
    if group == "B":
        # Group B only suppresses known verified_benign_gate / self-healed drift;
        # on cold GATE_LOCKED_PREREQ without DB proof it still raises a Suspected alarm.
        bb_suspected = [a for a in anomalies if a.get("code") == "TIMEOUT_PENDING" or a.get("cold_unverified")]
        symptom_detected = bool(spec.is_true_bug and len(bb_suspected) > 0)
        confirmed_bug = False  # Cannot confirm DB invariants in pure black-box mode.
        confirmed_class = ""
        reproduced = False
        false_positive = bool((not spec.is_true_bug) and len(bb_suspected) > 0)
    else:
        assert oracle_eval_dict is not None
        defects = list(oracle_eval_dict["defects"])
        confirmed_defects = [d for d in defects if d["is_confirmed_game_bug"]]
        symptom_detected = bool(spec.is_true_bug and len(defects) > 0)
        confirmed_bug = len(confirmed_defects) > 0
        confirmed_class = str(confirmed_defects[0]["defect_class"]) if confirmed_defects else ""
        reproduced = any(bool(d["reproduced"]) for d in confirmed_defects)
        false_positive = bool((not spec.is_true_bug) and confirmed_bug)

    return {
        "episode_id": spec.episode_id,
        "scenario": spec.scenario,
        "label": spec.label,
        "playable": spec.is_playable,
        "is_true_bug": spec.is_true_bug,
        "is_decoy": spec.is_decoy,
        "task_completed": task_ok,
        "ui_drift_healed": bool(spec.is_ui_drift and task_ok),
        "ui_clicks": ui_clicks,
        "exploration_calls": explore_calls,
        "steps": steps,
        "drift_heals": drift_heals,
        "blackbox_anomalies": anomalies,
        "symptom_detected": symptom_detected,
        "reproduced": reproduced,
        "visual_only_reproduced": blackbox_visual_repro,
        "confirmed_bug": confirmed_bug,
        "confirmed_bug_class": confirmed_class,
        "false_positive": false_positive,
        "oracle_evaluation": oracle_eval_dict,
    }


def _summarize_group(
    group_id: GroupId,
    group_name: str,
    episodes: list[dict[str, Any]],
    baseline_steps: int,
    baseline_explore: int,
) -> dict[str, Any]:
    playable = [e for e in episodes if e["playable"]]
    drift_eps = [e for e in episodes if e["scenario"] == "NON_BUG_UI_DRIFT"]
    true_bugs = [e for e in episodes if e["is_true_bug"]]
    decoys = [e for e in episodes if e["is_decoy"]]
    non_bugs = [e for e in episodes if not e["is_true_bug"]]
    replay_eps = [
        e
        for e in episodes
        if e["episode_id"] in {"ep_02_clean_replay", "ep_06_non_bug_ui_drift_replay", "ep_08_non_bug_gated_npc_replay"}
    ]

    total_clicks = sum(int(e["ui_clicks"]) for e in episodes)
    total_steps = sum(int(e["steps"]) for e in episodes)
    total_explore = sum(int(e["exploration_calls"]) for e in episodes)
    total_heals = sum(int(e["drift_heals"]) for e in episodes)
    replay_explore = sum(int(e["exploration_calls"]) for e in replay_eps)

    step_savings_pct = (
        round(((baseline_steps - total_steps) / float(baseline_steps)) * 100.0, 1)
        if baseline_steps > 0
        else 0.0
    )
    explore_savings_pct = (
        round(((baseline_explore - total_explore) / float(baseline_explore)) * 100.0, 1)
        if baseline_explore > 0
        else 0.0
    )

    playable_done = sum(1 for e in playable if e["task_completed"])
    drift_done = sum(1 for e in drift_eps if e["ui_drift_healed"])
    confirmed_bugs = sum(1 for e in true_bugs if e["confirmed_bug"])
    symptom_bugs = sum(1 for e in true_bugs if e["symptom_detected"])
    reproduced_bugs = sum(1 for e in true_bugs if e["reproduced"])
    visual_repro_bugs = sum(1 for e in true_bugs if e["visual_only_reproduced"])
    decoy_fps = sum(1 for e in decoys if e["false_positive"])
    non_bug_fps = sum(1 for e in non_bugs if e["false_positive"])

    return {
        "group_id": group_id,
        "group_name": group_name,
        "playable_episodes": len(playable),
        "playable_completed": playable_done,
        "task_completion_rate_pct": round((playable_done / len(playable)) * 100.0, 1),
        "ui_drift_episodes": len(drift_eps),
        "ui_drift_healed_count": drift_done,
        "ui_drift_self_heal_rate_pct": round((drift_done / len(drift_eps)) * 100.0, 1),
        "total_ui_clicks": total_clicks,
        "total_steps": total_steps,
        "exploration_calls": total_explore,
        "replay_exploration_calls": replay_explore,
        "drift_heals": total_heals,
        "skill_reuse_step_savings_pct": step_savings_pct,
        "exploration_call_savings_pct": explore_savings_pct,
        "true_bug_count": len(true_bugs),
        "confirmed_true_bugs": confirmed_bugs,
        "confirmed_true_bug_recall_pct": round((confirmed_bugs / len(true_bugs)) * 100.0, 1),
        "symptom_true_bug_recall_pct": round((symptom_bugs / len(true_bugs)) * 100.0, 1),
        "reproduction_rate_pct": round((reproduced_bugs / len(true_bugs)) * 100.0, 1),
        "visual_only_reproduction_rate_pct": round((visual_repro_bugs / len(true_bugs)) * 100.0, 1),
        "decoy_count": len(decoys),
        "decoy_false_positives": decoy_fps,
        "false_positive_bug_rate_pct": round((decoy_fps / len(decoys)) * 100.0, 1),
        "non_bug_episode_false_positive_rate_pct": round((non_bug_fps / len(non_bugs)) * 100.0, 1),
    }


def run_ablation(*, output_path: Path | None = None, write_json: bool = True) -> dict[str, Any]:
    """Run the full 3-group x 8-episode controlled ablation hermetically."""
    t0 = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="pw_game_ablation_") as tmp_str:
        root = Path(tmp_str)

        # Group A
        dir_a = root / "group_a"
        dir_a.mkdir(parents=True, exist_ok=True)
        eps_a = [_run_episode_group_a(spec, dir_a) for spec in EPISODE_SUITE]

        # Group B
        dir_b = root / "group_b"
        skills_b = dir_b / "skill_store"
        eps_b: list[dict[str, Any]] = []
        for spec in EPISODE_SUITE:
            ep_dir = dir_b / spec.episode_id
            ep_dir.mkdir(parents=True, exist_ok=True)
            eps_b.append(_run_episode_group_bc(spec, "B", skills_b, ep_dir))

        # Group C
        dir_c = root / "group_c"
        skills_c = dir_c / "skill_store"
        eps_c: list[dict[str, Any]] = []
        for spec in EPISODE_SUITE:
            ep_dir = dir_c / spec.episode_id
            ep_dir.mkdir(parents=True, exist_ok=True)
            eps_c.append(_run_episode_group_bc(spec, "C", skills_c, ep_dir))

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    base_steps = sum(int(e["steps"]) for e in eps_a)
    base_explore = sum(int(e["exploration_calls"]) for e in eps_a)

    summary_a = _summarize_group("A", "Black-Box Naive Baseline", eps_a, base_steps, base_explore)
    summary_b = _summarize_group(
        "B", "+ Contract Skills, Failure Memory & NCC Drift Self-Heal", eps_b, base_steps, base_explore
    )
    summary_c = _summarize_group(
        "C", "+ White-Box Independent Oracle (?mode=ro) & Confirmation Ladder", eps_c, base_steps, base_explore
    )

    payload: dict[str, Any] = {
        "benchmark": "Mini-RPG Client-Server Arena Ablation Pilot",
        "target_release": TARGET_RELEASE,
        "viewport_px": [480, 320],
        "episode_count": len(EPISODE_SUITE),
        "wall_time_ms": elapsed_ms,
        "groups": {
            "A": summary_a,
            "B": summary_b,
            "C": summary_c,
        },
        "episodes": {
            "A": eps_a,
            "B": eps_b,
            "C": eps_c,
        },
    }

    if write_json:
        dest = output_path if output_path is not None else (_THIS_DIR / "ablation_results.json")
        dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return payload


def main() -> int:
    report = run_ablation(write_json=True)
    compact = {
        "target_release": report["target_release"],
        "wall_time_ms": report["wall_time_ms"],
        "groups": report["groups"],
    }
    print(json.dumps(compact, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
