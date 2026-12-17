"""Multi-tier GUI grounding cascade: SoM -> Cloud Robotics-ER 2 -> Local VLM (Deixis) -> Direct.

Supports:
- Tier 1 (``som``): deterministic Set-of-Mark box lookup by ``som_id`` or case-insensitive ``target_desc``.
- Tier 2 (``robotics_er2``): cloud ``gemini-robotics-er-2-preview`` spatial pointing (free-first -> paid fallback).
- Tier 3 (``deixis``): optional local VLM grounding (Deixis-4B / Deixis-0.8B) via an OpenAI-compatible
  ``llama-server`` HTTP endpoint (``/v1/chat/completions``) or ``llama-mtmd-cli`` subprocess.
- Tier 4 (``direct``): explicit normalized ``(x_norm, y_norm)`` clamped to ``0..1000``.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Literal, Protocol
import urllib.error
import urllib.request

from PIL import Image

from .config import ApiKeyResolver, KeyTier, mask_key, normalize_proxy_env, resolve_api_key
from .distiller import DistilledAnchor, LearnedAnchorCache

if TYPE_CHECKING:
    from ..providers.router import CapabilityRouter
    from ..runtime.budget import BudgetController
    from .som_grid_grounder import SoMGridGrounder


def _default_cache_root() -> Path:
    return Path.home() / ".cache" / "patchwork-use"


def _default_local_vlm_dir(sub: str) -> Path:
    env_dir = os.environ.get("PATCHWORK_LOCAL_VLM_MODEL_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return _default_cache_root() / "models" / sub


def _default_llama_bin_dir() -> Path:
    env_dir = os.environ.get("PATCHWORK_LLAMA_BIN_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return _default_cache_root() / "bin" / "llama-cpp"


DEFAULT_DEIXIS_4B_MODEL_DIR: Path = _default_local_vlm_dir("deixis-4b")
DEFAULT_DEIXIS_MODEL_DIR: Path = _default_local_vlm_dir("deixis-0.8b")
DEFAULT_LLAMA_BIN_DIR: Path = _default_llama_bin_dir()
DeixisVariant = Literal["auto", "4b", "0.8b"]

DEIXIS_CLICK_PROMPT_PREFIX = (
    "Localize an element on the GUI image according to the provided target and output a click position.\n"
    " * You must output a valid JSON following the format: "
    "{'anyOf': [{'properties': {'x': {'type': 'integer'}, 'y': {'type': 'integer'}}, "
    "'required': ['x', 'y'], 'type': 'object'}, "
    "{'properties': {'not_found': {'const': True, 'type': 'boolean'}}, "
    "'required': ['not_found'], 'type': 'object'}]}\n"
    " * If the target is not visible on the screen, output {\"not_found\": true} instead.\n"
    " Your target is:\n"
)


class SomBoxLike(Protocol):
    """Structural read-only protocol compatible with ``core.protocol.SomBox``."""

    @property
    def box_id(self) -> int | str: ...
    @property
    def label(self) -> str: ...
    @property
    def x1(self) -> int: ...
    @property
    def y1(self) -> int: ...
    @property
    def x2(self) -> int: ...
    @property
    def y2(self) -> int: ...


GroundingTier = Literal[
    "anchor_cache",
    "uia",
    "template",
    "ocr",
    "som",
    "som_choice_decision2",
    "som_choice_live",
    "grid_choice_decision2",
    "grid_choice_live",
    "capability_router",
    "cli_agent",
    "robotics_er2",
    "robotics_er2_zoom",
    "deixis",
    "direct",
    "none",
]


@dataclass(slots=True)
class GroundingResult:
    """Result of resolving a target description / SoM id / direct coordinates."""

    ok: bool
    x_norm: int | None
    y_norm: int | None
    tier: GroundingTier
    not_found: bool = False
    latency_ms: float = 0.0
    raw_output: str = ""
    reason: str = ""


@dataclass(slots=True)
class GroundingCandidate:
    """Unverified VLM grounding candidate awaiting post-action verification before promotion."""

    target_desc: str
    x_norm: int
    y_norm: int
    tier: GroundingTier
    image: Image.Image | None = None


@dataclass(slots=True)
class RoboticsER2Config:
    """Configuration for ``gemini-robotics-er-2-preview`` spatial grounding (free-first -> paid fallback)."""

    model: str = "gemini-robotics-er-2-preview"
    tier: KeyTier = "free"
    fallback_to_paid: bool = True
    api_version: str = "v1beta"
    thinking_budget: int = 0
    timeout_s: float = 20.0
    env_file: Path | None = None
    usage_path: Path | None = None
    default_proxy: str | None = None


@dataclass(slots=True)
class DeixisConfig:
    """Runtime paths and connection settings for local VLM (Deixis) inference."""

    model_dir: Path
    gguf_path: Path | None
    mmproj_path: Path | None
    llama_bin_dir: Path
    server_url: str | None = None
    timeout_s: float = 15.0

    @classmethod
    def _discover_in_dir(cls, mdir: Path) -> tuple[Path | None, Path | None]:
        gguf_path: Path | None = None
        mmproj_path: Path | None = None
        if not mdir.is_dir():
            return None, None
        preferred_gguf = [
            mdir / "Deixis-4B-Q8_0.gguf",
            mdir / "Deixis-4B-Q6_K.gguf",
            mdir / "Deixis-4B-Q5_K_M.gguf",
            mdir / "Deixis-4B-Q4_K_M.gguf",
            mdir / "Deixis-0.8B-Q8_0.gguf",
            mdir / "Deixis-0.8B-Q4_K_M.gguf",
            mdir / "Deixis-0.8B.Q8_0.gguf",
            mdir / "Deixis-0.8B.Q4_K_M.gguf",
        ]
        for cand in preferred_gguf:
            if cand.is_file():
                gguf_path = cand
                break
        if gguf_path is None:
            for cand in sorted(mdir.glob("*.gguf")):
                if "mmproj" not in cand.name.lower():
                    gguf_path = cand
                    break

        preferred_mmproj = [
            mdir / "mmproj-Deixis-4B-F16.gguf",
            mdir / "mmproj-Deixis-4B-Q8_0.gguf",
            mdir / "mmproj-Deixis-0.8B-F16.gguf",
            mdir / "mmproj-Deixis-0.8B-Q8_0.gguf",
            mdir / "Deixis-0.8B.mmproj-f16.gguf",
            mdir / "Deixis-0.8B.mmproj-Q8_0.gguf",
        ]
        for cand in preferred_mmproj:
            if cand.is_file():
                mmproj_path = cand
                break
        if mmproj_path is None:
            for cand in sorted(mdir.glob("*mmproj*.gguf")):
                mmproj_path = cand
                break
        return gguf_path, mmproj_path

    @classmethod
    def default(
        cls,
        *,
        variant: DeixisVariant = "auto",
        model_dir: Path | None = None,
        llama_bin_dir: Path | None = None,
        server_url: str | None = None,
        timeout_s: float = 15.0,
    ) -> DeixisConfig:
        """Auto-discover local Deixis-4B or Deixis-0.8B GGUF + mmproj files."""
        bdir = llama_bin_dir if llama_bin_dir is not None else _default_llama_bin_dir()
        dir_4b = _default_local_vlm_dir("deixis-4b")
        dir_08b = _default_local_vlm_dir("deixis-0.8b")
        if model_dir is not None:
            mdir = model_dir
            gguf_path, mmproj_path = cls._discover_in_dir(mdir)
        elif variant == "4b":
            mdir = dir_4b
            gguf_path, mmproj_path = cls._discover_in_dir(mdir)
        elif variant == "0.8b":
            mdir = dir_08b
            gguf_path, mmproj_path = cls._discover_in_dir(mdir)
        else:
            g4, m4 = cls._discover_in_dir(dir_4b)
            if g4 is not None and m4 is not None:
                mdir, gguf_path, mmproj_path = dir_4b, g4, m4
            else:
                mdir = dir_08b
                gguf_path, mmproj_path = cls._discover_in_dir(mdir)

        eff_url = server_url
        if eff_url is None:
            env_url = (
                os.environ.get("PATCHWORK_LOCAL_VLM_URL", "").strip()
                or os.environ.get("PATCHWORK_LOCAL_VLM_BASE_URL", "").strip()
            )
            eff_url = env_url or None

        return cls(
            model_dir=mdir,
            gguf_path=gguf_path,
            mmproj_path=mmproj_path,
            llama_bin_dir=bdir,
            server_url=eff_url,
            timeout_s=timeout_s,
        )


LocalVLMConfig = DeixisConfig


def clamp_norm(val: float | int) -> int:
    """Clamp a normalized coordinate to ``0..1000``."""
    return max(0, min(1000, int(round(float(val)))))


def _normalize_coord_pair(
    x: float,
    y: float,
    image_size: tuple[int, int] | None = None,
) -> tuple[int, int]:
    """Normalize ``(x, y)`` into ``0..1000``."""
    if (
        0.0 <= x <= 1.0
        and 0.0 <= y <= 1.0
        and ((0.0 < x < 1.0) or (0.0 < y < 1.0))
    ):
        return clamp_norm(x * 1000.0), clamp_norm(y * 1000.0)
    if (x > 1000.0 or y > 1000.0) and image_size is not None:
        w, h = image_size
        if w > 0 and h > 0:
            return clamp_norm((x / w) * 1000.0), clamp_norm((y / h) * 1000.0)
    return clamp_norm(x), clamp_norm(y)


def _extract_json_candidates(text: str) -> list[Any]:
    """Extract JSON objects/arrays from raw VLM output (including fenced blocks)."""
    candidates: list[Any] = []
    stripped = text.strip()
    if not stripped:
        return candidates

    fence_matches = re.findall(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
    for block in fence_matches:
        try:
            candidates.append(json.loads(block))
        except Exception:
            pass

    try:
        candidates.append(json.loads(stripped))
    except Exception:
        pass

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(stripped):
        if ch in "{[":
            try:
                obj, _ = decoder.raw_decode(stripped, idx)
                candidates.append(obj)
            except Exception:
                continue

    return candidates


def parse_deixis_output(
    raw_output: str,
    *,
    image_size: tuple[int, int] | None = None,
    latency_ms: float = 0.0,
) -> GroundingResult:
    """Parse local VLM (Deixis) output into a normalized ``GroundingResult``."""
    candidates = _extract_json_candidates(raw_output)
    for obj in candidates:
        if isinstance(obj, dict):
            if obj.get("not_found") is True:
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="deixis",
                    not_found=True,
                    latency_ms=latency_ms,
                    raw_output=raw_output,
                    reason="deixis_not_found",
                )

            point = obj.get("point")
            if isinstance(point, (list, tuple)) and len(point) == 2:
                try:
                    nx, ny = _normalize_coord_pair(float(point[0]), float(point[1]), image_size)
                    return GroundingResult(
                        ok=True,
                        x_norm=nx,
                        y_norm=ny,
                        tier="deixis",
                        not_found=False,
                        latency_ms=latency_ms,
                        raw_output=raw_output,
                        reason="deixis_point",
                    )
                except (TypeError, ValueError):
                    pass

            if "x" in obj and "y" in obj:
                try:
                    nx, ny = _normalize_coord_pair(float(obj["x"]), float(obj["y"]), image_size)
                    return GroundingResult(
                        ok=True,
                        x_norm=nx,
                        y_norm=ny,
                        tier="deixis",
                        not_found=False,
                        latency_ms=latency_ms,
                        raw_output=raw_output,
                        reason="deixis_xy",
                    )
                except (TypeError, ValueError):
                    pass

            for box_key in ("box", "bbox", "box_2d"):
                box = obj.get(box_key)
                if isinstance(box, (list, tuple)) and len(box) == 4:
                    try:
                        cx = (float(box[0]) + float(box[2])) / 2.0
                        cy = (float(box[1]) + float(box[3])) / 2.0
                        nx, ny = _normalize_coord_pair(cx, cy, image_size)
                        return GroundingResult(
                            ok=True,
                            x_norm=nx,
                            y_norm=ny,
                            tier="deixis",
                            not_found=False,
                            latency_ms=latency_ms,
                            raw_output=raw_output,
                            reason=f"deixis_{box_key}",
                        )
                    except (TypeError, ValueError):
                        pass

            if all(k in obj for k in ("x1", "y1", "x2", "y2")):
                try:
                    cx = (float(obj["x1"]) + float(obj["x2"])) / 2.0
                    cy = (float(obj["y1"]) + float(obj["y2"])) / 2.0
                    nx, ny = _normalize_coord_pair(cx, cy, image_size)
                    return GroundingResult(
                        ok=True,
                        x_norm=nx,
                        y_norm=ny,
                        tier="deixis",
                        not_found=False,
                        latency_ms=latency_ms,
                        raw_output=raw_output,
                        reason="deixis_box_keys",
                    )
                except (TypeError, ValueError):
                    pass

        elif isinstance(obj, list):
            if len(obj) == 2 and all(isinstance(v, (int, float)) for v in obj):
                nx, ny = _normalize_coord_pair(float(obj[0]), float(obj[1]), image_size)
                return GroundingResult(
                    ok=True,
                    x_norm=nx,
                    y_norm=ny,
                    tier="deixis",
                    not_found=False,
                    latency_ms=latency_ms,
                    raw_output=raw_output,
                    reason="deixis_list_point",
                )
            if len(obj) == 4 and all(isinstance(v, (int, float)) for v in obj):
                cx = (float(obj[0]) + float(obj[2])) / 2.0
                cy = (float(obj[1]) + float(obj[3])) / 2.0
                nx, ny = _normalize_coord_pair(cx, cy, image_size)
                return GroundingResult(
                    ok=True,
                    x_norm=nx,
                    y_norm=ny,
                    tier="deixis",
                    not_found=False,
                    latency_ms=latency_ms,
                    raw_output=raw_output,
                    reason="deixis_list_box",
                )

    if re.search(r'"?not_found"?\s*:\s*true', raw_output, flags=re.IGNORECASE):
        return GroundingResult(
            ok=False,
            x_norm=None,
            y_norm=None,
            tier="deixis",
            not_found=True,
            latency_ms=latency_ms,
            raw_output=raw_output,
            reason="deixis_not_found_regex",
        )

    return GroundingResult(
        ok=False,
        x_norm=None,
        y_norm=None,
        tier="deixis",
        not_found=False,
        latency_ms=latency_ms,
        raw_output=raw_output,
        reason="deixis_parse_failed",
    )


def _image_to_png_bytes(image: Image.Image | Path | bytes) -> tuple[bytes, tuple[int, int] | None]:
    """Convert a PIL image, file path, or raw image bytes to PNG bytes + ``(w, h)``."""
    if isinstance(image, Path):
        data = image.read_bytes()
        with Image.open(io.BytesIO(data)) as im:
            size = im.size
            if im.format == "PNG":
                return data, size
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="PNG")
            return buf.getvalue(), size
    if isinstance(image, bytes):
        with Image.open(io.BytesIO(image)) as im:
            size = im.size
            if im.format == "PNG":
                return image, size
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="PNG")
            return buf.getvalue(), size
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="PNG")
    return buf.getvalue(), image.size


class DeixisLocalClient:
    """Local VLM (Deixis) client using ``llama-server`` HTTP or ``llama-mtmd-cli`` subprocess."""

    def __init__(self, config: DeixisConfig | None = None) -> None:
        self.config = config if config is not None else DeixisConfig.default()

    def _find_mtmd_cli(self) -> Path | None:
        for name in ("llama-mtmd-cli.exe", "llama-mtmd-cli"):
            cand = self.config.llama_bin_dir / name
            if cand.is_file():
                return cand
        return None

    def is_available(self) -> bool:
        """Return True if either HTTP ``server_url`` or local CLI + GGUF + mmproj are ready."""
        if self.config.server_url:
            return True
        cli = self._find_mtmd_cli()
        if cli is None:
            return False
        if self.config.gguf_path is None or not self.config.gguf_path.is_file():
            return False
        if self.config.mmproj_path is None or not self.config.mmproj_path.is_file():
            return False
        return True

    def build_prompt(self, target_desc: str) -> str:
        """Build the click-localization prompt."""
        return DEIXIS_CLICK_PROMPT_PREFIX + target_desc.strip()

    def ground(
        self,
        image: Image.Image | Path | bytes,
        target_desc: str,
    ) -> GroundingResult:
        """Run local VLM grounding for ``target_desc`` on ``image``."""
        if not target_desc.strip():
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="deixis",
                reason="empty_target_desc",
            )
        if not self.is_available():
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="deixis",
                reason="deixis_unavailable",
            )

        t0 = time.perf_counter()
        try:
            png_bytes, img_size = _image_to_png_bytes(image)
        except Exception as exc:
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="deixis",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                reason=f"image_encode_error:{exc}",
            )

        if self.config.server_url:
            return self._ground_via_http(png_bytes, img_size, target_desc, t0)
        return self._ground_via_cli(png_bytes, img_size, target_desc, t0)

    def _ground_via_http(
        self,
        png_bytes: bytes,
        img_size: tuple[int, int] | None,
        target_desc: str,
        t0: float,
    ) -> GroundingResult:
        base_url = (self.config.server_url or "").rstrip("/")
        if base_url.endswith("/v1/chat/completions"):
            url = base_url
        elif base_url.endswith("/v1"):
            url = f"{base_url}/chat/completions"
        else:
            url = f"{base_url}/v1/chat/completions"
        b64 = base64.b64encode(png_bytes).decode("ascii")
        payload = {
            "model": "deixis-0.8b",
            "temperature": 0.0,
            "max_tokens": 64,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{b64}"},
                        },
                        {
                            "type": "text",
                            "text": self.build_prompt(target_desc),
                        },
                    ],
                }
            ],
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_s) as resp:
                resp_text = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            data = json.loads(resp_text)
            msg = data.get("choices", [{}])[0].get("message", {})
            content = msg.get("content") or msg.get("reasoning_content") or ""
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            return parse_deixis_output(content, image_size=img_size, latency_ms=elapsed_ms)
        except urllib.error.URLError as exc:
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="deixis",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                reason=f"http_error:{exc.reason}",
            )
        except Exception as exc:
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="deixis",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                reason=f"http_exception:{exc}",
            )

    def _ground_via_cli(
        self,
        png_bytes: bytes,
        img_size: tuple[int, int] | None,
        target_desc: str,
        t0: float,
    ) -> GroundingResult:
        cli = self._find_mtmd_cli()
        if cli is None or self.config.gguf_path is None or self.config.mmproj_path is None:
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="deixis",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                reason="deixis_cli_missing",
            )

        with tempfile.TemporaryDirectory(prefix="deixis_img_") as tmp_dir:
            img_path = Path(tmp_dir) / "frame.png"
            img_path.write_bytes(png_bytes)
            cmd = [
                str(cli),
                "-m",
                str(self.config.gguf_path),
                "--mmproj",
                str(self.config.mmproj_path),
                "--image",
                str(img_path),
                "-p",
                self.build_prompt(target_desc),
                "--temp",
                "0",
                "-n",
                "64",
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.config.timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="deixis",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason="cli_timeout",
                )
            except OSError as exc:
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="deixis",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason=f"cli_os_error:{exc}",
                )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        stdout = (proc.stdout or "").strip()
        if proc.returncode != 0 and not stdout:
            stderr_tail = (proc.stderr or "").strip()[-300:]
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="deixis",
                latency_ms=elapsed_ms,
                raw_output=stderr_tail,
                reason=f"cli_rc_{proc.returncode}",
            )
        return parse_deixis_output(stdout, image_size=img_size, latency_ms=elapsed_ms)


def _extract_image_size(image: Image.Image | Path | bytes | None) -> tuple[int, int] | None:
    """Extract ``(width, height)`` from a PIL Image, file Path, or raw image bytes."""
    if image is None:
        return None
    if isinstance(image, Image.Image):
        return image.size
    if isinstance(image, Path):
        if not image.is_file():
            return None
        try:
            with Image.open(image) as im:
                return im.size
        except Exception:  # noqa: BLE001
            return None
    if isinstance(image, bytes):
        try:
            with Image.open(io.BytesIO(image)) as im:
                return im.size
        except Exception:  # noqa: BLE001
            return None
    return None


def _image_to_jpeg_720p(image: Image.Image | Path | bytes) -> bytes:
    """Convert a PIL image, file path, or raw image bytes to 1280x720 RGB JPEG bytes."""
    if isinstance(image, Path):
        with Image.open(image) as im:
            rgb = im.convert("RGB")
            if rgb.size != (1280, 720):
                rgb = rgb.resize((1280, 720), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85)
            return buf.getvalue()
    if isinstance(image, bytes):
        with Image.open(io.BytesIO(image)) as im:
            rgb = im.convert("RGB")
            if rgb.size != (1280, 720):
                rgb = rgb.resize((1280, 720), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85)
            return buf.getvalue()
    rgb = image.convert("RGB")
    if rgb.size != (1280, 720):
        rgb = rgb.resize((1280, 720), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def parse_robotics_er2_output(
    raw_output: str,
    *,
    latency_ms: float = 0.0,
) -> GroundingResult:
    """Parse Robotics-ER 2 JSON ``[{"point": [y, x], "label": "..."}]`` and swap ``[y, x] -> (x, y)``."""
    candidates = _extract_json_candidates(raw_output)
    saw_empty_list = False
    for obj in candidates:
        if isinstance(obj, list):
            if not obj:
                saw_empty_list = True
                continue
            for item in obj:
                if isinstance(item, dict):
                    pt = item.get("point")
                    if isinstance(pt, (list, tuple)) and len(pt) == 2:
                        try:
                            y_val = float(pt[0])
                            x_val = float(pt[1])
                            return GroundingResult(
                                ok=True,
                                x_norm=clamp_norm(x_val),
                                y_norm=clamp_norm(y_val),
                                tier="robotics_er2",
                                not_found=False,
                                latency_ms=latency_ms,
                                raw_output=raw_output,
                                reason="ok",
                            )
                        except (TypeError, ValueError):
                            continue
        elif isinstance(obj, dict):
            if obj.get("not_found") is True:
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="robotics_er2",
                    not_found=True,
                    latency_ms=latency_ms,
                    raw_output=raw_output,
                    reason="robotics_er2_not_found",
                )
            pt = obj.get("point")
            if isinstance(pt, (list, tuple)) and len(pt) == 2:
                try:
                    y_val = float(pt[0])
                    x_val = float(pt[1])
                    return GroundingResult(
                        ok=True,
                        x_norm=clamp_norm(x_val),
                        y_norm=clamp_norm(y_val),
                        tier="robotics_er2",
                        not_found=False,
                        latency_ms=latency_ms,
                        raw_output=raw_output,
                        reason="ok",
                    )
                except (TypeError, ValueError):
                    continue

    if saw_empty_list:
        return GroundingResult(
            ok=False,
            x_norm=None,
            y_norm=None,
            tier="robotics_er2",
            not_found=True,
            latency_ms=latency_ms,
            raw_output=raw_output,
            reason="robotics_er2_not_found",
        )

    return GroundingResult(
        ok=False,
        x_norm=None,
        y_norm=None,
        tier="robotics_er2",
        not_found=False,
        latency_ms=latency_ms,
        raw_output=raw_output,
        reason="robotics_er2_parse_failed",
    )


def parse_vlm_grounding_output(
    raw_output: str,
    *,
    image_size: tuple[int, int] | None = None,
    latency_ms: float = 0.0,
    tier: GroundingTier = "capability_router",
) -> GroundingResult:
    """Parse structured VLM grounding JSON into a normalized ``GroundingResult``.

    Supports:
    - ``{"x_norm": int, "y_norm": int}``
    - ``{"x": number, "y": number}`` (normalized 0..1000, 0..1, or pixels via ``image_size``)
    - ``{"point": [y, x]}`` or ``[{"point": [y, x], ...}]`` (swapping ``[y, x] -> (x, y)``)
    - ``{"not_found": true}`` or ``[]``
    """
    candidates = _extract_json_candidates(raw_output)
    saw_empty_list = False
    for obj in candidates:
        if isinstance(obj, dict):
            if obj.get("not_found") is True:
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier=tier,
                    not_found=True,
                    latency_ms=latency_ms,
                    raw_output=raw_output,
                    reason="vlm_not_found",
                )
            if "x_norm" in obj and "y_norm" in obj:
                try:
                    nx = clamp_norm(float(obj["x_norm"]))
                    ny = clamp_norm(float(obj["y_norm"]))
                    return GroundingResult(
                        ok=True,
                        x_norm=nx,
                        y_norm=ny,
                        tier=tier,
                        not_found=False,
                        latency_ms=latency_ms,
                        raw_output=raw_output,
                        reason="vlm_xy_norm",
                    )
                except (TypeError, ValueError):
                    pass
            if "x" in obj and "y" in obj:
                try:
                    nx, ny = _normalize_coord_pair(float(obj["x"]), float(obj["y"]), image_size)
                    return GroundingResult(
                        ok=True,
                        x_norm=nx,
                        y_norm=ny,
                        tier=tier,
                        not_found=False,
                        latency_ms=latency_ms,
                        raw_output=raw_output,
                        reason="vlm_xy",
                    )
                except (TypeError, ValueError):
                    pass
            pt = obj.get("point")
            if isinstance(pt, (list, tuple)) and len(pt) == 2:
                try:
                    y_val = float(pt[0])
                    x_val = float(pt[1])
                    nx, ny = _normalize_coord_pair(x_val, y_val, image_size)
                    return GroundingResult(
                        ok=True,
                        x_norm=nx,
                        y_norm=ny,
                        tier=tier,
                        not_found=False,
                        latency_ms=latency_ms,
                        raw_output=raw_output,
                        reason="vlm_point_yx",
                    )
                except (TypeError, ValueError):
                    pass
        elif isinstance(obj, list):
            if not obj:
                saw_empty_list = True
                continue
            for item in obj:
                if isinstance(item, dict):
                    if item.get("not_found") is True:
                        return GroundingResult(
                            ok=False,
                            x_norm=None,
                            y_norm=None,
                            tier=tier,
                            not_found=True,
                            latency_ms=latency_ms,
                            raw_output=raw_output,
                            reason="vlm_not_found",
                        )
                    pt = item.get("point")
                    if isinstance(pt, (list, tuple)) and len(pt) == 2:
                        try:
                            y_val = float(pt[0])
                            x_val = float(pt[1])
                            nx, ny = _normalize_coord_pair(x_val, y_val, image_size)
                            return GroundingResult(
                                ok=True,
                                x_norm=nx,
                                y_norm=ny,
                                tier=tier,
                                not_found=False,
                                latency_ms=latency_ms,
                                raw_output=raw_output,
                                reason="vlm_list_point_yx",
                            )
                        except (TypeError, ValueError):
                            continue

    if saw_empty_list or re.search(r'"?not_found"?\s*:\s*true', raw_output, flags=re.IGNORECASE):
        return GroundingResult(
            ok=False,
            x_norm=None,
            y_norm=None,
            tier=tier,
            not_found=True,
            latency_ms=latency_ms,
            raw_output=raw_output,
            reason="vlm_not_found",
        )

    return GroundingResult(
        ok=False,
        x_norm=None,
        y_norm=None,
        tier=tier,
        not_found=False,
        latency_ms=latency_ms,
        raw_output=raw_output,
        reason="vlm_parse_failed",
    )


_NON_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({400, 401, 403, 404, 422})
_QUOTA_TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({408, 429, 502, 503, 504})
_NON_RETRYABLE_TOKEN_RE = re.compile(
    r"(?:\b400\b|\b401\b|\b403\b|\b404\b|\b422\b"
    r"|invalid[_\s-]*argument|bad[_\s-]*request"
    r"|permission[_\s-]*denied|unauthenticated|forbidden"
    r"|not[_\s-]*found|api[_\s-]*key[_\s-]*(?:invalid|not[_\s-]*valid))",
    re.IGNORECASE,
)
_QUOTA_TRANSIENT_TOKEN_RE = re.compile(
    r"(?:\b429\b|\b502\b|\b503\b|\b504\b"
    r"|resource[_\s-]*exhausted|quota|rate[_\s-]*limit|ratelimit|too[_\s-]*many[_\s-]*requests"
    r"|service[_\s-]*unavailable|\bunavailable\b|bad[_\s-]*gateway|gateway[_\s-]*timeout"
    r"|timed[_\s-]*out|\btimeout\b|deadline[_\s-]*exceeded|temporarily[_\s-]*unavailable"
    r"|connection[_\s-]*reset|\boverloaded\b)",
    re.IGNORECASE,
)


_FREE_TIER_UNAVAILABLE_RE = re.compile(
    r"\bnot[_\s-]+(?:enabled|available)[_\s-]+on[_\s-]+free[_\s-]+tier\b",
    re.IGNORECASE,
)
_HARD_NON_RETRYABLE_FOR_FREE_TIER_RE = re.compile(
    r"(?:\b(?:400|401|404|422)\b|invalid[_\s-]*argument|bad[_\s-]*request"
    r"|unauthenticated|not[_\s-]*found|api[_\s-]*key[_\s-]*(?:invalid|not[_\s-]*valid))",
    re.IGNORECASE,
)


def is_quota_or_transient_error(exc: BaseException) -> bool:
    """Return True ONLY for 429 / quota / rate-limit / 502-504 / transient / free-tier model-disabled errors."""
    if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError, AssertionError, LookupError)):
        return False
    if isinstance(exc, TimeoutError):
        return True

    status = str(getattr(exc, "status", "") or "")
    combined = f"{type(exc).__name__} {status} {exc}"
    code = getattr(exc, "code", None)
    has_hard_client_code = (
        isinstance(code, int)
        and not isinstance(code, bool)
        and code in {400, 401, 404, 422}
    )
    if (
        not has_hard_client_code
        and not _HARD_NON_RETRYABLE_FOR_FREE_TIER_RE.search(combined)
        and _FREE_TIER_UNAVAILABLE_RE.search(combined)
    ):
        return True

    if isinstance(code, int) and not isinstance(code, bool):
        if code in _NON_RETRYABLE_STATUS_CODES:
            return False
        if code in _QUOTA_TRANSIENT_STATUS_CODES:
            return True

    if _NON_RETRYABLE_TOKEN_RE.search(combined):
        return False
    if _QUOTA_TRANSIENT_TOKEN_RE.search(combined):
        return True
    return False


class _TierKeyUnavailableError(RuntimeError):
    """Internal signal when a tier API key could not be resolved."""


class RoboticsER2Client:
    """Cloud ``gemini-robotics-er-2-preview`` UI grounding client.

    Defaults to free-tier key first (``GEMINI_API_KEY_FREE``) with automatic
    fallback to paid-tier key (``GEMINI_API_KEY_PAID``) ONLY on quota / rate-limit /
    502-504 / transient errors, gated by optional ``budget_controller``.
    Raw API keys are NEVER logged or returned.
    """

    def __init__(
        self,
        config: RoboticsER2Config | None = None,
        *,
        client_factory: Callable[[str, str], Any] | None = None,
        env_file: Path | None = None,
        api_key_resolver: ApiKeyResolver | None = None,
        default_proxy: str | None = None,
        usage_path: Path | None = None,
        budget_controller: Any | None = None,
    ) -> None:
        self.config = config if config is not None else RoboticsER2Config()
        if env_file is not None:
            self.config.env_file = env_file
        if usage_path is not None:
            self.config.usage_path = usage_path
        if default_proxy is not None:
            self.config.default_proxy = default_proxy
        self._api_key_resolver: ApiKeyResolver = (
            api_key_resolver if api_key_resolver is not None else resolve_api_key
        )
        self._client_factory = client_factory
        self.budget_controller: Any | None = budget_controller
        self._clients: dict[tuple[KeyTier, str], tuple[Any, str, str, str]] = {}
        self._client_lock = threading.Lock()
        self.last_tier_used: str = ""
        self.last_fallback_reason: str = ""

    def _get_client_entry(self, tier: KeyTier) -> tuple[Any, str, str, str]:
        cache_key = (tier, self.config.api_version)
        with self._client_lock:
            existing = self._clients.get(cache_key)
            if existing is not None:
                return existing

            try:
                api_key, key_source = self._api_key_resolver(tier, self.config.env_file)
            except Exception as exc:  # noqa: BLE001
                raise _TierKeyUnavailableError(f"{tier}_key_unavailable:{exc}") from exc

            key_masked = mask_key(api_key)
            if not self._clients:
                normalize_proxy_env(self.config.default_proxy)

            if self._client_factory is not None:
                client = self._client_factory(api_key, self.config.api_version)
            else:
                from google import genai  # type: ignore[import-not-found]

                client = genai.Client(
                    api_key=api_key,
                    http_options={"api_version": self.config.api_version},
                )
            entry = (client, api_key, key_masked, key_source)
            self._clients[cache_key] = entry
            return entry

    def _tiers_to_try(self) -> list[KeyTier]:
        tiers: list[KeyTier] = [self.config.tier]
        if self.config.tier == "free" and self.config.fallback_to_paid:
            tiers.append("paid")
        return tiers

    def is_available(self) -> bool:
        """Return True if any configured tier key resolves and ``google.genai`` is importable."""
        key_ok = False
        for tier in self._tiers_to_try():
            try:
                self._api_key_resolver(tier, self.config.env_file)
                key_ok = True
                break
            except Exception:  # noqa: BLE001
                continue
        if not key_ok:
            return False
        if self._client_factory is not None:
            return True
        return importlib.util.find_spec("google.genai") is not None

    @staticmethod
    def build_prompt(target_desc: str) -> str:
        """Build the Robotics-ER 2 pointing prompt with 0-1000 ``[y, x]`` JSON output."""
        target = target_desc.strip()
        return (
            f"Point to the UI element described as: {target}\n"
            "Return ONLY a JSON array in the format: "
            '[{"point": [y, x], "label": "<label>"}]\n'
            "where y and x are integer coordinates normalized to 0-1000 "
            "(y is vertical from top=0 to bottom=1000, x is horizontal from left=0 to right=1000).\n"
            "If the element is not visible on screen, return []."
        )

    def _append_usage(
        self,
        *,
        tier_used: str,
        fallback_reason: str,
        key_masked: str,
        key_source: str,
        target_desc: str,
        result: GroundingResult,
        response: Any = None,
    ) -> None:
        if self.config.usage_path is None:
            return
        record: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "model": self.config.model,
            "tier": tier_used,
            "tier_used": tier_used,
            "fallback_reason": fallback_reason,
            "key_masked": key_masked,
            "key_source": key_source,
            "target_desc": target_desc,
            "ok": result.ok,
            "not_found": result.not_found,
            "reason": result.reason,
            "latency_ms": round(result.latency_ms, 2),
        }
        usage_meta = getattr(response, "usage_metadata", None)
        if usage_meta is not None:
            for field_name in ("prompt_token_count", "candidates_token_count", "total_token_count"):
                val = getattr(usage_meta, field_name, None)
                if isinstance(val, int):
                    record[field_name] = val
        try:
            self.config.usage_path.parent.mkdir(parents=True, exist_ok=True)
            with self.config.usage_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def ground(
        self,
        image: Image.Image | Path | bytes,
        target_desc: str,
    ) -> GroundingResult:
        """Locate ``target_desc`` on ``image`` using ``gemini-robotics-er-2-preview``."""
        if not target_desc.strip():
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="robotics_er2",
                reason="empty_target_desc",
            )

        t0 = time.perf_counter()
        tiers = self._tiers_to_try()
        fallback_reason = ""
        jpg_bytes: bytes | None = None
        last_key_error: str = ""
        last_tier: KeyTier = tiers[0]

        for idx, tier in enumerate(tiers):
            last_tier = tier
            has_next = idx + 1 < len(tiers)

            if tier == "paid" and self.budget_controller is not None:
                auth = self.budget_controller.authorize_call(
                    self.config.model,
                    preferred_tier="paid",
                )
                if not auth.allowed:
                    res = GroundingResult(
                        ok=False,
                        x_norm=None,
                        y_norm=None,
                        tier="robotics_er2",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        reason=f"budget_denied:{auth.reason}",
                    )
                    self.last_tier_used = tier
                    self.last_fallback_reason = fallback_reason
                    self._append_usage(
                        tier_used=tier,
                        fallback_reason=fallback_reason,
                        key_masked="***",
                        key_source="budget_controller",
                        target_desc=target_desc,
                        result=res,
                    )
                    return res

            try:
                client, api_key, key_masked, key_source = self._get_client_entry(tier)
            except _TierKeyUnavailableError as exc:
                last_key_error = str(exc)
                if has_next:
                    fallback_reason = f"{tier}_key_unavailable:{type(exc).__name__}:{str(exc)[:200]}"
                    continue
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="robotics_er2",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason=last_key_error,
                )

            if jpg_bytes is None:
                try:
                    jpg_bytes = _image_to_jpeg_720p(image)
                except Exception as exc:  # noqa: BLE001
                    res = GroundingResult(
                        ok=False,
                        x_norm=None,
                        y_norm=None,
                        tier="robotics_er2",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        reason=f"image_encode_error:{exc}",
                    )
                    self.last_tier_used = tier
                    self.last_fallback_reason = fallback_reason
                    self._append_usage(
                        tier_used=tier,
                        fallback_reason=fallback_reason,
                        key_masked=key_masked,
                        key_source=key_source,
                        target_desc=target_desc,
                        result=res,
                    )
                    return res

            try:
                from google.genai import types  # type: ignore[import-not-found]

                prompt = self.build_prompt(target_desc)
                resp = client.models.generate_content(
                    model=self.config.model,
                    contents=[
                        types.Part.from_bytes(data=jpg_bytes, mime_type="image/jpeg"),
                        prompt,
                    ],
                    config=types.GenerateContentConfig(
                        thinking_config=types.ThinkingConfig(
                            thinking_budget=self.config.thinking_budget
                        )
                    ),
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                raw_text = getattr(resp, "text", None) or ""
                if not raw_text:
                    candidates = getattr(resp, "candidates", None) or []
                    for cand in candidates:
                        content = getattr(cand, "content", None)
                        for part in getattr(content, "parts", None) or []:
                            ptxt = getattr(part, "text", None)
                            if ptxt:
                                raw_text += str(ptxt)
                res = parse_robotics_er2_output(raw_text, latency_ms=elapsed_ms)
                self.last_tier_used = tier
                self.last_fallback_reason = fallback_reason
                self._append_usage(
                    tier_used=tier,
                    fallback_reason=fallback_reason,
                    key_masked=key_masked,
                    key_source=key_source,
                    target_desc=target_desc,
                    result=res,
                    response=resp,
                )
                return res
            except Exception as exc:  # noqa: BLE001
                safe_err = str(exc).replace(api_key, key_masked)
                if has_next and is_quota_or_transient_error(exc):
                    fallback_reason = f"{type(exc).__name__}:{safe_err[:200]}"
                    continue
                res = GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="robotics_er2",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason=f"robotics_er2_error:{type(exc).__name__}:{safe_err}",
                )
                self.last_tier_used = tier
                self.last_fallback_reason = fallback_reason
                self._append_usage(
                    tier_used=tier,
                    fallback_reason=fallback_reason,
                    key_masked=key_masked,
                    key_source=key_source,
                    target_desc=target_desc,
                    result=res,
                )
                return res

        return GroundingResult(
            ok=False,
            x_norm=None,
            y_norm=None,
            tier="robotics_er2",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            reason=last_key_error or f"{last_tier}_key_unavailable",
        )


class GroundingCascade:
    """Multi-tier grounding resolver: SoM -> Robotics-ER 2 -> Deixis -> Direct."""

    def __init__(
        self,
        deixis_client: DeixisLocalClient | None = None,
        *,
        enable_deixis: bool = True,
        robotics_client: RoboticsER2Client | None = None,
    ) -> None:
        self.deixis_client = deixis_client
        self.enable_deixis = enable_deixis
        self.robotics_client = robotics_client

    def resolve(
        self,
        *,
        image: Image.Image | Path | bytes | None = None,
        image_size: tuple[int, int] | None = None,
        som_id: int | str | None = None,
        target_desc: str | None = None,
        som_boxes: Sequence[SomBoxLike] | None = None,
        x_norm: int | float | None = None,
        y_norm: int | float | None = None,
    ) -> GroundingResult:
        """Resolve a target through SoM -> Robotics-ER 2 -> Deixis -> Direct."""
        effective_size = image_size if image_size is not None else _extract_image_size(image)

        # Tier 1: Set-of-Mark lookup (0 ms)
        if som_boxes:
            matched = self._match_som(som_boxes, som_id=som_id, target_desc=target_desc)
            if matched is not None:
                raw_cx = (int(matched.x1) + int(matched.x2)) / 2.0
                raw_cy = (int(matched.y1) + int(matched.y2)) / 2.0
                coord_space = getattr(matched, "coord_space", None)
                if coord_space == "norm":
                    cx = clamp_norm(raw_cx)
                    cy = clamp_norm(raw_cy)
                elif effective_size is not None and effective_size[0] > 0 and effective_size[1] > 0:
                    w, h = effective_size
                    cx = clamp_norm((raw_cx * 1000.0) / float(w))
                    cy = clamp_norm((raw_cy * 1000.0) / float(h))
                else:
                    cx = clamp_norm(raw_cx)
                    cy = clamp_norm(raw_cy)
                return GroundingResult(
                    ok=True,
                    x_norm=cx,
                    y_norm=cy,
                    tier="som",
                    not_found=False,
                    latency_ms=0.0,
                    reason=f"som_box:{matched.box_id}:{matched.label}",
                )

        # Tier 2: Cloud Robotics-ER 2 VLM grounding (free-first -> paid fallback)
        robotics_res: GroundingResult | None = None
        if (
            target_desc
            and target_desc.strip()
            and self.robotics_client is not None
            and self.robotics_client.is_available()
            and image is not None
        ):
            robotics_res = self.robotics_client.ground(image, target_desc)
            if robotics_res.ok:
                return robotics_res

        # Tier 3: Local VLM (Deixis) grounding (optional offline fallback)
        deixis_res: GroundingResult | None = None
        if (
            target_desc
            and target_desc.strip()
            and self.enable_deixis
            and self.deixis_client is not None
            and self.deixis_client.is_available()
            and image is not None
        ):
            deixis_res = self.deixis_client.ground(image, target_desc)
            if deixis_res.ok:
                return deixis_res

        # Tier 4: Direct normalized coordinates fallback
        if x_norm is not None and y_norm is not None:
            return GroundingResult(
                ok=True,
                x_norm=clamp_norm(x_norm),
                y_norm=clamp_norm(y_norm),
                tier="direct",
                not_found=False,
                latency_ms=0.0,
                reason="direct_coords",
            )

        if deixis_res is not None:
            return deixis_res
        if robotics_res is not None:
            return robotics_res

        return GroundingResult(
            ok=False,
            x_norm=None,
            y_norm=None,
            tier="none",
            not_found=False,
            latency_ms=0.0,
            reason="no_grounding_match",
        )

    @staticmethod
    def _match_som(
        som_boxes: Sequence[SomBoxLike],
        *,
        som_id: int | str | None,
        target_desc: str | None,
    ) -> SomBoxLike | None:
        if som_id is not None:
            wanted_id = str(som_id).strip()
            for box in som_boxes:
                if str(box.box_id).strip() == wanted_id:
                    return box

        if target_desc and target_desc.strip():
            needle = target_desc.strip().casefold()
            for box in som_boxes:
                if box.label.strip().casefold() == needle:
                    return box
            for box in som_boxes:
                lbl = box.label.strip().casefold()
                if lbl and (needle in lbl or lbl in needle):
                    return box

        return None


def _to_pil_image(image: Image.Image | Path | bytes | None) -> Image.Image | None:
    """Best-effort conversion of PIL Image / Path / bytes into an RGB PIL Image."""
    if image is None:
        return None
    if isinstance(image, Image.Image):
        return image
    if isinstance(image, Path):
        if not image.is_file():
            return None
        try:
            with Image.open(image) as im:
                return im.convert("RGB")
        except Exception:  # noqa: BLE001
            return None
    if isinstance(image, bytes):
        try:
            with Image.open(io.BytesIO(image)) as im:
                return im.convert("RGB")
        except Exception:  # noqa: BLE001
            return None
    return None


class AutoCoordinateResolver:
    """7-tier GUI coordinate resolver:
    Tier 0: ``anchor_cache`` (LearnedAnchorCache, <5ms)
    Tier 1: ``uia`` (UI Automation provider)
    Tier 2: ``template`` (template matching provider)
    Tier 3: ``ocr`` (OCR provider)
    Tier 4: ``som`` (Set-of-Mark box lookup)
    Tier 5: ``robotics_er2`` (+ optional coarse-to-fine ``robotics_er2_zoom`` via ``crop_roi_hd``)
    Tier 6: ``deixis`` -> ``direct`` normalized coordinates fallback.
    """

    def __init__(
        self,
        *,
        anchor_cache: LearnedAnchorCache | None = None,
        uia_provider: Callable[[str], tuple[int, int] | None] | None = None,
        template_provider: Callable[[Image.Image, str], tuple[int, int] | None] | None = None,
        ocr_provider: Callable[[Image.Image, str], tuple[int, int] | None] | None = None,
        som_grid_grounder: SoMGridGrounder | None = None,
        capability_router: CapabilityRouter | None = None,
        grounding_purpose: str = "cold_explore",
        prefer_som_grid_before_scarce_vlm: bool = True,
        robotics_client: RoboticsER2Client | None = None,
        deixis_client: DeixisLocalClient | None = None,
        enable_deixis: bool = True,
        enable_roi_zoom: bool = False,
        roi_zoom_half_span_norm: int = 150,
        auto_promote_anchor: bool = False,
        auto_promote: bool | None = None,
    ) -> None:
        self.anchor_cache = anchor_cache
        self.uia_provider = uia_provider
        self.template_provider = template_provider
        self.ocr_provider = ocr_provider
        self.som_grid_grounder = som_grid_grounder
        self.capability_router = capability_router
        self.grounding_purpose = grounding_purpose
        self.prefer_som_grid_before_scarce_vlm = bool(prefer_som_grid_before_scarce_vlm)
        self.robotics_client = robotics_client
        self.deixis_client = deixis_client
        self.enable_deixis = enable_deixis
        self.enable_roi_zoom = enable_roi_zoom
        self.roi_zoom_half_span_norm = max(30, min(400, int(roi_zoom_half_span_norm)))
        self.auto_promote_anchor = bool(auto_promote) if auto_promote is not None else bool(auto_promote_anchor)
        self.last_candidate: GroundingCandidate | None = None

    def _record_candidate_and_maybe_promote(
        self,
        target_desc: str | None,
        pil_img: Image.Image | None,
        res: GroundingResult,
    ) -> None:
        if (
            target_desc
            and target_desc.strip()
            and res.ok
            and res.x_norm is not None
            and res.y_norm is not None
        ):
            self.last_candidate = GroundingCandidate(
                target_desc=target_desc.strip(),
                x_norm=res.x_norm,
                y_norm=res.y_norm,
                tier=res.tier,
                image=pil_img,
            )
            if self.auto_promote_anchor and self.anchor_cache is not None and pil_img is not None:
                self.anchor_cache.promote(target_desc, pil_img, res.x_norm, res.y_norm)

    def _maybe_promote(
        self,
        target_desc: str | None,
        pil_img: Image.Image | None,
        res: GroundingResult,
    ) -> None:
        self._record_candidate_and_maybe_promote(target_desc, pil_img, res)

    def confirm_and_promote(
        self,
        candidate: GroundingCandidate | None = None,
        *,
        verified: bool = True,
        uia_name: str = "",
        ocr_text: str = "",
    ) -> DistilledAnchor | None:
        """Promote a VLM grounding candidate to ``anchor_cache`` ONLY when ``verified=True``."""
        if not verified or self.anchor_cache is None:
            return None
        cand = candidate if candidate is not None else self.last_candidate
        if cand is None or cand.image is None or not cand.target_desc.strip():
            return None
        return self.anchor_cache.promote(
            cand.target_desc,
            cand.image,
            cand.x_norm,
            cand.y_norm,
            uia_name=uia_name,
            ocr_text=ocr_text,
        )

    def resolve(
        self,
        *,
        image: Image.Image | Path | bytes | None = None,
        image_size: tuple[int, int] | None = None,
        som_id: int | str | None = None,
        target_desc: str | None = None,
        som_boxes: Sequence[SomBoxLike] | None = None,
        x_norm: int | float | None = None,
        y_norm: int | float | None = None,
        uia_elements: Sequence[Any] | None = None,
        ocr_hits: Sequence[Any] | None = None,
    ) -> GroundingResult:
        """Resolve ``target_desc`` / ``som_id`` / direct coords across all 7 tiers."""
        pil_img = _to_pil_image(image)
        effective_size = image_size if image_size is not None else (pil_img.size if pil_img is not None else _extract_image_size(image))
        desc = target_desc.strip() if target_desc else ""

        # Tier 0: Learned Anchor Cache (<5ms)
        if desc and self.anchor_cache is not None and pil_img is not None:
            t0 = time.perf_counter()
            anchor = self.anchor_cache.lookup(
                desc,
                pil_img,
                uia_elements=uia_elements,
                ocr_hits=ocr_hits,
            )
            if anchor is not None:
                return GroundingResult(
                    ok=True,
                    x_norm=clamp_norm(anchor.x_norm),
                    y_norm=clamp_norm(anchor.y_norm),
                    tier="anchor_cache",
                    not_found=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason=f"anchor_cache:{anchor.target_key}",
                )

        # Tier 1: UI Automation provider
        if desc and self.uia_provider is not None:
            t0 = time.perf_counter()
            hit = self.uia_provider(desc)
            if hit is not None:
                return GroundingResult(
                    ok=True,
                    x_norm=clamp_norm(hit[0]),
                    y_norm=clamp_norm(hit[1]),
                    tier="uia",
                    not_found=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason="uia_provider",
                )

        # Tier 2: Template matching provider
        if desc and self.template_provider is not None and pil_img is not None:
            t0 = time.perf_counter()
            hit = self.template_provider(pil_img, desc)
            if hit is not None:
                return GroundingResult(
                    ok=True,
                    x_norm=clamp_norm(hit[0]),
                    y_norm=clamp_norm(hit[1]),
                    tier="template",
                    not_found=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason="template_provider",
                )

        # Tier 3: OCR provider
        if desc and self.ocr_provider is not None and pil_img is not None:
            t0 = time.perf_counter()
            hit = self.ocr_provider(pil_img, desc)
            if hit is not None:
                return GroundingResult(
                    ok=True,
                    x_norm=clamp_norm(hit[0]),
                    y_norm=clamp_norm(hit[1]),
                    tier="ocr",
                    not_found=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    reason="ocr_provider",
                )

        # Tier 4a: Set-of-Mark lookup (0 ms)
        if som_boxes:
            matched = GroundingCascade._match_som(som_boxes, som_id=som_id, target_desc=target_desc)
            if matched is not None:
                raw_cx = (int(matched.x1) + int(matched.x2)) / 2.0
                raw_cy = (int(matched.y1) + int(matched.y2)) / 2.0
                coord_space = getattr(matched, "coord_space", None)
                if coord_space == "norm":
                    cx = clamp_norm(raw_cx)
                    cy = clamp_norm(raw_cy)
                elif effective_size is not None and effective_size[0] > 0 and effective_size[1] > 0:
                    w, h = effective_size
                    cx = clamp_norm((raw_cx * 1000.0) / float(w))
                    cy = clamp_norm((raw_cy * 1000.0) / float(h))
                else:
                    cx = clamp_norm(raw_cx)
                    cy = clamp_norm(raw_cy)
                return GroundingResult(
                    ok=True,
                    x_norm=cx,
                    y_norm=cy,
                    tier="som",
                    not_found=False,
                    latency_ms=0.0,
                    reason=f"som_box:{matched.box_id}:{matched.label}",
                )

        # Tier 4b: SoMGridGrounder (discrete choice via Decision 2 / Live 4 before scarce VLMs)
        som_grid_res: GroundingResult | None = None
        if (
            self.prefer_som_grid_before_scarce_vlm
            and desc
            and self.som_grid_grounder is not None
            and self.som_grid_grounder.is_available()
            and pil_img is not None
        ):
            som_grid_res = self.som_grid_grounder.ground(
                pil_img,
                desc,
                som_boxes=som_boxes,
                image_size=effective_size,
            )
            if som_grid_res.ok:
                self._maybe_promote(desc, pil_img, som_grid_res)
                return som_grid_res

        # Tier 5a: CapabilityRouter multi-model grounding pool
        router_res: GroundingResult | None = None
        if desc and self.capability_router is not None and image is not None:
            from ..providers.base import ModelCapability, ProviderRequest

            req = ProviderRequest(
                capability=ModelCapability.UI_GROUNDING,
                prompt=desc,
                image=pil_img if pil_img is not None else image,
                payload={
                    "purpose": self.grounding_purpose,
                    "image_size": effective_size,
                },
            )
            resp = self.capability_router.invoke(req)
            tier_label: GroundingTier = (
                "cli_agent" if resp.tier_used == "fallback" else "capability_router"
            )
            reason_tag = f"{resp.provider}:{resp.model}" if resp.model else resp.provider
            if resp.ok:
                rx_raw = resp.data.get("x_norm")
                ry_raw = resp.data.get("y_norm")
                gx_opt: int | None = None
                gy_opt: int | None = None
                not_found_flag = bool(resp.data.get("not_found", False))
                if (
                    isinstance(rx_raw, (int, float))
                    and not isinstance(rx_raw, bool)
                    and isinstance(ry_raw, (int, float))
                    and not isinstance(ry_raw, bool)
                ):
                    gx_opt = clamp_norm(rx_raw)
                    gy_opt = clamp_norm(ry_raw)
                elif not not_found_flag and resp.text:
                    parsed_resp = parse_vlm_grounding_output(
                        resp.text,
                        image_size=effective_size,
                        latency_ms=resp.latency_ms,
                        tier=tier_label,
                    )
                    if parsed_resp.ok:
                        gx_opt = parsed_resp.x_norm
                        gy_opt = parsed_resp.y_norm
                    else:
                        not_found_flag = parsed_resp.not_found

                if gx_opt is not None and gy_opt is not None:
                    total_latency = float(resp.latency_ms)
                    final_raw = resp.text
                    if self.enable_roi_zoom and pil_img is not None:
                        from ..live.frame_pipeline import crop_roi_hd

                        span = self.roi_zoom_half_span_norm
                        rx1 = max(0, gx_opt - span)
                        ry1 = max(0, gy_opt - span)
                        rx2 = min(1000, gx_opt + span)
                        ry2 = min(1000, gy_opt + span)
                        if rx2 <= rx1:
                            rx2 = min(1000, rx1 + 50)
                        if ry2 <= ry1:
                            ry2 = min(1000, ry1 + 50)
                        roi_bytes = crop_roi_hd(pil_img, rx1, ry1, rx2, ry2)
                        fine_req = ProviderRequest(
                            capability=ModelCapability.UI_GROUNDING,
                            prompt=desc,
                            image=roi_bytes,
                            payload={
                                "purpose": self.grounding_purpose,
                                "image_size": _extract_image_size(roi_bytes),
                            },
                        )
                        fine_resp = self.capability_router.invoke(fine_req)
                        if fine_resp.ok:
                            fx_raw = fine_resp.data.get("x_norm")
                            fy_raw = fine_resp.data.get("y_norm")
                            fx_opt: int | None = None
                            fy_opt: int | None = None
                            if (
                                isinstance(fx_raw, (int, float))
                                and not isinstance(fx_raw, bool)
                                and isinstance(fy_raw, (int, float))
                                and not isinstance(fy_raw, bool)
                            ):
                                fx_opt = clamp_norm(fx_raw)
                                fy_opt = clamp_norm(fy_raw)
                            elif fine_resp.text:
                                parsed_fine = parse_vlm_grounding_output(
                                    fine_resp.text,
                                    image_size=_extract_image_size(roi_bytes),
                                    latency_ms=fine_resp.latency_ms,
                                    tier=tier_label,
                                )
                                if parsed_fine.ok:
                                    fx_opt = parsed_fine.x_norm
                                    fy_opt = parsed_fine.y_norm
                            if fx_opt is not None and fy_opt is not None:
                                gx_opt = clamp_norm(rx1 + (rx2 - rx1) * (fx_opt / 1000.0))
                                gy_opt = clamp_norm(ry1 + (ry2 - ry1) * (fy_opt / 1000.0))
                                total_latency += float(fine_resp.latency_ms)
                                final_raw = fine_resp.text
                    router_res = GroundingResult(
                        ok=True,
                        x_norm=gx_opt,
                        y_norm=gy_opt,
                        tier=tier_label,
                        not_found=False,
                        latency_ms=total_latency,
                        raw_output=final_raw,
                        reason=reason_tag,
                    )
                    self._maybe_promote(desc, pil_img, router_res)
                    return router_res

                router_res = GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier=tier_label,
                    not_found=not_found_flag,
                    latency_ms=float(resp.latency_ms),
                    raw_output=resp.text,
                    reason=f"{reason_tag}:not_found" if not_found_flag else f"{reason_tag}:parse_failed",
                )
            else:
                router_res = GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier=tier_label,
                    not_found=bool(resp.data.get("not_found", False)),
                    latency_ms=float(resp.latency_ms),
                    raw_output=resp.text,
                    reason=resp.error or f"{reason_tag}:failed",
                )

        # Tier 5b: Cloud Robotics-ER 2 (+ optional coarse-to-fine ROI zoom)
        robotics_res: GroundingResult | None = None
        if (
            desc
            and self.robotics_client is not None
            and self.robotics_client.is_available()
            and image is not None
        ):
            coarse = self.robotics_client.ground(image, desc)
            robotics_res = coarse
            if coarse.ok and coarse.x_norm is not None and coarse.y_norm is not None:
                if self.enable_roi_zoom and pil_img is not None:
                    from ..live.frame_pipeline import crop_roi_hd

                    span = self.roi_zoom_half_span_norm
                    rx1 = max(0, coarse.x_norm - span)
                    ry1 = max(0, coarse.y_norm - span)
                    rx2 = min(1000, coarse.x_norm + span)
                    ry2 = min(1000, coarse.y_norm + span)
                    if rx2 <= rx1:
                        rx2 = min(1000, rx1 + 50)
                    if ry2 <= ry1:
                        ry2 = min(1000, ry1 + 50)
                    roi_bytes = crop_roi_hd(pil_img, rx1, ry1, rx2, ry2)
                    fine = self.robotics_client.ground(roi_bytes, desc)
                    if fine.ok and fine.x_norm is not None and fine.y_norm is not None:
                        gx = clamp_norm(rx1 + (rx2 - rx1) * (fine.x_norm / 1000.0))
                        gy = clamp_norm(ry1 + (ry2 - ry1) * (fine.y_norm / 1000.0))
                        zoom_res = GroundingResult(
                            ok=True,
                            x_norm=gx,
                            y_norm=gy,
                            tier="robotics_er2_zoom",
                            not_found=False,
                            latency_ms=coarse.latency_ms + fine.latency_ms,
                            raw_output=fine.raw_output,
                            reason="robotics_er2_zoom",
                        )
                        self._maybe_promote(desc, pil_img, zoom_res)
                        return zoom_res
                self._maybe_promote(desc, pil_img, coarse)
                return coarse

        # Tier 6a: Local VLM (Deixis)
        deixis_res: GroundingResult | None = None
        if (
            desc
            and self.enable_deixis
            and self.deixis_client is not None
            and self.deixis_client.is_available()
            and image is not None
        ):
            deixis_res = self.deixis_client.ground(image, desc)
            if deixis_res.ok:
                self._maybe_promote(desc, pil_img, deixis_res)
                return deixis_res

        # Tier 6b: Direct normalized coordinates fallback
        if x_norm is not None and y_norm is not None:
            return GroundingResult(
                ok=True,
                x_norm=clamp_norm(x_norm),
                y_norm=clamp_norm(y_norm),
                tier="direct",
                not_found=False,
                latency_ms=0.0,
                reason="direct_coords",
            )

        if deixis_res is not None:
            return deixis_res
        if robotics_res is not None:
            return robotics_res
        if router_res is not None:
            return router_res
        if som_grid_res is not None:
            return som_grid_res

        return GroundingResult(
            ok=False,
            x_norm=None,
            y_norm=None,
            tier="none",
            not_found=False,
            latency_ms=0.0,
            reason="no_grounding_match",
        )


def build_grounding_provider_pool(
    *,
    budget: BudgetController | None = None,
    free_gemini_models: Sequence[str] = ("gemini-robotics-er-2-preview", "gemini-4-hydrogen"),
    paid_gemini_model: str | None = "gemini-robotics-er-2-preview",
    openai_compat_configs: Sequence[Any] = (),
    cli_agent_config: Any | None = None,
    env_file: Path | None = None,
    usage_path: Path | None = None,
    default_proxy: str | None = None,
    api_key_resolver: ApiKeyResolver | None = None,
    cooldown_s: float = 30.0,
    clock: Callable[[], float] | None = None,
) -> CapabilityRouter:
    """Build a multi-model ``CapabilityRouter`` pool for ``UI_GROUNDING`` with per-model RPD spillover."""
    from ..providers.base import ModelCapability, ModelProvider
    from ..providers.cli_agent_provider import CliAgentProvider
    from ..providers.gemini_provider import GeminiProvider
    from ..providers.openai_compat_provider import OpenAICompatProvider
    from ..providers.router import CapabilityRouter
    from ..runtime.budget import BudgetController

    eff_budget = budget if budget is not None else BudgetController()
    providers: list[ModelProvider] = []
    grounding_caps = frozenset({ModelCapability.UI_GROUNDING})

    for model_name in free_gemini_models:
        providers.append(
            GeminiProvider(
                tier="free",
                name=f"gemini_free_{model_name}",
                capabilities=grounding_caps,
                env_file=env_file,
                usage_path=usage_path,
                default_proxy=default_proxy,
                api_key_resolver=api_key_resolver,
                grounding_model=model_name,
            )
        )

    for cfg in openai_compat_configs:
        providers.append(OpenAICompatProvider(cfg))

    if paid_gemini_model:
        providers.append(
            GeminiProvider(
                tier="paid",
                name=f"gemini_paid_{paid_gemini_model}",
                capabilities=grounding_caps,
                env_file=env_file,
                usage_path=usage_path,
                default_proxy=default_proxy,
                api_key_resolver=api_key_resolver,
                grounding_model=paid_gemini_model,
            )
        )

    if cli_agent_config is not None:
        providers.append(CliAgentProvider(cli_agent_config, clock=clock))

    return CapabilityRouter(
        providers,
        budget=eff_budget,
        cooldown_s=cooldown_s,
        clock=clock,
    )


GroundingRouter = GroundingCascade

__all__ = [
    "DEFAULT_DEIXIS_4B_MODEL_DIR",
    "DEFAULT_DEIXIS_MODEL_DIR",
    "DEFAULT_LLAMA_BIN_DIR",
    "DEIXIS_CLICK_PROMPT_PREFIX",
    "AutoCoordinateResolver",
    "DeixisConfig",
    "DeixisLocalClient",
    "DeixisVariant",
    "GroundingCandidate",
    "GroundingCascade",
    "GroundingResult",
    "GroundingRouter",
    "GroundingTier",
    "LocalVLMConfig",
    "RoboticsER2Client",
    "RoboticsER2Config",
    "SomBoxLike",
    "build_grounding_provider_pool",
    "clamp_norm",
    "is_quota_or_transient_error",
    "parse_deixis_output",
    "parse_robotics_er2_output",
    "parse_vlm_grounding_output",
]
