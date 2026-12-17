"""Zero-key offline demo of the Layer-5 Actuation Fabric (Waves A, B, and C).

Demonstrates:
- Wave A: 6-space ``CoordTransform`` across a negative multi-monitor virtual desktop (``left=-1920``),
  ``Win32SendInputDriver(dry_run=True)`` (``key_chord``, ``type_unicode``, ``drag_bezier``), and
  ``LearnedAnchorCache`` skill distillation (``promote`` -> sub-5 ms local ``lookup`` hit).
- Wave B: Bidirectional ``PipelineSchemaConverter`` round-trip between Patchwork macros and
  MaaFramework Pipeline v2 JSON.
- Wave C: Zero-dependency ``MacroGraph`` + ``MacroRunner`` with ``interrupt`` popup interception
  and ``WaitFreezeSpec`` frame-stability barrier.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time

from PIL import Image, ImageDraw

from patchwork_use import (
    ColorMatchRecognizer,
    CoordTransform,
    DirectHitRecognizer,
    DryRunInputBackend,
    FramePacket,
    LearnedAnchorCache,
    MacroActionSpec,
    MacroGraph,
    MacroNode,
    MacroRunner,
    Normalized1000,
    PipelineSchemaConverter,
    VirtualDesktopBounds,
    WaitFreezeSpec,
    Win32SendInputDriver,
)


def _make_canvas_with_button(width: int = 320, height: int = 180) -> Image.Image:
    """Create a synthetic desktop frame with a high-contrast button patch at center."""
    img = Image.new("RGB", (width, height), (24, 28, 36))
    draw = ImageDraw.Draw(img)
    # Textured background grid so pHash & NCC have clear gradients
    for x in range(0, width, 32):
        draw.line([(x, 0), (x, height)], fill=(34, 40, 52), width=1)
    for y in range(0, height, 32):
        draw.line([(0, y), (width, y)], fill=(34, 40, 52), width=1)
    # Distinct button centered around (160, 90) -> norm (500, 500)
    draw.rectangle([136, 74, 184, 106], fill=(48, 128, 224), outline=(240, 244, 255), width=2)
    draw.line([(144, 90), (176, 90)], fill=(255, 255, 255), width=3)
    return img


class _ScriptedPopupFrameSource:
    """FrameSource that emits a red modal popup on frame 0, then stable clean frames."""

    def __init__(self) -> None:
        self._base = _make_canvas_with_button(320, 180)
        self._popup = self._base.copy()
        draw = ImageDraw.Draw(self._popup)
        draw.rectangle([40, 20, 280, 70], fill=(220, 40, 40), outline=(255, 220, 220), width=2)
        self._index = 0

    def grab(self) -> FramePacket:
        img = self._popup if self._index == 0 else self._base
        self._index += 1
        return FramePacket(
            image=img,
            timestamp_ms=int(time.time() * 1000),
            source_label=f"scripted:{self._index}",
            width=img.width,
            height=img.height,
        )


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="patchwork_actuation_demo_") as tmp_dir:
        work = Path(tmp_dir)

        # ------------------------------------------------------------------
        # Wave A: Geometry + Win32 SendInput HAL + LearnedAnchorCache
        # ------------------------------------------------------------------
        bounds = VirtualDesktopBounds(left=-1920, top=0, width=3840, height=1080)
        tx = CoordTransform(
            virtual_bounds=bounds,
            monitor_id=1,
            monitor_origin=(-1920, 0),
            dpi_scale=1.25,
            window_hwnd=0x1234,
            window_rect=(-1920, 0, 1920, 1080),
        )
        norm_center = Normalized1000(500, 500)
        vpt = tx.norm_to_virtual(norm_center)
        roundtrip_norm = tx.virtual_to_norm(vpt)

        driver = Win32SendInputDriver(dry_run=True, virtual_bounds=bounds)
        chord_res = driver.key_chord(["ctrl", "s"])
        unicode_res = driver.type_unicode("Patchwork-Use 编排 ✓")
        drag_res = driver.drag_bezier(-1200, 300, -700, 600, duration_ms=120, steps=6)

        cache = LearnedAnchorCache(work / "anchors")
        frame = _make_canvas_with_button(320, 180)
        cache.promote("Export CSV button", frame, 500, 500, patch_size=40)
        t0 = time.perf_counter()
        hit = cache.lookup("Export CSV button", frame)
        lookup_ms = (time.perf_counter() - t0) * 1000.0

        wave_a_ok = bool(
            vpt.x == -960
            and vpt.y == 540
            and roundtrip_norm.x_norm == 500
            and roundtrip_norm.y_norm == 500
            and chord_res["ok"]
            and unicode_res["ok"]
            and drag_res["ok"]
            and hit is not None
            and hit.hit_count == 1
        )

        # ------------------------------------------------------------------
        # Wave B: Bidirectional PipelineSchemaConverter round-trip
        # ------------------------------------------------------------------
        patchwork_macro = {
            "nodes": {
                "OpenExport": {
                    "match": {"type": "ocr", "expected": "Export CSV"},
                    "action": {"type": "click"},
                    "wait_freezes": {"time": 300, "threshold": 0.95},
                    "next": ["ConfirmSave"],
                    "interrupt": ["DismissModal"],
                },
                "ConfirmSave": {
                    "match": {"type": "direct"},
                    "action": {"type": "key", "key": "enter"},
                },
                "DismissModal": {
                    "match": {"type": "color", "lower": [200, 20, 20], "upper": [255, 80, 80]},
                    "action": {"type": "key", "key": "esc"},
                },
            }
        }
        maa_pipeline = PipelineSchemaConverter.patchwork_to_maa_pipeline(patchwork_macro)
        roundtrip_macro = PipelineSchemaConverter.maa_to_patchwork_macro(maa_pipeline)

        wave_b_ok = bool(
            set(maa_pipeline.keys()) == {"OpenExport", "ConfirmSave", "DismissModal"}
            and maa_pipeline["OpenExport"]["recognition"] == "OCR"
            and set(roundtrip_macro["nodes"].keys()) == {"OpenExport", "ConfirmSave", "DismissModal"}
            and roundtrip_macro["nodes"]["OpenExport"]["next"] == ["ConfirmSave"]
            and roundtrip_macro["nodes"]["OpenExport"]["interrupt"] == ["DismissModal"]
        )

        # ------------------------------------------------------------------
        # Wave C: MacroGraph with interrupt popup + WaitFreezeSpec barrier
        # ------------------------------------------------------------------
        fake_now = [0.0]

        def _fake_clock() -> float:
            return fake_now[0]

        def _fake_sleep(sec: float) -> None:
            fake_now[0] += max(0.0, float(sec))

        graph = MacroGraph(
            entry="ClickExport",
            nodes={
                "ClickExport": MacroNode(
                    name="ClickExport",
                    recognizer=DirectHitRecognizer(roi_norm=(420, 400, 580, 600)),
                    action=MacroActionSpec(kind="click"),
                    wait_freeze=WaitFreezeSpec(
                        duration_ms=100,
                        mad_threshold=1.5,
                        timeout_ms=1000,
                        poll_interval_ms=25,
                    ),
                ),
                "DismissRedPopup": MacroNode(
                    name="DismissRedPopup",
                    recognizer=ColorMatchRecognizer(
                        lower_rgb=(200, 20, 20),
                        upper_rgb=(255, 80, 80),
                        roi_norm=(100, 80, 900, 420),
                        min_ratio=0.10,
                    ),
                    action=MacroActionSpec(kind="key", params={"key": "esc"}),
                ),
            },
            interrupt=["DismissRedPopup"],
        )

        runner = MacroRunner(
            frame_source=_ScriptedPopupFrameSource(),
            input_backend=DryRunInputBackend(),
            poll_interval_ms=10,
            clock_fn=_fake_clock,
            sleep_fn=_fake_sleep,
        )
        macro_res = runner.run(graph)

        wave_c_ok = bool(
            macro_res.ok
            and "DismissRedPopup" in macro_res.interrupts_handled
            and "ClickExport" in macro_res.visited_nodes
        )

        summary = {
            "ok": bool(wave_a_ok and wave_b_ok and wave_c_ok),
            "wave_a": {
                "ok": wave_a_ok,
                "virtual_px": [vpt.x, vpt.y],
                "roundtrip_norm": [roundtrip_norm.x_norm, roundtrip_norm.y_norm],
                "driver_events": len(driver.recorded_events),
                "anchor_hit": hit is not None,
                "anchor_lookup_ms": round(lookup_ms, 3),
            },
            "wave_b": {
                "ok": wave_b_ok,
                "maa_nodes": sorted(maa_pipeline.keys()),
                "roundtrip_nodes": sorted(roundtrip_macro["nodes"].keys()),
            },
            "wave_c": {
                "ok": wave_c_ok,
                "visited_nodes": macro_res.visited_nodes,
                "interrupts_handled": macro_res.interrupts_handled,
            },
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
