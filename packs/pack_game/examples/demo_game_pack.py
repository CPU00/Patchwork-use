"""Runnable zero-external-dependency showcase of ``patchwork-pack-game``."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from typing import Any


def _bootstrap_paths() -> None:
    pack_root = Path(__file__).resolve().parents[1]
    repo_root = pack_root.parents[1]
    for candidate in (str(pack_root / "src"), str(repo_root / "src"), str(repo_root)):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)


_bootstrap_paths()

from patchwork_pack_game import (  # noqa: E402
    BackendConfig,
    GenericRpcShimBackend,
    InMemoryMockBackend,
    MaaFrameworkBackend,
    OkMcpBackend,
    Win32LocalBackend,
    create_game_bundle,
)
from patchwork_use.agents.mcp_v2 import PatchworkMcpV2Server  # noqa: E402
from patchwork_use.runtime.evidence import EvidenceFusion  # noqa: E402
from patchwork_use.runtime.session import Session  # noqa: E402
from patchwork_use.spi.pack import load_domain_pack, run_pack_conformance  # noqa: E402


def run_demo() -> dict[str, Any]:
    """Run all offline verification scenarios and return a structured JSON report."""
    pack_root = Path(__file__).resolve().parents[1]

    with tempfile.TemporaryDirectory(prefix="patchwork_pack_game_demo_") as tmp_dir:
        root = Path(tmp_dir)

        # 1. DomainPack SPI Conformance (6/6) via manifest entry_point
        loaded_pack = load_domain_pack(pack_root)
        conformance = run_pack_conformance(loaded_pack).to_dict()
        if loaded_pack.on_close:
            loaded_pack.on_close()
        conformance_passed = sum(1 for c in conformance["checks"] if c["ok"])
        conformance_total = len(conformance["checks"])

        # 2. 3-Speed Local Reflex Loop (farming_loop) with P95 < 50 ms
        reflex_backend = InMemoryMockBackend(initial_screen="popup", curtain_ticks=2)
        reflex_pack, _reflex_bridge, _reflex_ws = create_game_bundle(
            backend=reflex_backend,
            workdir=root / "reflex",
        )
        with Session(domain="game", packs=[reflex_pack], profile="fast", dry_run=False) as sess:
            farm_env = sess.recipe(
                "game.farming_loop",
                {"target_stage_clears": 3, "tick_interval_ms": 2.0, "max_ticks": 60},
            )
            farm_data = farm_env.data.get("return_value", {})
            reflex_metrics = farm_data.get("reflex", {})
            reflex_summary = {
                "ok": bool(farm_env.ok and farm_data.get("ok")),
                "ticks": reflex_metrics.get("ticks"),
                "p50_tick_ms": reflex_metrics.get("p50_tick_ms"),
                "p95_tick_ms": reflex_metrics.get("p95_tick_ms"),
                "p95_under_50ms": float(reflex_metrics.get("p95_tick_ms", 999.0)) < 50.0,
                "interrupts_fired": len(reflex_metrics.get("interrupts_fired") or []),
                "stage_clears": reflex_backend.tables["stage_clears"]["count"],
            }

        # 3. Backend abstraction check (Maa / ok-MCP / RPC-shim / Win32 / Mock + ChannelRouter fallback)
        maa_b = MaaFrameworkBackend(config=BackendConfig(kind="maa", name="maa_demo"))
        ok_b = OkMcpBackend(config=BackendConfig(kind="ok_mcp", name="ok_demo", endpoint_url="http://127.0.0.1:0/mcp"))
        rpc_b = GenericRpcShimBackend(config=BackendConfig(kind="rpc_shim", name="rpc_demo", endpoint_url="http://127.0.0.1:0/rpc"))
        win_b = Win32LocalBackend(name="win32_demo", dry_run=True)
        maa_attach = maa_b.attach(dry_run=True)
        ok_attach = ok_b.attach(dry_run=True)
        rpc_attach = rpc_b.attach(dry_run=True)
        win_attach = win_b.attach(dry_run=True)
        maa_b.detach()
        ok_b.detach()
        rpc_b.detach()
        win_b.detach()

        fb_primary = Win32LocalBackend(name="primary_without_task", dry_run=True)
        fb_secondary = InMemoryMockBackend(name="fallback_mock", initial_screen="title")
        fb_pack, _fb_bridge, _fb_ws = create_game_bundle(
            backend=fb_primary,
            fallback_backends=[fb_secondary],
            workdir=root / "fallback",
        )
        with Session(domain="game", packs=[fb_pack], profile="fast", dry_run=False) as sess:
            fb_env = sess.act("game.run_task", {"task_name": "enter_lobby"})
            backend_abstraction = {
                "ok": bool(
                    maa_attach.get("ok")
                    and ok_attach.get("ok")
                    and rpc_attach.get("ok")
                    and win_attach.get("ok")
                    and fb_env.ok
                ),
                "backends_checked": ["maa", "ok_mcp", "rpc_shim", "win32_local", "mock"],
                "fallback_ok": fb_env.ok,
                "chosen_provider": fb_env.cost.get("chosen_provider"),
                "chosen_tier": fb_env.cost.get("chosen_tier"),
                "attempts": len((fb_env.data.get("route") or {}).get("attempts", [])),
            }

        # 4. Code Mode 1-turn execution
        cm_pack, _cm_bridge, _cm_ws = create_game_bundle(
            backend=InMemoryMockBackend(initial_screen="title"),
            workdir=root / "code_mode",
        )
        with Session(domain="game", packs=[cm_pack], profile="fast", dry_run=False) as sess:
            program = """
