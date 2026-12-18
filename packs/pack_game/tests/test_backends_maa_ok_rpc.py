"""Offline tests for MaaFramework, ok-MCP (JSON + SSE), JSON-RPC shim, Win32Local, and Mock backends."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import threading
from typing import Any

from PIL import Image
import pytest

from patchwork_pack_game import (
    BackendConfig,
    FrameRingBuffer,
    GenericRpcShimBackend,
    InMemoryMockBackend,
    MaaFrameworkBackend,
    OkMcpBackend,
    TimestampedFrame,
    Win32LocalBackend,
)
from patchwork_pack_game.backends.maa_backend import (
    PipelineSchemaConverter,
    resolve_screencap_flag,
)
from patchwork_use.kernel.contracts import SnapshotProviderProtocol


def _tiny_png_b64() -> str:
    img = Image.new("RGB", (32, 24), color=(40, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# 1. MaaFrameworkBackend
# ---------------------------------------------------------------------------


def test_maa_backend_dry_run_pipeline_discovery_flags_and_schema_roundtrip(tmp_path: Path) -> None:
    res_dir = tmp_path / "maa_res"
    pipe_dir = res_dir / "pipeline"
    pipe_dir.mkdir(parents=True)
    (pipe_dir / "daily.json").write_text(
        json.dumps(
            {
                "DailyEntry": {"recognition": "DirectHit", "action": "Click", "next": ["ClaimNode"]},
                "ClaimNode": {"recognition": "DirectHit", "action": "DoNothing"},
            }
        ),
        encoding="utf-8",
    )

    assert resolve_screencap_flag("background") == ((1 << 1) | (1 << 4))
    assert resolve_screencap_flag("foreground") == ((1 << 3) | (1 << 5))
    assert resolve_screencap_flag("gdi|print_window") == (1 | (1 << 4))

    cfg = BackendConfig(
        kind="maa",
        name="maa_test",
        resource_dir=str(res_dir),
        screencap_mode="background",
        extra={"dry_run": True},
    )
    backend = MaaFrameworkBackend(config=cfg)
    attach_res = backend.attach(dry_run=True)
    assert attach_res["ok"] is True
    assert backend.screencap_flag == resolve_screencap_flag("background")
    assert backend.health()["ok"] is True

    tasks = backend.list_tasks()
    assert "DailyEntry" in tasks
    assert "ClaimNode" in tasks

    task_res = backend.run_task("DailyEntry", {"dry": True})
    assert task_res.ok is True
    assert task_res.state == "succeeded"

    frame = backend.grab_frame()
    assert frame is not None
    assert frame.width > 0 and frame.height > 0

    inp = backend.send_input("click", {"x_norm": 500, "y_norm": 500})
    assert inp["ok"] is True
    bad_inp = backend.send_input("teleport", {})
    assert bad_inp["ok"] is False

    # PipelineSchemaConverter roundtrip
    macro: dict[str, Any] = {
        "nodes": {
            "Start": {
                "match": {"type": "ocr", "expected": "Confirm", "roi": [10, 20, 100, 40]},
                "action": {"type": "click", "target": [50, 30, 10, 10]},
                "next": ["Done"],
            },
            "Done": {
                "match": {"type": "direct"},
                "action": {"type": "noop"},
            },
        }
    }
    maa_pipe = PipelineSchemaConverter.patchwork_to_maa_pipeline(macro)
    assert maa_pipe["Start"]["recognition"] == "OCR"
    assert maa_pipe["Start"]["action"] == "Click"
    back_macro = PipelineSchemaConverter.maa_to_patchwork_macro(maa_pipe)
    assert back_macro["nodes"]["Start"]["match"]["type"] == "ocr"
    assert back_macro["nodes"]["Start"]["action"]["type"] == "click"
    assert back_macro["nodes"]["Start"]["next"] == ["Done"]

    # Idempotent stop & detach
    assert backend.stop_task()["ok"] is True
    assert backend.stop_task()["ok"] is True
    backend.detach()
    backend.detach()


# ---------------------------------------------------------------------------
# 2. OkMcpBackend (JSON & SSE over real localhost ephemeral HTTPServer)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_sse", [False, True])
def test_ok_mcp_backend_handshake_and_tools(use_sse: bool) -> None:
    png_b64 = _tiny_png_b64()
    seen_methods: list[str] = []
    seen_session_headers: list[str] = []
    seen_auth_headers: list[str] = []
    poll_counts: dict[str, int] = {}

    class _MockMcpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def _send_rpc(self, payload: dict[str, Any], *, session_id: str | None = None) -> None:
            if use_sse:
                body = f"event: message\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
                ctype = "text/event-stream"
            else:
                body = json.dumps(payload).encode("utf-8")
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if session_id:
                self.send_header("Mcp-Session-Id", session_id)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            req = json.loads(raw)
            method = str(req.get("method", ""))
            req_id = req.get("id")
            seen_methods.append(method)
            seen_session_headers.append(self.headers.get("Mcp-Session-Id", ""))
            seen_auth_headers.append(self.headers.get("Authorization", ""))

            if method == "initialize":
                self._send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
                    },
                    session_id="sess-mock-123",
                )
                return

            if method == "notifications/initialized":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if method == "tools/call":
                params = req.get("params") or {}
                tool_name = str(params.get("name", ""))
                args = params.get("arguments") or {}
                if tool_name == "list_tasks":
                    res: Any = [{"name": "DailyRoutine"}, {"name": "CollectMail"}]
                elif tool_name == "run_named_task":
                    rid = f"run_{args.get('task_name', 'x')}"
                    poll_counts[rid] = 0
                    res = {"run_id": rid, "state": "running"}
                elif tool_name == "get_run_status":
                    rid = str(args.get("run_id", ""))
                    poll_counts[rid] = poll_counts.get(rid, 0) + 1
                    state = "succeeded" if poll_counts[rid] >= 1 else "running"
                    res = {"run_id": rid, "state": state}
                elif tool_name == "stop_task":
                    res = {"run_id": args.get("run_id", ""), "state": "cancelled"}
                elif tool_name == "grab_frame_som":
                    res = {"image_b64": png_b64, "boxes": [{"id": 1, "label": "Start"}]}
                elif tool_name == "send_input":
                    res = {"ok": True, "echo": args}
                else:
                    res = {"ok": False}

                self._send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"structuredContent": {"result": res}},
                    }
                )
                return

            self._send_rpc({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not found"}})

    server = HTTPServer(("127.0.0.1", 0), _MockMcpHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        backend = OkMcpBackend(
            name="ok_test",
            endpoint_url=f"http://127.0.0.1:{port}/mcp",
            bearer_token="tok_local_test",
            timeout_s=5.0,
        )
        attach_res = backend.attach(dry_run=False)
        assert attach_res["ok"] is True
        assert attach_res["session_id"] == "sess-mock-123"

        tasks = backend.list_tasks()
        assert tasks == ["DailyRoutine", "CollectMail"]

        run_res = backend.run_task("DailyRoutine", {"repeat": 1}, timeout_s=5.0)
        assert run_res.ok is True
        assert run_res.state == "succeeded"

        # Simulate active run_id to exercise remote stop_task
        backend._active_run_id = "run_cancel_me"
        stop_res = backend.stop_task()
        assert stop_res["ok"] is True
        assert stop_res["status"]["state"] == "cancelled"

        frame = backend.grab_frame()
        assert frame is not None
        assert frame.width == 32 and frame.height == 24
        assert len(frame.metadata["som_boxes"]) == 1

        inp = backend.send_input("key", {"key": "escape"})
        assert inp["ok"] is True

        # Verify handshake sequence & headers
        assert seen_methods[0] == "initialize"
        assert seen_methods[1] == "notifications/initialized"
        assert seen_methods[2] == "tools/call"
        assert seen_session_headers[1] == "sess-mock-123"
        assert seen_session_headers[2] == "sess-mock-123"
        assert all(h == "Bearer tok_local_test" for h in seen_auth_headers)
        backend.detach()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_ok_mcp_backend_rejects_non_loopback_url() -> None:
    backend = OkMcpBackend(endpoint_url="http://192.0.2.10:8765/mcp", dry_run=False)
    with pytest.raises(ValueError, match="non-loopback"):
        backend.list_tasks()


# ---------------------------------------------------------------------------
# 3. GenericRpcShimBackend (all 8 methods + Bearer auth + non-loopback rejection)
# ---------------------------------------------------------------------------


def test_generic_rpc_shim_backend_all_8_methods_and_auth() -> None:
    png_b64 = _tiny_png_b64()
    called_methods: list[str] = []
    auth_headers: list[str] = []

    class _MockRpcHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            method = str(req.get("method", ""))
            req_id = req.get("id")
            params = req.get("params") or {}
            called_methods.append(method)
            auth_headers.append(self.headers.get("Authorization", ""))

            if self.headers.get("Authorization") != "Bearer secret_shim_token":
                self.send_response(401)
                self.end_headers()
                return

            if method == "health":
                res: Any = {"ok": True, "version": "1.0"}
            elif method == "list_tasks":
                res = ["task_alpha", {"name": "task_beta"}]
            elif method == "run_task":
                res = {"run_id": "shim_run_1", "state": "running"}
            elif method == "poll_task":
                res = {"run_id": params.get("run_id"), "state": "succeeded", "ok": True}
            elif method == "stop_task":
                res = {"run_id": params.get("run_id"), "stopped": True}
            elif method == "grab_frame":
                res = {"image_b64": png_b64, "boxes": [{"id": 1}]}
            elif method == "send_input":
                res = {"ok": True, "received": params}
            elif method == "get_state":
                res = {"screen": "lobby", "tables": {"wallet": {"gold": 500}}}
            else:
                res = None

            body = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": res}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), _MockRpcHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        backend = GenericRpcShimBackend(
            name="rpc_test",
            endpoint_url=f"http://127.0.0.1:{port}/rpc",
            bearer_token="secret_shim_token",
            timeout_s=5.0,
        )
        assert backend.attach(dry_run=False)["ok"] is True
        assert backend.health()["ok"] is True
        assert backend.list_tasks() == ["task_alpha", "task_beta"]

        task_res = backend.run_task("task_alpha", {"count": 2}, timeout_s=5.0)
        assert task_res.ok is True
        assert task_res.state == "succeeded"

        assert backend.poll_task("shim_run_1")["state"] == "succeeded"

        backend._active_run_id = "shim_run_cancel"
        assert backend.stop_task()["ok"] is True

        frame = backend.grab_frame()
        assert frame is not None
        assert frame.width == 32 and frame.height == 24

        assert backend.send_input("click", {"x_norm": 250, "y_norm": 750})["ok"] is True
        assert backend.get_state()["screen"] == "lobby"

        expected_methods = {
            "health",
            "list_tasks",
            "run_task",
            "poll_task",
            "stop_task",
            "grab_frame",
            "send_input",
            "get_state",
        }
        assert expected_methods.issubset(set(called_methods))
        assert all(h == "Bearer secret_shim_token" for h in auth_headers)
        backend.detach()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_generic_rpc_shim_rejects_non_loopback_url() -> None:
    backend = GenericRpcShimBackend(endpoint_url="https://example.com/rpc", dry_run=False)
    with pytest.raises(ValueError, match="non-loopback"):
        backend.list_tasks()


# ---------------------------------------------------------------------------
# 4. Win32LocalBackend, InMemoryMockBackend, FrameRingBuffer, SnapshotProviderProtocol
# ---------------------------------------------------------------------------


def test_win32_local_backend_dry_run_safety() -> None:
    backend = Win32LocalBackend(name="win32_dry", resolution=(1280, 720), dry_run=True)
    assert backend.attach(dry_run=True)["ok"] is True
    assert backend.health()["ok"] is True

    frame = backend.grab_frame()
    assert frame is not None
    assert (frame.width, frame.height) == (1280, 720)

    assert backend.send_input("click", {"x_norm": 500, "y_norm": 500})["ok"] is True
    assert backend.send_input("key", {"key": "escape"})["ok"] is True
    assert backend.send_input("sequence", {"steps": [{"kind": "key", "params": {"key": "space"}}]})["ok"] is True
    assert len(backend.driver.recorded_events) >= 3

    unknown_task = backend.run_task("nonexistent_task")
    assert unknown_task.ok is False
    backend.detach()


def test_frame_ring_buffer_and_snapshot_protocol() -> None:
    buf = FrameRingBuffer(capacity=3)
    assert len(buf) == 0
    assert buf.latest() is None

    for idx in range(1, 6):
        img = Image.new("RGB", (16, 16), color=(idx * 20, 0, 0))
        buf.push(TimestampedFrame(frame_id=idx, timestamp_ns=idx * 10_000_000, width=16, height=16, image=img))

    assert len(buf) == 3
    latest = buf.latest()
    assert latest is not None and latest.frame_id == 5
    assert [f.frame_id for f in buf.recent(2)] == [4, 5]
    stats = buf.stats()
    assert stats["total_pushed"] == 5
    assert stats["buffered"] == 3
    assert stats["fps_estimate"] > 0.0
    buf.clear()
    assert len(buf) == 0

    mock_backend = InMemoryMockBackend(initial_screen="title")
    assert isinstance(mock_backend, SnapshotProviderProtocol)
    snap_id = mock_backend.take_snapshot()
    mock_backend.run_task("enter_lobby")
    mock_backend.run_task("claim_reward", {"gold": 500})
    assert mock_backend.screen == "lobby"
    assert mock_backend.tables["wallet"]["gold"] == 1500

    assert mock_backend.restore_snapshot(snap_id) is True
    assert mock_backend.screen == "title"
    assert mock_backend.tables["wallet"]["gold"] == 1000
    assert mock_backend.restore_snapshot("unknown_snap") is False
