"""v0.1.1 ActionGateway, ControlLease, WorldStateStore, and 7-scenario fault-injection tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

from PIL import Image

import patchwork_use
from patchwork_use import (
    ActionGateway,
    ActionIntent,
    AutoCoordinateResolver,
    ControlLease,
    GatewayDecision,
    GroundingCandidate,
    GroundingResult,
    LearnedAnchorCache,
    LeaseManager,
    PatchworkArbitrator,
    PatchworkConfig,
    PatchworkV2Session,
    RepairVerdict,
    SkillAdapter,
    WorldState,
    WorldStateStore,
)
from patchwork_use.core.gateway import (
    PRIORITY_EMERGENCY_STOP,
    PRIORITY_HUMAN,
    PRIORITY_LIVE,
    PRIORITY_MACRO,
)
from patchwork_use.core.input_guard import DryRunInputBackend
from patchwork_use.core.protocol import AdapterEvent, AdapterStatus, FramePacket
from patchwork_use.live.decision_engine import GeminiDecision2Engine
from patchwork_use.live.frame_pipeline import SyntheticFrameSource
from patchwork_use.live.proactive_live import GeminiLiveProactiveSession
from patchwork_use.live.video_recorder import TimeSlicePacket
from patchwork_use.macros.engine import MacroActionSpec, MacroGraph, MacroNode, MacroRunner
from patchwork_use.macros.recognizers import DirectHitRecognizer


class _MinimalSkillAdapter(SkillAdapter):
    """Minimal SkillAdapter subclass verifying invoke_autofight is no longer abstract."""

    name = "minimal_desktop"

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        return {"ok": True, "dry_run": dry_run}

    def list_skills(self) -> list[str]:
        return ["open_settings", "export_csv"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": True, "skill": skill_name, "options": options or {}}

    def stop_skill(self) -> dict[str, Any]:
        return {"ok": True}

    def poll_events(self) -> list[AdapterEvent]:
        return []

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state="IDLE",
            active_task="",
            last_node="",
            last_5_nodes=[],
            supports_background=False,
            pid=None,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        _ = lines
        return []


class _FailingInputBackend(DryRunInputBackend):
    """Input backend whose click_norm always reports ok=False."""

    def click_norm(
        self,
        x_norm: int,
        y_norm: int,
        *,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        _ = (x_norm, y_norm, button, clicks)
        return {"ok": False, "reason": "WIN32_UIPI_DENIED"}


class _FakeDecisionClient:
    """Mock Decision 2 client returning clean visual scores with configurable goal probability."""

    def __init__(self, *, goal_prob: float = 0.9) -> None:
        self.decisions = self
        self._goal_prob = goal_prob

    def create(self, *, model: str, input: Any, questions: dict[str, Any]) -> dict[str, Any]:
        _ = (model, input, questions)
        return {
            "answers": {
                "transient_error_toast": {"type": "noul", "noul": 0.02, "confidence": 0.98},
                "black_screen_freeze": {"type": "noul", "noul": 0.01, "confidence": 0.99},
                "stage_goal_progressed": {"type": "noul", "noul": self._goal_prob, "confidence": 0.92},
                "visual_integrity_score": {"type": "score", "score": 5.0, "confidence": 0.95},
            }
        }


class _FakeRoboticsClient:
    def __init__(self, x_norm: int = 420, y_norm: int = 580) -> None:
        self._x = x_norm
        self._y = y_norm

    def is_available(self) -> bool:
        return True

    def ground(self, image: Any, target_desc: str) -> GroundingResult:
        _ = (image, target_desc)
        return GroundingResult(
            ok=True,
            x_norm=self._x,
            y_norm=self._y,
            tier="robotics_er2",
            latency_ms=12.0,
            reason="ok",
        )


class _DummyProactiveLive(GeminiLiveProactiveSession):
    """No-network stand-in for PatchworkV2Session stage tests."""

    def send_directive(self, text: str) -> bool:
        _ = text
        return True

    def push_video_frame(self, jpeg_bytes: bytes) -> bool:
        _ = jpeg_bytes
        return True


class _DummyEmbeddingMemory:
    def index_clip(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        _ = (args, kwargs)
        return {"ok": True, "entry_id": 1, "segment_id": "seg_test"}


class _DummyRecorder:
    """In-memory recorder stand-in that does not require ffmpeg on PATH."""

    def __init__(self, output_dir: Path, fps: int = 5) -> None:
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.fps = fps
        self._stage_id = ""
        self._frames = 0
        self._start_ts = 0.0

    def start_segment(self, stage_id: str) -> str:
        self._stage_id = stage_id
        self._frames = 0
        self._start_ts = time.time()
        return f"seg_{stage_id}"

    def push_frame(self, img: Image.Image) -> bytes:
        _ = img
        self._frames += 1
        return b"\xff\xd8\xffmockjpeg"

    def finish_segment(
        self,
        *,
        obs_summary: dict[str, Any] | None = None,
        db_changed_tables: list[str] | None = None,
        actions_log: list[str] | None = None,
    ) -> TimeSlicePacket:
        clip_path = self.output_dir / f"{self._stage_id}.mp4"
        clip_path.write_bytes(b"0000ftypmp42mockclip")
        now = time.time()
        return TimeSlicePacket(
            segment_id=f"seg_{self._stage_id}",
            zone="default",
            stage_id=self._stage_id,
            clip_path=clip_path,
            start_ts=self._start_ts,
            end_ts=now,
            duration_s=max(0.01, now - self._start_ts),
            frame_count=max(1, self._frames),
            fps=self.fps,
            width=320,
            height=180,
            keyframe_jpeg=b"\xff\xd8\xffmockjpeg",
            encoder_used="mock",
            obs_summary=dict(obs_summary or {}),
            db_changed_tables=list(db_changed_tables or []),
            actions_log=list(actions_log or []),
        )


# ---------------------------------------------------------------------------
# 0. Version & exports sanity
# ---------------------------------------------------------------------------


def test_v011_version_and_top_level_exports() -> None:
    assert tuple(int(p) for p in patchwork_use.__version__.split(".")[:3]) >= (0, 1, 1)
    for sym in (
        ActionGateway,
        ActionIntent,
        ControlLease,
        GatewayDecision,
        GroundingCandidate,
        LeaseManager,
        WorldState,
        WorldStateStore,
    ):
        assert sym is not None


# ---------------------------------------------------------------------------
# 1. Fault-Injection Scenario 1: ActionGateway 7-gate safety enforcement
# ---------------------------------------------------------------------------


def test_gateway_blocks_cancelled_human_estop_lease_deadline_window_revision_and_dry_run() -> None:
    lm = LeaseManager()
    ws = WorldStateStore(dry_run=False)
    ws.update(active_hwnd=1001, active_window_title="MainWindow")
    gw = ActionGateway(lease_manager=lm, world_state=ws, dry_run=False)

    lease = lm.acquire("live_agent", PRIORITY_LIVE)
    assert lm.active_owner() == "live_agent"
    assert lm.is_valid(lease.lease_id, lease.epoch) == (True, "")

    executed_count = 0

    def _exec() -> dict[str, Any]:
        nonlocal executed_count
        executed_count += 1
        return {"ok": True, "clicks": executed_count}

    # Gate 1: CancelToken
    cancel_evt = gw.register_cancel_token("act_cancel")
    gw.cancel_call("act_cancel")
    assert cancel_evt.is_set()
    d_cancel = gw.dispatch(
        ActionIntent(
            action_id="act_cancel",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
        ),
        _exec,
    )
    assert d_cancel.ok is False and d_cancel.executed is False and d_cancel.blocked_reason == "CANCELLED"

    # Gate 4: Deadline exceeded
    d_dead = gw.dispatch(
        ActionIntent(
            action_id="act_dead",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
            deadline_ns=time.monotonic_ns() - 1_000_000,
        ),
        _exec,
    )
    assert d_dead.ok is False and d_dead.blocked_reason == "DEADLINE_EXCEEDED"

    # Gate 5: Stale window HWND
    d_win = gw.dispatch(
        ActionIntent(
            action_id="act_win",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
            expected_hwnd=9999,
        ),
        _exec,
    )
    assert d_win.ok is False and d_win.blocked_reason == "STALE_WINDOW"

    # Gate 6: Stale world revision
    obs_rev = ws.snapshot().revision
    ws.record_event("ui_changed", {"panel": "dialog"})
    ws.record_event("ui_changed", {"panel": "confirm"})
    d_rev = gw.dispatch(
        ActionIntent(
            action_id="act_rev",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
            observed_revision=obs_rev,
            max_revision_skew=1,
        ),
        _exec,
    )
    assert d_rev.ok is False and d_rev.blocked_reason == "STALE_WORLD_REVISION"

    # Gate 7: Intent-level dry_run prevents executor invocation
    d_dry = gw.dispatch(
        ActionIntent(
            action_id="act_dry",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
            dry_run=True,
        ),
        _exec,
    )
    assert d_dry.ok is True and d_dry.executed is False and d_dry.dry_run is True
    assert d_dry.detail.get("simulated") is True
    assert executed_count == 0

    # Valid live execution succeeds
    d_ok = gw.dispatch(
        ActionIntent(
            action_id="act_ok",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
            expected_hwnd=1001,
        ),
        _exec,
    )
    assert d_ok.ok is True and d_ok.executed is True and d_ok.dry_run is False
    assert executed_count == 1

    # Gate 2: Human takeover revokes lower-priority lease & blocks live intents
    lm.force_human_takeover("operator_intervened")
    assert lm.human_locked is True and lm.active_owner() == "human"
    d_human = gw.dispatch(
        ActionIntent(
            action_id="act_after_human",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
        ),
        _exec,
    )
    assert d_human.ok is False and d_human.blocked_reason == "HUMAN_LOCKED"

    # Resume from human -> old lease is still revoked!
    lm.resume_from_human()
    assert lm.human_locked is False
    d_revoked = gw.dispatch(
        ActionIntent(
            action_id="act_old_lease",
            source="live",
            capability="click",
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
        ),
        _exec,
    )
    assert d_revoked.ok is False and d_revoked.blocked_reason == "LEASE_REVOKED"

    # Stale epoch on fresh lease
    fresh = lm.acquire("macro", PRIORITY_MACRO)
    d_stale_ep = gw.dispatch(
        ActionIntent(
            action_id="act_stale_ep",
            source="macro",
            capability="click",
            lease_id=fresh.lease_id,
            lease_epoch=fresh.epoch - 1,
        ),
        _exec,
    )
    assert d_stale_ep.ok is False and d_stale_ep.blocked_reason == "STALE_LEASE_EPOCH"

    # Emergency stop overrides everything non-emergency
    lm.trigger_emergency_stop("watchdog_fault")
    assert lm.emergency_stopped is True and lm.active_owner() == "emergency_stop"
    d_estop = gw.dispatch(
        ActionIntent(
            action_id="act_estop",
            source="macro",
            capability="click",
            lease_id=fresh.lease_id,
            lease_epoch=fresh.epoch,
        ),
        _exec,
    )
    assert d_estop.ok is False and d_estop.blocked_reason == "EMERGENCY_STOPPED"
    assert executed_count == 1
    assert PRIORITY_EMERGENCY_STOP > PRIORITY_HUMAN > PRIORITY_MACRO > PRIORITY_LIVE


# ---------------------------------------------------------------------------
# 2. Fault-Injection Scenario 2: PatchworkV2Session dry_run=True = ZERO real input
# ---------------------------------------------------------------------------


def test_orchestrator_v2_dry_run_never_invokes_click_or_key_callbacks(tmp_path: Path) -> None:
    clicks: list[tuple[int, float, float]] = []
    keys: list[tuple[int, int]] = []

    def _click_fn(hwnd: int, nx: float, ny: float) -> dict[str, Any]:
        clicks.append((hwnd, nx, ny))
        return {"ok": True}

    def _key_fn(hwnd: int, vk: int) -> dict[str, Any]:
        keys.append((hwnd, vk))
        return {"ok": True}

    frame = Image.new("RGB", (320, 180), (40, 80, 120))
    session = PatchworkV2Session(
        workdir=tmp_path / "sess",
        recorder=_DummyRecorder(output_dir=tmp_path / "clips", fps=5),  # type: ignore[arg-type]
        proactive_live=_DummyProactiveLive(),
        decision_engine=GeminiDecision2Engine(
            usage_path=tmp_path / "usage.json",
            client_factory=lambda _tier: _FakeDecisionClient(),
        ),
        embedding_memory=_DummyEmbeddingMemory(),  # type: ignore[arg-type]
        robotics_client=_FakeRoboticsClient(),  # type: ignore[arg-type]
        click_fn=_click_fn,
        key_fn=_key_fn,
    )

    report = session.run_recorded_stage(
        stage_id="dry_stage",
        goal_prompt="Verify zero real OS inputs in dry_run",
        hwnd=777,
        duration_s=0.35,
        scripted_actions=[
            {"at_s": 0.0, "kind": "click", "nx": 500, "ny": 500},
            {"at_s": 0.05, "kind": "key", "key": "ESC"},
            {"at_s": 0.1, "kind": "robotics_click", "target": "Confirm"},
        ],
        capture_fn=lambda _hwnd: frame,
        dry_run=True,
    )

    assert len(clicks) == 0
    assert len(keys) == 0
    assert report.passed is True
    assert report.frame_count > 0


# ---------------------------------------------------------------------------
# 3. Fault-Injection Scenario 3: All actions fail -> passed=False despite clean visuals
# ---------------------------------------------------------------------------


def test_decision_engine_and_orchestrator_fail_when_all_actions_fail(tmp_path: Path) -> None:
    clip = tmp_path / "fake.mp4"
    clip.write_bytes(b"0000ftypmp42mockclip")
    pkt = TimeSlicePacket(
        segment_id="seg_fail_actions",
        zone="default",
        stage_id="stage_a",
        clip_path=clip,
        start_ts=1.0,
        end_ts=2.0,
        duration_s=1.0,
        frame_count=5,
        fps=5,
        width=320,
        height=180,
        keyframe_jpeg=b"\xff\xd8\xffmockjpeg",
        encoder_used="mock",
    )

    engine = GeminiDecision2Engine(
        usage_path=tmp_path / "usage.json",
        client_factory=lambda _tier: _FakeDecisionClient(goal_prob=0.1),
    )

    # All actions failed -> must fail even with visual_score=5.0
    rep = engine.audit_video_clip(
        pkt,
        stage_goal="Open menu",
        action_outcomes=[
            {"kind": "scripted_click", "ok": False, "reason": "HUMAN_LOCKED"},
            {"kind": "scripted_key", "ok": False, "reason": "HUMAN_LOCKED"},
        ],
    )
    assert rep.passed is False
    assert any(a["question"] == "action_execution_failed" for a in rep.anomalies)

    # require_goal_progress=True with goal_prob=0.1 -> must fail with goal_not_achieved
    rep_goal = engine.audit_video_clip(
        pkt,
        stage_goal="Open menu",
        require_goal_progress=True,
    )
    assert rep_goal.passed is False
    assert any(a["question"] == "goal_not_achieved" for a in rep_goal.anomalies)

    # End-to-end via PatchworkV2Session when human lock blocks all scripted actions
    gw = ActionGateway(dry_run=False)
    frame = Image.new("RGB", (320, 180), (20, 50, 90))
    session = PatchworkV2Session(
        workdir=tmp_path / "sess_fail",
        recorder=_DummyRecorder(output_dir=tmp_path / "clips_fail", fps=5),  # type: ignore[arg-type]
        proactive_live=_DummyProactiveLive(),
        decision_engine=GeminiDecision2Engine(
            usage_path=tmp_path / "usage2.json",
            client_factory=lambda _tier: _FakeDecisionClient(goal_prob=0.95),
        ),
        embedding_memory=_DummyEmbeddingMemory(),  # type: ignore[arg-type]
        robotics_client=_FakeRoboticsClient(),  # type: ignore[arg-type]
        click_fn=lambda _h, _x, _y: {"ok": True},
        key_fn=lambda _h, _vk: {"ok": True},
        gateway=gw,
    )
    gw.lease_manager.force_human_takeover("user_grabbed_mouse")
    stage_rep = session.run_recorded_stage(
        stage_id="blocked_stage",
        goal_prompt="Click confirm button",
        hwnd=888,
        duration_s=0.35,
        scripted_actions=[{"at_s": 0.0, "kind": "click", "nx": 500, "ny": 500}],
        capture_fn=lambda _hwnd: frame,
        dry_run=False,
    )
    assert stage_rep.passed is False
    assert any(a.get("question") == "action_execution_failed" for a in stage_rep.anomalies)


# ---------------------------------------------------------------------------
# 4. Fault-Injection Scenario 4: Live cancel_tools propagates synchronously to ActionGateway
# ---------------------------------------------------------------------------


def test_proactive_live_cancel_propagates_synchronously_to_gateway() -> None:
    gw = ActionGateway(dry_run=False)
    cancelled_seen: list[str] = []

    def _on_cancel(ids: list[str]) -> None:
        for cid in ids:
            cancelled_seen.append(cid)
            gw.cancel_call(cid)

    live = GeminiLiveProactiveSession(on_cancel_callback=_on_cancel)
    evt = threading.Event()
    live._in_flight_cancel_events["fc_42"] = evt
    gw.register_cancel_token("fc_42")

    assert live.get_cancel_event("fc_42") is evt
    assert evt.is_set() is False

    live._cancel_tools(SimpleNamespace(ids=["fc_42"]))
    assert evt.is_set() is True
    assert cancelled_seen == ["fc_42"]

    called = False

    def _exec() -> dict[str, Any]:
        nonlocal called
        called = True
        return {"ok": True}

    dec = gw.dispatch(
        ActionIntent(
            action_id="fc_42",
            source="live_tool",
            capability="click_ui",
            cancel_event=evt,
        ),
        _exec,
    )
    assert dec.ok is False and dec.blocked_reason == "CANCELLED"
    assert called is False

    # Also verify _cancel_all_tools sets all remaining cancel events
    evt2 = threading.Event()
    live._in_flight_cancel_events["fc_99"] = evt2
    asyncio.run(live._cancel_all_tools())
    assert evt2.is_set() is True
    assert "fc_99" in cancelled_seen


# ---------------------------------------------------------------------------
# 5. Fault-Injection Scenario 5: MacroRunner rejects unknown kinds & failed action dicts
# ---------------------------------------------------------------------------


def test_macro_runner_escalates_unknown_action_and_failed_backend_and_gateway_block() -> None:
    # 5a. Unknown action kind on normal node
    events_u: list[AdapterEvent] = []
    graph_unknown = MacroGraph(
        entry="step1",
        nodes={
            "step1": MacroNode(
                name="step1",
                recognizer=DirectHitRecognizer(),
                action=MacroActionSpec(kind="teleport_magic"),
            )
        },
    )
    runner_u = MacroRunner(
        SyntheticFrameSource(max_frames=3),
        DryRunInputBackend(),
        event_sink=events_u,
        poll_interval_ms=0,
    )
    res_u = runner_u.run(graph_unknown, task_name="bad_macro")
    assert res_u.ok is False
    assert res_u.escalated is True
    assert res_u.failed_node == "step1"
    assert res_u.reason == "UNKNOWN_ACTION_KIND:teleport_magic"
    assert any(ev.kind == "on_error" for ev in events_u)

    # 5b. Failing backend on normal node
    events_f: list[AdapterEvent] = []
    graph_click = MacroGraph(
        entry="click_node",
        nodes={
            "click_node": MacroNode(
                name="click_node",
                recognizer=DirectHitRecognizer(),
                action=MacroActionSpec(kind="click"),
            )
        },
    )
    runner_f = MacroRunner(
        SyntheticFrameSource(max_frames=3),
        _FailingInputBackend(),
        event_sink=events_f,
        poll_interval_ms=0,
    )
    res_f = runner_f.run(graph_click, task_name="fail_click")
    assert res_f.ok is False
    assert res_f.escalated is True
    assert res_f.reason == "WIN32_UIPI_DENIED"
    assert any(ev.kind == "on_error" for ev in events_f)

    # 5c. Failing backend on interrupt node
    events_i: list[AdapterEvent] = []
    graph_intr = MacroGraph(
        entry="main",
        interrupt=["popup_dismiss"],
        nodes={
            "main": MacroNode(name="main", recognizer=DirectHitRecognizer(), action=MacroActionSpec(kind="noop")),
            "popup_dismiss": MacroNode(
                name="popup_dismiss",
                recognizer=DirectHitRecognizer(),
                action=MacroActionSpec(kind="click"),
            ),
        },
    )
    runner_i = MacroRunner(
        SyntheticFrameSource(max_frames=3),
        _FailingInputBackend(),
        event_sink=events_i,
        poll_interval_ms=0,
    )
    res_i = runner_i.run(graph_intr, task_name="fail_interrupt")
    assert res_i.ok is False
    assert res_i.escalated is True
    assert res_i.failed_node == "popup_dismiss"
    assert res_i.reason == "WIN32_UIPI_DENIED"
    assert any(ev.kind == "on_error" and ev.node_name == "popup_dismiss" for ev in events_i)

    # 5d. MacroRunner wired to ActionGateway blocked by human lock
    gw = ActionGateway(dry_run=False)
    gw.lease_manager.force_human_takeover("human_override")
    runner_gw = MacroRunner(
        SyntheticFrameSource(max_frames=3),
        DryRunInputBackend(),
        poll_interval_ms=0,
        gateway=gw,
    )
    res_gw = runner_gw.run(graph_click, task_name="blocked_macro")
    assert res_gw.ok is False
    assert res_gw.escalated is True
    assert res_gw.reason == "HUMAN_LOCKED"


# ---------------------------------------------------------------------------
# 6. Fault-Injection Scenario 6: Arbitrator repair verdict fencing + gateway human lock
# ---------------------------------------------------------------------------


def test_arbitrator_repair_verdict_fencing_and_gateway_human_lock(tmp_path: Path) -> None:
    cfg = PatchworkConfig(incident_root=tmp_path / "incidents")
    adapter = _MinimalSkillAdapter()
    gw = ActionGateway(dry_run=False)
    arb = PatchworkArbitrator(cfg=cfg, adapter=adapter, gateway=gw)

    # Not in MODE_REPAIR -> reject verdict
    wrong_mode = arb.apply_repair_verdict(
        RepairVerdict(incident_id="inc_fake", decision="REPAIRED_RETEST", note="stale")
    )
    assert wrong_mode["ok"] is False
    assert str(wrong_mode["reason"]).startswith("NOT_IN_MODE_REPAIR:")

    # Enter MODE_REPAIR -> mismatched incident_id rejected
    rep = arb.enter_repair(trigger_source="test", symptom="dialog_stuck")
    real_id = str(rep["incident_id"])
    assert arb.mode == "MODE_REPAIR"

    mismatch = arb.apply_repair_verdict(
        RepairVerdict(incident_id="inc_wrong_id", decision="REPAIRED_RETEST", note="wrong")
    )
    assert mismatch["ok"] is False
    assert "INCIDENT_ID_MISMATCH" in str(mismatch["reason"])
    assert arb.mode == "MODE_REPAIR"

    # Matching incident_id succeeds
    ok_res = arb.apply_repair_verdict(
        RepairVerdict(incident_id=real_id, decision="REPAIRED_RETEST", note="fixed")
    )
    assert ok_res["ok"] is True
    assert arb.mode == "MODE_LIVE"

    # Human kill switch syncs with ActionGateway.lease_manager
    arb.trigger_human_kill_switch("manual_stop")
    assert gw.lease_manager.human_locked is True
    arb.resume_from_human()
    assert gw.lease_manager.human_locked is False


# ---------------------------------------------------------------------------
# 7. Fault-Injection Scenario 7: Deferred anchor promotion & non-abstract autofight
# ---------------------------------------------------------------------------


def test_deferred_anchor_promotion_and_adapter_capabilities(tmp_path: Path) -> None:
    frame = Image.new("RGB", (640, 360), (30, 50, 70))
    cache = LearnedAnchorCache(tmp_path / "anchors")
    resolver = AutoCoordinateResolver(
        anchor_cache=cache,
        robotics_client=_FakeRoboticsClient(x_norm=500, y_norm=500),  # type: ignore[arg-type]
    )

    # Default auto_promote_anchor is False -> VLM hit does NOT poison anchor_cache
    res = resolver.resolve(image=frame, target_desc="Save Button")
    assert res.ok is True and res.tier == "robotics_er2"
    assert cache.get("Save Button") is None
    assert isinstance(resolver.last_candidate, GroundingCandidate)
    assert (resolver.last_candidate.x_norm, resolver.last_candidate.y_norm) == (500, 500)

    # Unverified confirmation must NOT write to anchor_cache
    assert resolver.confirm_and_promote(verified=False) is None
    assert cache.get("Save Button") is None

    # Verified confirmation promotes to anchor_cache
    promoted = resolver.confirm_and_promote(verified=True, uia_name="BtnSave", ocr_text="Save")
    assert promoted is not None
    assert cache.get("Save Button") is not None

    # Minimal SkillAdapter without invoke_autofight works cleanly
    adapter = _MinimalSkillAdapter()
    af = adapter.invoke_autofight()
    assert af["ok"] is False
    assert af["reason"] == "CAPABILITY_NOT_SUPPORTED:autofight:minimal_desktop"
    assert adapter.capabilities() == ["open_settings", "export_csv"]
    assert adapter.supports("open_settings") is True
    assert adapter.supports("OPEN_SETTINGS") is True
    assert adapter.supports("autofight") is False
