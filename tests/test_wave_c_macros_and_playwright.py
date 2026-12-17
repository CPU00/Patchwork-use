"""Wave C tests: zero-dep MacroGraph, visual/semantic recognizers, and PlaywrightAdapter."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from patchwork_use.adapters.playwright_adapter import PlaywrightAdapter, PlaywrightConfig
from patchwork_use.core.arbitrator import MODE_REPAIR, PatchworkArbitrator
from patchwork_use.core.config import PatchworkConfig
from patchwork_use.core.input_guard import DryRunInputBackend
from patchwork_use.core.protocol import ActionSpec, FramePacket
from patchwork_use.macros import (
    ColorMatchRecognizer,
    DirectHitRecognizer,
    FeatureMatchRecognizer,
    LogicalAndRecognizer,
    LogicalOrRecognizer,
    MacroActionSpec,
    MacroGraph,
    MacroNode,
    MacroRunner,
    MacroSkillAdapter,
    MockOcrBackend,
    MockUiaProvider,
    OcrBox,
    OcrRecognizer,
    TemplateMatchRecognizer,
    UiaElement,
    UiaRecognizer,
    VlmDecisionRecognizer,
    WaitFreezeSpec,
)


class _SequenceFrameSource:
    """Deterministic FrameSource returning a sequence of PIL images."""

    def __init__(self, images: list[Image.Image]) -> None:
        self._images = list(images)
        self._idx = 0

    def grab(self) -> FramePacket | None:
        if self._idx >= len(self._images):
            return None
        img = self._images[self._idx]
        self._idx += 1
        w, h = img.size
        return FramePacket(
            image=img,
            timestamp_ms=1_700_000_000_000 + self._idx * 100,
            source_label=f"seq:{self._idx}",
            width=w,
            height=h,
        )


class _SimClock:
    """Deterministic virtual clock so WaitFreeze/timeout tests run instantaneously."""

    def __init__(self) -> None:
        self.now_s = 0.0

    def __call__(self) -> float:
        return self.now_s

    def sleep(self, dt: float) -> None:
        self.now_s += max(0.0, dt)


def _make_patterned_patch(size: tuple[int, int] = (32, 24)) -> Image.Image:
    w, h = size
    img = Image.new("RGB", (w, h), (20, 40, 80))
    draw = ImageDraw.Draw(img)
    draw.rectangle([2, 2, w - 3, h - 3], outline=(245, 210, 40), width=2)
    draw.line([(4, 4), (w - 5, h - 5)], fill=(230, 60, 50), width=2)
    draw.ellipse([w // 3, h // 4, (2 * w) // 3, (3 * h) // 4], fill=(80, 220, 140))
    return img


def test_template_match_pure_numpy_exact_roi_threshold_and_green_mask() -> None:
    canvas = Image.new("RGB", (200, 120), (15, 20, 30))
    patch = _make_patterned_patch((32, 24))
    canvas.paste(patch, (110, 60))

    rec = TemplateMatchRecognizer([patch], threshold=0.95, prefer_cv2=False)
    hit = rec.match(canvas)
    assert hit.ok is True
    assert hit.kind == "template"
    assert hit.detail["backend"] == "numpy"
    assert hit.score >= 0.99
    assert hit.box_px == (110, 60, 142, 84)

    # ROI covering right half (x_norm 500..1000 -> x_px 100..200) must preserve global coordinates
    rec_roi = TemplateMatchRecognizer([patch], roi_norm=(500, 400, 1000, 900), threshold=0.95, prefer_cv2=False)
    hit_roi = rec_roi.match(canvas)
    assert hit_roi.ok is True
    assert hit_roi.box_px == (110, 60, 142, 84)

    # ROI in top-left corner where patch is absent must fail
    rec_miss = TemplateMatchRecognizer([patch], roi_norm=(0, 0, 450, 450), threshold=0.82, prefer_cv2=False)
    hit_miss = rec_miss.match(canvas)
    assert hit_miss.ok is False
    assert hit_miss.box_px is None

    # Green chroma-key mask ignores pure-green border pixels in template
    masked_tmpl = patch.copy()
    draw = ImageDraw.Draw(masked_tmpl)
    draw.rectangle([0, 0, 5, 5], fill=(0, 255, 0))
    rec_green = TemplateMatchRecognizer([masked_tmpl], threshold=0.95, green_mask=True, prefer_cv2=False)
    hit_green = rec_green.match(canvas)
    assert hit_green.ok is True
    assert hit_green.box_px == (110, 60, 142, 84)


def test_feature_match_graceful_when_opencv_unavailable() -> None:
    canvas = Image.new("RGB", (120, 80), (10, 10, 10))
    patch = _make_patterned_patch((24, 24))
    rec = FeatureMatchRecognizer([patch], _force_unavailable=True)
    hit = rec.match(canvas)
    assert hit.ok is False
    assert hit.kind == "feature"
    assert hit.detail["reason"] == "OPENCV_UNAVAILABLE"


def test_color_match_and_logical_combinators() -> None:
    img = Image.new("RGB", (200, 100), (10, 10, 10))
    draw = ImageDraw.Draw(img)
    draw.rectangle([100, 20, 180, 80], fill=(220, 40, 40))

    red_rec = ColorMatchRecognizer((200, 0, 0), (255, 80, 80), roi_norm=(500, 0, 1000, 1000), min_ratio=0.30)
    hit_red = red_rec.match(img)
    assert hit_red.ok is True
    assert hit_red.kind == "color"
    assert hit_red.box_px == (100, 20, 181, 81)

    blue_rec = ColorMatchRecognizer((0, 0, 200), (60, 60, 255), min_ratio=0.05)
    assert blue_rec.match(img).ok is False

    and_ok = LogicalAndRecognizer([DirectHitRecognizer(), red_rec]).match(img)
    assert and_ok.ok is True
    assert and_ok.kind == "and"

    and_fail = LogicalAndRecognizer([red_rec, blue_rec]).match(img)
    assert and_fail.ok is False

    or_ok = LogicalOrRecognizer([blue_rec, red_rec]).match(img)
    assert or_ok.ok is True
    assert or_ok.kind == "or"
    assert or_ok.box_px == (100, 20, 181, 81)


def test_ocr_recognizer_spatial_relations_and_uia_and_vlm() -> None:
    img = Image.new("RGB", (400, 200), (30, 30, 30))
    backend = MockOcrBackend(
        [
            OcrBox(text="Username", box_px=(20, 40, 120, 70), score=0.98),
            OcrBox(text="alice", box_px=(140, 42, 230, 68), score=0.95),
            OcrBox(text="Submit", box_px=(30, 110, 130, 145), score=0.99),
            OcrBox(text="Cancel", box_px=(260, 110, 360, 145), score=0.97),
        ]
    )

    right_rec = OcrRecognizer(
        ["alice"],
        backend,
        relation="right_of",
        anchor_text="Username",
    )
    hit_right = right_rec.match(img)
    assert hit_right.ok is True
    assert hit_right.label == "alice"
    assert hit_right.box_px == (140, 42, 230, 68)

    below_rec = OcrRecognizer(
        [r"^Sub.*$"],
        backend,
        regex=True,
        relation="below",
        anchor_text="Username",
    )
    hit_below = below_rec.match(img)
    assert hit_below.ok is True
    assert hit_below.label == "Submit"

    wrong_rel = OcrRecognizer(["Username"], backend, relation="right_of", anchor_text="alice")
    assert wrong_rel.match(img).ok is False

    uia_prov = MockUiaProvider(
        [
            UiaElement(name="Deploy", control_type="Button", box_px=(50, 60, 150, 95), automation_id="btn_deploy"),
        ]
    )
    uia_rec = UiaRecognizer(name="Deploy", control_type="Button", automation_id="btn_deploy", provider=uia_prov)
    uia_hit = uia_rec.match(img)
    assert uia_hit.ok is True
    assert uia_hit.kind == "uia"
    assert uia_hit.box_px == (50, 60, 150, 95)

    vlm_rec = VlmDecisionRecognizer(
        lambda _im: {"state": "ready", "score": 0.91, "box_px": [10, 20, 50, 60]},
        expected_key="state",
        expected_value="ready",
        min_score=0.8,
    )
    vlm_hit = vlm_rec.match(img)
    assert vlm_hit.ok is True
    assert vlm_hit.kind == "vlm"
    assert vlm_hit.box_px == (10, 20, 50, 60)


def test_macro_runner_wait_freeze_barrier() -> None:
    # Frame 0 matches entry; frames 1..2 animate (high MAD); frames 3..7 are identical (stable >= 150ms)
    base = Image.new("RGB", (128, 72), (20, 20, 20))
    anim1 = Image.new("RGB", (128, 72), (220, 220, 220))
    anim2 = Image.new("RGB", (128, 72), (40, 40, 40))
    stable = Image.new("RGB", (128, 72), (100, 100, 100))

    src = _SequenceFrameSource([base, anim1, anim2, stable, stable, stable, stable, stable])
    inp = DryRunInputBackend(128, 72)
    clock = _SimClock()

    graph = MacroGraph(
        entry="click_go",
        nodes={
            "click_go": MacroNode(
                name="click_go",
                recognizer=DirectHitRecognizer(),
                action=MacroActionSpec(kind="click"),
                wait_freeze=WaitFreezeSpec(
                    duration_ms=150,
                    mad_threshold=1.5,
                    timeout_ms=1000,
                    poll_interval_ms=50,
                ),
            )
        },
    )
    runner = MacroRunner(src, inp, clock_fn=clock, sleep_fn=clock.sleep)
    res = runner.run(graph)
    assert res.ok is True
    assert res.visited_nodes == ["click_go"]
    assert len(inp.records) == 1


def test_macro_runner_interrupt_mid_graph_preserves_next_state() -> None:
    # Colors distinguish scenes:
    # - Red frame -> step1 matches, transitions to next=['step2']
    # - Yellow frame -> global interrupt 'dismiss_popup' fires WITHOUT losing next=['step2']
    # - Blue frame -> step2 matches and completes graph
    red_frame = Image.new("RGB", (200, 100), (220, 20, 20))
    yellow_frame = Image.new("RGB", (200, 100), (235, 220, 20))
    blue_frame = Image.new("RGB", (200, 100), (20, 60, 230))

    src = _SequenceFrameSource([red_frame, yellow_frame, blue_frame])
    inp = DryRunInputBackend(200, 100)
    clock = _SimClock()

    graph = MacroGraph(
        entry="step1",
        interrupt=["dismiss_popup"],
        nodes={
            "step1": MacroNode(
                name="step1",
                recognizer=ColorMatchRecognizer((200, 0, 0), (255, 50, 50), min_ratio=0.5),
                action=MacroActionSpec(kind="click"),
                next_nodes=["step2"],
            ),
            "step2": MacroNode(
                name="step2",
                recognizer=ColorMatchRecognizer((0, 40, 200), (50, 90, 255), min_ratio=0.5),
                action=MacroActionSpec(kind="key", params={"vk_name": "ENTER"}),
            ),
            "dismiss_popup": MacroNode(
                name="dismiss_popup",
                recognizer=ColorMatchRecognizer((200, 200, 0), (255, 255, 50), min_ratio=0.5),
                action=MacroActionSpec(kind="click", params={"x_norm": 900, "y_norm": 100}),
            ),
        },
    )

    runner = MacroRunner(src, inp, clock_fn=clock, sleep_fn=clock.sleep)
    res = runner.run(graph)
    assert res.ok is True
    assert res.visited_nodes == ["step1", "step2"]
    assert res.interrupts_handled == ["dismiss_popup"]
    assert [r.kind for r in inp.records] == ["click_norm", "click_norm", "key_action"]


def test_macro_graph_from_json_and_on_error_escalation_into_arbitrator(tmp_path: Path) -> None:
    graph_doc = {
        "entry": "open_panel",
        "nodes": {
            "open_panel": {
                "recognizer": {"type": "direct"},
                "action": {"kind": "click"},
                "next_nodes": ["missing_button"],
            },
            "missing_button": {
                "recognizer": {
                    "type": "color",
                    "lower_rgb": [240, 0, 240],
                    "upper_rgb": [255, 20, 255],
                    "min_ratio": 0.5,
                },
                "action": {"kind": "click"},
                "on_error": ["recover_live"],
                "timeout_ms": 60,
            },
        },
    }
    json_path = tmp_path / "routine.json"
    json_path.write_text(json.dumps(graph_doc), encoding="utf-8")

    loaded = MacroGraph.from_json_file(json_path)
    black_frames = [Image.new("RGB", (160, 90), (0, 0, 0)) for _ in range(10)]
    src = _SequenceFrameSource(black_frames)
    inp = DryRunInputBackend(160, 90)
    clock = _SimClock()

    adapter = MacroSkillAdapter(
        {"routine": loaded},
        frame_source=src,
        input_backend=inp,
        poll_interval_ms=25,
        clock_fn=clock,
        sleep_fn=clock.sleep,
    )
    assert adapter.attach(dry_run=True)["ok"] is True
    assert adapter.list_skills() == ["routine"]

    cfg = PatchworkConfig(incident_root=tmp_path / "incidents")
    arb = PatchworkArbitrator(cfg=cfg, adapter=adapter, input_backend=inp)

    run_res = adapter.run_skill("routine")
    assert run_res["ok"] is False
    assert run_res["escalated"] is True
    assert run_res["failed_node"] == "missing_button"

    events = adapter.poll_events()
    assert len(events) == 1
    assert events[0].kind == "on_error"
    assert events[0].node_name == "missing_button"

    handled = arb.handle_adapter_event(events[0])
    assert handled["ok"] is True
    assert arb.mode == MODE_REPAIR
    assert arb.last_incident_path is not None
    assert arb.last_incident_path.is_file()


class _MockLocator:
    def __init__(self, selector: str, log: list[tuple[str, Any]]) -> None:
        self._selector = selector
        self._log = log

    def click(self) -> None:
        self._log.append(("click_selector", self._selector))

    def fill(self, value: str) -> None:
        self._log.append(("fill_selector", (self._selector, value)))


class _MockMouse:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self._log = log

    def click(self, x: int, y: int, *, button: str = "left", click_count: int = 1) -> None:
        self._log.append(("mouse.click", (x, y, button, click_count)))

    def wheel(self, dx: int, dy: int) -> None:
        self._log.append(("mouse.wheel", (dx, dy)))

    def move(self, x: int, y: int) -> None:
        self._log.append(("mouse.move", (x, y)))

    def down(self) -> None:
        self._log.append(("mouse.down", None))

    def up(self) -> None:
        self._log.append(("mouse.up", None))


class _MockKeyboard:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self._log = log

    def press(self, key: str) -> None:
        self._log.append(("keyboard.press", key))


class _MockPlaywrightPage:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.mouse = _MockMouse(self.calls)
        self.keyboard = _MockKeyboard(self.calls)

    def goto(self, url: str) -> None:
        self.calls.append(("goto", url))

    def locator(self, selector: str) -> _MockLocator:
        return _MockLocator(selector, self.calls)

    def evaluate(self, expression: str) -> Any:
        if "querySelectorAll" in expression:
            return [
                {"label": "Sign In", "tag": "button", "x1": 100, "y1": 200, "x2": 240, "y2": 244},
                {"label": "Email", "tag": "input", "x": 100, "y": 120, "width": 300, "height": 36},
            ]
        self.calls.append(("evaluate", expression))
        return {"title": "Mock Page"}

    def screenshot(self, *, type: str = "png") -> bytes:
        _ = type
        img = Image.new("RGB", (1280, 720), (30, 40, 50))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


def test_playwright_adapter_dry_run_and_mock_page() -> None:
    # 1. Offline dry_run mode
    dry_adapter = PlaywrightAdapter(PlaywrightConfig(dry_run=True))
    assert dry_adapter.attach(dry_run=True)["ok"] is True
    assert dry_adapter.list_skills() == [
        "navigate",
        "click_selector",
        "fill_selector",
        "evaluate_js",
        "extract_som",
    ]
    assert dry_adapter.run_skill("navigate", {"url": "https://example.test"})["ok"] is True
    dry_pkt = dry_adapter.grab_frame_som()
    assert dry_pkt is not None
    assert len(dry_pkt.som_boxes) >= 1
    assert all(b.source == "dom" for b in dry_pkt.som_boxes)

    # 2. Missing playwright graceful degradation
    missing_adapter = PlaywrightAdapter(
        PlaywrightConfig(dry_run=False),
        _force_missing_playwright=True,
    )
    miss_res = missing_adapter.attach(dry_run=False)
    assert miss_res["ok"] is False
    assert miss_res["reason"] == "PLAYWRIGHT_NOT_INSTALLED"

    # 3. Mock Playwright page injection (DOM -> SomBox + semantic skills + send_input)
    mock_page = _MockPlaywrightPage()
    live_adapter = PlaywrightAdapter(PlaywrightConfig(dry_run=False), page=mock_page)
    att = live_adapter.attach(dry_run=False)
    assert att["ok"] is True
    assert att["attached_mode"] == "injected_page"

    assert live_adapter.run_skill("navigate", {"url": "https://example.test/login"})["ok"] is True
    assert live_adapter.run_skill("fill_selector", {"selector": "#email", "value": "user@example.test"})["ok"] is True
    assert live_adapter.run_skill("click_selector", {"selector": "button.submit"})["ok"] is True
    eval_res = live_adapter.run_skill("evaluate_js", {"expression": "document.title"})
    assert eval_res["ok"] is True
    assert eval_res["result"] == {"title": "Mock Page"}

    pkt = live_adapter.grab_frame_som()
    assert pkt is not None
    assert pkt.width == 1280 and pkt.height == 720
    assert len(pkt.som_boxes) == 2
    assert pkt.som_boxes[0].box_id == "D1"
    assert pkt.som_boxes[0].label == "Sign In"
    assert pkt.som_boxes[0].source == "dom"
    assert pkt.som_boxes[1].box_id == "D2"
    assert pkt.som_boxes[1].x2 == 400 and pkt.som_boxes[1].y2 == 156

    som_skill = live_adapter.run_skill("extract_som")
    assert som_skill["ok"] is True
    assert som_skill["som_count"] == 2

    assert live_adapter.send_input(ActionSpec(kind="click", params={"x_px": 150, "y_px": 220})).ok is True
    assert live_adapter.send_input(ActionSpec(kind="key", params={"key": "Enter"})).ok is True
    assert live_adapter.send_input(ActionSpec(kind="scroll", params={"delta": 240})).ok is True
    assert live_adapter.send_input(
        ActionSpec(kind="drag", params={"x1_px": 10, "y1_px": 20, "x2_px": 110, "y2_px": 120})
    ).ok is True

    call_kinds = [c[0] for c in mock_page.calls]
    assert "goto" in call_kinds
    assert "fill_selector" in call_kinds
    assert "click_selector" in call_kinds
    assert "mouse.click" in call_kinds
    assert "keyboard.press" in call_kinds
    assert "mouse.wheel" in call_kinds
    assert "mouse.down" in call_kinds and "mouse.up" in call_kinds
