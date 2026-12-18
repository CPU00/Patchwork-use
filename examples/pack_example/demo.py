"""Runnable end-to-end demonstration of the reference ``pack-example`` Domain Pack."""

from __future__ import annotations

import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
from typing import Any


def _bootstrap_paths() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    src_dir = repo_root / "src"
    for candidate in (str(repo_root), str(src_dir)):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)


_bootstrap_paths()

from examples.pack_example.pack import create_example_bundle  # noqa: E402
from patchwork_use.agents.mcp_v2 import PatchworkMcpV2Server  # noqa: E402
from patchwork_use.core.gateway import ActionGateway, ActionIntent  # noqa: E402
from patchwork_use.runtime.evidence import EvidenceFusion  # noqa: E402
from patchwork_use.runtime.session import Session  # noqa: E402
from patchwork_use.spi.decorators import CapabilityContext  # noqa: E402
from patchwork_use.spi.pack import run_pack_conformance  # noqa: E402


def _measure_gateway_latency(profile: str, iterations: int = 120) -> float:
    gw = ActionGateway(dry_run=False, profile=profile)  # type: ignore[arg-type]
    samples_us: list[float] = []

    def _noop() -> dict[str, Any]:
        return {"ok": True}

    for i in range(iterations):
        intent = ActionIntent(
            action_id=f"bench_{profile}_{i}",
            source="demo",
            capability="studio.select_subject",
            dry_run=False,
            side_effect="local_write",
        )
        t0 = time.perf_counter_ns()
        dec = gw.dispatch(intent, _noop)
        dt_us = (time.perf_counter_ns() - t0) / 1000.0
        assert dec.ok
        samples_us.append(dt_us)
    return round(statistics.median(samples_us), 2)


