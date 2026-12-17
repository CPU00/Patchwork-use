"""Offline unit tests for Patchwork-Use v2:
- V2ApiModelsConfig on PatchworkConfig
- Free-first -> Paid-fallback RoboticsER2Client ([y, x] -> (x, y) swap, 720p JPEG, proxy norm, usage log, no key leak)
- GroundingRouter / GroundingCascade 4-tier priority (SoM -> Robotics-ER 2 -> Deixis -> Direct)
- Persistent GeminiLiveProactiveSession (ProactivityConfig, NON_BLOCKING tools, rate-limited drop-oldest queue,
  live directives, GoAway session resumption, and free -> paid 429 fallback)
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

from PIL import Image
import pytest

from patchwork_use.core.config import PatchworkConfig, V2ApiModelsConfig
from patchwork_use.core.grounding import (
    GroundingCascade,
    GroundingResult,
    GroundingRouter,
    RoboticsER2Client,
    RoboticsER2Config,
    parse_robotics_er2_output,
)
from patchwork_use.core.protocol import SomBox
from patchwork_use.live.proactive_live import (
    GeminiLiveProactiveSession,
    build_v2_tool_declarations,
)


def test_v2_api_models_config_defaults_and_attachment() -> None:
    cfg = PatchworkConfig()
    assert isinstance(cfg.v2_models, V2ApiModelsConfig)
    assert cfg.v2_models.live_model == "gemini-4-live"
    assert cfg.v2_models.decision_model == "gemini-decision-2"
    assert cfg.v2_models.embedding_model == "gemini-embedding-2"
    assert cfg.v2_models.robotics_model == "gemini-robotics-er-2-preview"
    assert cfg.v2_models.robotics_streaming_model == "gemini-robotics-er-2-streaming-preview"
    assert cfg.v2_models.api_version == "v1beta"
    assert cfg.v2_models.default_tier == "free"
    assert cfg.v2_models.robotics_tier == "free"
    assert cfg.v2_models.robotics_fallback_to_paid is True
    assert cfg.v2_models.enable_deixis_local is False


def test_parse_robotics_er2_output_swaps_yx_to_xy() -> None:
    raw = '```json\n[{"point": [250, 750], "label": "Confirm Button"}]\n```'
    res = parse_robotics_er2_output(raw, latency_ms=42.5)
    assert res.ok is True
    assert res.tier == "robotics_er2"
    assert res.x_norm == 750
    assert res.y_norm == 250
    assert res.reason == "ok"
    assert res.latency_ms == 42.5

    clamped = parse_robotics_er2_output('[{"point": [-20, 1250], "label": "Edge"}]')
    assert clamped.ok is True
    assert (clamped.x_norm, clamped.y_norm) == (1000, 0)

    empty = parse_robotics_er2_output("[]")
    assert empty.ok is False
    assert empty.not_found is True
    assert empty.tier == "robotics_er2"

    bad = parse_robotics_er2_output("no coordinates here")
    assert bad.ok is False
    assert bad.not_found is False
    assert bad.reason == "robotics_er2_parse_failed"


def test_robotics_er2_client_default_uses_free_tier_720p_proxy_and_usage_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("GEMINI_API_KEY_PAID", "GEMINI_API_KEY_FREE", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "1")
    monkeypatch.setenv("HTTP_PROXY", "")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9999")
    monkeypatch.setenv("PATCHWORK_PROXY_URL", "http://127.0.0.1:18889")

    raw_free_key = "PW_TEST_FREE_SECRET_KEY_ABCDEF1234"
    raw_paid_key = "PW_TEST_PAID_SECRET_KEY_ZYXWVU9876"
    env_file = tmp_path / ".env.local"
    env_file.write_text(
        f"GEMINI_API_KEY_FREE={raw_free_key}\n"
        f"GEMINI_API_KEY_PAID={raw_paid_key}\n",
        encoding="utf-8",
    )
    usage_path = tmp_path / "usage" / "robotics_usage.jsonl"

    captured: dict[str, Any] = {}

    class _FakeModels:
        def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config
            return SimpleNamespace(
                text='```json\n[{"point": [310, 820], "label": "Deploy"}]\n```',
                usage_metadata=SimpleNamespace(
                    prompt_token_count=258,
                    candidates_token_count=18,
                    total_token_count=276,
                ),
            )

    def _factory(api_key: str, api_version: str) -> Any:
        captured["api_key"] = api_key
        captured["api_version"] = api_version
        return SimpleNamespace(models=_FakeModels())

    cfg = RoboticsER2Config(env_file=env_file, usage_path=usage_path)
    assert cfg.tier == "free"
    assert cfg.fallback_to_paid is True

    client = RoboticsER2Client(cfg, client_factory=_factory)
    assert client.is_available() is True

    img = Image.new("RGB", (1920, 1080), (10, 20, 30))
    res = client.ground(img, "Deploy button")

    assert res.ok is True
    assert res.tier == "robotics_er2"
    assert (res.x_norm, res.y_norm) == (820, 310)
    assert captured["api_key"] == raw_free_key
    assert captured["api_version"] == "v1beta"
    assert captured["model"] == "gemini-robotics-er-2-preview"
    assert captured["config"].thinking_config.thinking_budget == 0

    img_part = captured["contents"][0]
    jpg_bytes = img_part.inline_data.data
    assert jpg_bytes[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(jpg_bytes)) as decoded:
        assert decoded.size == (1280, 720)

    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:18889"
    assert os.environ["HTTP_PROXY"] == "http://127.0.0.1:18889"
    assert os.environ["ALL_PROXY"] == ""
    assert os.environ["NO_PROXY"] == "127.0.0.1,localhost"

    raw_log = usage_path.read_text(encoding="utf-8")
    assert raw_free_key not in raw_log
    assert raw_paid_key not in raw_log
    entry = json.loads(raw_log.strip())
    assert entry["tier"] == "free"
    assert entry["tier_used"] == "free"
    assert entry["fallback_reason"] == ""
    assert entry["ok"] is True
    assert entry["total_token_count"] == 276

    # Pre-existing corporate NO_PROXY entries are preserved while loopback defaults remain appended
    monkeypatch.setenv("NO_PROXY", "10.0.0.0/8")
    client_corp = RoboticsER2Client(cfg, client_factory=_factory)
    res_corp = client_corp.ground(img, "Deploy button")
    assert res_corp.ok is True
    assert os.environ["NO_PROXY"] == "10.0.0.0/8,127.0.0.1,localhost"


@pytest.mark.parametrize(
    "free_error_msg",
    [
        "429 RESOURCE_EXHAUSTED: free tier quota exceeded",
        "403 PERMISSION_DENIED: robotics model not enabled on free tier",
    ],
)
def test_robotics_er2_client_free_to_paid_fallback_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    free_error_msg: str,
) -> None:
    for var in ("GEMINI_API_KEY_PAID", "GEMINI_API_KEY_FREE", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    raw_free_key = "PW_TEST_FREE_FALLBACK_111111"
    raw_paid_key = "PW_TEST_PAID_FALLBACK_222222"
    env_file = tmp_path / ".env.local"
    env_file.write_text(
        f"GEMINI_API_KEY_FREE={raw_free_key}\n"
        f"GEMINI_API_KEY_PAID={raw_paid_key}\n",
        encoding="utf-8",
    )
    usage_path = tmp_path / "usage" / "robotics_fallback.jsonl"
    keys_tried: list[str] = []

    class _FakeModels:
        def __init__(self, api_key: str) -> None:
            self._api_key = api_key

        def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
            if self._api_key == raw_free_key:
                raise RuntimeError(free_error_msg)
            return SimpleNamespace(
                text='[{"point": [400, 600], "label": "Confirm"}]',
                usage_metadata=SimpleNamespace(
                    prompt_token_count=200,
                    candidates_token_count=12,
                    total_token_count=212,
                ),
            )

    def _factory(api_key: str, api_version: str) -> Any:
        keys_tried.append(api_key)
        return SimpleNamespace(models=_FakeModels(api_key))

    client = RoboticsER2Client(
        RoboticsER2Config(env_file=env_file, usage_path=usage_path),
        client_factory=_factory,
    )
    assert client.is_available() is True

    res = client.ground(Image.new("RGB", (1280, 720), (10, 20, 30)), "Confirm")
    assert res.ok is True
    assert res.tier == "robotics_er2"
    assert (res.x_norm, res.y_norm) == (600, 400)
    assert keys_tried == [raw_free_key, raw_paid_key]
    assert client.last_tier_used == "paid"
    assert free_error_msg[:20] in client.last_fallback_reason

    raw_log = usage_path.read_text(encoding="utf-8")
    assert raw_free_key not in raw_log
    assert raw_paid_key not in raw_log
    entry = json.loads(raw_log.strip())
    assert entry["tier_used"] == "paid"
    assert entry["tier"] == "paid"
    assert free_error_msg[:20] in entry["fallback_reason"]
    assert entry["ok"] is True


def test_robotics_er2_client_explicit_paid_tier_and_availability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("GEMINI_API_KEY_PAID", "GEMINI_API_KEY_FREE", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    free_only_env = tmp_path / ".env.free_only"
    free_only_env.write_text("GEMINI_API_KEY_FREE=PW_TEST_FREEKEYONLY1234567890\n", encoding="utf-8")

    default_client = RoboticsER2Client(
        RoboticsER2Config(env_file=free_only_env),
        client_factory=lambda key, ver: None,
    )
    assert default_client.is_available() is True

    paid_only_client = RoboticsER2Client(
        RoboticsER2Config(tier="paid", env_file=free_only_env),
        client_factory=lambda key, ver: None,
    )
    assert paid_only_client.is_available() is False
    res_unavail = paid_only_client.ground(Image.new("RGB", (640, 360), (20, 30, 40)), "Start")
    assert res_unavail.ok is False
    assert res_unavail.tier == "robotics_er2"
    assert "paid_key_unavailable" in res_unavail.reason

    raw_paid_key = "PW_TEST_EXPLICIT_PAID_KEY_555555"
    both_env = tmp_path / ".env.both"
    both_env.write_text(
        f"GEMINI_API_KEY_FREE=PW_TEST_FREE_UNUSED_666666\n"
        f"GEMINI_API_KEY_PAID={raw_paid_key}\n",
        encoding="utf-8",
    )
    usage_path = tmp_path / "usage" / "robotics_explicit_paid.jsonl"
    keys_tried: list[str] = []

    class _FakeModels:
        def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
            return SimpleNamespace(text='[{"point": [120, 340], "label": "Play"}]')

    def _factory(api_key: str, api_version: str) -> Any:
        keys_tried.append(api_key)
        return SimpleNamespace(models=_FakeModels())

    explicit_paid = RoboticsER2Client(
        RoboticsER2Config(tier="paid", env_file=both_env, usage_path=usage_path),
        client_factory=_factory,
    )
    assert explicit_paid.is_available() is True
    res_ok = explicit_paid.ground(Image.new("RGB", (1280, 720), (0, 0, 0)), "Play")
    assert res_ok.ok is True
    assert (res_ok.x_norm, res_ok.y_norm) == (340, 120)
    assert keys_tried == [raw_paid_key]
    entry = json.loads(usage_path.read_text(encoding="utf-8").strip())
    assert entry["tier_used"] == "paid"
    assert entry["fallback_reason"] == ""


def test_grounding_router_priority_som_robotics_deixis_direct() -> None:
    assert GroundingRouter is GroundingCascade

    class _StubRobotics:
        def __init__(self, result: GroundingResult) -> None:
            self.result = result
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def ground(self, image: Any, target_desc: str) -> GroundingResult:
            self.calls += 1
            return self.result

    class _StubDeixis:
        def __init__(self, result: GroundingResult) -> None:
            self.result = result
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def ground(self, image: Any, target_desc: str) -> GroundingResult:
            self.calls += 1
            return self.result

    img = Image.new("RGB", (1280, 720), (0, 0, 0))
    som_box = SomBox("B1", "Confirm", 100, 100, 300, 200, coord_space="norm")

    rob_ok = _StubRobotics(GroundingResult(ok=True, x_norm=777, y_norm=333, tier="robotics_er2", reason="ok"))
    dei_ok = _StubDeixis(GroundingResult(ok=True, x_norm=444, y_norm=555, tier="deixis", reason="deixis_xy"))
    router = GroundingRouter(
        deixis_client=dei_ok,  # type: ignore[arg-type]
        enable_deixis=True,
        robotics_client=rob_ok,  # type: ignore[arg-type]
    )

    r_som = router.resolve(image=img, target_desc="Confirm", som_boxes=[som_box])
    assert r_som.ok and r_som.tier == "som"
    assert rob_ok.calls == 0 and dei_ok.calls == 0

    r_rob = router.resolve(image=img, target_desc="Settings", som_boxes=[som_box])
    assert r_rob.ok and r_rob.tier == "robotics_er2"
    assert (r_rob.x_norm, r_rob.y_norm) == (777, 333)
    assert rob_ok.calls == 1 and dei_ok.calls == 0

    rob_miss = _StubRobotics(GroundingResult(ok=False, x_norm=None, y_norm=None, tier="robotics_er2", not_found=True))
    router2 = GroundingRouter(
        deixis_client=dei_ok,  # type: ignore[arg-type]
        enable_deixis=True,
        robotics_client=rob_miss,  # type: ignore[arg-type]
    )
    r_dei = router2.resolve(image=img, target_desc="Settings")
    assert r_dei.ok and r_dei.tier == "deixis"
    assert (r_dei.x_norm, r_dei.y_norm) == (444, 555)
    assert rob_miss.calls == 1 and dei_ok.calls == 1


def test_build_v2_tool_declarations_all_non_blocking() -> None:
    from google.genai import types

    decls = build_v2_tool_declarations()
    names = [d.name for d in decls]
    assert names == [
        "click_ui",
        "press_key",
        "invoke_ok_skill",
        "query_truth_db",
        "flag_anomaly",
        "report_stage_complete",
    ]
    assert all(d.behavior == types.Behavior.NON_BLOCKING for d in decls)


def _wait_until(pred: Any, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def test_proactive_live_session_video_directive_tools_and_go_away_resumption(
    tmp_path: Path,
) -> None:
    from google.genai import types

    connect_calls: list[dict[str, Any]] = []
    sent_videos: list[bytes] = []
    sent_directives: list[str] = []
    sent_tool_responses: list[Any] = []
    usage_path = tmp_path / "live_usage.jsonl"

    class _FakeLiveSession:
        def __init__(self, conn_index: int) -> None:
            self.conn_index = conn_index
            self._emitted = False

        async def __aenter__(self) -> _FakeLiveSession:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send_realtime_input(self, *, video: Any = None, text: Any = None) -> None:
            if video is not None:
                sent_videos.append(video.data)

        async def send_client_content(self, *, turns: Any = None, turn_complete: bool = True) -> None:
            if turns is not None and turns.parts:
                sent_directives.append(str(turns.parts[0].text))

        async def send_tool_response(self, *, function_responses: list[Any]) -> None:
            sent_tool_responses.extend(function_responses)

        async def receive(self) -> Any:
            if self._emitted:
                await asyncio.sleep(0.05)
                return
            self._emitted = True
            if self.conn_index == 0:
                yield SimpleNamespace(
                    usage_metadata=SimpleNamespace(prompt_token_count=100, total_token_count=140),
                    server_content=SimpleNamespace(
                        output_transcription=SimpleNamespace(text="Seeing main screen.")
                    ),
                )
                yield SimpleNamespace(
                    tool_call=SimpleNamespace(
                        function_calls=[
                            SimpleNamespace(
                                id="fc_1",
                                name="click_ui",
                                args={"target_desc": "Start App", "reason": "enter workspace"},
                            ),
                            SimpleNamespace(
                                id="fc_2",
                                name="flag_anomaly",
                                args={"severity": "HIGH", "category": "ui_freeze", "summary": "Spinner stuck"},
                            ),
                            SimpleNamespace(
                                id="fc_3",
                                name="report_stage_complete",
                                args={"verdict": "PASS", "summary": "Stage 1 verified"},
                            ),
                        ]
                    )
                )
                yield SimpleNamespace(
                    session_resumption_update=SimpleNamespace(
                        new_handle="handle_v2_abc",
                        resumable=True,
                    )
                )
                await asyncio.sleep(0.08)
                yield SimpleNamespace(go_away=SimpleNamespace(time_left="2s"))
            else:
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        output_transcription=SimpleNamespace(text="Resumed cleanly.")
                    )
                )

    def _client_factory(*, api_key: str, api_version: str, tier: str) -> Any:
        def _connect(*, model: str, config: Any) -> _FakeLiveSession:
            idx = len(connect_calls)
            connect_calls.append({"model": model, "config": config, "tier": tier, "api_version": api_version})
            return _FakeLiveSession(idx)

        return SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)))

    clicked: list[tuple[str, str]] = []

    def _on_click(target_desc: str, reason: str) -> dict[str, Any]:
        clicked.append((target_desc, reason))
        return {"ok": True, "clicked": target_desc}

    sess = GeminiLiveProactiveSession(
        max_fps=20.0,
        usage_path=usage_path,
        client_factory=_client_factory,
    )
    start_res = sess.start(
        system_instruction="Watch application screen proactively.",
        tool_handlers={"click_ui": _on_click},
        connect_timeout_s=5.0,
    )
    try:
        assert start_res["ok"] is True
        assert start_res["connected"] is True

        assert _wait_until(lambda: len(connect_calls) >= 2 and sess.get_stats()["connected"], timeout_s=3.0)

        cfg0 = connect_calls[0]["config"]
        assert cfg0.proactivity.proactive_audio is True
        assert cfg0.proactivity.proactive_video is True
        assert cfg0.session_resumption is not None
        assert cfg0.session_resumption.transparent is None
        assert cfg0.session_resumption.handle is None
        assert (
            cfg0.realtime_input_config.turn_coverage
            == types.TurnCoverage.TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO
        )
        cfg1 = connect_calls[1]["config"]
        assert cfg1.session_resumption.handle == "handle_v2_abc"
        assert cfg1.session_resumption.transparent is None

        assert sess.push_video_frame(b"\xff\xd8frame1") is True
        assert sess.push_video_frame(b"\xff\xd8frame2_rate_limited") is False

        assert sess.send_directive("Focus on the primary action button.") is True

        assert _wait_until(
            lambda: len(sent_videos) >= 1 and len(sent_directives) >= 1 and len(sent_tool_responses) >= 3,
            timeout_s=3.0,
        )
        assert sent_videos[0] == b"\xff\xd8frame1"
        assert sent_directives[0] == "Focus on the primary action button."
        assert clicked == [("Start App", "enter workspace")]

        events = sess.drain_events()
        kinds = [e.kind for e in events]
        assert "transcript" in kinds
        assert "tool_call" in kinds
        assert "anomaly_flagged" in kinds
        assert "stage_done" in kinds
        assert "resumption_handle" in kinds

        stats = sess.get_stats()
        assert stats["frames_sent"] >= 1
        assert stats["directives_sent"] == 1
        assert stats["transcripts_count"] >= 2
        assert stats["tool_calls_count"] == 3
        assert stats["anomalies_flagged"] == 1
        assert stats["resumption_handles_seen"] == 1
        assert stats["reconnects"] == 1
        assert stats["tier_used"] == "free"
        assert usage_path.is_file()
    finally:
        stop_res = sess.stop(timeout_s=3.0)
        assert stop_res["ok"] is True
        assert stop_res["connected"] is False


def test_proactive_live_session_free_to_paid_fallback_on_429() -> None:
    tiers_tried: list[str] = []

    class _OkSession:
        async def __aenter__(self) -> _OkSession:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send_realtime_input(self, **kwargs: Any) -> None:
            return None

        async def send_client_content(self, **kwargs: Any) -> None:
            return None

        async def send_tool_response(self, **kwargs: Any) -> None:
            return None

        async def receive(self) -> Any:
            if False:
                yield None

    class _Fail429Session:
        async def __aenter__(self) -> _Fail429Session:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: free tier quota exceeded")

        async def __aexit__(self, *args: Any) -> None:
            return None

    def _client_factory(*, api_key: str, api_version: str, tier: str) -> Any:
        def _connect(*, model: str, config: Any) -> Any:
            tiers_tried.append(tier)
            if tier == "free":
                return _Fail429Session()
            return _OkSession()

        return SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)))

    sess = GeminiLiveProactiveSession(
        default_tier="free",
        fallback_to_paid=True,
        client_factory=_client_factory,
    )
    try:
        res = sess.start(connect_timeout_s=5.0)
        assert res["ok"] is True
        assert res["tier_used"] == "paid"
        assert "429" in res["fallback_reason"]
        assert tiers_tried == ["free", "paid"]
        assert res["reconnects"] == 1
    finally:
        sess.stop(timeout_s=3.0)


def test_proactive_live_drop_oldest_queue_size_4() -> None:
    sess = GeminiLiveProactiveSession(max_fps=10_000.0)
    sess._thread = SimpleNamespace(is_alive=lambda: True)  # type: ignore[assignment]
    for i in range(6):
        sess._last_frame_push_t = 0.0
        assert sess.push_video_frame(f"frame_{i}".encode("ascii")) is True
    assert list(sess._frame_queue) == [b"frame_2", b"frame_3", b"frame_4", b"frame_5"]
