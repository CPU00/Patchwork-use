"""Unit and integration tests for Patchwork-Use v2:
- ``live/video_recorder.py`` (SegmentedVideoRecorder + TimeSlicePacket)
- ``live/decision_engine.py`` (GeminiDecision2Engine + VideoAuditReport + record_v2_api_usage)
- ``live/embedding_memory.py`` (GeminiEmbedding2Memory + SimilarMatch)
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import threading
from typing import Any

from PIL import Image
import pytest

from patchwork_use.live.decision_engine import (
    GeminiDecision2Engine,
    VideoAuditReport,
    normalize_proxy_env,
    record_v2_api_usage,
)
from patchwork_use.live.embedding_memory import (
    GeminiEmbedding2Memory,
    cosine_similarity,
)
from patchwork_use.live.video_recorder import (
    SegmentedVideoRecorder,
    TimeSlicePacket,
    find_ffmpeg_binary,
)


def _make_jpeg(color: tuple[int, int, int] = (40, 120, 200), size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_find_ffmpeg_binary_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffmpeg = tmp_path / "ffmpeg_custom.exe"
    fake_ffmpeg.write_bytes(b"stub")
    monkeypatch.setenv("FFMPEG_PATH", str(fake_ffmpeg))
    assert find_ffmpeg_binary() == fake_ffmpeg


def test_time_slice_packet_to_meta_dict(tmp_path: Path) -> None:
    clip = tmp_path / "seg_test.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    jpeg = _make_jpeg()
    pkt = TimeSlicePacket(
        segment_id="demo_stage1_12345",
        zone="demo_app",
        stage_id="stage1",
        clip_path=clip,
        start_ts=100.0,
        end_ts=102.5,
        duration_s=2.5,
        frame_count=12,
        fps=5.0,
        width=640,
        height=360,
        keyframe_jpeg=jpeg,
        encoder_used="libx264",
        obs_summary={"errors": 0},
        db_changed_tables=["items"],
        actions_log=["click(500,500)"],
    )
    meta = pkt.to_meta_dict()
    assert "keyframe_jpeg" not in meta
    assert meta["clip_bytes"] == clip.stat().st_size
    assert meta["keyframe_bytes"] == len(jpeg)
    assert meta["encoder_used"] == "libx264"
    encoded = json.dumps(meta)
    assert "demo_stage1_12345" in encoded


def test_segmented_video_recorder_real_synthetic_mp4(tmp_path: Path) -> None:
    ffmpeg = find_ffmpeg_binary()
    if ffmpeg is None:
        pytest.skip("ffmpeg binary not installed on this machine")

    rec = SegmentedVideoRecorder(
        output_dir=tmp_path / "clips",
        zone="demo_app",
        width=320,
        height=180,
        fps=5,
        prefer_amf=True,
        ffmpeg_path=ffmpeg,
    )
    seg_id = rec.start_segment("stage_synth_1s")
    assert seg_id.startswith("demo_app_stage_synth_1s_")

    colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (0, 255, 255)]
    last_jpeg = b""
    for c in colors:
        img = Image.new("RGB", (640, 360), color=c)
        last_jpeg = rec.push_frame(img)
        assert last_jpeg[:2] == b"\xff\xd8"

    packet = rec.finish_segment(
        obs_summary={"fps": 60},
        db_changed_tables=["records"],
        actions_log=["scroll_down"],
    )
    assert packet.segment_id == seg_id
    assert packet.frame_count == 5
    assert packet.clip_path.is_file()
    clip_data = packet.clip_path.read_bytes()
    assert len(clip_data) > 512
    assert b"ftyp" in clip_data[:64]
    assert b"moov" in clip_data
    assert packet.keyframe_jpeg == last_jpeg
    assert packet.encoder_used in ("h264_amf", "libx264")


def test_segmented_video_recorder_record_window_for(tmp_path: Path) -> None:
    ffmpeg = find_ffmpeg_binary()
    if ffmpeg is None:
        pytest.skip("ffmpeg binary not installed on this machine")

    rec = SegmentedVideoRecorder(
        output_dir=tmp_path / "window_clips",
        zone="demo_app",
        width=320,
        height=180,
        fps=5,
        prefer_amf=False,
        ffmpeg_path=ffmpeg,
    )
    captured_jpegs: list[bytes] = []
    stop_evt = threading.Event()
    counter = {"n": 0}

    def fake_capture(_hwnd: int) -> Image.Image:
        counter["n"] += 1
        if counter["n"] >= 3:
            stop_evt.set()
        return Image.new("RGB", (320, 180), color=(counter["n"] * 40 % 255, 80, 120))

    packet = rec.record_window_for(
        hwnd=12345,
        duration_s=2.0,
        stage_id="window_loop",
        capture_fn=fake_capture,
        on_frame=lambda jpg, _ts: captured_jpegs.append(jpg),
        stop_event=stop_evt,
    )
    assert packet.frame_count >= 3
    assert len(captured_jpegs) == packet.frame_count
    assert packet.clip_path.is_file()
    assert packet.clip_path.stat().st_size > 256


@dataclass
class _FakeNoulAnswer:
    type: str = "noul"
    noul: float = 0.05
    confidence: float = 0.95


@dataclass
class _FakeChoiceAnswer:
    type: str = "choice"
    choice: str = "3d_world"
    confidence: float = 0.92
    probabilities: dict[str, float] | None = None


@dataclass
class _FakeScoreAnswer:
    type: str = "score"
    score: float = 4.5
    confidence: float = 0.88
    probabilities: dict[str, float] | None = None


@dataclass
class _FakeDecisionResponse:
    answers: dict[str, Any]


class _FakeDecisionsAPI:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def create(self, *, model: str, input: list[dict[str, Any]], questions: dict[str, Any]) -> Any:
        self.calls.append({"model": model, "input": input, "questions": questions})
        return self._handler(model, input, questions)


class _FakeGenAIClient:
    def __init__(self, *, decisions_handler: Any = None, embed_handler: Any = None) -> None:
        self.decisions = _FakeDecisionsAPI(decisions_handler)
        self.models = _FakeModelsAPI(embed_handler)


class _FakeModelsAPI:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def embed_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        return self._handler(model, contents, config)


def test_normalize_proxy_env_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "1")
    monkeypatch.setenv("HTTP_PROXY", "")
    monkeypatch.setenv("ALL_PROXY", "socks5://bad:1080")
    monkeypatch.delenv("NO_PROXY", raising=False)
    res = normalize_proxy_env("http://127.0.0.1:18888")
    assert res["HTTPS_PROXY"] == "http://127.0.0.1:18888"
    assert res["HTTP_PROXY"] == "http://127.0.0.1:18888"
    assert res["ALL_PROXY"] == ""
    assert res["NO_PROXY"] == "127.0.0.1,localhost"
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:18888"

    monkeypatch.setenv("NO_PROXY", "10.0.0.0/8,corp.internal")
    res_corp = normalize_proxy_env("http://127.0.0.1:18888")
    assert res_corp["NO_PROXY"] == "10.0.0.0/8,corp.internal,127.0.0.1,localhost"


def test_record_v2_api_usage_accumulates(tmp_path: Path) -> None:
    usage_file = tmp_path / "api_usage_v2.json"
    record_v2_api_usage(usage_file, model="gemini-decision-2", tier_used="free", ok=True, latency_ms=123.4)
    record_v2_api_usage(
        usage_file,
        model="gemini-embedding-2",
        tier_used="paid",
        fallback_reason="429 RESOURCE_EXHAUSTED",
        ok=True,
        latency_ms=456.7,
    )
    data = json.loads(usage_file.read_text(encoding="utf-8"))
    assert data["total_calls"] == 2
    assert data["ok_calls"] == 2
    assert data["by_tier"] == {"free": 1, "paid": 1}
    assert data["by_model"]["gemini-decision-2"] == 1
    assert data["by_model"]["gemini-embedding-2"] == 1
    assert len(data["events"]) == 2


def test_decision_engine_classify_frame_free_and_persistent_client(tmp_path: Path) -> None:
    created_tiers: list[str] = []

    def fake_handler(_model: str, _inp: Any, _qs: Any) -> _FakeDecisionResponse:
        return _FakeDecisionResponse(
            answers={
                "screen_state": _FakeChoiceAnswer(choice="3d_world", confidence=0.96),
                "in_3d_world": _FakeNoulAnswer(noul=0.97, confidence=0.97),
                "is_loading": _FakeNoulAnswer(noul=0.02, confidence=0.98),
                "has_error_popup": _FakeNoulAnswer(noul=0.01, confidence=0.99),
                "has_red_dot": _FakeNoulAnswer(noul=0.65, confidence=0.65),
                "in_combat": _FakeNoulAnswer(noul=0.10, confidence=0.90),
                "is_dialogue": _FakeNoulAnswer(noul=0.03, confidence=0.97),
                "visual_quality": _FakeScoreAnswer(score=5.0, confidence=0.91),
            }
        )

    def factory(tier: str) -> _FakeGenAIClient:
        created_tiers.append(tier)
        return _FakeGenAIClient(decisions_handler=fake_handler)

    engine = GeminiDecision2Engine(
        usage_path=tmp_path / "usage.json",
        client_factory=factory,
    )
    jpeg = _make_jpeg()
    r1 = engine.classify_frame(jpeg, context="main_view")
    r2 = engine.classify_frame(jpeg, context="main_view_2")

    assert r1["ok"] is True
    assert r1["tier_used"] == "free"
    assert r1["screen_state"] == "3d_world"
    assert r1["visual_quality"] == 5.0
    assert r1["flags"]["in_3d_world"] == pytest.approx(0.97)
    assert r2["ok"] is True
    assert created_tiers == ["free"]


def test_decision_engine_free_to_paid_fallback_and_video_audit(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x11" * 128)
    packet = TimeSlicePacket(
        segment_id="demo_s2_001",
        zone="demo_app",
        stage_id="stage_action",
        clip_path=clip,
        start_ts=1.0,
        end_ts=6.0,
        duration_s=5.0,
        frame_count=25,
        fps=5.0,
        width=1280,
        height=720,
        keyframe_jpeg=_make_jpeg(),
        encoder_used="libx264",
        obs_summary={"errors": 1},
        db_changed_tables=["audit_log"],
        actions_log=["key_q", "click"],
    )

    def free_fail(_model: str, _inp: Any, _qs: Any) -> Any:
        raise RuntimeError("429 RESOURCE_EXHAUSTED: free tier TPM limit")

    def paid_ok(_model: str, inp: list[dict[str, Any]], qs: dict[str, Any]) -> _FakeDecisionResponse:
        assert inp[0]["type"] == "video"
        assert inp[0]["mime_type"] == "video/mp4"
        assert len(qs) >= 12
        return _FakeDecisionResponse(
            answers={
                "transient_error_toast": _FakeNoulAnswer(noul=0.82, confidence=0.82),
                "void_fall_or_oob": _FakeNoulAnswer(noul=0.04, confidence=0.96),
                "black_screen_freeze": _FakeNoulAnswer(noul=0.05, confidence=0.95),
                "loading_stuck": _FakeNoulAnswer(noul=0.03, confidence=0.97),
                "missing_texture_or_art": _FakeNoulAnswer(noul=0.02, confidence=0.98),
                "ui_unresponsive_or_stuck": _FakeNoulAnswer(noul=0.08, confidence=0.92),
                "red_dot_unresolved": _FakeNoulAnswer(noul=0.10, confidence=0.90),
                "server_desync_or_rubberband": _FakeNoulAnswer(noul=0.61, confidence=0.61),
                "render_artifact_or_flicker": _FakeNoulAnswer(noul=0.04, confidence=0.96),
                "stage_goal_progressed": _FakeNoulAnswer(noul=0.40, confidence=0.60),
                "screen_primary_category": _FakeChoiceAnswer(choice="combat", confidence=0.90),
                "visual_integrity_score": _FakeScoreAnswer(score=2.5, confidence=0.85),
            }
        )

    def factory(tier: str) -> _FakeGenAIClient:
        return _FakeGenAIClient(decisions_handler=free_fail if tier == "free" else paid_ok)

    usage_path = tmp_path / "usage_fallback.json"
    engine = GeminiDecision2Engine(usage_path=usage_path, client_factory=factory)
    report = engine.audit_video_clip(packet, stage_goal="complete action flow", anomaly_threshold=0.55)

    assert isinstance(report, VideoAuditReport)
    assert report.tier_used == "paid"
    assert "429 RESOURCE_EXHAUSTED" in report.fallback_reason
    assert report.passed is False
    assert report.visual_score == pytest.approx(2.5)
    anomaly_names = [a["question"] for a in report.anomalies]
    assert anomaly_names == ["server_desync_or_rubberband", "transient_error_toast"]
    usage = json.loads(usage_path.read_text(encoding="utf-8"))
    assert usage["by_tier"]["paid"] == 1
    assert "429 RESOURCE_EXHAUSTED" in usage["events"][0]["fallback_reason"]


def test_embedding_memory_stuck_detection_and_known_bug_retrieval(tmp_path: Path) -> None:
    db_path = tmp_path / "vector_memory.db"
    mem = GeminiEmbedding2Memory(db_path=db_path, usage_path=tmp_path / "usage.json")

    bug_id = mem.seed_known_bug(
        zone="demo_app",
        stage_id="stage_inbox",
        fixed_bug_id="APP-BUG-042",
        summary="Inbox claim button triggers transient error toast 10042",
        jpeg_bytes=_make_jpeg((180, 30, 30)),
        dry_run=True,
    )
    assert bug_id >= 1

    clip1 = tmp_path / "clip1.mp4"
    clip1.write_bytes(b"IDENTICAL_VIDEO_BYTES_FOR_STUCK_TEST")
    pkt1 = TimeSlicePacket(
        segment_id="demo_inbox_001",
        zone="demo_app",
        stage_id="stage_inbox",
        clip_path=clip1,
        start_ts=10.0,
        end_ts=15.0,
        duration_s=5.0,
        frame_count=25,
        fps=5.0,
        width=1280,
        height=720,
        keyframe_jpeg=_make_jpeg(),
        encoder_used="libx264",
    )

    res1 = mem.index_clip(pkt1, summary="inbox screen idle", dry_run=True)
    assert res1["stuck_detected"] is False
    assert res1["prev_similarity"] is None
    assert len(res1["similar_anomalies"]) == 1
    assert res1["similar_anomalies"][0]["fixed_bug_id"] == "APP-BUG-042"

    pkt2 = TimeSlicePacket(
        segment_id="demo_inbox_002",
        zone="demo_app",
        stage_id="stage_inbox",
        clip_path=clip1,
        start_ts=15.0,
        end_ts=20.0,
        duration_s=5.0,
        frame_count=25,
        fps=5.0,
        width=1280,
        height=720,
        keyframe_jpeg=_make_jpeg(),
        encoder_used="libx264",
    )
    res2 = mem.index_clip(pkt2, summary="inbox screen idle", stuck_threshold=0.96, dry_run=True)
    assert res2["stuck_detected"] is True
    assert res2["prev_similarity"] == pytest.approx(1.0, abs=1e-3)

    clip3 = tmp_path / "clip3.mp4"
    clip3.write_bytes(b"COMPLETELY_DIFFERENT_CLIP_BYTES_999999")
    pkt3 = TimeSlicePacket(
        segment_id="demo_action_003",
        zone="demo_app",
        stage_id="stage_action",
        clip_path=clip3,
        start_ts=20.0,
        end_ts=25.0,
        duration_s=5.0,
        frame_count=25,
        fps=5.0,
        width=1280,
        height=720,
        keyframe_jpeg=_make_jpeg(),
        encoder_used="libx264",
    )
    res3 = mem.index_clip(pkt3, summary="active dashboard workflow", stuck_threshold=0.96, dry_run=True)
    assert res3["stuck_detected"] is False
    assert res3["prev_similarity"] is not None
    assert res3["prev_similarity"] < 0.96


def test_embedding_memory_free_to_paid_fallback(tmp_path: Path) -> None:
    def free_err(_model: str, _contents: Any, _cfg: Any) -> Any:
        raise RuntimeError("429 quota exceeded on free tier")

    def paid_ok(_model: str, _contents: Any, cfg: Any) -> dict[str, Any]:
        assert cfg.output_dimensionality == 768
        vec = [1.0] + [0.0] * 767
        return {"embeddings": [{"values": vec}]}

    def factory(tier: str) -> _FakeGenAIClient:
        return _FakeGenAIClient(embed_handler=free_err if tier == "free" else paid_ok)

    usage_path = tmp_path / "embed_usage.json"
    mem = GeminiEmbedding2Memory(
        db_path=tmp_path / "mem.db",
        usage_path=usage_path,
        client_factory=factory,
    )
    vec, meta = mem.embed_text_or_image(text="blank viewport error", dry_run=False)
    assert len(vec) == 768
    assert meta["tier_used"] == "paid"
    assert "429 quota exceeded" in meta["fallback_reason"]
    assert cosine_similarity(vec, vec) == pytest.approx(1.0)
    usage = json.loads(usage_path.read_text(encoding="utf-8"))
    assert usage["by_model"]["gemini-embedding-2"] == 1
    assert usage["by_tier"]["paid"] == 1


def test_decision_engine_extra_questions_str_wrap_score_threshold_and_red_dot_gating(tmp_path: Path) -> None:
    clip = tmp_path / "dark_menu.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x22" * 2048)
    packet = TimeSlicePacket(
        segment_id="demo_d6_s7",
        zone="demo_app",
        stage_id="S7_dashboard_oracle",
        clip_path=clip,
        start_ts=1.0,
        end_ts=5.0,
        duration_s=4.0,
        frame_count=20,
        fps=5.0,
        width=1280,
        height=720,
        keyframe_jpeg=_make_jpeg(),
        encoder_used="libx264",
    )

    seen_questions: list[dict[str, Any]] = []

    def handler(_model: str, _inp: Any, qs: dict[str, Any]) -> _FakeDecisionResponse:
        seen_questions.append(dict(qs))
        return _FakeDecisionResponse(
            answers={
                "transient_error_toast": _FakeNoulAnswer(noul=0.02, confidence=0.98),
                "void_fall_or_oob": _FakeNoulAnswer(noul=0.01, confidence=0.99),
                "black_screen_freeze": _FakeNoulAnswer(noul=0.01, confidence=0.99),
                "loading_stuck": _FakeNoulAnswer(noul=0.01, confidence=0.99),
                "missing_texture_or_art": _FakeNoulAnswer(noul=0.02, confidence=0.98),
                "ui_unresponsive_or_stuck": _FakeNoulAnswer(noul=0.03, confidence=0.97),
                "red_dot_unresolved": _FakeNoulAnswer(noul=0.91, confidence=0.91),
                "server_desync_or_rubberband": _FakeNoulAnswer(noul=0.02, confidence=0.98),
                "render_artifact_or_flicker": _FakeNoulAnswer(noul=0.01, confidence=0.99),
                "stage_goal_progressed": _FakeNoulAnswer(noul=0.88, confidence=0.88),
                "screen_primary_category": _FakeChoiceAnswer(choice="menu_management", confidence=0.95),
                "visual_integrity_score": _FakeScoreAnswer(score=1.8, confidence=0.82),
                "metrics_panel_visible": _FakeNoulAnswer(noul=0.93, confidence=0.93),
            }
        )

    engine = GeminiDecision2Engine(
        usage_path=tmp_path / "usage_extra.json",
        client_factory=lambda _tier: _FakeGenAIClient(decisions_handler=handler),
    )

    rep_no_red = engine.audit_video_clip(
        packet,
        stage_goal="Inspect metrics panel",
        extra_questions={"metrics_panel_visible": "Is the metrics panel visible?"},
        check_red_dot=False,
    )
    assert seen_questions[0]["metrics_panel_visible"] == {
        "type": "noul",
        "instructions": "Is the metrics panel visible?",
    }
    assert rep_no_red.visual_score == pytest.approx(1.8)
    assert rep_no_red.anomalies == []
    assert rep_no_red.passed is True

    rep_with_red = engine.audit_video_clip(
        packet,
        stage_goal="Clear notification badge",
        check_red_dot=True,
    )
    assert [a["question"] for a in rep_with_red.anomalies] == ["red_dot_unresolved"]
    assert rep_with_red.passed is False


def test_embedding_memory_short_clip_and_api_error_fallback(tmp_path: Path) -> None:
    calls: list[list[Any]] = []

    def handler(_model: str, contents: list[Any], _cfg: Any) -> dict[str, Any]:
        calls.append(list(contents))
        if any(not isinstance(c, str) for c in contents):
            raise RuntimeError("400 INVALID_ARGUMENT: corrupt mp4 stream")
        vec = [0.5] + [0.0] * 767
        return {"embeddings": [{"values": vec}]}

    mem = GeminiEmbedding2Memory(
        db_path=tmp_path / "fallback_mem.db",
        usage_path=tmp_path / "fallback_usage.json",
        client_factory=lambda _tier: _FakeGenAIClient(embed_handler=handler),
    )

    short_clip = tmp_path / "short.mp4"
    short_clip.write_bytes(b"tiny_mp4")
    pkt_short = TimeSlicePacket(
        segment_id="seg_short",
        zone="demo_app",
        stage_id="S9",
        clip_path=short_clip,
        start_ts=0.0,
        end_ts=0.5,
        duration_s=0.5,
        frame_count=1,
        fps=5.0,
        width=1280,
        height=720,
        keyframe_jpeg=_make_jpeg(),
        encoder_used="libx264",
    )
    res_short = mem.index_clip(pkt_short, summary="short clip summary", dry_run=False)
    assert res_short["ok"] is True
    assert res_short["entry_id"] >= 1
    assert "clip_missing_or_too_small" in res_short["embed_meta"]["video_fallback"]
    assert all(isinstance(c, str) for c in calls[-1])

    corrupt_clip = tmp_path / "corrupt.mp4"
    corrupt_clip.write_bytes(b"\x00" * 2048)
    pkt_corrupt = TimeSlicePacket(
        segment_id="seg_corrupt",
        zone="demo_app",
        stage_id="S9",
        clip_path=corrupt_clip,
        start_ts=1.0,
        end_ts=2.0,
        duration_s=1.0,
        frame_count=5,
        fps=5.0,
        width=1280,
        height=720,
        keyframe_jpeg=_make_jpeg(),
        encoder_used="libx264",
    )
    res_corrupt = mem.index_clip(pkt_corrupt, summary="corrupt clip summary", dry_run=False)
    assert res_corrupt["ok"] is True
    assert "400 INVALID_ARGUMENT" in res_corrupt["embed_meta"]["video_fallback"]

    def always_fail(_model: str, _contents: Any, _cfg: Any) -> Any:
        raise RuntimeError("503 UNAVAILABLE")

    mem_broken = GeminiEmbedding2Memory(
        db_path=tmp_path / "broken_mem.db",
        usage_path=tmp_path / "broken_usage.json",
        client_factory=lambda _tier: _FakeGenAIClient(embed_handler=always_fail),
    )
    res_err = mem_broken.index_clip(pkt_short, summary="will fail", dry_run=False)
    assert res_err["ok"] is False
    assert res_err["entry_id"] == 0
    assert "503 UNAVAILABLE" in res_err["error"]