def run_demo() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="patchwork_pack_demo_") as tmp_dir:
        root = Path(tmp_dir)

        # 1. Conformance check
        conf_pack, _conf_bridge, _conf_ws = create_example_bundle(root / "conformance")
        conformance = run_pack_conformance(conf_pack).to_dict()
        conf_pack.on_close() if conf_pack.on_close else None

        # 2. Standalone capability usage (no MCP, no Session required)
        standalone_pack, _standalone_bridge, _standalone_ws = create_example_bundle(root / "standalone")
        add_layer_cap = standalone_pack.capabilities[0]
        assert callable(add_layer_cap)
        standalone_ctx = CapabilityContext(runtime_dry_run=False, action_id="standalone_01")
        standalone_res = add_layer_cap(standalone_ctx, name="StandaloneAccent", opacity=0.9)
        standalone_pack.on_close() if standalone_pack.on_close else None

        # 3. Code Mode 1-turn execution (select_subject + add_drop_shadow + 3 PNG exports + verify)
        cm_pack, _cm_bridge, cm_ws = create_example_bundle(root / "code_mode")
        with Session(domain="studio", packs=[cm_pack], profile="fast", dry_run=False) as sess:
            program = """
doc = pw.observe("studio.document")
sel = pw.act(
    "studio.select_subject",
    {"layer_id": doc.active_layer.id},
    expect={"mask.coverage": (">=", 0.5)},
)
pw.act("studio.add_drop_shadow", {"layer_id": sel.layer_id, "radius": 14.0, "opacity": 0.65})
exports = []
checks = ["studio.layer_count_at_least(min_count=2)", "studio.no_visual_conflict"]
for size in inputs.sizes:
    out_path = f"{inputs.out_dir}/hero_{size}.png"
    res = pw.act("studio.export", {"path": out_path, "width": size, "height": size, "layer_id": sel.layer_id})
    exports.append({"size": size, "path": res.path, "size_bytes": res.file.size_bytes})
    checks.append(f"studio.export_png_valid(path={res.path!r}, min_width={size}, min_height={size})")
ver = pw.verify(checks)
return {"exports": exports, "verified": ver.ok, "check_count": len(ver.checks)}
"""
            cm_env = sess.run(
                program,
                inputs={"sizes": [1080, 720, 360], "out_dir": str(cm_ws / "exports")},
            )
            code_mode_1_turn = {
                "ok": cm_env.ok,
                "status": cm_env.status,
                "actions_executed": cm_env.cost.get("actions_executed"),
                "steps_executed": cm_env.cost.get("steps_executed"),
                "artifact_count": len(cm_env.artifacts),
                "return_value": cm_env.data.get("return_value"),
            }

        # 4. Latency benchmark: fast vs strict gateway dispatch
        fast_p50_us = _measure_gateway_latency("fast", iterations=120)
        strict_p50_us = _measure_gateway_latency("strict", iterations=120)
        latency_fast_vs_strict = {
            "iterations": 120,
            "fast_p50_us": fast_p50_us,
            "strict_p50_us": strict_p50_us,
        }

        # 5. Commit point gate + automatic rollback on failed expectation
        cp_pack, cp_bridge, _cp_ws = create_example_bundle(root / "commit_rollback")
        with Session(domain="studio", packs=[cp_pack], profile="fast", dry_run=False) as sess:
            blocked_env = sess.act("studio.publish", {"channel": "cdn", "title": "Hero Release"})
            confirmed_env = sess.act(
                "studio.publish",
                {"channel": "cdn", "title": "Hero Release"},
                confirm_commit=True,
            )

            layers_before = len(cp_bridge.app.layers)
            failed_expect_env = sess.act(
                "studio.add_layer",
                {"name": "ShouldRollback"},
                expect={"studio.document.layer_count": 999},
            )
            layers_after = len(cp_bridge.app.layers)
            commit_point_and_rollback = {
                "unconfirmed_status": blocked_env.status,
                "unconfirmed_reason": blocked_env.data.get("blocked_reason"),
                "confirmed_status": confirmed_env.status,
                "published_count": confirmed_env.data.get("result", {}).get("published_count"),
                "failed_expect_status": failed_expect_env.status,
                "rollback_applied": failed_expect_env.data.get("rollback_applied"),
                "layers_before": layers_before,
                "layers_after": layers_after,
            }

        # 6. P0->P2 ChannelRouter fallback + EvidenceFusion visual-vs-native conflict
        fc_pack, fc_bridge, _fc_ws = create_example_bundle(root / "fallback_conflict")
        with Session(domain="studio", packs=[fc_pack], profile="fast", dry_run=False) as sess:
            fc_bridge.app.fail_p0_select_subject = True
            fb_env = sess.act("studio.select_subject", {"layer_id": "layer_hero"})

            fc_bridge.app.simulated_ocr_layer_count_offset = 2
            ver_conflict = sess.verify(["studio.no_visual_conflict"])
            fused = EvidenceFusion.fuse_world_attribute(
                sess.world_model,
                "studio.document",
                fc_bridge.app.doc_id,
                "layer_count",
            )
            fallback_and_conflict = {
                "fallback_ok": fb_env.ok,
                "fallback_provider": fb_env.cost.get("chosen_provider"),
                "fallback_tier": fb_env.cost.get("chosen_tier"),
                "attempts": len((fb_env.data.get("route") or {}).get("attempts", [])),
                "conflict_verify_ok": ver_conflict.ok,
                "conflict_detected": bool(fused.get("conflict")),
                "fused_sources": fused.get("sources"),
            }

        # 7. MCP v2 round-trip: tools/list (8 tools) + session_open + run + artifact_get
        mcp_pack, _mcp_bridge, mcp_ws = create_example_bundle(root / "mcp_v2")
        with PatchworkMcpV2Server(packs=[mcp_pack], profile="fast", dry_run=False) as server:
            list_resp = server.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            )
            assert list_resp is not None
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]

            open_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "session_open", "arguments": {"domain": "studio"}},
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
                                "res = pw.act('studio.export', "
                                "{'path': inputs.out_path, 'width': 320, 'height': 240})\n"
                                "return {'path': res.path, 'handle': res.artifact.handle}"
                            ),
                            "inputs": {"out_path": str(mcp_ws / "mcp_preview.png")},
                        },
                    },
                }
            )
            assert run_resp is not None
            run_sc = run_resp["result"]["structuredContent"]
            art_handle = run_sc["data"]["return_value"]["handle"]

            art_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "artifact_get",
                        "arguments": {
                            "session_id": session_id,
                            "handle": art_handle,
                            "format": "metadata",
                        },
                    },
                }
            )
            assert art_resp is not None
            art_sc = art_resp["result"]["structuredContent"]
            mcp_v2_roundtrip = {
                "tool_count": len(tool_names),
                "tools": tool_names,
                "session_id": session_id,
                "run_ok": run_sc["ok"],
                "artifact_handle": art_handle,
                "artifact_media_type": art_sc["data"]["ref"]["media_type"],
                "artifact_size_bytes": art_sc["data"]["ref"]["size_bytes"],
            }

        return {
            "conformance": conformance,
            "standalone_usage": standalone_res,
            "code_mode_1_turn": code_mode_1_turn,
            "latency_fast_vs_strict": latency_fast_vs_strict,
            "commit_point_and_rollback": commit_point_and_rollback,
            "fallback_and_conflict": fallback_and_conflict,
            "mcp_v2_roundtrip": mcp_v2_roundtrip,
        }


def main() -> None:
    report = run_demo()
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