pw.act("game.observe_telemetry", {"mode": "snapshot"})
pw.act("game.run_task", {"task_name": "enter_lobby"})
pw.act("game.click_target", {"target_key": "quest_btn", "target_desc": "Quest Button", "x_norm": 640, "y_norm": 480})
pw.act("game.run_task", {"task_name": "complete_quest", "params": {"quest_id": inputs.quest_id}})
diff = pw.act("game.observe_telemetry", {"mode": "diff"})
ver = pw.verify(["game.telemetry_clean", "game.state_mutated(tables=['quests', 'wallet'])", "game.no_visual_telemetry_conflict"])
return {"mutated_tables": diff.mutated_tables, "verified": ver.ok}
"""
            cm_env = sess.run(program, inputs={"quest_id": "cm_quest_01"})
            code_mode = {
                "ok": bool(cm_env.ok and cm_env.data.get("return_value", {}).get("verified")),
                "actions_executed": cm_env.cost.get("actions_executed"),
                "return_value": cm_env.data.get("return_value"),
            }

        # 5. Commit-point gate + automatic snapshot rollback on failed expectation
        cp_backend = InMemoryMockBackend(initial_screen="lobby")
        cp_pack, _cp_bridge, _cp_ws = create_game_bundle(
            backend=cp_backend,
            workdir=root / "commit_point",
        )
        with Session(domain="game", packs=[cp_pack], profile="fast", dry_run=False) as sess:
            blocked = sess.act("game.commit_destructive", {"action": "reset_save", "reason": "test"})
            confirmed = sess.act(
                "game.commit_destructive",
                {"action": "reset_save", "reason": "confirmed_reset"},
                confirm_commit=True,
            )
            gold_before = cp_backend.tables["wallet"]["gold"]
            failed_exp = sess.act(
                "game.run_task",
                {"task_name": "claim_reward", "params": {"gold": 500}},
                expect={"game.state.gold": 999999},
            )
            gold_after = cp_backend.tables["wallet"]["gold"]
            commit_and_rollback = {
                "ok": bool(
                    blocked.status == "needs_confirmation"
                    and blocked.data.get("blocked_reason") == "COMMIT_POINT_CONFIRMATION_REQUIRED"
                    and confirmed.ok
                    and (not failed_exp.ok)
                    and failed_exp.data.get("rollback_applied") is True
                    and gold_before == gold_after
                ),
                "unconfirmed_status": blocked.status,
                "blocked_reason": blocked.data.get("blocked_reason"),
                "confirmed_ok": confirmed.ok,
                "rollback_applied": failed_exp.data.get("rollback_applied"),
                "gold_before": gold_before,
                "gold_after": gold_after,
            }

        # 6. False-pass rejection (silent no-op + visual conflict + cold restart rollback)
        noop_pack, _nb, _nw = create_game_bundle(
            backend=InMemoryMockBackend(initial_screen="lobby", silent_noop_mode=True),
            workdir=root / "false_noop",
        )
        with Session(domain="game", packs=[noop_pack], profile="fast", dry_run=False) as sess:
            noop_env = sess.recipe(
                "game.execute_journey",
                {
                    "journey": {
                        "journey_id": "noop_check",
                        "title": "Silent No-op Check",
                        "steps": [{"step_id": "q1", "action": "run_task", "params": {"task_name": "complete_quest"}}],
                        "expected_mutated_tables": ["quests", "wallet"],
                    }
                },
            )
            noop_rejected = not bool(noop_env.data.get("return_value", {}).get("ok", True))

        vis_pack, vis_bridge, _vw = create_game_bundle(
            backend=InMemoryMockBackend(initial_screen="lobby", visual_conflict_mode=True),
            workdir=root / "false_vis",
        )
        with Session(domain="game", packs=[vis_pack], profile="fast", dry_run=False) as sess:
            vis_ver = sess.verify(["game.no_visual_telemetry_conflict"])
            fused = EvidenceFusion.fuse_world_attribute(
                sess.world_model,
                "game.state",
                vis_bridge.profile.game_id,
                "screen",
            )
            visual_conflict_caught = (not vis_ver.ok) and bool(fused.get("conflict"))

        cr_pack, _cb, _cw = create_game_bundle(
            backend=InMemoryMockBackend(initial_screen="lobby", cold_restart_rollback_mode=True),
            workdir=root / "false_cr",
        )
        with Session(domain="game", packs=[cr_pack], profile="fast", dry_run=False) as sess:
            cr_env = sess.recipe(
                "game.execute_journey",
                {
                    "journey": {
                        "journey_id": "cr_rollback",
                        "title": "Cold Restart Rollback Check",
                        "steps": [{"step_id": "r1", "action": "run_task", "params": {"task_name": "claim_reward"}}],
                        "expected_mutated_tables": ["wallet", "inventory"],
                        "verify_cold_restart": True,
                    }
                },
            )
            cold_restart_caught = not bool(cr_env.data.get("return_value", {}).get("ok", True))

        false_pass_rejection = {
            "ok": bool(noop_rejected and visual_conflict_caught and cold_restart_caught),
            "silent_noop_rejected": noop_rejected,
            "visual_conflict_caught": visual_conflict_caught,
            "cold_restart_rollback_caught": cold_restart_caught,
        }

        # 7. Inline skill distillation (VerifiedSkill + MaaFramework pipeline JSON export)
        dist_pack, _db, _dw = create_game_bundle(
            backend=InMemoryMockBackend(initial_screen="title"),
            workdir=root / "distill",
        )
        with Session(domain="game", packs=[dist_pack], profile="fast", dry_run=False) as sess:
            j_env = sess.recipe(
                "game.execute_journey",
                {
                    "journey": {
                        "journey_id": "distill_demo",
                        "title": "Quest + Inline Distillation",
                        "steps": [
                            {"step_id": "enter", "action": "run_task", "params": {"task_name": "enter_lobby"}},
                            {"step_id": "quest", "action": "run_task", "params": {"task_name": "complete_quest"}},
                        ],
                        "expected_mutated_tables": ["quests", "wallet"],
                        "verify_cold_restart": True,
                        "distill_skill_id": "demo_daily_quest",
                    }
                },
            )
            j_res = j_env.data.get("return_value", {})
            dist_info = j_res.get("distillation") or {}
            inline_distillation = {
                "ok": bool(j_res.get("ok") and dist_info.get("skill_status") == "verified"),
                "skill_id": dist_info.get("skill_id"),
                "skill_status": dist_info.get("skill_status"),
                "negative_gate_rejected": dist_info.get("negative_gate_rejected"),
                "positive_gate_passed": dist_info.get("positive_gate_passed"),
                "maa_pipeline_nodes": dist_info.get("maa_pipeline_nodes"),
            }

        # 8. MCP v2 8-tool roundtrip
        mcp_pack, _mb, _mw = create_game_bundle(
            backend=InMemoryMockBackend(initial_screen="title"),
            workdir=root / "mcp_v2",
        )
        with PatchworkMcpV2Server(packs=[mcp_pack], profile="fast", dry_run=False) as server:
            list_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert list_resp is not None
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]

            open_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "session_open", "arguments": {"domain": "game"}},
                }
            )
            assert open_resp is not None
            session_id = open_resp["result"]["structuredContent"]["data"]["session_id"]

            run_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "run",
                        "arguments": {
                            "session_id": session_id,
                            "program": (
                                "pw.act('game.observe_telemetry', {'mode': 'snapshot'})\n"
                                "pw.act('game.run_task', {'task_name': 'enter_lobby'})\n"
                                "pw.act('game.run_task', {'task_name': 'claim_reward', 'params': {'gold': 100}})\n"
                                "diff = pw.act('game.observe_telemetry', {'mode': 'diff'})\n"
                                "return {'mutated': diff.mutated_tables}"
                            ),
                        },
                    },
                }
            )
            assert run_resp is not None
            run_sc = run_resp["result"]["structuredContent"]

            ver_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "verify",
                        "arguments": {
                            "session_id": session_id,
                            "assertions": ["game.telemetry_clean", "game.state_mutated"],
                        },
                    },
                }
            )
            assert ver_resp is not None
            ver_sc = ver_resp["result"]["structuredContent"]

            mcp_v2_roundtrip = {
                "ok": bool(len(tool_names) == 8 and run_sc.get("ok") and ver_sc.get("ok")),
                "tool_count": len(tool_names),
                "tools": tool_names,
                "session_id": session_id,
                "run_ok": run_sc.get("ok"),
                "verify_ok": ver_sc.get("ok"),
                "mutated_tables": run_sc.get("data", {}).get("return_value", {}).get("mutated"),
            }

        overall_ok = bool(
            conformance["ok"]
            and conformance_passed == 6
            and conformance_total == 6
            and reflex_summary["ok"]
            and reflex_summary["p95_under_50ms"]
            and backend_abstraction["ok"]
            and code_mode["ok"]
            and commit_and_rollback["ok"]
            and false_pass_rejection["ok"]
            and inline_distillation["ok"]
            and mcp_v2_roundtrip["ok"]
        )

        return {
            "ok": overall_ok,
            "conformance": {
                "ok": conformance["ok"],
                "passed": conformance_passed,
                "total": conformance_total,
                "checks": conformance["checks"],
            },
            "reflex_loop": reflex_summary,
            "backend_abstraction": backend_abstraction,
            "code_mode": code_mode,
            "commit_and_rollback": commit_and_rollback,
            "false_pass_rejection": false_pass_rejection,
            "inline_distillation": inline_distillation,
            "mcp_v2_roundtrip": mcp_v2_roundtrip,
        }


def main() -> None:
    report = run_demo()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
