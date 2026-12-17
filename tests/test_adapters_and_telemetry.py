"""Unit tests for Win32DesktopAdapter, HttpRpcAdapter, ReadOnlySqliteObserver, and stream_tail_lines."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from PIL import Image
import pytest

from patchwork_use.adapters.http_rpc_adapter import HttpRpcAdapter, HttpRpcConfig
from patchwork_use.adapters.win32_desktop import Win32DesktopAdapter, Win32DesktopConfig
from patchwork_use.core.protocol import ActionSpec
from patchwork_use.telemetry.base import stream_tail_lines
from patchwork_use.telemetry.sqlite_observer import ReadOnlySqliteObserver, ServerObserver


def test_win32_desktop_adapter_dry_run_lifecycle() -> None:
    adapter = Win32DesktopAdapter(Win32DesktopConfig(window_title="Demo Window", dry_run=True))
    att = adapter.attach(dry_run=True)
    assert att["ok"] is True
    assert att["dry_run"] is True

    skills = adapter.list_skills()
    assert "focus_window" in skills

    run_res = adapter.run_skill("focus_window", {"bring_to_front": True})
    assert run_res["ok"] is True
    assert adapter.get_status().state == "RUNNING"
    assert adapter.get_status().active_task == "focus_window"

    events = adapter.poll_events()
    assert len(events) == 1 and events[0].kind == "task_started"

    pkt = adapter.grab_frame_som()
    assert pkt is not None
    assert pkt.width == 1280 and pkt.height == 720

    act_res = adapter.send_input(ActionSpec(kind="click", params={"x_norm": 500, "y_norm": 500}))
    assert act_res.ok is True and act_res.dry_run is True

    stop_res = adapter.stop_skill()
    assert stop_res["ok"] is True
    assert adapter.get_status().state == "STOPPED"
    assert len(adapter.tail_logs(10)) >= 3


def test_http_rpc_adapter_dry_run_and_live_loopback_server() -> None:
    # 1. Dry-run mode works offline
    dry_adapter = HttpRpcAdapter(HttpRpcConfig(target="demo", backend="worker"))
    assert dry_adapter.attach(dry_run=True)["ok"] is True
    assert "default_routine" in dry_adapter.list_skills()
    assert dry_adapter.run_skill("default_routine")["ok"] is True
    assert dry_adapter.stop_skill()["ok"] is True

    # 2. Refuses non-loopback URL
    remote_adapter = HttpRpcAdapter(HttpRpcConfig(endpoint_url="http://example.com:8080/rpc"))
    res_remote = remote_adapter.attach(dry_run=False)
    assert res_remote["ok"] is False
    assert "non-loopback" in res_remote["reason"].lower()

    # 3. Live loopback JSON-RPC 2.0 round-trip
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), (10, 40, 80)).save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    class _RpcHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            method = req["method"]
            if method == "health":
                result: Any = {"status": "ok", "pid": 9999}
            elif method == "list_tasks":
                result = [{"name": "sync_records"}, {"name": "clear_modal"}]
            elif method == "run_task":
                result = {"run_id": "run_001"}
            elif method == "stop_task":
                result = {"stopped": True}
            elif method == "grab_frame":
                result = {"image_b64": img_b64, "boxes": [{"box_id": "B1", "label": "OK", "x1": 10, "y1": 10, "x2": 30, "y2": 20}]}
            elif method == "send_input":
                result = {"ok": True}
            elif method == "get_events":
                result = {"cursor": 1, "events": [{"ts": time.time(), "kind": "step_done", "payload": {"step": 1}}]}
            else:
                result = None
            body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _RpcHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        live_adapter = HttpRpcAdapter(
            HttpRpcConfig(endpoint_url=f"http://127.0.0.1:{port}/rpc", bearer_token="tok")
        )
        assert live_adapter.attach(dry_run=False)["ok"] is True
        assert live_adapter.list_skills() == ["sync_records", "clear_modal"]
        assert live_adapter.run_skill("sync_records")["run_id"] == "run_001"
        pkt = live_adapter.grab_frame_som()
        assert pkt is not None and len(pkt.som_boxes) == 1 and pkt.som_boxes[0].box_id == "B1"
        assert live_adapter.send_input(ActionSpec(kind="key", params={"vk_name": "ESC"})).ok is True
        evs = live_adapter.poll_events()
        assert len(evs) == 1 and evs[0].kind == "step_done"
        assert live_adapter.stop_skill()["ok"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_read_only_sqlite_observer_diff_snapshot_and_tail(tmp_path: Path) -> None:
    assert ServerObserver is ReadOnlySqliteObserver

    db_path = tmp_path / "backend.db"
    trace_path = tmp_path / "trace.ndjson"
    log_path = tmp_path / "server.log"

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO jobs VALUES (1, 'queued')")
        conn.commit()
    finally:
        conn.close()

    trace_path.write_text(
        json.dumps({"ts_ms": int(time.time() * 1000), "op": "submit", "status": "ok"}) + "\n"
        + json.dumps({"ts_ms": int(time.time() * 1000), "op": "settle", "status": "error", "error": "timeout"}) + "\n",
        encoding="utf-8",
    )
    log_path.write_text("INFO booted\nERROR handler timeout\n", encoding="utf-8")

    obs = ReadOnlySqliteObserver(db_path, trace_ndjson_path=trace_path, server_log_path=log_path)
    base = obs.record_baseline()
    assert base["ok"] is True and base["tables"] == {"jobs": 1}

    # Mutate DB externally
    conn2 = sqlite3.connect(str(db_path))
    try:
        conn2.execute("INSERT INTO jobs VALUES (2, 'done')")
        conn2.commit()
    finally:
        conn2.close()

    diff = obs.diff_db_state()
    assert diff["changed"] is True
    assert diff["row_deltas"] == {"jobs": 1}

    sl = obs.query_tail(window_lines=10)
    assert len(sl.net_events) == 2
    assert len(sl.exceptions) >= 2

    hit = obs.check_action_hit(since_ms=0)
    assert hit["hit"] is True and hit["db_changed"] is True and hit["trace_hits"] == 2

    art_dir = tmp_path / "incident_art"
    inc = obs.slice_incident(art_dir)
    assert inc["ok"] is True
    assert (art_dir / "pre_incident.db").is_file()
    assert (art_dir / "server_trace.slice.ndjson").is_file()
    assert (art_dir / "server_stdout.slice.log").is_file()
    assert (art_dir / "server_summary.json").is_file()

    assert stream_tail_lines(log_path, max_lines=1) == ["ERROR handler timeout"]
