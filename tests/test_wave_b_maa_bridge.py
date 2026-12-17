"""Offline unit tests for Wave B: Bidirectional MaaFramework Bridge."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from PIL import Image
import pytest

from patchwork_use.adapters.maa_bridge import (
    MAA_CTRL_OPTIONS,
    MAA_WIN32_INPUT_FLAGS,
    MAA_WIN32_SCREENCAP_FLAGS,
    MaaBridgeConfig,
    MaaFrameworkAdapter,
    PatchworkDecisionRecognition,
    PatchworkGroundingRecognition,
    PatchworkLiveEscapeAction,
    PipelineSchemaConverter,
    bgr_ndarray_to_pil,
    norm1000_to_pixel_rect,
    register_patchwork_extensions,
    resolve_input_flag,
    resolve_screencap_flag,
)
from patchwork_use.core.grounding import GroundingResult
from patchwork_use.core.protocol import ActionSpec, AdapterEvent


# ---------------------------------------------------------------------------
# Fake MaaFramework runtime for 100% offline testing
# ---------------------------------------------------------------------------


class _FakeJob:
    def __init__(self, *, succeeded: bool = True, value: Any = None) -> None:
        self.succeeded = succeeded
        self._value = value
        self.waited = False

    def wait(self) -> _FakeJob:
        self.waited = True
        return self

    def get(self) -> Any:
        return self._value


class _FakeBaseController:
    def __init__(self, kind: str, init_kwargs: dict[str, Any]) -> None:
        self.kind = kind
        self.init_kwargs = init_kwargs
        self.connected = False
        self.options: list[tuple[str, Any]] = []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        # BGR frame with pure blue pixel at (0, 0): B=250, G=40, R=10 -> RGB (10, 40, 250)
        frame = np.zeros((180, 320, 3), dtype=np.uint8)
        frame[:, :, 0] = 250
        frame[:, :, 1] = 40
        frame[:, :, 2] = 10
        self.cached_image: np.ndarray = frame

    def post_connection(self) -> _FakeJob:
        self.connected = True
        return _FakeJob(succeeded=True)

    def set_screenshot_target_expand(self, w: int, h: int) -> None:
        self.options.append(("screenshot_target_expand", (w, h)))

    def set_mouse_lock_follow(self, enabled: bool) -> None:
        self.options.append(("mouse_lock_follow", enabled))

    def set_background_managed_keys(self, keys: list[int]) -> None:
        self.options.append(("background_managed_keys", list(keys)))

    def post_screencap(self) -> _FakeJob:
        self.calls.append(("post_screencap", ()))
        return _FakeJob(succeeded=True, value=self.cached_image)

    def post_click(self, x: int, y: int) -> _FakeJob:
        self.calls.append(("post_click", (x, y)))
        return _FakeJob(succeeded=True)

    def post_swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> _FakeJob:
        self.calls.append(("post_swipe", (x1, y1, x2, y2, duration)))
        return _FakeJob(succeeded=True)

    def post_scroll(self, dx: int, dy: int) -> _FakeJob:
        self.calls.append(("post_scroll", (dx, dy)))
        return _FakeJob(succeeded=True)

    def post_click_key(self, keycode: int) -> _FakeJob:
        self.calls.append(("post_click_key", (keycode,)))
        return _FakeJob(succeeded=True)


class _FakeResource:
    def __init__(self) -> None:
        self.bundles: list[str] = []
        self.node_list: list[str] = ["StartFlow", "AutoFight", "ClaimReward"]
        self.custom_recognitions: dict[str, Any] = {}
        self.custom_actions: dict[str, Any] = {}

    def post_bundle(self, path: str) -> _FakeJob:
        self.bundles.append(path)
        return _FakeJob(succeeded=True)

    def register_custom_recognition(self, name: str, recognizer: Any) -> bool:
        self.custom_recognitions[name] = recognizer
        return True

    def register_custom_action(self, name: str, action: Any) -> bool:
        self.custom_actions[name] = action
        return True


class _FakeTasker:
    def __init__(self, notification_handler: Any = None) -> None:
        self.notification_handler = notification_handler
        self.bound: tuple[Any, Any] | None = None
        self.posted_tasks: list[tuple[str, dict[str, Any]]] = []
        self.stopped = False

    def bind(self, resource: Any, controller: Any) -> bool:
        self.bound = (resource, controller)
        return True

    def post_task(self, entry: str, pipeline_override: dict[str, Any] | None = None) -> _FakeJob:
        self.posted_tasks.append((entry, dict(pipeline_override or {})))
        if self.notification_handler is not None:
            self.notification_handler(
                "Node.Recognition.Succeeded",
                json.dumps({"entry": entry, "name": f"{entry}_Hit"}),
            )
        return _FakeJob(succeeded=True)

    def post_stop(self) -> _FakeJob:
        self.stopped = True
        return _FakeJob(succeeded=True)


@dataclass
class _FakeAnalyzeResult:
    box: tuple[int, int, int, int]
    detail: dict[str, Any]


class _FakeCustomRecognition:
    AnalyzeResult = _FakeAnalyzeResult


def _build_fake_maa_module() -> SimpleNamespace:
    def _win32_ctrl(
        hwnd: int,
        *,
        screencap_method: int = 0,
        mouse_method: int = 0,
        keyboard_method: int = 0,
    ) -> _FakeBaseController:
        return _FakeBaseController(
            "win32",
            {
                "hwnd": hwnd,
                "screencap_method": screencap_method,
                "mouse_method": mouse_method,
                "keyboard_method": keyboard_method,
            },
        )

    def _adb_ctrl(*, adb_path: str = "adb", address: str = "") -> _FakeBaseController:
        return _FakeBaseController("adb", {"adb_path": adb_path, "address": address})

    def _browser_ctrl(*, url: str = "") -> _FakeBaseController:
        return _FakeBaseController("browser", {"url": url})

    return SimpleNamespace(
        Win32Controller=_win32_ctrl,
        AdbController=_adb_ctrl,
        BrowserController=_browser_ctrl,
        Resource=_FakeResource,
        Tasker=_FakeTasker,
        CustomRecognition=_FakeCustomRecognition,
    )


# ---------------------------------------------------------------------------
# 1. Flag Tables & Resolution Tests
# ---------------------------------------------------------------------------


def test_exact_maa_flag_tables_and_resolution() -> None:
    assert MAA_WIN32_SCREENCAP_FLAGS == {
        "gdi": 1,
        "frame_pool": 1 << 1,
        "dxgi": 1 << 2,
        "dxgi_window": 1 << 3,
        "print_window": 1 << 4,
        "screen_dc": 1 << 5,
        "foreground": (1 << 3) | (1 << 5),
        "background": (1 << 1) | (1 << 4),
    }
    assert MAA_WIN32_INPUT_FLAGS == {
        "seize": 1,
        "send_message": 1 << 1,
        "post_message": 1 << 2,
        "legacy_event": 1 << 3,
        "post_thread_message": 1 << 4,
        "send_message_cursor": 1 << 5,
        "post_message_cursor": 1 << 6,
        "send_message_window": 1 << 7,
        "post_message_window": 1 << 8,
    }
    assert MAA_CTRL_OPTIONS == {
        "screenshot_target_long_side": 1,
        "screenshot_target_short_side": 2,
        "screenshot_use_raw_size": 3,
        "mouse_lock_follow": 4,
        "screenshot_resize_method": 6,
        "background_managed_keys": 7,
        "screenshot_target_expand": 8,
    }

    assert resolve_screencap_flag("background") == ((1 << 1) | (1 << 4))
    assert resolve_screencap_flag("frame_pool | print_window") == ((1 << 1) | (1 << 4))
    assert resolve_screencap_flag(42) == 42
    assert resolve_input_flag("post_message_cursor") == (1 << 6)
    assert resolve_input_flag("send_message|post_message_window") == ((1 << 1) | (1 << 8))

    with pytest.raises(ValueError, match="Unknown MaaFramework screencap mode"):
        resolve_screencap_flag("nonexistent_mode")
    with pytest.raises(ValueError, match="Unknown MaaFramework input mode"):
        resolve_input_flag("nonexistent_input")


# ---------------------------------------------------------------------------
# 2. Direction A — Patchwork-Use -> MaaFramework
# ---------------------------------------------------------------------------


def test_direction_a_dry_run_and_missing_maa_graceful_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe_dir = tmp_path / "res" / "pipeline"
    pipe_dir.mkdir(parents=True)
    (pipe_dir / "main.json").write_text(
        json.dumps({"DailyCheck": {"recognition": "DirectHit"}, "OpenMenu": {"recognition": "DirectHit"}}),
        encoding="utf-8",
    )

    cfg = MaaBridgeConfig(
        controller_kind="win32",
        hwnd=0x1234,
        screencap_mode="background",
        input_mode="post_message_cursor",
        screenshot_target_expand=(1920, 1080),
        mouse_lock_follow=True,
        background_managed_keys=[0x57, 0x41],
        resource_dirs=[tmp_path / "res"],
    )
    adapter = MaaFrameworkAdapter(cfg)

    res = adapter.attach(dry_run=True)
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["screencap_flag"] == MAA_WIN32_SCREENCAP_FLAGS["background"]
    assert res["input_flag"] == MAA_WIN32_INPUT_FLAGS["post_message_cursor"]
    assert res["applied_options"]["screenshot_target_expand"]["option_id"] == 8
    assert adapter.list_skills() == ["DailyCheck", "OpenMenu"]

    frame = adapter.grab_frame_som()
    assert frame is not None
    assert (frame.width, frame.height) == (1280, 720)

    run_res = adapter.run_skill("DailyCheck", {"pipeline_override": {"DailyCheck": {"timeout": 5000}}})
    assert run_res["ok"] is True
    assert run_res["dry_run"] is True

    click_res = adapter.send_input(ActionSpec(kind="click", params={"x_norm": 500, "y_norm": 500}))
    assert click_res.ok is True
    assert click_res.dry_run is True
    assert click_res.detail["x"] == 640
    assert click_res.detail["y"] == 360

    # Force missing maa package on dry_run=False -> graceful MAA_FRAMEWORK_NOT_INSTALLED
    import importlib as _importlib

    def _raise_import(name: str) -> Any:
        if name == "maa":
            raise ImportError("No module named 'maa'")
        return _importlib.import_module(name)

    monkeypatch.setattr("patchwork_use.adapters.maa_bridge.importlib.import_module", _raise_import)
    fail_res = adapter.attach(dry_run=False)
    assert fail_res["ok"] is False
    assert fail_res["error"] == "MAA_FRAMEWORK_NOT_INSTALLED"
    assert adapter.get_status().state == "ERROR"


def test_direction_a_win32_fake_runtime_full_lifecycle(tmp_path: Path) -> None:
    fake_maa = _build_fake_maa_module()
    sink_events: list[AdapterEvent] = []
    res_dir = tmp_path / "bundle_a"
    res_dir.mkdir()

    cfg = MaaBridgeConfig(
        controller_kind="win32",
        hwnd=98765,
        screencap_mode="background",
        input_mode="post_message_cursor",
        screenshot_target_expand=(1280, 720),
        mouse_lock_follow=True,
        background_managed_keys=[0x20, 0x1B],
        resource_dirs=[res_dir],
        dry_run=False,
    )
    adapter = MaaFrameworkAdapter(cfg, maa_module=fake_maa, event_sink=sink_events.append)

    attach_res = adapter.attach(dry_run=False)
    assert attach_res["ok"] is True
    assert attach_res["dry_run"] is False
    ctrl = adapter.controller
    assert ctrl.kind == "win32"
    assert ctrl.connected is True
    assert ctrl.init_kwargs["hwnd"] == 98765
    assert ctrl.init_kwargs["screencap_method"] == MAA_WIN32_SCREENCAP_FLAGS["background"]
    assert ctrl.init_kwargs["mouse_method"] == MAA_WIN32_INPUT_FLAGS["post_message_cursor"]
    assert ctrl.init_kwargs["keyboard_method"] == MAA_WIN32_INPUT_FLAGS["post_message_cursor"]
    assert ("screenshot_target_expand", (1280, 720)) in ctrl.options
    assert ("mouse_lock_follow", True) in ctrl.options
    assert ("background_managed_keys", [0x20, 0x1B]) in ctrl.options
    assert adapter.resource.bundles == [str(res_dir)]
    assert adapter.list_skills() == ["StartFlow", "AutoFight", "ClaimReward"]

    # Pipeline override & autofight
    override = {"StartFlow": {"timeout": 3000}}
    run_res = adapter.run_skill("StartFlow", {"pipeline_override": override})
    assert run_res["ok"] is True
    assert adapter.tasker.posted_tasks[0] == ("StartFlow", override)

    af_res = adapter.invoke_autofight(timeout_s=45.0, exit_nodes=["VictoryNode", "DefeatNode"])
    assert af_res["ok"] is True
    assert adapter.tasker.posted_tasks[1][0] == "AutoFight"
    assert adapter.tasker.posted_tasks[1][1]["AutoFight"]["next"] == ["VictoryNode", "DefeatNode"]
    assert adapter.tasker.posted_tasks[1][1]["AutoFight"]["timeout"] == 45000

    # Grab frame BGR -> RGB
    pkt = adapter.grab_frame_som()
    assert pkt is not None
    assert (pkt.width, pkt.height) == (320, 180)
    assert pkt.image.getpixel((0, 0)) == (10, 40, 250)

    # send_input mapping: click / drag / scroll / key
    assert adapter.send_input(ActionSpec(kind="click", params={"x": 100, "y": 200})).ok is True
    assert (
        adapter.send_input(
            ActionSpec(kind="drag", params={"x1": 10, "y1": 20, "x2": 300, "y2": 400, "duration_ms": 250})
        ).ok
        is True
    )
    assert adapter.send_input(ActionSpec(kind="scroll", params={"dx": 0, "dy": -240})).ok is True
    assert adapter.send_input(ActionSpec(kind="key", params={"key": "enter"})).ok is True

    assert ("post_click", (100, 200)) in ctrl.calls
    assert ("post_swipe", (10, 20, 300, 400, 250)) in ctrl.calls
    assert ("post_scroll", (0, -240)) in ctrl.calls
    assert ("post_click_key", (0x0D,)) in ctrl.calls

    # Notifications -> poll_events
    adapter.poll_events()  # drain prior lifecycle events
    ev1 = adapter.on_maa_notification(
        "Node.Recognition.Failed",
        json.dumps({"entry": "AutoFight", "name": "BossCheck", "ocr_texts": ["Retry"]}),
    )
    ev2 = adapter.on_maa_notification("Task.Failed", json.dumps({"entry": "AutoFight", "name": "BossCheck"}))
    assert ev1.kind == "node_recognition_failed"
    assert ev1.ocr_texts == ["Retry"]
    assert ev2.kind == "task_failed"
    assert adapter.get_status().state == "ERROR"
    assert adapter.get_status().last_node == "BossCheck"
    assert adapter.get_status().supports_background is True

    polled = adapter.poll_events()
    assert [e.kind for e in polled] == ["node_recognition_failed", "task_failed"]
    assert adapter.poll_events() == []
    assert len(sink_events) >= 2

    stop_res = adapter.stop_skill()
    assert stop_res["ok"] is True
    assert adapter.tasker.stopped is True
    assert len(adapter.tail_logs(5)) > 0


def test_direction_a_adb_and_browser_controllers() -> None:
    fake_maa = _build_fake_maa_module()

    adb_adapter = MaaFrameworkAdapter(
        MaaBridgeConfig(controller_kind="adb", adb_path="/usr/bin/adb", adb_address="127.0.0.1:5555"),
        maa_module=fake_maa,
    )
    adb_res = adb_adapter.attach(dry_run=False)
    assert adb_res["ok"] is True
    assert adb_adapter.controller.kind == "adb"
    assert adb_adapter.controller.init_kwargs == {"adb_path": "/usr/bin/adb", "address": "127.0.0.1:5555"}

    browser_adapter = MaaFrameworkAdapter(
        MaaBridgeConfig(controller_kind="browser", browser_url="http://127.0.0.1:9222"),
        maa_module=fake_maa,
    )
    br_res = browser_adapter.attach(dry_run=False)
    assert br_res["ok"] is True
    assert browser_adapter.controller.kind == "browser"
    assert browser_adapter.controller.init_kwargs == {"url": "http://127.0.0.1:9222"}


# ---------------------------------------------------------------------------
# 3. Direction B — MaaFramework -> Patchwork-Use
# ---------------------------------------------------------------------------


def test_bgr_conversion_and_norm1000_projection() -> None:
    bgr = np.zeros((10, 20, 3), dtype=np.uint8)
    bgr[3, 4] = [12, 34, 56]  # B=12, G=34, R=56
    pil = bgr_ndarray_to_pil(bgr)
    assert pil.size == (20, 10)
    assert pil.getpixel((4, 3)) == (56, 34, 12)

    bgra = np.zeros((8, 8, 4), dtype=np.uint8)
    bgra[1, 2] = [100, 150, 200, 255]
    assert bgr_ndarray_to_pil(bgra).getpixel((2, 1)) == (200, 150, 100)

    # Center projection
    assert norm1000_to_pixel_rect(500, 500, 1000, 500, box_px=24) == (488, 238, 24, 24)
    # Clamping at top-left and bottom-right corners
    assert norm1000_to_pixel_rect(0, 0, 1000, 500, box_px=24) == (0, 0, 24, 24)
    assert norm1000_to_pixel_rect(1000, 1000, 1000, 500, box_px=24) == (976, 476, 24, 24)
    assert norm1000_to_pixel_rect(1500, -50, 100, 100, box_px=20) == (80, 0, 20, 20)


def test_direction_b_grounding_decision_escape_and_registration() -> None:
    fake_maa = _build_fake_maa_module()
    bgr_img = np.zeros((720, 1280, 3), dtype=np.uint8)
    bgr_img[:, :, 2] = 220  # Red channel in BGR

    # Fake grounding engine
    seen_images: list[Image.Image] = []

    class _FakeGrounding:
        def resolve(self, *, image: Image.Image, target_desc: str) -> GroundingResult:
            seen_images.append(image)
            if target_desc == "Confirm Button":
                return GroundingResult(
                    ok=True,
                    x_norm=500,
                    y_norm=250,
                    tier="robotics_er2",
                    latency_ms=42.5,
                )
            return GroundingResult(ok=False, x_norm=None, y_norm=None, tier="none", not_found=True)

    # Without maa_module -> dict result
    rec_plain = PatchworkGroundingRecognition(_FakeGrounding())
    argv_hit = SimpleNamespace(
        image=bgr_img,
        custom_recognition_param=json.dumps({"target": "Confirm Button", "box_px": 24}),
    )
    out = rec_plain.analyze(context=None, argv=argv_hit)
    assert isinstance(out, dict)
    assert out["box"] == (628, 168, 24, 24)
    assert out["detail"]["tier"] == "robotics_er2"
    assert out["detail"]["x_norm"] == 500
    assert out["detail"]["y_norm"] == 250
    assert seen_images[0].getpixel((0, 0)) == (220, 0, 0)

    # With maa_module -> CustomRecognition.AnalyzeResult
    rec_typed = PatchworkGroundingRecognition(_FakeGrounding(), maa_module=fake_maa)
    typed_out = rec_typed.analyze(context=None, argv=argv_hit)
    assert isinstance(typed_out, _FakeAnalyzeResult)
    assert typed_out.box == (628, 168, 24, 24)

    # Not found -> None
    argv_miss = SimpleNamespace(
        image=bgr_img,
        custom_recognition_param=json.dumps({"target": "Missing Widget"}),
    )
    assert rec_plain.analyze(context=None, argv=argv_miss) is None

    # Fake decision engine
    class _FakeDecisionEngine:
        def classify_frame(
            self,
            image: Image.Image,
            *,
            extra_questions: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            assert isinstance(image, Image.Image)
            return {
                "ok": True,
                "screen_state": "menu_ui",
                "visual_quality": 4.5,
                "flags": {"has_error_popup": 0.05, "has_red_dot": 0.92},
                "answers": {
                    "has_red_dot": {"type": "noul", "noul": 0.92},
                    "modal_kind": {"type": "choice", "choice": "daily_rewards"},
                    "extra_seen": {"type": "noul", "noul": 1.0 if extra_questions else 0.0},
                },
            }

    dec = PatchworkDecisionRecognition(_FakeDecisionEngine(), maa_module=fake_maa)
    dec_match = dec.analyze(
        context=None,
        argv=SimpleNamespace(
            image=bgr_img,
            custom_recognition_param=json.dumps(
                {
                    "expected_state": "menu_ui",
                    "expected_answer": {"has_red_dot": True, "modal_kind": "daily_rewards"},
                    "min_score": 4.0,
                    "extra_questions": {"extra_seen": "Is extra question present?"},
                }
            ),
        ),
    )
    assert isinstance(dec_match, _FakeAnalyzeResult)
    assert dec_match.box == (0, 0, 1280, 720)
    assert dec_match.detail["screen_state"] == "menu_ui"

    # Mismatched state or score -> None (branches Maa `next` to alternate node)
    dec_wrong_state = dec.analyze(
        context=None,
        argv=SimpleNamespace(
            image=bgr_img,
            custom_recognition_param=json.dumps({"expected_state": "combat"}),
        ),
    )
    assert dec_wrong_state is None

    dec_low_score = dec.analyze(
        context=None,
        argv=SimpleNamespace(
            image=bgr_img,
            custom_recognition_param=json.dumps({"expected_state": "menu_ui", "min_score": 4.9}),
        ),
    )
    assert dec_low_score is None

    # Live escape action with bounded max_steps
    escape_calls: list[tuple[str, dict[str, Any]]] = []

    def _escape_handler(ctx: Any, node_name: str, params: dict[str, Any]) -> bool:
        del ctx
        escape_calls.append((node_name, params))
        return params["max_steps"] <= 3

    esc = PatchworkLiveEscapeAction(_escape_handler, max_steps=3)
    ok = esc.run(
        context="ctx",
        argv=SimpleNamespace(
            node_name="StuckModal",
            custom_action_param=json.dumps({"max_steps": 10, "hint": "close popup"}),
        ),
    )
    assert ok is True
    assert escape_calls == [("StuckModal", {"max_steps": 3, "hint": "close popup"})]
    assert esc.invocations == 1

    # Registration helper
    fake_res = _FakeResource()
    registered = register_patchwork_extensions(
        fake_res,
        grounding=_FakeGrounding(),
        decision_engine=_FakeDecisionEngine(),
        escape_handler=_escape_handler,
        maa_module=fake_maa,
    )
    assert registered == ["PatchworkGrounding", "PatchworkDecision", "PatchworkLiveEscape"]
    assert "PatchworkGrounding" in fake_res.custom_recognitions
    assert "PatchworkDecision" in fake_res.custom_recognitions
    assert "PatchworkLiveEscape" in fake_res.custom_actions


# ---------------------------------------------------------------------------
# 4. Bi-Directional Schema Converter Tests
# ---------------------------------------------------------------------------


def test_pipeline_schema_converter_round_trip_all_types() -> None:
    macro: dict[str, Any] = {
        "nodes": {
            "Entry": {
                "match": {"type": "direct"},
                "action": {"type": "click", "target": [100, 200, 40, 40], "target_offset": [0, 0, 0, 0]},
                "next": ["CheckBanner"],
                "interrupt": ["DismissPopup"],
                "on_error": ["LiveEscape"],
                "timeout": 15000,
            },
            "CheckBanner": {
                "match": {
                    "type": "template",
                    "templates": ["banner_ok.png"],
                    "roi": [10, 20, 300, 120],
                    "threshold": 0.85,
                    "green_mask": True,
                },
                "action": {"type": "swipe", "begin": [200, 400, 10, 10], "end": [200, 100, 10, 10], "duration": 350},
                "next": ["MatchIcon"],
            },
            "MatchIcon": {
                "match": {
                    "type": "feature",
                    "templates": ["icon_star.png"],
                    "detector": "SIFT",
                    "count": 6,
                    "ratio": 0.6,
                },
                "action": {"type": "key", "key": 13},
                "next": ["CheckColor"],
            },
            "CheckColor": {
                "match": {
                    "type": "color",
                    "lower": [200, 10, 10],
                    "upper": [255, 60, 60],
                    "method": 4,
                    "connected": True,
                },
                "action": {"type": "type_text", "input_text": "hello world"},
                "next": ["ReadLabel"],
            },
            "ReadLabel": {
                "match": {
                    "type": "ocr",
                    "expected": "Confirm",
                    "replace": [["0", "O"]],
                    "only_rec": False,
                },
                "action": {"type": "scroll", "dx": 0, "dy": -120},
                "next": ["CompositeCheck"],
            },
            "CompositeCheck": {
                "match": {
                    "type": "all",
                    "all_of": [
                        {"type": "any", "any_of": ["CheckBanner", "ReadLabel"]},
                        {"type": "vlm_ground", "target": "Submit button", "box_px": 24},
                    ],
                },
                "action": {"type": "wait_freeze", "time": 500, "threshold": 0.95},
                "next": ["RouteState"],
            },
            "RouteState": {
                "match": {
                    "type": "vlm_decision",
                    "expected_state": "menu_ui",
                    "min_score": 4.0,
                },
                "action": {"type": "noop"},
            },
            "LiveEscape": {
                "match": {"type": "direct"},
                "action": {"type": "live_escape", "max_steps": 3},
            },
        }
    }

    maa_pipeline = PipelineSchemaConverter.patchwork_to_maa_pipeline(macro)
    assert maa_pipeline["Entry"]["recognition"] == "DirectHit"
    assert maa_pipeline["Entry"]["action"] == "Click"
    assert maa_pipeline["Entry"]["next"] == ["CheckBanner"]
    assert maa_pipeline["Entry"]["interrupt"] == ["DismissPopup"]
    assert maa_pipeline["Entry"]["on_error"] == ["LiveEscape"]

    assert maa_pipeline["CheckBanner"]["recognition"] == "TemplateMatch"
    assert maa_pipeline["CheckBanner"]["template"] == ["banner_ok.png"]
    assert maa_pipeline["CheckBanner"]["action"] == "Swipe"

    assert maa_pipeline["MatchIcon"]["recognition"] == "FeatureMatch"
    assert maa_pipeline["MatchIcon"]["detector"] == "SIFT"
    assert maa_pipeline["MatchIcon"]["action"] == "ClickKey"

    assert maa_pipeline["CheckColor"]["recognition"] == "ColorMatch"
    assert maa_pipeline["CheckColor"]["connected"] is True
    assert maa_pipeline["CheckColor"]["action"] == "InputText"
    assert maa_pipeline["CheckColor"]["input_text"] == "hello world"

    assert maa_pipeline["ReadLabel"]["recognition"] == "OCR"
    assert maa_pipeline["ReadLabel"]["action"] == "Scroll"

    assert maa_pipeline["CompositeCheck"]["recognition"] == "And"
    assert maa_pipeline["CompositeCheck"]["all_of"][0]["recognition"] == "Or"
    assert maa_pipeline["CompositeCheck"]["all_of"][1]["custom_recognition"] == "PatchworkGrounding"
    assert maa_pipeline["CompositeCheck"]["wait_freezes"] == {"time": 500, "threshold": 0.95}

    assert maa_pipeline["RouteState"]["recognition"] == "Custom"
    assert maa_pipeline["RouteState"]["custom_recognition"] == "PatchworkDecision"
    assert maa_pipeline["LiveEscape"]["action"] == "Custom"
    assert maa_pipeline["LiveEscape"]["custom_action"] == "PatchworkLiveEscape"

    # Round-trip back to Patchwork macro and again to Maa pipeline
    restored_macro = PipelineSchemaConverter.maa_to_patchwork_macro(maa_pipeline)
    assert restored_macro == macro
    assert PipelineSchemaConverter.patchwork_to_maa_pipeline(restored_macro) == maa_pipeline


def test_pipeline_schema_converter_supports_nested_maa_v2_nodes() -> None:
    maa_v2 = {
        "NestedNode": {
            "recognition": {
                "type": "OCR",
                "param": {"expected": "Ready", "only_rec": True},
            },
            "action": {
                "type": "Click",
                "param": {"target": [10, 20, 30, 40]},
            },
            "next": "DoneNode",
        }
    }
    macro = PipelineSchemaConverter.maa_to_patchwork_macro(maa_v2)
    node = macro["nodes"]["NestedNode"]
    assert node["match"] == {"type": "ocr", "expected": "Ready", "only_rec": True}
    assert node["action"] == {"type": "click", "target": [10, 20, 30, 40]}
    assert node["next"] == ["DoneNode"]
