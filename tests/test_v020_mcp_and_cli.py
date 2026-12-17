"""Unit tests for v0.2.0 MCP server, CodingAgentDelegate, and upgraded CLI subcommands."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
from typing import Any

from PIL import Image
import pytest

from patchwork_use.adapters.base import SkillAdapter
from patchwork_use.agents import (
    CodingAgentDelegate,
    DelegationPacket,
    McpToolSpec,
    PatchworkMcpServer,
)
from patchwork_use.cli import main as cli_main
from patchwork_use.core.gateway import (
    ActionGateway,
    PRIORITY_HUMAN,
    PRIORITY_LIVE,
)
from patchwork_use.core.protocol import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterStatus,
    FramePacket,
    SomBox,
)
from patchwork_use.core.repair_bridge import IncidentBundler, RepairBridge
from patchwork_use.runtime.task_engine import TaskEngine


class _RecordingAdapter(SkillAdapter):
    """Test adapter that counts side-effecting send_input/run_skill invocations."""

    name = "recording_test_adapter"

    def __init__(self) -> None:
        self.input_calls: list[ActionSpec] = []
        self.skill_calls: list[tuple[str, dict[str, Any]]] = []

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        return {"ok": True, "adapter": self.name, "dry_run": dry_run}

    def list_skills(self) -> list[str]:
        return ["alpha_focus", "beta_capture", "gamma_dismiss"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        self.skill_calls.append((skill_name, dict(options or {})))
        return {"ok": True, "skill": skill_name, "options": dict(options or {})}

    def stop_skill(self) -> dict[str, Any]:
        return {"ok": True}

    def grab_frame_som(self) -> FramePacket:
        img = Image.new("RGB", (640, 360), (16, 20, 28))
        return FramePacket(
            image=img,
            timestamp_ms=1700000000000,
            source_label="recording:frame",
            width=640,
            height=360,
            som_boxes=[SomBox(box_id="B1", label="Submit", x1=10, y1=20, x2=110, y2=60)],
        )

    def send_input(self, action: ActionSpec) -> ActionResult:
        self.input_calls.append(action)
        return ActionResult(ok=True, kind=action.kind, detail=dict(action.params), dry_run=False)

    def poll_events(self) -> list[AdapterEvent]:
        return []

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state="IDLE",
            active_task="",
            last_node="init",
            last_5_nodes=["init"],
            supports_background=True,
            pid=4242,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        _ = lines
        return ["adapter ready"]


class _CustomSkillProvider:
    """Mock SkillRegistry-compatible provider."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, dict[str, Any]]] = []

    def list_skills(self) -> list[dict[str, Any]]:
        return [
            {"skill_id": "nav.home", "name": "Navigate Home", "tags": ["nav"]},
            {"skill_id": "dialog.confirm", "name": "Confirm Dialog", "tags": ["ui"]},
        ]

    def search_skills(self, query: str) -> list[dict[str, Any]]:
        q = query.casefold()
        return [s for s in self.list_skills() if q in s["skill_id"].casefold() or q in s["name"].casefold()]

    def run_skill(self, skill_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.ran.append((skill_id, dict(params)))
        return {"ok": True, "provider": "custom", "skill_id": skill_id, "params": dict(params)}


def _call_tool(server: PatchworkMcpServer, req_id: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert resp is not None
    assert "result" in resp, f"Unexpected JSON-RPC error: {resp}"
    return resp["result"]


def _emit_sample_incident(incident_root: Path) -> tuple[Path, str]:
    bundler = IncidentBundler(incident_root=incident_root, session_id="sess_test", zone="demo_app")
    bpath, bundle = bundler.emit_bundle(
        trigger_source="test_suite",
        mode_before_incident="MODE_LIVE",
        symptom="Dialog timeout 500",
        expected="Dialog closes cleanly",
    )
    return bpath, str(bundle["incident_id"])


def test_mcp_protocol_handshake_and_ten_tools(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "tasks.db")
    try:
        server = PatchworkMcpServer(task_engine=engine, incident_root=tmp_path / "inc", dry_run=True)

        init_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp is not None
        assert init_resp["result"]["capabilities"] == {"tools": {}}
        assert init_resp["result"]["serverInfo"]["name"] == "patchwork-use"
        assert "protocolVersion" in init_resp["result"]

        ping_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

        list_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert list_resp is not None
        tools = list_resp["result"]["tools"]
        names = [t["name"] for t in tools]
        expected_names = [
            "computer_observe",
            "computer_inspect",
            "computer_execute",
            "task_submit",
            "task_status",
            "task_resume",
            "task_cancel",
            "skill_list",
            "skill_run",
            "incident_inspect",
            "policy_inspect",
        ]
        assert names == expected_names
        assert all(isinstance(spec, McpToolSpec) for spec in server.tool_specs())
        for t in tools:
            assert t["inputSchema"]["type"] == "object"

        # Legacy dotted alias compatibility in tools/call
        pol_alias = _call_tool(server, 4, "policy.inspect", {})
        assert pol_alias["isError"] is False
        assert pol_alias["structuredContent"]["ok"] is True

        # Notification returns None
        assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    finally:
        engine.close()


def test_mcp_computer_tools_and_gateway_gating(tmp_path: Path) -> None:
    adapter = _RecordingAdapter()
    gateway = ActionGateway(dry_run=True)
    gateway.world_state.update(active_hwnd=1001, active_window_title="Target App")
    engine = TaskEngine(tmp_path / "tasks.db")
    try:
        server = PatchworkMcpServer(
            gateway=gateway,
            task_engine=engine,
            adapter=adapter,
            incident_root=tmp_path / "inc",
            dry_run=True,
        )

        obs = _call_tool(server, 10, "computer.observe", {})
        assert obs["isError"] is False
        obs_sc = obs["structuredContent"]
        assert obs_sc["ok"] is True
        assert obs_sc["world_state"]["active_hwnd"] == 1001
        assert obs_sc["adapter_status"]["adapter"] == "recording_test_adapter"

        insp = _call_tool(server, 11, "computer.inspect", {"max_events": 10})
        assert insp["isError"] is False
        insp_sc = insp["structuredContent"]
        assert insp_sc["frame"]["width"] == 640
        assert len(insp_sc["som_boxes"]) == 1
        assert insp_sc["som_boxes"][0]["box_id"] == "B1"

        # dry_run=True MUST block real adapter.send_input side effects
        exec_res = _call_tool(
            server,
            12,
            "computer.execute",
            {"action": "click", "params": {"x_norm": 500, "y_norm": 500}, "expected_hwnd": 1001},
        )
        assert exec_res["isError"] is False
        assert exec_res["structuredContent"]["dry_run"] is True
        assert exec_res["structuredContent"]["executed"] is False
        assert len(adapter.input_calls) == 0

        # Stale expected_hwnd MUST be blocked by ActionGateway
        stale_res = _call_tool(
            server,
            13,
            "computer.execute",
            {"action": "key", "params": {"key": "ENTER"}, "expected_hwnd": 9999},
        )
        assert stale_res["isError"] is True
        assert stale_res["structuredContent"]["blocked_reason"] == "STALE_WINDOW"

        # Cancelled action_id MUST be blocked by ActionGateway
        gateway.cancel_call("act_cancelled_1")
        cancel_res = _call_tool(
            server,
            14,
            "computer.execute",
            {"action": "type_text", "params": {"text": "hello"}, "action_id": "act_cancelled_1"},
        )
        assert cancel_res["isError"] is True
        assert cancel_res["structuredContent"]["blocked_reason"] == "CANCELLED"
    finally:
        engine.close()


def test_mcp_task_lifecycle_and_cancel_revokes_non_human_leases(tmp_path: Path) -> None:
    gateway = ActionGateway(dry_run=True)
    engine = TaskEngine(tmp_path / "tasks.db")
    engine.register_handler("noop_step", lambda step, ctx: {"done": step.step_id})
    try:
        server = PatchworkMcpServer(
            gateway=gateway,
            task_engine=engine,
            incident_root=tmp_path / "inc",
            dry_run=True,
        )

        # Submit a 1-step task and resume it to SUCCEEDED
        sub = _call_tool(
            server,
            20,
            "task.submit",
            {
                "task_id": "t_run_1",
                "goal": "Run one step",
                "steps": [{"step_id": "s1", "action": "noop_step"}],
            },
        )
        assert sub["isError"] is False
        assert sub["structuredContent"]["task"]["status"] == "PENDING"

        st = _call_tool(server, 21, "task.status", {"task_id": "t_run_1"})
        assert st["structuredContent"]["task"]["task_id"] == "t_run_1"

        resumed = _call_tool(server, 22, "task.resume", {"task_id": "t_run_1"})
        assert resumed["isError"] is False
        assert resumed["structuredContent"]["task"]["status"] == "SUCCEEDED"

        # Submit a second task, acquire both task-scoped and unrelated worker leases,
        # then cancel and verify ONLY the cancelled task's lease is revoked.
        _call_tool(
            server,
            23,
            "task.submit",
            {
                "task_id": "t_cancel_1",
                "goal": "Cancel me",
                "steps": [{"step_id": "s1", "action": "noop_step"}],
            },
        )
        task_lease = gateway.lease_manager.acquire("task:t_cancel_1", PRIORITY_LIVE)
        other_lease = gateway.lease_manager.acquire("other_worker", PRIORITY_LIVE)
        assert not task_lease.revoked
        assert not other_lease.revoked

        cancelled = _call_tool(server, 24, "task.cancel", {"task_id": "t_cancel_1", "reason": "user_abort"})
        assert cancelled["isError"] is False
        assert cancelled["structuredContent"]["task"]["status"] == "CANCELLED"
        assert cancelled["structuredContent"]["revoked_leases"] == 1
        valid, reason = gateway.lease_manager.is_valid(task_lease.lease_id, task_lease.epoch)
        assert valid is False
        assert reason == "LEASE_REVOKED"
        assert task_lease.revoked is True
        assert other_lease.revoked is False
        assert gateway.lease_manager.active_owner() == "other_worker"

        # Human lease is NOT revoked by task.cancel
        human_lease = gateway.lease_manager.acquire("human", PRIORITY_HUMAN)
        _call_tool(
            server,
            25,
            "task.submit",
            {"task_id": "t_cancel_2", "goal": "Cancel with human", "steps": [{"step_id": "s1", "action": "noop_step"}]},
        )
        _call_tool(server, 26, "task.cancel", {"task_id": "t_cancel_2"})
        assert not human_lease.revoked

        # task.status without task_id lists all tasks
        listed = _call_tool(server, 27, "task.status", {})
        assert listed["structuredContent"]["count"] == 3
    finally:
        engine.close()


def test_mcp_skill_and_incident_tools_plus_serve_stdio(tmp_path: Path) -> None:
    provider = _CustomSkillProvider()
    inc_root = tmp_path / "incidents"
    bpath, inc_id = _emit_sample_incident(inc_root)

    # Non-dry-run gateway to verify skill_provider.run_skill executes when allowed
    live_gateway = ActionGateway(dry_run=False)
    engine = TaskEngine(tmp_path / "tasks.db")
    try:
        server = PatchworkMcpServer(
            gateway=live_gateway,
            task_engine=engine,
            skill_provider=provider,
            incident_root=inc_root,
            dry_run=False,
        )

        slist = _call_tool(server, 30, "skill.list", {"query": "home"})
        assert slist["isError"] is False
        assert slist["structuredContent"]["count"] == 1
        assert slist["structuredContent"]["skills"][0]["skill_id"] == "nav.home"

        srun = _call_tool(server, 31, "skill.run", {"skill_id": "nav.home", "params": {"retry": 1}})
        assert srun["isError"] is False
        assert srun["structuredContent"]["executed"] is True
        assert provider.ran == [("nav.home", {"retry": 1})]

        # Incident list
        ilist = _call_tool(server, 32, "incident.inspect", {})
        assert ilist["isError"] is False
        assert ilist["structuredContent"]["count"] == 1
        assert ilist["structuredContent"]["incidents"][0]["incident_id"] == inc_id

        # Incident inspect + write valid verdict
        iwrite = _call_tool(
            server,
            33,
            "incident.inspect",
            {
                "incident_id": inc_id,
                "verdict": {
                    "decision": "REPAIRED_RETEST",
                    "note": "Fixed handler",
                    "patch_files": ["src/handler.py"],
                },
            },
        )
        assert iwrite["isError"] is False
        assert iwrite["structuredContent"]["verdict"]["decision"] == "REPAIRED_RETEST"
        assert RepairBridge.read_verdict(bpath.parent) is not None

        # serve_stdio round-trip via StringIO
        in_lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                "{not-valid-json",
            ]
        ) + "\n"
        stdin_buf = io.StringIO(in_lines)
        stdout_buf = io.StringIO()
        handled = server.serve_stdio(stdin=stdin_buf, stdout=stdout_buf)
        assert handled == 3
        out_msgs = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        assert len(out_msgs) == 3
        assert out_msgs[0]["id"] == 1
        assert out_msgs[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
        assert out_msgs[2]["error"]["code"] == -32700
    finally:
        engine.close()


def test_coding_agent_delegate_packet_worker_and_verdict_validation(tmp_path: Path) -> None:
    inc_root = tmp_path / "incidents"
    bpath, inc_id = _emit_sample_incident(inc_root)
    delegate = CodingAgentDelegate()

    packet = delegate.prepare_delegation(bpath, suggested_files=["src/app/dialog.py"])
    assert isinstance(packet, DelegationPacket)
    assert packet.incident_id == inc_id
    assert packet.suggested_files == ["src/app/dialog.py"]
    handoff_file = bpath.parent / "delegation_packet.json"
    assert handoff_file.is_file()
    handoff_json = json.loads(handoff_file.read_text(encoding="utf-8"))
    assert handoff_json["incident_id"] == inc_id

    # Fail-closed dry_run=True worker
    dry_res = delegate.invoke_cli_worker(packet, [sys.executable, "-c", "raise SystemExit(99)"], dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["executed"] is False

    # Real CLI worker invocation (dry_run=False) reading PATCHWORK_DELEGATION_PATH
    worker_code = (
        "import json, os; "
        "p = json.loads(open(os.environ['PATCHWORK_DELEGATION_PATH'], encoding='utf-8').read()); "
        "print(json.dumps({'incident_id': p['incident_id'], 'decision': 'REPAIRED_RETEST', "
        "'note': 'patched', 'patch_files': p['suggested_files']}))"
    )
    live_res = delegate.invoke_cli_worker(
        packet,
        [sys.executable, "-B", "-c", worker_code],
        timeout_s=15.0,
        dry_run=False,
    )
    assert live_res["ok"] is True
    assert live_res["executed"] is True
    assert live_res["verdict"]["incident_id"] == inc_id
    assert live_res["verdict"]["decision"] == "REPAIRED_RETEST"

    # Strict parse_verdict checks
    ok_v, verdict_obj, err_v = delegate.parse_verdict(
        {"incident_id": inc_id, "decision": "NEEDS_HUMAN", "note": "check", "patch_files": []},
        expected_incident_id=inc_id,
    )
    assert ok_v is True
    assert verdict_obj is not None
    assert err_v == ""

    bad_inc_ok, bad_inc_obj, bad_inc_err = delegate.parse_verdict(
        {"incident_id": "inc_WRONG", "decision": "REPAIRED_RETEST"},
        expected_incident_id=inc_id,
    )
    assert bad_inc_ok is False
    assert bad_inc_obj is None
    assert "INCIDENT_ID_MISMATCH" in bad_inc_err

    bad_dec_ok, _, bad_dec_err = delegate.parse_verdict(
        json.dumps({"incident_id": inc_id, "decision": "AUTO_SKIP"}),
        expected_incident_id=inc_id,
    )
    assert bad_dec_ok is False
    assert "INVALID_DECISION" in bad_dec_err


def test_cli_v020_task_skill_and_incident_subcommands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "cli_tasks.db"

    # task list (empty)
    assert cli_main(["task", "list", "--db", str(db_file)]) == 0
    out_empty = json.loads(capsys.readouterr().out)
    assert out_empty["ok"] is True
    assert out_empty["count"] == 0

    # task submit
    assert (
        cli_main(
            [
                "task",
                "submit",
                "--db",
                str(db_file),
                "--task-id",
                "cli_t1",
                "--goal",
                "Verify CLI submit",
                "--steps-json",
                json.dumps([{"step_id": "s1", "action": "check_ui"}]),
            ]
        )
        == 0
    )
    out_sub = json.loads(capsys.readouterr().out)
    assert out_sub["ok"] is True
    assert out_sub["task"]["task_id"] == "cli_t1"
    assert out_sub["task"]["status"] == "PENDING"

    # task status
    assert cli_main(["task", "status", "--db", str(db_file), "--task-id", "cli_t1"]) == 0
    out_st = json.loads(capsys.readouterr().out)
    assert out_st["ok"] is True
    assert out_st["task"]["goal"] == "Verify CLI submit"

    # task cancel
    assert cli_main(["task", "cancel", "--db", str(db_file), "--task-id", "cli_t1"]) == 0
    out_can = json.loads(capsys.readouterr().out)
    assert out_can["ok"] is True
    assert out_can["task"]["status"] == "CANCELLED"

    # skill list & search & run & export-maa
    assert cli_main(["skill", "list"]) == 0
    out_skills = json.loads(capsys.readouterr().out)
    assert out_skills["ok"] is True
    assert out_skills["count"] >= 1

    assert cli_main(["skill", "search", "--query", "focus"]) == 0
    out_search = json.loads(capsys.readouterr().out)
    assert out_search["ok"] is True
    assert out_search["count"] >= 1

    assert cli_main(["skill", "run", "--skill-id", "focus_window"]) == 0
    out_run = json.loads(capsys.readouterr().out)
    assert out_run["ok"] is True
    assert out_run["dry_run"] is True

    maa_out = tmp_path / "exported_maa.json"
    assert cli_main(["skill", "export-maa", "--output", str(maa_out)]) == 0
    out_exp = json.loads(capsys.readouterr().out)
    assert out_exp["ok"] is True
    assert maa_out.is_file()

    # incident inspect (list and single)
    inc_root = tmp_path / "cli_incidents"
    _, inc_id = _emit_sample_incident(inc_root)

    assert cli_main(["incident", "inspect", "--incident-dir", str(inc_root)]) == 0
    out_inc_list = json.loads(capsys.readouterr().out)
    assert out_inc_list["ok"] is True
    assert out_inc_list["count"] == 1

    assert cli_main(["incident", "inspect", "--incident-dir", str(inc_root), "--incident-id", inc_id]) == 0
    out_inc_one = json.loads(capsys.readouterr().out)
    assert out_inc_one["ok"] is True
    assert out_inc_one["incident_id"] == inc_id
