"""DomainPack SPI conformance, Session lifecycle, MCP v2, commit-point, and rollback tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from patchwork_pack_game import InMemoryMockBackend, create_game_bundle
from patchwork_use.agents.mcp_v2 import PatchworkMcpV2Server
from patchwork_use.runtime.session import Session
from patchwork_use.spi.pack import load_domain_pack, run_pack_conformance

PACK_DIR = Path(__file__).resolve().parents[1]


def test_pack_conformance_6_of_6_from_manifest_and_entrypoint() -> None:
    """Both directory manifest loading and entry-point loading pass 6/6 conformance."""
    pack_from_dir = load_domain_pack(PACK_DIR)
    try:
        report_dir = run_pack_conformance(pack_from_dir)
        assert report_dir.ok is True
        assert len(report_dir.checks) == 6
        assert all(c.ok for c in report_dir.checks), report_dir.to_dict()
    finally:
        if pack_from_dir.on_close:
            pack_from_dir.on_close()

    pack_from_ep = load_domain_pack("patchwork_pack_game.pack:create_game_pack")
    try:
        report_ep = run_pack_conformance(pack_from_ep)
        assert report_ep.ok is True
        assert len(report_ep.checks) == 6
        assert all(c.ok for c in report_ep.checks), report_ep.to_dict()
    finally:
        if pack_from_ep.on_close:
            pack_from_ep.on_close()


def test_session_act_observe_run_recipe_verify(tmp_path: Path) -> None:
    """Session(domain='game') supports act, observe, run, recipe, and verify end-to-end."""
    backend = InMemoryMockBackend(initial_screen="title")
    pack, _bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "sess_ws")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        obs0 = sess.observe("game.state")
        assert obs0.ok is True
        obs_all = sess.observe()
        assert obs_all.ok is True

        snap_env = sess.act("game.observe_telemetry", {"mode": "snapshot"})
        assert snap_env.ok is True

        enter_env = sess.act("game.run_task", {"task_name": "enter_lobby"})
        assert enter_env.ok is True
        assert backend.screen == "lobby"

        # Code Mode run
        program = """
pw.act("game.run_task", {"task_name": "complete_quest", "params": {"quest_id": inputs.qid}})
diff = pw.act("game.observe_telemetry", {"mode": "diff"})
return {"mutated": diff.mutated_tables, "clean": diff.clean}
"""
        run_env = sess.run(program, inputs={"qid": "daily_cm"})
        assert run_env.ok is True
        rv = run_env.data.get("return_value", {})
        assert rv.get("clean") is True
        assert "quests" in rv.get("mutated", [])
        assert "wallet" in rv.get("mutated", [])

        # Verify
        ver_env = sess.verify(
            [
                "game.telemetry_clean",
                "game.state_mutated(tables=['quests', 'wallet'])",
                "game.no_visual_telemetry_conflict",
                "game.architecture_compliant",
            ]
        )
        assert ver_env.ok is True

        # Recipe (dismiss_overlays)
        backend.run_task("open_popup")
        assert backend.screen == "popup"
        rec_env = sess.recipe(
            "game.dismiss_overlays",
            {"target_screen": "lobby", "timeout_s": 5.0, "poll_interval_ms": 2.0, "vote_window": 2},
        )
        assert rec_env.ok is True
        assert backend.screen == "lobby"


def test_mcp_v2_8_tool_jsonrpc_roundtrip(tmp_path: Path) -> None:
    """PatchworkMcpV2Server exposes 8 tools and executes full JSON-RPC roundtrip."""
    backend = InMemoryMockBackend(initial_screen="title")
    pack, _bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "mcp_ws")

    with PatchworkMcpV2Server(packs=[pack], profile="fast", dry_run=False) as server:
        list_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert list_resp is not None
        tools: list[dict[str, Any]] = list_resp["result"]["tools"]
        tool_names = [str(t["name"]) for t in tools]
        assert len(tool_names) == 8

        open_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "session_open", "arguments": {"domain": "game"}},
            }
        )
        assert open_resp is not None
        sid = str(open_resp["result"]["structuredContent"]["data"]["session_id"])
        assert sid

        obs_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "observe", "arguments": {"session_id": sid, "scope": "game.state"}},
            }
        )
        assert obs_resp is not None
        assert obs_resp["result"]["structuredContent"]["ok"] is True

        search_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {"name": "capability_search", "arguments": {"session_id": sid, "query": "game"}},
            }
        )
        assert search_resp is not None
        assert search_resp["result"]["structuredContent"]["ok"] is True

        act_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "act",
                    "arguments": {
                        "session_id": sid,
                        "capability": "game.observe_telemetry",
                        "params": {"mode": "snapshot"},
                    },
                },
            }
        )
        assert act_resp is not None
        assert act_resp["result"]["structuredContent"]["ok"] is True

        run_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "run",
                    "arguments": {
                        "session_id": sid,
                        "program": (
                            "pw.act('game.run_task', {'task_name': 'enter_lobby'})\n"
                            "pw.act('game.run_task', {'task_name': 'claim_reward', 'params': {'gold': 150}})\n"
                            "diff = pw.act('game.observe_telemetry', {'mode': 'diff'})\n"
                            "return {'mutated': diff.mutated_tables}"
                        ),
                    },
                },
            }
        )
        assert run_resp is not None
        run_sc = run_resp["result"]["structuredContent"]
        assert run_sc["ok"] is True
        assert "wallet" in run_sc["data"]["return_value"]["mutated"]

        ver_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "verify",
                    "arguments": {
                        "session_id": sid,
                        "assertions": ["game.telemetry_clean", "game.state_mutated"],
                    },
                },
            }
        )
        assert ver_resp is not None
        assert ver_resp["result"]["structuredContent"]["ok"] is True

        rec_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "recipe",
                    "arguments": {
                        "session_id": sid,
                        "name": "game.dismiss_overlays",
                        "params": {"target_screen": "lobby", "timeout_s": 2.0, "poll_interval_ms": 2.0},
                    },
                },
            }
        )
        assert rec_resp is not None
        assert rec_resp["result"]["structuredContent"]["ok"] is True


def test_commit_point_gating_and_snapshot_rollback(tmp_path: Path) -> None:
    """@commit_point gates game.commit_destructive and failed expect triggers snapshot rollback."""
    backend = InMemoryMockBackend(initial_screen="lobby")
    pack, bridge, _ws = create_game_bundle(backend=backend, workdir=tmp_path / "cp_ws")

    with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
        # 1. Unconfirmed destructive action must be blocked
        blocked = sess.act("game.commit_destructive", {"action": "reset_save", "reason": "unconfirmed"})
        assert blocked.status == "needs_confirmation"
        assert blocked.data.get("blocked_reason") == "COMMIT_POINT_CONFIRMATION_REQUIRED"
        assert len(bridge.destructive_log) == 0

        # 2. Confirmed destructive action must execute
        confirmed = sess.act(
            "game.commit_destructive",
            {"action": "reset_save", "reason": "owner_approved"},
            confirm_commit=True,
        )
        assert confirmed.ok is True
        assert len(bridge.destructive_log) == 1

        # 3. Failed expect must roll back wallet gold via SnapshotProviderProtocol
        gold_before = backend.tables["wallet"]["gold"]
        failed_exp = sess.act(
            "game.run_task",
            {"task_name": "claim_reward", "params": {"gold": 777}},
            expect={"game.state.gold": 999_999},
        )
        assert failed_exp.ok is False
        assert failed_exp.data.get("rollback_applied") is True
        assert backend.tables["wallet"]["gold"] == gold_before
