"""Unit tests for multi-tier GUI grounding cascade (SoM -> Local VLM -> Direct)."""

from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

from PIL import Image
import pytest

from patchwork_use.core.grounding import (
    DeixisConfig,
    DeixisLocalClient,
    GroundingCascade,
    GroundingResult,
    LocalVLMConfig,
    parse_deixis_output,
)
from patchwork_use.core.protocol import SomBox


@dataclass(slots=True)
class _FakeSomBox:
    box_id: int
    label: str
    x1: int
    y1: int
    x2: int
    y2: int
    score: float = 0.99
    source: str = "ocr"


def _make_tiny_image() -> Image.Image:
    return Image.new("RGB", (64, 64), (30, 40, 50))


def test_tier1_som_match_by_id() -> None:
    boxes = [
        _FakeSomBox(1, "Cancel", 200, 500, 400, 600),
        _FakeSomBox(2, "Confirm", 700, 500, 900, 600),
    ]
    cascade = GroundingCascade()
    res = cascade.resolve(som_id=2, som_boxes=boxes)
    assert res.ok is True
    assert res.tier == "som"
    assert res.x_norm == 800
    assert res.y_norm == 550
    assert res.latency_ms == 0.0
    assert res.not_found is False


def test_tier1_som_match_by_case_insensitive_label_and_substring() -> None:
    boxes = [
        _FakeSomBox(1, "Confirm Action", 100, 100, 300, 200),
        _FakeSomBox(2, "Confirm", 600, 700, 800, 800),
    ]
    cascade = GroundingCascade()

    exact = cascade.resolve(target_desc="confirm", som_boxes=boxes)
    assert exact.ok is True
    assert exact.tier == "som"
    assert (exact.x_norm, exact.y_norm) == (700, 750)

    sub = cascade.resolve(target_desc="action", som_boxes=boxes)
    assert sub.ok is True
    assert sub.tier == "som"
    assert (sub.x_norm, sub.y_norm) == (200, 150)


def test_tier1_som_pixel_normalization_1080p_and_1440p() -> None:
    cascade = GroundingCascade()

    box_1080 = SomBox("B1", "Deploy", 1400, 500, 1700, 600, coord_space="pixel")
    img_1080 = Image.new("RGB", (1920, 1080), (10, 10, 10))
    res_1080 = cascade.resolve(image=img_1080, som_id="B1", som_boxes=[box_1080])
    assert res_1080.ok is True
    assert res_1080.tier == "som"
    assert (res_1080.x_norm, res_1080.y_norm) == (807, 509)

    box_1440 = SomBox("B2", "Start Job", 1800, 900, 2200, 1100, coord_space="pixel")
    res_1440 = cascade.resolve(image_size=(2560, 1440), target_desc="Start Job", som_boxes=[box_1440])
    assert res_1440.ok is True
    assert res_1440.tier == "som"
    assert (res_1440.x_norm, res_1440.y_norm) == (781, 694)

    box_norm = SomBox("B3", "Close", 800, 100, 900, 200, coord_space="norm")
    res_norm = cascade.resolve(image=img_1080, som_id="B3", som_boxes=[box_norm])
    assert res_norm.ok is True
    assert (res_norm.x_norm, res_norm.y_norm) == (850, 150)


@pytest.mark.parametrize(
    ("raw", "img_size", "expected_xy"),
    [
        ('{"x": 719, "y": 762}', None, (719, 762)),
        ('{"point": [500, 250]}', None, (500, 250)),
        ("[420, 680]", None, (420, 680)),
        ('{"box": [100, 200, 300, 400]}', None, (200, 300)),
        ('{"bbox": [200, 400, 400, 600]}', None, (300, 500)),
        ('{"x1": 100, "y1": 100, "x2": 500, "y2": 300}', None, (300, 200)),
        ("[100, 200, 300, 400]", None, (200, 300)),
        ('```json\n{"x": 123, "y": 456}\n```', None, (123, 456)),
        ('{"point": [0.5, 0.25]}', None, (500, 250)),
        ('{"x": 1440, "y": 540}', (1920, 1080), (750, 500)),
        ('{"x": 1200, "y": -10}', None, (1000, 0)),
    ],
)
def test_parse_deixis_output_coordinates(
    raw: str,
    img_size: tuple[int, int] | None,
    expected_xy: tuple[int, int],
) -> None:
    res = parse_deixis_output(raw, image_size=img_size, latency_ms=12.5)
    assert res.ok is True
    assert res.tier == "deixis"
    assert res.not_found is False
    assert (res.x_norm, res.y_norm) == expected_xy
    assert res.latency_ms == 12.5


