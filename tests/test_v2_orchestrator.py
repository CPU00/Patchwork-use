"""Deterministic offline unit tests for Patchwork-Use v2 Orchestrator."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import time
from typing import Any

from PIL import Image
import pytest

from patchwork_use import live as live_pkg
from patchwork_use.core.grounding import GroundingResult, RoboticsER2Client, RoboticsER2Config
from patchwork_use.live.decision_engine import GeminiDecision2Engine
from patchwork_use.live.embedding_memory import GeminiEmbedding2Memory
from patchwork_use.live.orchestrator_v2 import (
    AutoloopV2Session,
    PatchworkV2Session,
    StageV2Report,
)
from patchwork_use.live.proactive_live import ProactiveEvent
from patchwork_use.live.video_recorder import SegmentedVideoRecorder, find_ffmpeg_binary


class _FakePersistentLiveSession:
    """In-memory mock of ``GeminiLiveProactiveSession`` tracking multi-stage persistence."""

    def __init__(self) -> None:
        self.start_calls: int = 0
        self.stop_calls: int = 0
        self.connected: bool = False
        self.system_instruction: str = ""
        self.tool_handlers: dict[str, Any] = {}
        self.directives: list[str] = []
        self.frames: list[bytes] = []
        self._events: list[ProactiveEvent] = []

    def start(
        self,
        *,
        system_instruction: str = "",
        tool_handlers: dict[str, Any] | None = None,
        connect_timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        self.start_calls += 1
        self.connected = True
        self.system_instruction = system_instruction
        self.tool_handlers = dict(tool_handlers or {})
        return {"ok": True, "connected": True, "tier_used": "free"}

    def send_directive(self, text: str) -> bool:
        if not self.connected:
            return False
        self.directives.append(text)
        self._events.append(
            ProactiveEvent(ts=time.time(), kind="transcript", payload={"text": f"ack:{text[:32]}"})
        )
        return True

    def push_video_frame(self, jpeg_bytes: bytes) -> bool:
        if not self.connected:
            return False
        self.frames.append(jpeg_bytes)
        return True

    def drain_events(self) -> list[ProactiveEvent]:
        out = list(self._events)
        self._events.clear()
        return out

    def get_stats(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "tier_used": "free",
            "frames_sent": len(self.frames),
            "directives_sent": len(self.directives),
            "start_calls": self.start_calls,
            "reconnects": 0,
        }

    def stop(self, timeout_s: float = 8.0) -> dict[str, Any]:
        self.stop_calls += 1
        self.connected = False
        return {"ok": True, **self.get_stats()}


class _FakeDecisionClient:
    """Mock ``genai.Client`` exposing ``.decisions.create(...)``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.decisions = self

    def create(self, *, model: str, input: list[dict[str, Any]], questions: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        self.calls.append({"model": model, "input": input, "questions": list(questions.keys())})
        if "screen_state" in questions:
            return {
                "answers": {
                    "screen_state": {"type": "choice", "choice": "3d_world", "confidence": 0.97},
                    "in_3d_world": {"type": "noul", "noul": 0.95},
                    "is_loading": {"type": "noul", "noul": 0.02},
                    "has_error_popup": {"type": "noul", "noul": 0.01},
                    "has_red_dot": {"type": "noul", "noul": 0.1},
                    "in_combat": {"type": "noul", "noul": 0.0},
                    "is_dialogue": {"type": "noul", "noul": 0.0},
                    "visual_quality": {"type": "score", "score": 5.0},
                }
            }
        return {
            "answers": {
                "transient_error_toast": {"type": "noul", "noul": 0.02},
                "void_fall_or_oob": {"type": "noul", "noul": 0.01},
                "black_screen_freeze": {"type": "noul", "noul": 0.01},
                "loading_stuck": {"type": "noul", "noul": 0.01},
                "missing_texture_or_art": {"type": "noul", "noul": 0.02},
                "ui_unresponsive_or_stuck": {"type": "noul", "noul": 0.03},
                "red_dot_unresolved": {"type": "noul", "noul": 0.05},
                "server_desync_or_rubberband": {"type": "noul", "noul": 0.01},
                "render_artifact_or_flicker": {"type": "noul", "noul": 0.01},
                "stage_goal_progressed": {"type": "noul", "noul": 0.96},
                "screen_primary_category": {"type": "choice", "choice": "3d_exploration"},
                "visual_integrity_score": {"type": "score", "score": 4.8},
            }
        }


class _FakeEmbedClient:
    """Mock ``genai.Client`` exposing ``.models.embed_content(...)``."""

    def __init__(self, dim: int = 768) -> None:
        self.dim = dim
        self.calls: int = 0
        self.models = self

    def embed_content(self, *, model: str, contents: list[Any], config: Any) -> dict[str, Any]:
        self.calls += 1
        vec = [0.0] * self.dim
        vec[self.calls % self.dim] = 1.0
        return {"embeddings": [{"values": vec}]}


class _FakeRoboticsClient(RoboticsER2Client):
    """Offline mock of ``RoboticsER2Client``."""

    def __init__(self) -> None:
        super().__init__(RoboticsER2Config(tier="free", fallback_to_paid=True))
        self.calls: list[str] = []

    def is_available(self) -> bool:
        return True

    def ground(self, image: Image.Image | Path | bytes, target_desc: str) -> GroundingResult:
        self.calls.append(target_desc)
        return GroundingResult(
            ok=True,
            x_norm=420,
            y_norm=615,
            tier="robotics_er2",
            not_found=False,
            latency_ms=12.5,
            raw_output='[{"point": [615, 420], "label": "mock"}]',
            reason="ok",
        )


def _create_sample_truth_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE ledger (currency_id TEXT PRIMARY KEY, amount INTEGER);
            INSERT INTO ledger VALUES ('credits', 50000), ('tokens', 1600);
            CREATE TABLE records (record_id TEXT PRIMARY KEY, level INTEGER);
            INSERT INTO records VALUES ('rec_001', 40);
            CREATE TABLE docs (entry_id TEXT PRIMARY KEY, unlocked INTEGER);
            INSERT INTO docs VALUES ('doc_001', 1);
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_live_package_exports_v2_symbols() -> None:
    assert AutoloopV2Session is PatchworkV2Session
    for sym in (
        "PatchworkV2Session",
        "AutoloopV2Session",
        "StageV2Report",
        "SegmentedVideoRecorder",
        "TimeSlicePacket",
        "GeminiDecision2Engine",
        "VideoAuditReport",
        "GeminiEmbedding2Memory",
        "GeminiLiveProactiveSession",
        "ProactiveEvent",
    ):
        assert hasattr(live_pkg, sym), f"Missing export {sym} in live/__init__.py"
        assert sym in live_pkg.__all__


def test_orchestrator_v2_tool_handlers_and_truth_db(tmp_path: Path) -> None:
    db_path = tmp_path / "app_state.db"
    _create_sample_truth_db(db_path)

    clicks: list[tuple[int, float, float]] = []
    keys: list[tuple[int, int]] = []
    ok_skills: list[tuple[str, float]] = []

    fake_live = _FakePersistentLiveSession()
    fake_robotics = _FakeRoboticsClient()
    fake_dec = _FakeDecisionClient()
    fake_emb = _FakeEmbedClient()

    session = PatchworkV2Session(
        workdir=tmp_path,
        db_path=db_path,
        truth_db_topics={
            "ledger": "SELECT * FROM ledger LIMIT 50",
            "records": "SELECT * FROM records LIMIT 50",
            "docs": "SELECT * FROM docs LIMIT 50",
        },
        proactive_live=fake_live,  # type: ignore[arg-type]
        decision_engine=GeminiDecision2Engine(
            usage_path=tmp_path / "usage.json",
            client_factory=lambda _tier: fake_dec,
        ),
        embedding_memory=GeminiEmbedding2Memory(
            db_path=tmp_path / "vector_memory.db",
            usage_path=tmp_path / "usage.json",
            client_factory=lambda _tier: fake_emb,
        ),
        robotics_client=fake_robotics,
        ok_skill_handler=lambda name, t: (ok_skills.append((name, t)) or {"ok": True, "skill": name}),
        click_fn=lambda hwnd, nx, ny: (clicks.append((hwnd, nx, ny)) or {"ok": True}),
        key_fn=lambda hwnd, vk: (keys.append((hwnd, vk)) or {"ok": True}),
    )

    start_res = session.start_session("Test instruction")
    assert start_res["ok"] is True
    assert fake_live.start_calls == 1
    assert set(fake_live.tool_handlers.keys()) == {
        "click_ui",
        "press_key",
        "query_truth_db",
        "flag_anomaly",
        "report_stage_complete",
        "invoke_ok_skill",
    }

    session._active_hwnd = 12345
    session._latest_jpeg = b"\xff\xd8\xff\xe0MOCK_JPEG"

    click_res = fake_live.tool_handlers["click_ui"](target_desc="Settings tab", reason="verify panel")
    assert click_res["ok"] is True
    assert clicks == [(12345, 420.0, 615.0)]
    assert fake_robotics.calls == ["Settings tab"]

    key_res = fake_live.tool_handlers["press_key"](key_name="M", reason="open map")
    assert key_res["ok"] is True
    assert keys == [(12345, 0x4D)]

    ledger_res = fake_live.tool_handlers["query_truth_db"](topic="ledger")
    assert ledger_res["ok"] is True
    assert ledger_res["total_count"] == 2

    overview_res = fake_live.tool_handlers["query_truth_db"](topic="overview")
    assert overview_res["ok"] is True
    assert overview_res["known_table_counts"]["records"] == 1
    assert overview_res["known_table_counts"]["docs"] == 1

    anom_res = fake_live.tool_handlers["flag_anomaly"](
        severity="HIGH", category="ui_freeze", summary="Mock freeze"
    )
    assert anom_res["ok"] is True
    assert anom_res["anomaly_count"] == 1

    skill_res = fake_live.tool_handlers["invoke_ok_skill"](skill_name="BatchSync", timeout_s=12.0)
    assert skill_res["ok"] is True
    assert ok_skills == [("BatchSync", 12.0)]

    done_res = fake_live.tool_handlers["report_stage_complete"](verdict="PASS", summary="All good")
    assert done_res["ok"] is True
    assert session._stage_done_event.is_set()

    stop_res = session.stop_session()
    assert stop_res["ok"] is True
    assert fake_live.stop_calls == 1


@pytest.mark.skipif(find_ffmpeg_binary() is None, reason="ffmpeg binary not found")
def test_orchestrator_v2_multi_stage_recording_end_to_end(tmp_path: Path) -> None:
    db_path = tmp_path / "app_state.db"
    _create_sample_truth_db(db_path)

    clicks: list[tuple[int, float, float]] = []
    keys: list[tuple[int, int]] = []

    fake_live = _FakePersistentLiveSession()
    fake_dec = _FakeDecisionClient()
    fake_emb = _FakeEmbedClient(dim=768)
    fake_robotics = _FakeRoboticsClient()

    recorder = SegmentedVideoRecorder(
        output_dir=tmp_path / "clips",
        zone="demo_app",
        width=320,
        height=180,
        fps=5,
        prefer_amf=False,
    )

    session = PatchworkV2Session(
        workdir=tmp_path,
        zone="demo_app",
        db_path=db_path,
        recorder=recorder,
        proactive_live=fake_live,  # type: ignore[arg-type]
        decision_engine=GeminiDecision2Engine(
            usage_path=tmp_path / "api_usage_v2.json",
            client_factory=lambda _tier: fake_dec,
        ),
        embedding_memory=GeminiEmbedding2Memory(
            db_path=tmp_path / "vector_memory.db",
            usage_path=tmp_path / "api_usage_v2.json",
            client_factory=lambda _tier: fake_emb,
        ),
        robotics_client=fake_robotics,
        click_fn=lambda hwnd, nx, ny: (clicks.append((hwnd, nx, ny)) or {"ok": True}),
        key_fn=lambda hwnd, vk: (keys.append((hwnd, vk)) or {"ok": True}),
    )

    frame_counter = {"n": 0}

    def _capture_synth(_hwnd: int) -> Image.Image:
        frame_counter["n"] += 1
        c = (frame_counter["n"] * 37) % 255
        return Image.new("RGB", (320, 180), color=(c, 120, 200))

    session.start_session()
    try:
        rep1 = session.run_recorded_stage(
            stage_id="S1_nav",
            goal_prompt="Open navigation panel and verify anchors",
            hwnd=999,
            duration_s=0.45,
            scripted_actions=[
                {"at_s": 0.05, "kind": "key", "key": "M"},
                {"at_s": 0.15, "kind": "decision_check", "context": "nav view"},
                {"at_s": 0.25, "kind": "robotics_click", "target": "Primary button"},
            ],
            capture_fn=_capture_synth,
            dry_run=False,
        )
        rep2 = session.run_recorded_stage(
            stage_id="S2_settings",
            goal_prompt="Open settings and dismiss",
            hwnd=999,
            duration_s=0.45,
            scripted_actions=[
                {"at_s": 0.05, "kind": "key", "key": "C"},
                {"at_s": 0.20, "kind": "key", "key": "ESC"},
            ],
            capture_fn=_capture_synth,
            dry_run=False,
        )
    finally:
        session.stop_session()

    assert fake_live.start_calls == 1
    assert fake_live.stop_calls == 1
    assert len(fake_live.directives) == 2
    assert len(fake_live.frames) >= 4

    for rep in (rep1, rep2):
        assert isinstance(rep, StageV2Report)
        d = rep.to_dict()
        assert d["passed"] is True
        assert d["frame_count"] >= 2
        assert d["clip_bytes"] > 0
        assert Path(d["clip_path"]).is_file()
        assert d["decision_audit"]["passed"] is True
        assert d["embedding_index"]["entry_id"] > 0
        assert len(d["live_events"]) >= 1

    assert len(rep1.decision_checks) == 1
    assert rep1.decision_checks[0]["screen_state"] == "3d_world"
    assert len(rep1.robotics_clicks) == 1
    assert rep1.robotics_clicks[0]["clicked"] is True
    assert clicks == [(999, 420.0, 615.0)]
    assert keys == [(999, 0x4D), (999, 0x43), (999, 0x1B)]

    assert rep2.embedding_index["prev_similarity"] is not None
    assert fake_emb.calls == 2
    assert len(fake_dec.calls) == 3
