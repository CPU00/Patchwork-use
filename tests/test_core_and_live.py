"""Comprehensive offline unit tests for Core, VDD Stage, and Gemini 4 Live."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import io
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

from PIL import Image
import pytest

from patchwork_use.adapters.base import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterStatus,
    SkillAdapter,
)
from patchwork_use.core.arbitrator import (
    MODE_MAA,
    MODE_SKILL,
    LiveAutoloopArbitrator,
    PatchworkArbitrator,
)
from patchwork_use.core.config import (
    CostBudgetConfig,
    LiveAutoloopConfig,
    PatchworkConfig,
    normalize_proxy_env,
)
from patchwork_use.core.cost_guard import BudgetExceededError, CostGuard
from patchwork_use.core.input_guard import (
    AdapterInputBackend,
    InputMutex,
    UnattendedGuard,
    resolve_vk_code,
)
from patchwork_use.core.protocol import (
    INCIDENT_SCHEMA_V2,
    FramePacket,
    RepairVerdict,
    SomBox,
)
from patchwork_use.core.repair_bridge import RepairBridge, _snapshot_sqlite_db
from patchwork_use.core.stage_vdd import (
    STAGE_TOPOLOGY_SPECS,
    VddStageManager,
    compute_stage_window_rect,
)
from patchwork_use.live.frame_pipeline import (
    AdapterFrameSource,
    SyntheticFrameSource,
    crop_roi_hd,
    draw_som_overlay,
    prepare_jpeg_frame,
)
from patchwork_use.live.gemini_driver import GeminiLiveDriver
from patchwork_use.live.prompts import build_system_prompt, build_tool_declarations
from patchwork_use.telemetry.base import TelemetrySources, stream_tail_lines


class _StubSkillAdapter(SkillAdapter):
    """Deterministic stub adapter that clears active_task on stop_skill() to test pre-stop snapshot."""

    name = "stub_adapter"

    def __init__(self) -> None:
        self.state: Any = "IDLE"
        self.active_task = ""
        self.last_nodes: list[str] = []
        self.events: list[AdapterEvent] = []

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        return {"ok": True, "dry_run": dry_run}

    def list_skills(self) -> list[str]:
        return ["RunPipeline", "AutoLoop", "DailyRoutine"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        self.state = "RUNNING"
        self.active_task = skill_name
        self.last_nodes.append(f"{skill_name}:Start")
        return {"ok": True, "skill": skill_name, "options": options or {}}

    def stop_skill(self) -> dict[str, Any]:
        self.state = "STOPPED"
        self.active_task = ""
        return {"ok": True}

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        return {"ok": True, "timeout_s": timeout_s, "exit_nodes": exit_nodes or []}

    def grab_frame_som(self) -> FramePacket | None:
        return SyntheticFrameSource(max_frames=1).grab()

    def send_input(self, action: ActionSpec) -> ActionResult:
        return ActionResult(ok=True, kind=action.kind, detail=dict(action.params), dry_run=True)

    def poll_events(self) -> list[AdapterEvent]:
        out = list(self.events)
        self.events.clear()
        return out

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self.state,
            active_task=self.active_task,
            last_node=self.last_nodes[-1] if self.last_nodes else "",
            last_5_nodes=self.last_nodes[-5:],
            supports_background=True,
            pid=4242,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        return [f"stub log {i}" for i in range(min(lines, 5))]


def test_stream_tail_lines_bounded_eof_seek(tmp_path: Path) -> None:
    log_path = tmp_path / "huge_client.log"
    lines = [f"line_{i:06d} payload_abcdef0123456789" for i in range(15_000)]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tail = stream_tail_lines(log_path, max_lines=10, max_bytes=4096)
    assert len(tail) == 10
    assert tail[0].startswith("line_014990")
    assert tail[-1].startswith("line_014999")
    assert stream_tail_lines(tmp_path / "missing.log") == []


def test_frame_pipeline_preserves_16_9_som_and_roi_hd() -> None:
    src = SyntheticFrameSource(width=1280, height=720, max_frames=2)
    f0 = src.grab()
    f1 = src.grab()
    assert f0 is not None and f1 is not None
    assert len(f1.som_boxes) == 1
    assert f1.som_boxes[0].box_id == "B1" and f1.som_boxes[0].label == "CONFIRM"

    jpg = prepare_jpeg_frame(f1.image, target_size=(1024, 576), som_boxes=f1.som_boxes)
    with Image.open(io.BytesIO(jpg)) as decoded:
        assert decoded.size == (1024, 576)

    jpg_sq = prepare_jpeg_frame(f1.image, target_size=(768, 768), preserve_aspect=True)
    with Image.open(io.BytesIO(jpg_sq)) as decoded_sq:
        assert decoded_sq.size == (768, 432)

    over = draw_som_overlay(f1.image, f1.som_boxes, with_grid=True)
    assert over.size == (1280, 720)

    roi_bytes = crop_roi_hd(f1.image, 200, 200, 800, 700, max_dim=512)
    with Image.open(io.BytesIO(roi_bytes)) as roi_img:
        assert max(roi_img.size) <= 512
        assert roi_img.size[0] > 100 and roi_img.size[1] > 100


def test_phase_scoped_prompts_and_tool_declarations() -> None:
    assert MODE_SKILL == MODE_MAA
    assert LiveAutoloopArbitrator is PatchworkArbitrator
    assert LiveAutoloopConfig is PatchworkConfig

    maa_tools = build_tool_declarations("MODE_MAA")
    live_tools = build_tool_declarations("MODE_LIVE")
    rep_tools = build_tool_declarations("MODE_REPAIR")
    hum_tools = build_tool_declarations("MODE_HUMAN")

    assert [t["name"] for t in maa_tools] == [
        "report_visual_anomaly",
        "query_truth_snapshot",
        "request_takeover",
    ]
    assert [t["name"] for t in live_tools] == [
        "click_target",
        "inspect_roi_hd",
        "key_or_camera",
        "run_deterministic_skill",
        "invoke_autofight",
        "emit_incident_bundle",
    ]
    assert rep_tools == []
    assert hum_tools == []
    assert all(t["behavior"] == "NON_BLOCKING" for t in maa_tools + live_tools)

    for mode in ("MODE_MAA", "MODE_LIVE", "MODE_REPAIR", "MODE_HUMAN"):
        sp = build_system_prompt(mode, zone="desktop_app", available_skills=["RunPipeline"])  # type: ignore[arg-type]
        assert "NEVER speak tool names" in sp


def test_proxy_normalization_respects_opt_in_and_strips_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "1")
    monkeypatch.setenv("HTTP_PROXY", "1")
    monkeypatch.setenv("ALL_PROXY", "socks5://bad:1080")
    monkeypatch.delenv("PATCHWORK_PROXY_URL", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)

    # Without explicit proxy, broken "1" sentinels are removed rather than hardcoded
    res_none = normalize_proxy_env()
    assert res_none["HTTPS_PROXY"] == ""
    assert res_none["HTTP_PROXY"] == ""
    assert res_none["ALL_PROXY"] == ""
    assert res_none["NO_PROXY"] == "127.0.0.1,localhost"

    # Pre-existing corporate NO_PROXY entries are preserved while loopback defaults are appended
    monkeypatch.setenv("NO_PROXY", "10.0.0.0/8,corp.internal")
    res_corp = normalize_proxy_env()
    assert res_corp["NO_PROXY"] == "10.0.0.0/8,corp.internal,127.0.0.1,localhost"

    # With PATCHWORK_PROXY_URL set, proxies are populated cleanly
    monkeypatch.setenv("PATCHWORK_PROXY_URL", "http://127.0.0.1:19999")
    res_set = normalize_proxy_env()
    assert res_set["HTTPS_PROXY"] == "http://127.0.0.1:19999"
    assert res_set["HTTP_PROXY"] == "http://127.0.0.1:19999"


def test_unattended_guard_vdd_vs_human_present(tmp_path: Path) -> None:
    stop_file = tmp_path / "STOP"
    g_vdd = UnattendedGuard(execution_mode="unattended_vdd", stop_sentinel_path=stop_file)
    g_vdd.note_synthetic_cursor(100.0, 100.0)
    assert not g_vdd.on_physical_mouse(900.0, 900.0)
    assert not g_vdd.triggered

    stop_file.write_text("halt", encoding="utf-8")
    assert g_vdd.triggered and "STOP_SENTINEL" in g_vdd.trigger_reason
    stop_file.unlink()
    g_vdd.reset()
    assert not g_vdd.triggered

    assert g_vdd.note_process_health(alive=False) is None
    assert g_vdd.note_process_health(alive=False) is None
    assert g_vdd.note_process_health(alive=False) == "CRASH_WATCHDOG(3x)"

    g_hum = UnattendedGuard(execution_mode="human_present", stop_sentinel_path=stop_file)
    g_hum.note_synthetic_cursor(100.0, 100.0)
    assert g_hum.on_physical_mouse(400.0, 400.0)
    assert g_hum.triggered and "PHYSICAL_MOUSE_DELTA" in g_hum.trigger_reason


def test_vdd_stage_manager_dry_run_and_topologies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PATCHWORK_VDD_ROOT", raising=False)
    mgr_none = VddStageManager()
    assert mgr_none.vdd_root is None
    assert mgr_none.is_available() is False

    mgr = VddStageManager(vdd_root=tmp_path, stage_mode="single_vdd_windowed_16x9")
    assert not mgr.is_available()
    assert set(STAGE_TOPOLOGY_SPECS.keys()) == {
        "single_vdd_windowed_16x9",
        "single_vdd_1080p_exclusive",
        "multi_vdd_headless",
    }
    plan = mgr.plan_stage("single_vdd_1080p_exclusive")
    assert len(plan["steps"]) == 2
    assert all(step["dry_run"] is True and step["mutating"] is True for step in plan["steps"])

    res = mgr.apply_stage("multi_vdd_headless", apply=False)
    assert res["ok"] and res["dry_run"] is True


def test_arbitrator_v2_snapshot_before_stop_db_stagnation_and_verdict(tmp_path: Path) -> None:
    db_file = tmp_path / "server.db"
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE accounts (uid INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO accounts VALUES (10001, 'TestUser')")
        conn.commit()

    cfg = PatchworkConfig(
        zone="demo_app",
        incident_root=tmp_path / "incidents",
        stop_sentinel_path=tmp_path / "STOP",
        budget=CostBudgetConfig(stagnation_repeat_clicks=3, stagnation_mad_threshold=2.0),
    )
    adapter = _StubSkillAdapter()
    bundler = RepairBridge(
        incident_root=cfg.incident_root,
        session_id="sess_v2",
        sources=TelemetrySources(db_path=db_file),
    )
    arb = PatchworkArbitrator(cfg=cfg, adapter=adapter, bundler=bundler)

    src = SyntheticFrameSource(max_frames=2)
    f0 = src.grab()
    f1 = src.grab()
    assert f0 is not None and f1 is not None
    arb.update_frame(f1.image, f1.som_boxes)

    assert arb.switch_to_skill("RunPipeline", "start")["ok"]
    assert adapter.get_status().active_task == "RunPipeline"

    rep = arb.enter_repair(trigger_source="test", symptom="RPC 500 timeout")
    assert rep["ok"] and rep["task_name_captured"] == "RunPipeline"
    assert adapter.get_status().active_task == ""

    bundle_path = Path(rep["bundle_path"])
    doc = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert doc["schema"] == INCIDENT_SCHEMA_V2
    assert doc["maa_context"]["task_name"] == "RunPipeline"
    assert doc["maa_context"]["state_before_stop"] == "RUNNING"
    assert doc["server_context"]["pre_incident_db_path"] == "artifacts/pre_incident.db"
    assert (bundle_path.parent / "artifacts" / "pre_incident.db").is_file()

    verdict = RepairVerdict(
        incident_id=doc["incident_id"],
        decision="REPAIRED_RETEST",
        note="Patched settle handler",
        patch_files=["server/handlers.py"],
    )
    RepairBridge.write_verdict(bundle_path.parent, verdict)
    read_v = bundler.poll_verdict(bundle_path.parent, timeout_s=0.1)
    assert read_v is not None and read_v.decision == "REPAIRED_RETEST"
    sw = arb.apply_repair_verdict(read_v)
    assert sw["ok"] and arb.mode == "MODE_LIVE"

    click_res = arb.dispatch_live_tool("click_target", {"box_id": "B1"})
    assert click_res["ok"] and click_res["resolved_via"] == "som:B1:CONFIRM"

    roi_res = arb.dispatch_live_tool("inspect_roi_hd", {"x1_norm": 200, "y1_norm": 200, "x2_norm": 800, "y2_norm": 600})
    assert roi_res["ok"] and isinstance(roi_res["_inline_jpeg_bytes"], bytes)
    assert roi_res["_inline_jpeg_bytes"][:2] == b"\xff\xd8"

    arb.update_frame(f1.image, f1.som_boxes)
    arb._execute_verified_click(500, 500, post_frame=f1.image)
    arb._execute_verified_click(502, 501, post_frame=f1.image)
    stag_res = arb._execute_verified_click(501, 499, post_frame=f1.image)
    assert stag_res["ok"] and arb.mode == "MODE_REPAIR"


def test_gemini_driver_multiturn_cancel_context_update_and_resumable(tmp_path: Path) -> None:
    cfg = PatchworkConfig(incident_root=tmp_path / "incidents")
    cg = CostGuard(cfg=cfg.budget, daily_ledger_path=tmp_path / "spend.json")

    started = asyncio.Event()
    cancelled_flag = {"hit": False}

    async def _slow_dispatcher(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "slow_tool":
            started.set()
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled_flag["hit"] = True
                raise
        return {"ok": True, "name": name, "args": args}

    driver = GeminiLiveDriver(cfg=cfg, cost_guard=cg, tool_dispatcher=_slow_dispatcher)

    @dataclass
    class _FakeSession:
        turns: list[list[Any]]
        sent_responses: list[Any]
        context_updates: list[dict[str, Any]]
        turn_idx: int = 0

        async def receive(self) -> Any:
            if self.turn_idx >= len(self.turns):
                return
            batch = self.turns[self.turn_idx]
            self.turn_idx += 1
            for item in batch:
                yield item
                await asyncio.sleep(0.02)

        async def send_tool_response(self, *, function_responses: list[Any]) -> None:
            self.sent_responses.extend(function_responses)

        async def send_context_update(self, *, system_instruction: Any = None, tools: Any = None) -> None:
            self.context_updates.append({"system_instruction": system_instruction, "tools": tools})

    async def _run() -> None:
        msg_turn1 = [
            SimpleNamespace(
                session_resumption_update=SimpleNamespace(new_handle="bad_handle", resumable=False),
            ),
            SimpleNamespace(
                session_resumption_update=SimpleNamespace(new_handle="good_handle_v1", resumable=True),
            ),
            SimpleNamespace(
                tool_call=SimpleNamespace(
                    function_calls=[SimpleNamespace(id="c_slow", name="slow_tool", args={})]
                )
            ),
            SimpleNamespace(tool_call_cancellation=SimpleNamespace(ids=["c_slow"])),
        ]
        msg_turn2 = [
            SimpleNamespace(
                tool_call=SimpleNamespace(
                    function_calls=[SimpleNamespace(id="c_fast", name="report_visual_anomaly", args={"severity": "LOW"})]
                )
            ),
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interaction_status="IDLE",
                    output_transcription=SimpleNamespace(text="Noted."),
                ),
                go_away=SimpleNamespace(time_left="5s"),
            ),
        ]
        sess = _FakeSession(turns=[msg_turn1, msg_turn2], sent_responses=[], context_updates=[])
        stop_ev = asyncio.Event()
        idle_seen = {"hit": False}
        go_away_seen = {"hit": False}

        cu = await driver.switch_phase(sess, "MODE_MAA")
        assert cu["ok"] and cu["tools_count"] == 3 and len(sess.context_updates) == 1

        await driver._receiver_loop(
            sess,
            stop_ev,
            on_idle=lambda: idle_seen.__setitem__("hit", True),
            on_go_away=lambda: go_away_seen.__setitem__("hit", True),
        )
        await asyncio.sleep(0.05)

        assert driver.resumption_handle == "good_handle_v1"
        assert cancelled_flag["hit"] is True
        assert driver.stats.tool_calls_cancelled == 1
        assert driver.stats.tool_calls_handled == 1
        assert len(sess.sent_responses) == 1
        assert idle_seen["hit"] is True
        assert go_away_seen["hit"] is True
        assert driver.stats.last_interaction_status == "IDLE"

    asyncio.run(_run())


def test_adapter_input_backend_and_frame_source() -> None:
    stub = _StubSkillAdapter()
    captured_specs: list[ActionSpec] = []
    orig_send = stub.send_input

    def _capture_send(spec: ActionSpec) -> ActionResult:
        captured_specs.append(spec)
        return orig_send(spec)

    stub.send_input = _capture_send  # type: ignore[method-assign]
    backend = AdapterInputBackend(stub, frame_size_provider=lambda: (1920, 1080))
    c_res = backend.click_norm(500, 250, button="left", clicks=2)
    assert c_res["ok"] and c_res["x_px"] == 960 and c_res["y_px"] == 270
    k_res = backend.key_action("ESC", hold_ms=120)
    assert k_res["ok"] and k_res["vk_code"] == 0x1B and resolve_vk_code("F4") == ("F4", 0x73)
    d_res = backend.drag_norm(100, 200, 900, 800, duration_ms=300)
    assert d_res["ok"] and d_res["x1_px"] == 192 and d_res["x2_px"] == 1728
    s_res = backend.scroll(-120)
    assert s_res["ok"] and s_res["delta"] == -120
    m_res = backend.relative_move(15, -10)
    assert m_res["ok"] and m_res["dx"] == 15 and m_res["dy"] == -10
    assert [sp.kind for sp in captured_specs] == ["click", "key", "drag", "scroll", "relative_move"]

    afs = AdapterFrameSource(stub, max_frames=1)
    assert afs.grab() is not None
    assert afs.grab() is None

    mtx = InputMutex()
    mtx.acquire("LIVE")
    mtx.require("LIVE")
    mtx.release("LIVE")
    assert mtx.owner == "NONE"


def test_stagnation_real_post_frame_repair_cap_crash_watchdog_and_skill_router(tmp_path: Path) -> None:
    static_img = Image.new("RGB", (1280, 720), (40, 50, 60))

    class _StaticSource:
        def grab(self) -> FramePacket:
            return FramePacket(
                image=static_img,
                timestamp_ms=1_700_000_000_000,
                source_label="static",
                width=1280,
                height=720,
                som_boxes=[SomBox("B1", "Retry", 500, 300, 700, 400)],
            )

    cfg = PatchworkConfig(
        zone="demo_app",
        incident_root=tmp_path / "incidents",
        stop_sentinel_path=tmp_path / "STOP",
        max_repair_rounds_per_node=1,
        budget=CostBudgetConfig(stagnation_repeat_clicks=3, stagnation_mad_threshold=2.0),
    )
    adapter = _StubSkillAdapter()
    arb = PatchworkArbitrator(cfg=cfg, adapter=adapter, frame_source=_StaticSource())
    arb.update_frame(static_img, [SomBox("B1", "Retry", 500, 300, 700, 400)])

    ok_known, resolved = arb.skill_router.resolve_skill("runpipeline")
    assert ok_known and resolved == "RunPipeline"
    ok_unknown, reason = arb.skill_router.resolve_skill("TotallyBogusSkill")
    assert not ok_unknown and reason == "UNKNOWN_SKILL:TotallyBogusSkill"
    ok_unlisted, unlisted_name = arb.skill_router.resolve_skill("CustomAdhoc", allow_unlisted=True)
    assert ok_unlisted and unlisted_name == "CustomAdhoc"

    assert arb.switch_to_live("test_stagnation")["ok"]
    assert arb.dispatch_live_tool("click_target", {"box_id": "B1"})["ok"]
    assert arb.mode == "MODE_LIVE"
    assert arb.dispatch_live_tool("click_target", {"box_id": "B1"})["ok"]
    assert arb.mode == "MODE_LIVE"
    r3 = arb.dispatch_live_tool("click_target", {"box_id": "B1"})
    assert r3["ok"] and arb.mode == "MODE_REPAIR"

    assert arb.switch_to_live("retry")["ok"]
    r_cap = arb.enter_repair(trigger_source="test", symptom="same failure", failed_node="NodeX")
    assert r_cap["repair_round"] == 1 and not r_cap["repair_cap_reached"] and arb.mode == "MODE_REPAIR"
    assert arb.switch_to_live("retry2")["ok"]
    r_cap2 = arb.enter_repair(trigger_source="test", symptom="same failure", failed_node="NodeX")
    assert r_cap2["repair_round"] == 2 and r_cap2["repair_cap_reached"] is True and arb.mode == "MODE_HUMAN"

    arb.resume_from_human()
    adapter.state = "ERROR"
    sess_res = asyncio.run(arb.run_session(_StaticSource(), max_ticks=5, tick_interval_s=0.001))
    assert sess_res["final_mode"] == "MODE_HUMAN"
    assert "CRASH_WATCHDOG" in sess_res["stop_reason"]


def test_vdd_stage_window_rect_screens_and_crash_safe_session(tmp_path: Path) -> None:
    assert STAGE_TOPOLOGY_SPECS["single_vdd_windowed_16x9"]["recommended_app_window"] == (1600, 900)
    assert compute_stage_window_rect((0, 0, 1920, 1080), 1600, 900) == (160, 90, 1600, 900)
    assert compute_stage_window_rect((1920, 0, 3840, 1080), 2560, 1440) == (1920, 0, 1920, 1080)

    cfg_path = tmp_path / "config.json"
    orig_cfg = '{"allow_extra_with_physical": true, "target": "1920x1080@60"}\n'
    cfg_path.write_text(orig_cfg, encoding="utf-8")
    (tmp_path / "vdd.state.json").write_text('{"has_physical": true}', encoding="utf-8")

    mgr = VddStageManager(vdd_root=tmp_path, stage_mode="single_vdd_windowed_16x9")
    plan = mgr.plan_stage()
    assert plan["has_physical"] is True
    assert plan["allow_extra_with_physical"] is True
    assert mgr.screens_set(["1920x1080@60"], apply=False)["dry_run"] is True
    assert mgr.screens_clear(apply=False)["dry_run"] is True

    with pytest.raises(RuntimeError, match="boom"):
        with mgr.stage_session(apply=False):
            cfg_path.write_text('{"corrupted": true}', encoding="utf-8")
            raise RuntimeError("boom")
    assert cfg_path.read_text(encoding="utf-8") == orig_cfg


def test_sqlite_wal_snapshot_with_spaces_in_path(tmp_path: Path) -> None:
    space_dir = tmp_path / "Patchwork Space Dir"
    space_dir.mkdir(parents=True)
    db_file = space_dir / "app server.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE t (k INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO t VALUES (1, 'wal_committed_value')")
        conn.commit()
        dst_file = tmp_path / "out" / "pre_incident.db"
        assert _snapshot_sqlite_db(db_file, dst_file) is True
    finally:
        conn.close()

    verify_conn = sqlite3.connect(str(dst_file))
    try:
        row = verify_conn.execute("SELECT v FROM t WHERE k=1").fetchone()
        assert row == ("wal_committed_value",)
    finally:
        verify_conn.close()


def test_key_or_camera_drag_schema_and_budget_no_reconnect(tmp_path: Path) -> None:
    live_tools = {t["name"]: t for t in build_tool_declarations("MODE_LIVE")}
    kc_props = live_tools["key_or_camera"]["parameters"]["properties"]
    for req_key in ("x1_norm", "y1_norm", "x2_norm", "y2_norm", "duration_ms"):
        assert req_key in kc_props

    cfg = PatchworkConfig(
        incident_root=tmp_path / "incidents",
        budget=CostBudgetConfig(max_session_usd=0.0001),
    )
    cg = CostGuard(cfg=cfg.budget, daily_ledger_path=tmp_path / "spend.json")
    cg.ledger.output_audio = 1000
    driver = GeminiLiveDriver(cfg=cfg, cost_guard=cg, tool_dispatcher=lambda n, a: {"ok": True})
    driver.resumption_handle = "should_not_reconnect_on_budget"

    class _FakeConnectCtx:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def receive(self) -> Any:
            if False:
                yield None

    class _FakeClient:
        def __init__(self) -> None:
            self.connects = 0
            self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

        def _connect(self, **kwargs: Any) -> _FakeConnectCtx:
            self.connects += 1
            return _FakeConnectCtx()

    fake_client = _FakeClient()
    driver._build_client = lambda tier=None: (fake_client, "PWKEY...test", "test")  # type: ignore[method-assign]

    with pytest.raises(BudgetExceededError):
        asyncio.run(driver.stream_frame_source(SyntheticFrameSource(max_frames=2), max_frames=2))
    assert fake_client.connects == 1
    assert driver.stats.reconnects == 0
