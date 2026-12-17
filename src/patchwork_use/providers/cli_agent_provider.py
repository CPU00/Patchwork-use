"""Opt-in low-frequency Coding Agent CLI fallback provider (gemini/codex/claude/opencode/custom)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Literal

from PIL import Image

from ..core.grounding import _extract_json_candidates, parse_vlm_grounding_output
from .base import (
    ModelCapability,
    ProviderRequest,
    ProviderResponse,
    ProviderTier,
)

CliKind = Literal["gemini", "codex", "claude", "opencode", "custom"]
CliRunnerFn = Callable[[list[str], str, float], tuple[int, str, str]]

DEFAULT_CLI_AGENT_CAPABILITIES: frozenset[ModelCapability] = frozenset(
    {
        ModelCapability.UI_GROUNDING,
        ModelCapability.LONG_HORIZON_PLANNING,
        ModelCapability.SKILL_GENERATION,
    }
)

DEFAULT_CLI_AGENT_PURPOSES: frozenset[str] = frozenset(
    {
        "cold_explore",
        "drift_self_heal",
        "planning",
        "skill_generation",
        "som_selection",
    }
)


def _default_subprocess_runner(
    cmd: list[str],
    prompt: str,
    timeout_s: float,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"CLI_AGENT_TIMEOUT after {timeout_s}s"
    except OSError as exc:
        return 127, "", f"CLI_AGENT_OS_ERROR: {exc}"


def _write_image_png(image: Any, out_path: Path) -> tuple[int, int] | None:
    """Persist ``PIL.Image``, ``Path``, or ``bytes`` as a PNG file and return ``(w, h)``."""
    if isinstance(image, Image.Image):
        rgb = image.convert("RGB")
        rgb.save(out_path, format="PNG")
        return rgb.size
    if isinstance(image, Path):
        with Image.open(image) as opened:
            rgb = opened.convert("RGB")
            rgb.save(out_path, format="PNG")
            return rgb.size
    if isinstance(image, bytes):
        with Image.open(io.BytesIO(image)) as opened:
            rgb = opened.convert("RGB")
            rgb.save(out_path, format="PNG")
            return rgb.size
    raise TypeError(f"Unsupported image input type: {type(image).__name__}")


@dataclass(slots=True)
class CliAgentConfig:
    """Configuration for opt-in low-frequency local Coding Agent CLI fallback."""

    name: str = "cli_agent_fallback"
    cli_kind: CliKind = "gemini"
    command: tuple[str, ...] = ()
    enabled: bool = False
    tier: ProviderTier = "fallback"
    is_local: bool = False
    max_calls_per_minute: int = 4
    min_interval_s: float = 10.0
    timeout_s: float = 45.0
    allowed_purposes: frozenset[str] = DEFAULT_CLI_AGENT_PURPOSES
    capabilities: frozenset[ModelCapability] = DEFAULT_CLI_AGENT_CAPABILITIES
    estimated_cost_per_call_usd: float = 0.0


class CliAgentProvider:
    """Safe, opt-in ``ModelProvider`` wrapping local Coding Agent CLIs."""

    def __init__(
        self,
        config: CliAgentConfig | None = None,
        *,
        runner: CliRunnerFn | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config: CliAgentConfig = config if config is not None else CliAgentConfig()
        self.name: str = self.config.name
        self.model: str = f"cli:{self.config.cli_kind}"
        self.is_local: bool = self.config.is_local
        self.tier: ProviderTier = self.config.tier
        self._runner: CliRunnerFn = runner if runner is not None else _default_subprocess_runner
        self._custom_runner: bool = runner is not None
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._lock = threading.RLock()
        self._call_timestamps: list[float] = []

    def supported_capabilities(self) -> frozenset[ModelCapability]:
        return self.config.capabilities

    def estimated_cost_usd(self, req: ProviderRequest) -> float:
        del req
        return max(0.0, float(self.config.estimated_cost_per_call_usd))

    def _resolve_command_base(self) -> list[str]:
        if self.config.command:
            return list(self.config.command)
        if self.config.cli_kind == "gemini":
            return ["gemini", "-p"]
        if self.config.cli_kind == "codex":
            return ["codex", "exec"]
        if self.config.cli_kind == "claude":
            return ["claude", "-p"]
        if self.config.cli_kind == "opencode":
            return ["opencode", "run"]
        return []

    def is_available(self) -> bool:
        if not self.config.enabled:
            return False
        if self._custom_runner:
            return True
        cmd = self._resolve_command_base()
        if not cmd:
            return False
        exe = cmd[0]
        return shutil.which(exe) is not None or Path(exe).is_file()

    def _check_and_record_rate_limit(self) -> str | None:
        now = float(self._clock())
        with self._lock:
            cutoff = now - 60.0
            self._call_timestamps = [ts for ts in self._call_timestamps if ts > cutoff]
            if (
                self._call_timestamps
                and self.config.min_interval_s > 0.0
                and (now - self._call_timestamps[-1]) < self.config.min_interval_s
            ):
                remaining = self.config.min_interval_s - (now - self._call_timestamps[-1])
                return (
                    f"CLI_AGENT_RATE_LIMITED: min_interval_s={self.config.min_interval_s} "
                    f"(wait {remaining:.2f}s)"
                )
            if (
                self.config.max_calls_per_minute > 0
                and len(self._call_timestamps) >= self.config.max_calls_per_minute
            ):
                return (
                    f"CLI_AGENT_RATE_LIMITED: max_calls_per_minute="
                    f"{self.config.max_calls_per_minute}"
                )
            self._call_timestamps.append(now)
            return None

    def _build_prompt(self, req: ProviderRequest, img_path: Path | None) -> str:
        parts: list[str] = []
        if img_path is not None:
            parts.append(f"Image file: {img_path}")
        if req.capability == ModelCapability.UI_GROUNDING:
            parts.append(
                f"Locate the UI element: {req.prompt.strip()}\n"
                'Respond ONLY with JSON: {"x_norm": <0..1000>, "y_norm": <0..1000>} '
                'or {"not_found": true}.'
            )
        else:
            parts.append(req.prompt.strip())
        return "\n".join(p for p in parts if p)

    def _parse_stdout_data(
        self,
        stdout: str,
        *,
        image_size: tuple[int, int] | None,
        latency_ms: float,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {}
        parsed = parse_vlm_grounding_output(
            stdout,
            image_size=image_size,
            latency_ms=latency_ms,
            tier="cli_agent",
        )
        if parsed.ok or parsed.not_found:
            data["x_norm"] = parsed.x_norm
            data["y_norm"] = parsed.y_norm
            data["not_found"] = parsed.not_found

        for obj in _extract_json_candidates(stdout):
            if isinstance(obj, dict):
                if "box_id" in obj and "box_id" not in data:
                    data["box_id"] = obj["box_id"]
                if "cell" in obj and "cell" not in data:
                    data["cell"] = obj["cell"]
                if "not_found" in obj and "not_found" not in data:
                    data["not_found"] = bool(obj["not_found"])
                if "parsed_json" not in data:
                    data["parsed_json"] = obj
        return data

    def invoke(self, req: ProviderRequest) -> ProviderResponse:
        if not self.config.enabled:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.model,
                tier_used=self.tier,
                error="CLI_AGENT_DISABLED: opt-in required",
            )

        if req.capability not in self.config.capabilities:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.model,
                tier_used=self.tier,
                error=f"unsupported_capability: {req.capability.value}",
            )

        purpose = str(req.payload.get("purpose", "")).strip()
        if not purpose or purpose not in self.config.allowed_purposes:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.model,
                tier_used=self.tier,
                error=f"CLI_AGENT_PURPOSE_DISALLOWED: purpose={purpose!r}",
            )

        rl_error = self._check_and_record_rate_limit()
        if rl_error is not None:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.model,
                tier_used=self.tier,
                error=rl_error,
            )

        t0 = time.perf_counter()
        timeout_s = min(self.config.timeout_s, max(1.0, req.deadline_ms / 1000.0))
        cmd_base = self._resolve_command_base()
        if not cmd_base and not self._custom_runner:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.model,
                tier_used=self.tier,
                error="CLI_AGENT_NO_COMMAND: configure command or cli_kind",
            )

        tmp_dir_obj: tempfile.TemporaryDirectory[str] | None = None
        img_path: Path | None = None
        img_size: tuple[int, int] | None = None
        raw_size = req.payload.get("image_size")
        if isinstance(raw_size, (list, tuple)) and len(raw_size) == 2:
            try:
                img_size = (int(raw_size[0]), int(raw_size[1]))
            except (TypeError, ValueError):
                img_size = None

        try:
            if req.image is not None:
                tmp_dir_obj = tempfile.TemporaryDirectory(prefix="pw_cli_agent_")
                img_path = Path(tmp_dir_obj.name) / "frame.png"
                written_size = _write_image_png(req.image, img_path)
                if img_size is None:
                    img_size = written_size

            prompt_text = self._build_prompt(req, img_path)
            cmd = list(cmd_base) if cmd_base else [self.config.cli_kind]
            if img_path is not None:
                cmd.extend(["--image", str(img_path)])

            rc, stdout, stderr = self._runner(cmd, prompt_text, timeout_s)
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.model,
                tier_used=self.tier,
                latency_ms=round(elapsed_ms, 2),
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if tmp_dir_obj is not None:
                tmp_dir_obj.cleanup()

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        out_text = (stdout or "").strip()
        if rc != 0 and not out_text:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model=self.model,
                tier_used=self.tier,
                latency_ms=round(elapsed_ms, 2),
                error=f"CLI_AGENT_EXIT_{rc}: {(stderr or '').strip()[:300]}",
            )

        data = self._parse_stdout_data(out_text, image_size=img_size, latency_ms=elapsed_ms)
        data["returncode"] = rc
        data["purpose"] = purpose
        if stderr and stderr.strip():
            data["stderr"] = stderr.strip()[:300]

        # Ensure JSON serializability of any extra parsed fields
        if "parsed_json" in data:
            try:
                json.dumps(data["parsed_json"])
            except TypeError:
                data.pop("parsed_json", None)

        return ProviderResponse(
            ok=True,
            provider=self.name,
            model=self.model,
            tier_used=self.tier,
            latency_ms=round(elapsed_ms, 2),
            cost_usd=self.estimated_cost_usd(req),
            data=data,
            text=out_text,
            error="",
        )


__all__ = [
    "CliAgentConfig",
    "CliAgentProvider",
    "CliKind",
    "CliRunnerFn",
    "DEFAULT_CLI_AGENT_CAPABILITIES",
    "DEFAULT_CLI_AGENT_PURPOSES",
]
