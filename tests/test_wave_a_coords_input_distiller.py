"""Wave A unit tests: typed coordinates, Win32 SendInput HAL, Skill Distiller, and 7-tier grounding."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
import pytest

from patchwork_use.adapters import input_win32 as input_win32_mod
from patchwork_use.adapters.input_win32 import (
    INPUT,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_VIRTUALDESK,
    Win32SendInputDriver,
    check_uipi_compatibility,
    cubic_bezier_points,
    virtual_desktop_to_abs65535,
)
from patchwork_use.adapters.win32_desktop import Win32DesktopAdapter, Win32DesktopConfig
from patchwork_use.core.coords import (
    ContentViewportPx,
    CoordTransform,
    MonitorLocalPx,
    Normalized1000,
    RelativeAnchor,
    VirtualDesktopBounds,
    VirtualDesktopPx,
    WindowClientPx,
    detect_content_viewport,
    localized_roi_mad,
)
from patchwork_use.core.distiller import (
    LearnedAnchorCache,
    compute_image_phash,
    hamming_distance,
    match_patch_ncc,
)
from patchwork_use.core.grounding import (
    AutoCoordinateResolver,
    GroundingResult,
)
from patchwork_use.core.protocol import ActionSpec, SomBox


def _make_textured_ui_frame(size: tuple[int, int] = (640, 360), seed: int = 7) -> Image.Image:
    """Create a deterministic synthetic UI screenshot with distinct local patterns."""
    rng = np.random.default_rng(seed)
    base = rng.integers(25, 45, size=(size[1], size[0], 3), dtype=np.uint8)
    img = Image.fromarray(base, mode="RGB")
    draw = ImageDraw.Draw(img)
    # Distinct button at roughly (480, 270) -> norm (750, 750)
    draw.rectangle((440, 245, 520, 295), fill=(40, 140, 220), outline=(240, 240, 255), width=3)
    draw.line((452, 270, 508, 270), fill=(255, 255, 255), width=4)
    draw.line((480, 255, 480, 285), fill=(255, 220, 40), width=4)
    # Secondary badge in top-left
    draw.ellipse((40, 30, 110, 100), fill=(200, 60, 80), outline=(255, 255, 255), width=2)
    return img


# ---------------------------------------------------------------------------
# 1. Coordinates & Localized ROI MAD
# ---------------------------------------------------------------------------


def test_normalized1000_from_yx_and_clamping() -> None:
    pt = Normalized1000.from_yx(250, 750)
    assert (pt.x_norm, pt.y_norm) == (750, 250)

    clamped = Normalized1000.from_yx(1400, -40)
    assert (clamped.x_norm, clamped.y_norm) == (0, 1000)


def test_negative_multimonitor_coord_transform_and_abs65535() -> None:
    # Left monitor [-1920..0), primary monitor [0..1920) -> total 3840x1080
    bounds = VirtualDesktopBounds(left=-1920, top=0, width=3840, height=1080)
    tx = CoordTransform(
        virtual_bounds=bounds,
        monitor_id=1,
        monitor_origin=(-1920, 0),
        dpi_scale=1.0,
        window_hwnd=42,
        window_rect=(-1920, 0, 1920, 1080),
        content_rect=(160, 90, 1600, 900),
    )

    center = Normalized1000(500, 500)
    c_pt = tx.norm_to_content(center)
    assert isinstance(c_pt, ContentViewportPx)
    assert (c_pt.x, c_pt.y) == (800, 450)

    w_pt = tx.content_to_window(c_pt)
    assert isinstance(w_pt, WindowClientPx)
    assert (w_pt.x, w_pt.y) == (960, 540)

    v_pt = tx.window_to_virtual(w_pt)
    assert isinstance(v_pt, VirtualDesktopPx)
    assert (v_pt.x, v_pt.y) == (-960, 540)

    # Round-trip back to Normalized1000
    rt = tx.virtual_to_norm(v_pt)
    assert (rt.x_norm, rt.y_norm) == (500, 500)

    # RelativeAnchor -> WindowClientPx -> Normalized1000
    anchor = RelativeAnchor(anchor_box=(160, 90, 1760, 990), dx_pct=0.25, dy_pct=0.75)
    a_norm = tx.anchor_to_norm(anchor)
    assert (a_norm.x_norm, a_norm.y_norm) == (250, 750)

    # Virtual desktop edges & midpoint in Win32 0..65535 absolute space
    assert virtual_desktop_to_abs65535(-1920, 0, bounds) == (0, 0)
    assert virtual_desktop_to_abs65535(1919, 1079, bounds) == (65535, 65535)
    mid_ax, mid_ay = virtual_desktop_to_abs65535(-960, 540, bounds)
    assert 16300 <= mid_ax <= 16500
    assert 32700 <= mid_ay <= 32900


@pytest.mark.parametrize("dpi_scale", [1.0, 1.25, 1.5, 2.0])
def test_per_monitor_v2_dpi_scales_roundtrip(dpi_scale: float) -> None:
    bounds = VirtualDesktopBounds(left=-2560, top=0, width=5120, height=1440)
    tx = CoordTransform(
        virtual_bounds=bounds,
        monitor_id=2,
        monitor_origin=(-2560, 0),
        dpi_scale=dpi_scale,
        window_hwnd=100,
        window_rect=(-2560, 0, 2560, 1440),
    )
    src = Normalized1000(600, 400)
    mon_pt = tx.norm_to_monitor(src)
    assert isinstance(mon_pt, MonitorLocalPx)
    assert mon_pt.dpi_scale == dpi_scale
    rt = tx.monitor_to_norm(mon_pt)
    assert abs(rt.x_norm - src.x_norm) <= 1
    assert abs(rt.y_norm - src.y_norm) <= 1


def test_detect_content_viewport_letterbox_and_pillarbox() -> None:
    # 1000x600 image with 50px top/bottom letterbox and 100px left/right pillarbox
    img = Image.new("RGB", (1000, 600), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle((100, 50, 899, 549), fill=(60, 80, 110))

    rect = detect_content_viewport(img, black_threshold=12)
    assert rect == (100, 50, 800, 500)

    # All-black frame returns full image bounds safely
    black = Image.new("RGB", (320, 180), (0, 0, 0))
    assert detect_content_viewport(black) == (0, 0, 320, 180)


def test_localized_roi_mad_ignores_animated_background() -> None:
    before = _make_textured_ui_frame((640, 360), seed=11)
    # Animated background far away from button at (750, 750)
    after_bg_only = before.copy()
    draw = ImageDraw.Draw(after_bg_only)
    draw.rectangle((0, 0, 260, 200), fill=(250, 250, 250))

    mad_button_unchanged = localized_roi_mad(before, after_bg_only, 750, 750, radius_px=40)
    mad_bg_region = localized_roi_mad(before, after_bg_only, 150, 150, radius_px=40)
    assert mad_button_unchanged == 0.0
    assert mad_bg_region > 50.0


# ---------------------------------------------------------------------------
# 2. Win32 SendInput HAL
# ---------------------------------------------------------------------------


def test_sendinput_key_chord_releases_modifiers_on_exception() -> None:
    call_idx = 0

    def flaky_send(packets: list[INPUT]) -> int:
        nonlocal call_idx
        call_idx += 1
        # Fail on the 3rd key down (e.g. 'C' after CTRL + SHIFT pressed)
        if call_idx == 3:
            raise RuntimeError("simulated SendInput failure")
        return len(packets)

    driver = Win32SendInputDriver(dry_run=True, send_input_fn=flaky_send)
    with pytest.raises(RuntimeError, match="simulated SendInput failure"):
        driver.key_chord(["CTRL", "SHIFT", "C"])

    ops = [(ev["op"], ev["key"]) for ev in driver.recorded_events]
    # CTRL down, SHIFT down, C down (raised), then finally releases SHIFT up, CTRL up in reverse!
    assert ops == [
        ("key_chord_down", "CTRL"),
        ("key_chord_down", "SHIFT"),
        ("key_chord_down", "C"),
        ("key_chord_up", "SHIFT"),
        ("key_chord_up", "CTRL"),
    ]
    # Verify KEYEVENTF_KEYUP bit on release packets
    assert driver.recorded_events[-2]["packets"][0]["dwFlags"] & KEYEVENTF_KEYUP
    assert driver.recorded_events[-1]["packets"][0]["dwFlags"] & KEYEVENTF_KEYUP


def test_sendinput_type_unicode_cjk_and_emoji_surrogates() -> None:
    driver = Win32SendInputDriver(dry_run=True)
    text = "你好🚀!"
    res = driver.type_unicode(text)
    assert res["ok"] is True
    # '你' (1), '好' (1), '🚀' (2 UTF-16 surrogates), '!' (1) => 5 UTF-16 code units
    assert res["utf16_units"] == 5
    assert len(driver.recorded_events) == 5
    for ev in driver.recorded_events:
        assert ev["op"] == "type_unicode_unit"
        down_pkt, up_pkt = ev["packets"]
        assert down_pkt["dwFlags"] == KEYEVENTF_UNICODE
        assert up_pkt["dwFlags"] == (KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)


def test_sendinput_drag_bezier_extended_keys_and_background_messages() -> None:
    bounds = VirtualDesktopBounds(left=-1920, top=0, width=3840, height=1080)
    driver = Win32SendInputDriver(dry_run=True, virtual_bounds=bounds)

    pts = cubic_bezier_points((100.0, 200.0), (500.0, 400.0), steps=12)
    assert len(pts) == 13
    assert pts[0] == (100.0, 200.0)
    assert pts[-1] == (500.0, 400.0)

    drag_res = driver.drag_bezier(-1000, 200, -400, 600, steps=8, duration_ms=120)
    assert drag_res["ok"] is True
    assert drag_res["steps"] == 8
    ops = [ev["op"] for ev in driver.recorded_events]
    assert ops[0] == "drag_bezier_down"
    assert ops[-1] == "drag_bezier_up"
    assert ops.count("drag_bezier_move") == 8
    first_mv_flags = driver.recorded_events[0]["packets"][0]["dwFlags"]
    assert first_mv_flags & MOUSEEVENTF_ABSOLUTE
    assert first_mv_flags & MOUSEEVENTF_VIRTUALDESK
    assert driver.recorded_events[0]["packets"][1]["dwFlags"] == MOUSEEVENTF_LEFTDOWN
    assert driver.recorded_events[-1]["packets"][1]["dwFlags"] == MOUSEEVENTF_LEFTUP

    # Extended key flag on arrow key
    driver.recorded_events.clear()
    key_res = driver.key_scancode("LEFT", hold_ms=40)
    assert key_res["ok"] is True
    assert driver.recorded_events[0]["packets"][0]["dwFlags"] & KEYEVENTF_EXTENDEDKEY

    # Tier S3 PostMessage / SendMessage background click
    driver.recorded_events.clear()
    pm_res = driver.post_message_click(hwnd=999, client_x=320, client_y=240, button="right")
    sm_res = driver.send_message_click(hwnd=999, client_x=100, client_y=50, button="left")
    assert pm_res["ok"] is True and pm_res["lparam"] == ((240 << 16) | 320)
    assert sm_res["ok"] is True and sm_res["lparam"] == ((50 << 16) | 100)
    assert [ev["op"] for ev in driver.recorded_events] == ["post_message_click", "send_message_click"]


def test_check_uipi_compatibility_detects_elevation_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(input_win32_mod, "is_process_elevated", lambda: False)
    monkeypatch.setattr(input_win32_mod, "_is_hwnd_process_elevated", lambda _hwnd: (True, 4321))
    res = check_uipi_compatibility(12345)
    assert res["ok"] is False
    assert res["reason"] == "ERR_UIPI_ELEVATION_MISMATCH"
    assert res["pid"] == 4321

    monkeypatch.setattr(input_win32_mod, "is_process_elevated", lambda: True)
    ok_res = check_uipi_compatibility(12345)
    assert ok_res["ok"] is True


# ---------------------------------------------------------------------------
# 3. Skill Distiller & LearnedAnchorCache
# ---------------------------------------------------------------------------


def test_learned_anchor_cache_promote_fast_lookup_drift_invalidation_and_export(tmp_path: Path) -> None:
    frame = _make_textured_ui_frame((640, 360), seed=21)
    h1 = compute_image_phash(frame)
    assert len(h1) == 16
    assert hamming_distance(h1, h1) == 0

    cache = LearnedAnchorCache(tmp_path / "anchors", max_consecutive_misses=3)
    anchor = cache.promote(
        "Confirm Button",
        frame,
        750,
        750,
        patch_size=48,
        roi_pad_norm=120,
        uia_name="BtnConfirm",
        ocr_text="Confirm",
    )
    assert Path(anchor.patch_path).is_file()

    # Verify raw NCC directly
    with Image.open(anchor.patch_path) as patch_im:
        matched, score, cx, cy = match_patch_ncc(frame, patch_im, roi_norm=anchor.roi_norm)
    assert matched is True
    assert score > 0.95
    assert abs(cx - 750) <= 5 and abs(cy - 750) <= 5

    # Warm lookup latency check (<5ms typical; generous 50ms ceiling for CI jitter, plus verify hit)
    t0 = time.perf_counter()
    hit = cache.lookup("Confirm Button", frame)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert hit is not None
    assert hit.hit_count == 1
    assert hit.miss_count == 0
    assert abs(hit.x_norm - 750) <= 5 and abs(hit.y_norm - 750) <= 5
    assert elapsed_ms < 50.0

    # Export MaaFramework pipeline node and Patchwork macro node
    maa_node = cache.export_maa_pipeline_node(hit)
    assert "confirm_button" in maa_node
    assert maa_node["confirm_button"]["action"] == "Click"
    macro_node = cache.export_patchwork_macro_node(hit)
    assert macro_node["kind"] == "click_anchor"
    assert macro_node["target_key"] == "confirm button"

    # Simulate UI redesign / completely different screen -> 3 consecutive misses auto-invalidate!
    redesigned = Image.new("RGB", (640, 360), (240, 240, 240))
    draw = ImageDraw.Draw(redesigned)
    for x in range(0, 640, 20):
        draw.line((x, 0, x, 360), fill=(10, 10, 10), width=5)

    assert cache.lookup("Confirm Button", redesigned) is None
    assert cache.get("Confirm Button") is not None
    assert cache.lookup("Confirm Button", redesigned) is None
    assert cache.get("Confirm Button") is not None
    assert cache.lookup("Confirm Button", redesigned) is None
    # Invalidated after 3rd miss
    assert cache.get("Confirm Button") is None


# ---------------------------------------------------------------------------
# 4. AutoCoordinateResolver 7-tier cascade + coarse-to-fine ROI zoom
# ---------------------------------------------------------------------------


class _FakeRoboticsClient:
    def __init__(self, responses: list[GroundingResult]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[Any, str]] = []

    def is_available(self) -> bool:
        return True

    def ground(self, image: Any, target_desc: str) -> GroundingResult:
        self.calls.append((image, target_desc))
        return self._responses.pop(0)


class _FakeDeixisClient:
    def __init__(self, result: GroundingResult) -> None:
        self._result = result

    def is_available(self) -> bool:
        return True

    def ground(self, image: Any, target_desc: str) -> GroundingResult:
        return self._result


def test_auto_coordinate_resolver_seven_tier_cascade_and_roi_zoom(tmp_path: Path) -> None:
    frame = _make_textured_ui_frame((640, 360), seed=33)

    # Tier 0: Anchor cache hit
    cache = LearnedAnchorCache(tmp_path / "cache")
    cache.promote("Confirm Button", frame, 750, 750)
    r0 = AutoCoordinateResolver(anchor_cache=cache).resolve(image=frame, target_desc="Confirm Button")
    assert r0.ok is True and r0.tier == "anchor_cache"

    # Tier 1: UIA provider hit
    r1 = AutoCoordinateResolver(uia_provider=lambda _desc: (310, 420)).resolve(
        image=frame, target_desc="Settings"
    )
    assert r1.ok is True and r1.tier == "uia" and (r1.x_norm, r1.y_norm) == (310, 420)

    # Tier 2: Template provider hit
    r2 = AutoCoordinateResolver(
        uia_provider=lambda _desc: None,
        template_provider=lambda _img, _desc: (615, 225),
    ).resolve(image=frame, target_desc="Close")
    assert r2.ok is True and r2.tier == "template" and (r2.x_norm, r2.y_norm) == (615, 225)

    # Tier 3: OCR provider hit
    r3 = AutoCoordinateResolver(
        template_provider=lambda _img, _desc: None,
        ocr_provider=lambda _img, _desc: (120, 880),
    ).resolve(image=frame, target_desc="Accept")
    assert r3.ok is True and r3.tier == "ocr" and (r3.x_norm, r3.y_norm) == (120, 880)

    # Tier 4: SoM box hit
    som_boxes = [SomBox("B1", "Deploy", 200, 400, 400, 600, coord_space="norm")]
    r4 = AutoCoordinateResolver().resolve(image=frame, target_desc="Deploy", som_boxes=som_boxes)
    assert r4.ok is True and r4.tier == "som" and (r4.x_norm, r4.y_norm) == (300, 500)

    # Tier 5: Robotics-ER 2 with two-stage coarse-to-fine ROI zoom
    # Coarse hit at (500, 500) with half_span=100 -> ROI [400..600, 400..600]
    # Fine hit at (750, 250) inside ROI -> global (400 + 200*0.75, 400 + 200*0.25) = (550, 450)
    fake_robotics: Any = _FakeRoboticsClient(
        [
            GroundingResult(ok=True, x_norm=500, y_norm=500, tier="robotics_er2", latency_ms=10.0),
            GroundingResult(ok=True, x_norm=750, y_norm=250, tier="robotics_er2", latency_ms=8.0),
        ]
    )
    r5 = AutoCoordinateResolver(
        robotics_client=fake_robotics,
        enable_roi_zoom=True,
        roi_zoom_half_span_norm=100,
    ).resolve(image=frame, target_desc="Tiny Icon")
    assert r5.ok is True
    assert r5.tier == "robotics_er2_zoom"
    assert (r5.x_norm, r5.y_norm) == (550, 450)
    assert len(fake_robotics.calls) == 2
    assert isinstance(fake_robotics.calls[1][0], bytes)  # crop_roi_hd JPEG bytes

    # Tier 6a: Deixis fallback
    fake_deixis: Any = _FakeDeixisClient(
        GroundingResult(ok=True, x_norm=810, y_norm=190, tier="deixis", latency_ms=15.0)
    )
    r6a = AutoCoordinateResolver(deixis_client=fake_deixis).resolve(image=frame, target_desc="Menu")
    assert r6a.ok is True and r6a.tier == "deixis" and (r6a.x_norm, r6a.y_norm) == (810, 190)

    # Tier 6b: Direct fallback
    r6b = AutoCoordinateResolver().resolve(x_norm=999, y_norm=1)
    assert r6b.ok is True and r6b.tier == "direct" and (r6b.x_norm, r6b.y_norm) == (999, 1)


# ---------------------------------------------------------------------------
# 5. Win32DesktopAdapter upgraded SendInput wiring
# ---------------------------------------------------------------------------


def test_win32_desktop_adapter_all_input_actions_dry_run() -> None:
    adapter = Win32DesktopAdapter(Win32DesktopConfig(window_title="Test App", dry_run=True))
    assert adapter.attach(dry_run=True)["ok"] is True

    actions: list[ActionSpec] = [
        ActionSpec(kind="click", params={"x_norm": 500, "y_norm": 500}),
        ActionSpec(kind="key", params={"vk_name": "ESC", "hold_ms": 50}),
        ActionSpec(kind="drag", params={"x1_norm": 100, "y1_norm": 100, "x2_norm": 800, "y2_norm": 700, "steps": 6}),
        ActionSpec(kind="scroll", params={"delta": -3, "x_norm": 500, "y_norm": 500}),
        ActionSpec(kind="relative_move", params={"dx": 40, "dy": -20, "steps": 4}),
    ]
    for spec in actions:
        res = adapter.send_input(spec)
        assert res.ok is True and res.dry_run is True

    # Also verify type_text and key_chord dispatch
    type_spec: Any = ActionSpec(kind="type_text", params={"text": "Hello 世界"})  # type: ignore[arg-type]
    chord_spec: Any = ActionSpec(kind="key_chord", params={"keys": ["CTRL", "A"]})  # type: ignore[arg-type]
    assert adapter.send_input(type_spec).ok is True
    assert adapter.send_input(chord_spec).ok is True
    assert len(adapter.input_driver.recorded_events) > 10