def test_parse_deixis_output_not_found_and_malformed() -> None:
    nf = parse_deixis_output('{"not_found": true}')
    assert nf.ok is False
    assert nf.not_found is True
    assert nf.tier == "deixis"
    assert nf.x_norm is None and nf.y_norm is None

    bad = parse_deixis_output("Sorry, I cannot see any button here.")
    assert bad.ok is False
    assert bad.not_found is False
    assert bad.tier == "deixis"
    assert bad.reason == "deixis_parse_failed"


def test_deixis_client_graceful_degradation_when_missing(tmp_path: Path) -> None:
    assert LocalVLMConfig is DeixisConfig
    cfg = DeixisConfig(
        model_dir=tmp_path / "no_model",
        gguf_path=None,
        mmproj_path=None,
        llama_bin_dir=tmp_path / "no_bin",
        server_url=None,
    )
    client = DeixisLocalClient(cfg)
    assert client.is_available() is False
    res = client.ground(_make_tiny_image(), "Confirm")
    assert res.ok is False
    assert res.tier == "deixis"
    assert res.reason == "deixis_unavailable"


def test_deixis_client_mock_http_server_and_cascade(tmp_path: Path) -> None:
    seen_payloads: list[dict[str, Any]] = []
    next_response: dict[str, str] = {"content": '{"x": 716, "y": 762}'}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            seen_payloads.append(json.loads(raw))
            resp_body = json.dumps(
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": next_response["content"]}}
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = DeixisConfig(
            model_dir=tmp_path,
            gguf_path=None,
            mmproj_path=None,
            llama_bin_dir=tmp_path,
            server_url=f"http://127.0.0.1:{port}",
            timeout_s=5.0,
        )
        client = DeixisLocalClient(cfg)
        cascade = GroundingCascade(deixis_client=client, enable_deixis=True)
        img = _make_tiny_image()

        res_hit = cascade.resolve(
            image=img,
            target_desc="the Confirm button",
            som_boxes=[_FakeSomBox(1, "Cancel", 100, 100, 200, 200)],
        )
        assert res_hit.ok is True
        assert res_hit.tier == "deixis"
        assert (res_hit.x_norm, res_hit.y_norm) == (716, 762)
        assert res_hit.latency_ms >= 0.0
        assert len(seen_payloads) == 1
        assert seen_payloads[0]["chat_template_kwargs"]["enable_thinking"] is False

        next_response["content"] = '{"not_found": true}'
        res_nf = cascade.resolve(image=img, target_desc="Settings gear")
        assert res_nf.ok is False
        assert res_nf.tier == "deixis"
        assert res_nf.not_found is True

        res_fb = cascade.resolve(
            image=img,
            target_desc="Settings gear",
            x_norm=512,
            y_norm=384,
        )
        assert res_fb.ok is True
        assert res_fb.tier == "direct"
        assert (res_fb.x_norm, res_fb.y_norm) == (512, 384)
    finally:
        server.shutdown()
        server.server_close()


def test_tier3_direct_fallback_and_clamping() -> None:
    cascade = GroundingCascade()
    res = cascade.resolve(x_norm=-25, y_norm=1420)
    assert res.ok is True
    assert res.tier == "direct"
    assert (res.x_norm, res.y_norm) == (0, 1000)

    none_res = cascade.resolve(target_desc="Unmatched")
    assert none_res == GroundingResult(
        ok=False,
        x_norm=None,
        y_norm=None,
        tier="none",
        not_found=False,
        latency_ms=0.0,
        raw_output="",
        reason="no_grounding_match",
    )


def test_local_vlm_config_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model_dir = tmp_path / "custom_vlm"
    model_dir.mkdir()
    (model_dir / "Deixis-0.8B-Q8_0.gguf").write_bytes(b"gguf")
    (model_dir / "mmproj-Deixis-0.8B-F16.gguf").write_bytes(b"mmproj")
    bin_dir = tmp_path / "llama_bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATCHWORK_LOCAL_VLM_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("PATCHWORK_LLAMA_BIN_DIR", str(bin_dir))
    monkeypatch.setenv("PATCHWORK_LOCAL_VLM_URL", "http://127.0.0.1:18089")

    cfg = LocalVLMConfig.default()
    assert cfg.model_dir == model_dir
    assert cfg.llama_bin_dir == bin_dir
    assert cfg.gguf_path == model_dir / "Deixis-0.8B-Q8_0.gguf"
    assert cfg.mmproj_path == model_dir / "mmproj-Deixis-0.8B-F16.gguf"
    assert cfg.server_url == "http://127.0.0.1:18089"
