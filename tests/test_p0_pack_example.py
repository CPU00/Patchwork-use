"""End-to-end tests for the reference Domain Pack at examples/pack_example/."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from examples.pack_example import (
    HttpStudioBridgeClient,
    StudioBridge,
    StudioCanvasApp,
    create_example_bundle,
    create_example_pack,
)
from examples.pack_example.bridge import inspect_png_header
from patchwork_use.agents.mcp_v2 import MCP_V2_TOOL_NAMES, PatchworkMcpV2Server
from patchwork_use.kernel.contracts import BridgeTransportProtocol, SnapshotProviderProtocol
from patchwork_use.runtime.evidence import EvidenceFusion
from patchwork_use.runtime.session import Session
from patchwork_use.spi.decorators import CapabilityCallable, CapabilityContext
from patchwork_use.spi.pack import load_domain_pack, run_pack_conformance

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK_DIR = REPO_ROOT / "examples" / "pack_example"


def test_pack_conformance_and_loaders(tmp_path: Path) -> None:
    pack = create_example_pack(workspace_dir=tmp_path)
    try:
        report = run_pack_conformance(pack)
        assert report.ok, report.to_dict()
        assert report.pack_name == "pack-example"
        assert all(chk.ok for chk in report.checks)

        # Verify manifest discovery & entry_point loading
        loaded_from_dir = load_domain_pack(PACK_DIR)
        assert loaded_from_dir.manifest.name == "pack-example"
        assert loaded_from_dir.on_close is not None
        loaded_from_dir.on_close()

        loaded_from_entry = load_domain_pack("examples.pack_example.pack:create_example_pack")
        assert loaded_from_entry.manifest.name == "pack-example"
        assert loaded_from_entry.on_close is not None
        loaded_from_entry.on_close()
    finally:
        if pack.on_close is not None:
            pack.on_close()


def test_standalone_capability_usage_without_mcp(tmp_path: Path) -> None:
    pack, bridge, _ws = create_example_bundle(tmp_path)
    try:
        caps: dict[str, CapabilityCallable] = {
            c.spec.name: c for c in pack.capabilities if isinstance(c, CapabilityCallable)
        }
        ctx = CapabilityContext(runtime_dry_run=False, action_id="standalone_test")
        res = caps["studio.add_layer"](ctx, name="StandaloneLayer", opacity=0.8)
        assert res["ok"] is True
        assert res["layer_count"] == 3
        assert bridge.app.layers[-1]["name"] == "StandaloneLayer"

        exp = caps["studio.export"](ctx, path=str(tmp_path / "standalone.png"), width=128, height=96)
        assert exp["ok"] is True
        hdr = inspect_png_header(exp["path"])
        assert hdr["valid"] is True
        assert hdr["width"] == 128
        assert hdr["height"] == 96
    finally:
        bridge.close()


def test_http_jsonrpc_bridge_roundtrip(tmp_path: Path) -> None:
    app = StudioCanvasApp(workspace_dir=tmp_path)
    bridge = StudioBridge(app)
    assert isinstance(bridge, BridgeTransportProtocol)
    assert isinstance(bridge, SnapshotProviderProtocol)
    host, port = bridge.start_http_server()
    client = HttpStudioBridgeClient(host, port)
    assert isinstance(client, BridgeTransportProtocol)
    try:
        doc = client.call("document.get")
        assert doc["ok"] is True
        assert doc["layer_count"] == 2

        added = client.call("layer.add", {"name": "RpcLayer", "opacity": 0.75})
        assert added["ok"] is True
        assert added["layer_count"] == 3

        snap = client.call("snapshot.take")
        assert snap["ok"] is True
        snap_id = snap["snapshot_id"]

        client.call("layer.add", {"name": "TemporaryLayer"})
        assert client.call("document.get")["layer_count"] == 4

        restored = client.call("snapshot.restore", {"snapshot_id": snap_id})
        assert restored["ok"] is True
        assert client.call("document.get")["layer_count"] == 3

        exported = client.call("document.export", {"filename": "rpc_out.png", "width": 64, "height": 48})
        assert exported["ok"] is True
        hdr = inspect_png_header(exported["path"])
        assert hdr["valid"] is True
        assert (hdr["width"], hdr["height"]) == (64, 48)
    finally:
        client.close()
        bridge.close()


def test_commit_point_gate_and_rollback(tmp_path: Path) -> None:
    pack, bridge, _ws = create_example_bundle(tmp_path)
    with Session(domain="studio", packs=[pack], profile="fast", dry_run=False) as sess:
        # Commit point must require confirmation even in fast profile
        blocked = sess.act("studio.publish", {"channel": "cdn", "title": "v1"})
        assert blocked.status == "needs_confirmation"
        assert blocked.data["blocked_reason"] == "COMMIT_POINT_CONFIRMATION_REQUIRED"
        assert len(bridge.app.publish_log) == 0

        allowed = sess.act("studio.publish", {"channel": "cdn", "title": "v1"}, confirm_commit=True)
        assert allowed.ok is True
        assert allowed.status == "ok"
        assert len(bridge.app.publish_log) == 1

        # Failed post-action expectation triggers automatic snapshot rollback
        before_count = len(bridge.app.layers)
        failed = sess.act(
            "studio.add_layer",
            {"name": "WillBeRolledBack"},
            expect={"studio.document.layer_count": 99},
        )
        assert failed.ok is False
        assert failed.status == "failed"
        assert failed.data["rollback_applied"] is True
        assert len(bridge.app.layers) == before_count


def test_channel_router_p0_to_p2_fallback_and_visual_conflict(tmp_path: Path) -> None:
    pack, bridge, _ws = create_example_bundle(tmp_path)
    with Session(domain="studio", packs=[pack], profile="fast", dry_run=False) as sess:
        bridge.app.fail_p0_select_subject = True
        env = sess.act("studio.select_subject", {"layer_id": "layer_hero"})
        assert env.ok is True
        assert env.cost["chosen_provider"] == "studio_local_cv_fallback"
        assert env.cost["chosen_tier"] == 2
        assert len(env.data["route"]["attempts"]) == 2

        # Clean baseline has no visual conflict
        clean_ver = sess.verify(["studio.no_visual_conflict"])
        assert clean_ver.ok is True

        # Inject OCR offset -> deterministic EvidenceFusion conflict
        bridge.app.simulated_ocr_layer_count_offset = 2
        conflict_ver = sess.verify(["studio.no_visual_conflict"])
        assert conflict_ver.ok is False
        fused = EvidenceFusion.fuse_world_attribute(
            sess.world_model,
            "studio.document",
            bridge.app.doc_id,
            "layer_count",
        )
        assert fused["conflict"] is True


def test_golden_fixtures_cases(tmp_path: Path) -> None:
    fixtures_path = PACK_DIR / "fixtures" / "golden_cases.json"
    payload = json.loads(fixtures_path.read_text(encoding="utf-8"))
    cases = payload["cases"]
    assert len(cases) == 3

    for case in cases:
        case_dir = tmp_path / case["id"]
        pack, bridge, _ws = create_example_bundle(case_dir)
        setup = case["setup"]
        bridge.app.simulated_mask_coverage = setup["simulated_mask_coverage"]
        bridge.app.simulated_ocr_layer_count_offset = int(setup["simulated_ocr_layer_count_offset"])
        bridge.app.fail_p0_select_subject = bool(setup["fail_p0_select_subject"])

        with Session(domain="studio", packs=[pack], profile="fast", dry_run=False) as sess:
            kind = case["kind"]
            exp = case["expected"]

            if kind == "recipe":
                params = dict(case["params"])
                params["output_dir"] = str(case_dir / "exports")
                env = sess.recipe(case["recipe"], params)
                assert env.ok is exp["ok"]
                assert env.status == exp["status"]
                exported = env.data["return_value"]["exported"]
                assert len(exported) == exp["export_count"]
                for item in exported:
                    hdr = inspect_png_header(item["path"])
                    assert hdr["valid"] is True
                    assert hdr["width"] == item["size"]
                    assert hdr["height"] == item["size"]
            elif kind == "act":
                expect_spec = {
                    k: (tuple(v) if isinstance(v, list) and len(v) == 2 else v)
                    for k, v in case["expect"].items()
                }
                env = sess.act(case["capability"], case["args"], expect=expect_spec)
                assert env.ok is exp["ok"]
                assert env.status == exp["status"]
                assert env.data["rollback_applied"] is exp["rollback_applied"]
            elif kind == "verify":
                env = sess.verify(case["assertions"])
                assert env.ok is exp["ok"]
                checks = env.data["checks"]
                assert any(chk["conflict"] for chk in checks) is exp["conflict"]
            else:
                raise AssertionError(f"Unexpected golden case kind: {kind}")


def test_mcp_v2_server_roundtrip(tmp_path: Path) -> None:
    pack, _bridge, ws = create_example_bundle(tmp_path)
    with PatchworkMcpV2Server(packs=[pack], profile="fast", dry_run=False) as server:
        list_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert list_resp is not None
        names = tuple(t["name"] for t in list_resp["result"]["tools"])
        assert names == MCP_V2_TOOL_NAMES
        assert len(names) == 8

        open_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "session_open", "arguments": {"domain": "studio"}},
            }
        )
        assert open_resp is not None
        sid = open_resp["result"]["structuredContent"]["data"]["session_id"]

        run_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "run",
                    "arguments": {
                        "session_id": sid,
                        "program": (
                            "exp = pw.act('studio.export', "
                            "{'path': inputs.path, 'width': 200, 'height': 100})\n"
                            "return {'handle': exp.artifact.handle, 'path': exp.path}"
                        ),
                        "inputs": {"path": str(ws / "mcp_test.png")},
                    },
                },
            }
        )
        assert run_resp is not None
        run_payload = run_resp["result"]["structuredContent"]
        assert run_payload["ok"] is True
        handle = run_payload["data"]["return_value"]["handle"]

        art_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "artifact_get",
                    "arguments": {"session_id": sid, "handle": handle, "format": "metadata"},
                },
            }
        )
        assert art_resp is not None
        art_payload = art_resp["result"]["structuredContent"]
        assert art_payload["ok"] is True
        assert art_payload["data"]["ref"]["media_type"] == "image/png"
        assert art_payload["data"]["ref"]["size_bytes"] > 24


def test_demo_script_subprocess_outputs_valid_json() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(PACK_DIR / "demo.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    expected_keys = {
        "conformance",
        "standalone_usage",
        "code_mode_1_turn",
        "latency_fast_vs_strict",
        "commit_point_and_rollback",
        "fallback_and_conflict",
        "mcp_v2_roundtrip",
    }
    assert expected_keys.issubset(data.keys())
    assert data["conformance"]["ok"] is True
    assert data["code_mode_1_turn"]["ok"] is True
    assert data["commit_point_and_rollback"]["unconfirmed_status"] == "needs_confirmation"
    assert data["commit_point_and_rollback"]["confirmed_status"] == "ok"
    assert data["commit_point_and_rollback"]["rollback_applied"] is True
    assert data["fallback_and_conflict"]["fallback_ok"] is True
    assert data["fallback_and_conflict"]["conflict_detected"] is True
    assert data["mcp_v2_roundtrip"]["tool_count"] == 8
    assert data["mcp_v2_roundtrip"]["run_ok"] is True
