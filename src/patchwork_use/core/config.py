"""Configuration and safe credential loading for ``patchwork_use``.

Raw API keys are NEVER logged, printed, or stored inside tracked repository files.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Literal

KeyTier = Literal["paid", "free"]
ExecutionMode = Literal["unattended_vdd", "human_present"]
StageMode = Literal["single_vdd_windowed_16x9", "single_vdd_1080p_exclusive", "multi_vdd_headless"]

ApiKeyResolver = Callable[[KeyTier, Path | None], tuple[str, str]]


def default_work_home() -> Path:
    """Resolve the runtime working directory from ``PATCHWORK_HOME`` or ``./.patchwork``."""
    raw = os.environ.get("PATCHWORK_HOME", "").strip()
    if raw:
        return Path(raw)
    return Path.cwd() / ".patchwork"


def default_env_file() -> Path:
    """Resolve the dotenv file from ``PATCHWORK_ENV_FILE``, ``.env.local``, or ``.env``."""
    raw = os.environ.get("PATCHWORK_ENV_FILE", "").strip()
    if raw:
        return Path(raw)
    local_candidate = Path.cwd() / ".env.local"
    if local_candidate.is_file():
        return local_candidate
    return Path.cwd() / ".env"


def _default_vdd_root() -> Path | None:
    raw = os.environ.get("PATCHWORK_VDD_ROOT", "").strip()
    return Path(raw) if raw else None


DEFAULT_ENV_FILE: Path = default_env_file()
DEFAULT_INCIDENT_ROOT: Path = default_work_home() / "incidents"
DEFAULT_STOP_SENTINEL: Path = default_work_home() / "STOP"
DEFAULT_VDD_WORK_ROOT: Path | None = _default_vdd_root()


def normalize_proxy_env(default_proxy: str | None = None) -> dict[str, str]:
    """Normalize HTTP/HTTPS proxy env vars for ``google-genai`` SDK calls.

    - Strips broken ``"1"`` sentinels and unsupported ``socks*`` URIs from ``ALL_PROXY``.
    - Only populates ``HTTPS_PROXY`` / ``HTTP_PROXY`` when ``default_proxy`` or
      ``PATCHWORK_PROXY_URL`` is explicitly configured.
    - Preserves non-SOCKS ``ALL_PROXY`` and pre-existing ``NO_PROXY`` entries while
      ensuring loopback defaults (``127.0.0.1,localhost``) are present in ``NO_PROXY``.
    """
    configured = (
        default_proxy.strip()
        if isinstance(default_proxy, str) and default_proxy.strip()
        else os.environ.get("PATCHWORK_PROXY_URL", "").strip()
    )
    for key in ("HTTPS_PROXY", "HTTP_PROXY"):
        val = os.environ.get(key, "").strip()
        if val == "1":
            if configured:
                os.environ[key] = configured
            else:
                os.environ.pop(key, None)
        elif not val and configured:
            os.environ[key] = configured

    all_val = os.environ.get("ALL_PROXY", "").strip()
    if all_val == "1" or all_val.lower().startswith("socks"):
        os.environ["ALL_PROXY"] = ""

    existing_no_proxy = os.environ.get("NO_PROXY", "").strip()
    if not existing_no_proxy:
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    else:
        parts = [part.strip() for part in existing_no_proxy.split(",") if part.strip()]
        seen = {part.lower() for part in parts}
        changed = False
        for loopback in ("127.0.0.1", "localhost"):
            if loopback not in seen:
                parts.append(loopback)
                seen.add(loopback)
                changed = True
        if changed:
            os.environ["NO_PROXY"] = ",".join(parts)

    return {
        "HTTPS_PROXY": os.environ.get("HTTPS_PROXY", ""),
        "HTTP_PROXY": os.environ.get("HTTP_PROXY", ""),
        "ALL_PROXY": os.environ.get("ALL_PROXY", ""),
        "NO_PROXY": os.environ.get("NO_PROXY", ""),
    }


def resolve_local_vlm_url(
    default: str | None = None,
    env_file: Path | None = None,
) -> str | None:
    """Resolve the local VLM server URL from ``PATCHWORK_LOCAL_VLM_URL`` then ``PATCHWORK_LOCAL_VLM_BASE_URL``."""
    for env_var in ("PATCHWORK_LOCAL_VLM_URL", "PATCHWORK_LOCAL_VLM_BASE_URL"):
        direct = os.environ.get(env_var, "").strip()
        if direct:
            return direct
    if env_file is not None:
        file_vals = load_dotenv_file(env_file)
        for env_var in ("PATCHWORK_LOCAL_VLM_URL", "PATCHWORK_LOCAL_VLM_BASE_URL"):
            from_file = file_vals.get(env_var, "").strip()
            if from_file:
                return from_file
    if isinstance(default, str) and default.strip():
        return default.strip()
    return None


def mask_key(key: str) -> str:
    """Return a safe masked representation of an API key for logs."""
    cleaned = key.strip()
    if len(cleaned) <= 12:
        return "***"
    return f"{cleaned[:7]}...{cleaned[-4:]}"


def load_dotenv_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE dotenv file without mutating ``os.environ``."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


def resolve_api_key(
    tier: KeyTier = "free",
    env_file: Path | None = None,
) -> tuple[str, str]:
    """Resolve ``(api_key, source_label)`` for the requested tier (Free-first default).

    Search order:
    1. Process env ``GEMINI_API_KEY_FREE`` / ``GEMINI_API_KEY_PAID``
    2. ``env_file`` (default: :func:`default_env_file`)
    3. Fallback process env or dotenv ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY``
    """
    env_var = "GEMINI_API_KEY_PAID" if tier == "paid" else "GEMINI_API_KEY_FREE"
    direct = os.environ.get(env_var, "").strip()
    if direct:
        return direct, f"env:{env_var}"

    target_file = env_file if env_file is not None else default_env_file()
    file_vals = load_dotenv_file(target_file)
    from_file = file_vals.get(env_var, "").strip()
    if from_file:
        return from_file, f"dotenv:{target_file.name}:{env_var}"

    for generic in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(generic, "").strip() or file_vals.get(generic, "").strip()
        if val:
            return val, f"fallback:{generic}"

    raise RuntimeError(
        f"Missing Gemini API key for tier={tier!r}. Set {env_var} or place it in {target_file}."
    )


@dataclass(slots=True)
class CostBudgetConfig:
    """USD pricing and hard circuit breakers for Gemini Live sessions."""

    input_text_usd_per_1m: float = 0.75
    input_image_usd_per_1m: float = 1.00
    input_audio_usd_per_1m: float = 3.00
    output_text_usd_per_1m: float = 4.50
    output_audio_usd_per_1m: float = 12.00

    max_session_usd: float = 2.00
    max_daily_usd: float = 10.00
    stagnation_repeat_clicks: int = 5
    stagnation_radius_px: float = 30.0
    stagnation_mad_threshold: float = 2.0
    usage_is_cumulative: bool = False


@dataclass(slots=True)
class LiveModelConfig:
    """Configuration for ``gemini-4-live`` WebSocket sessions."""

    model: str = "gemini-4-live"
    api_version: str = "v1beta"
    use_vertexai: bool = False
    monitor_thinking_level: str = "MINIMAL"
    active_thinking_level: str = "MINIMAL"
    diagnosis_thinking_level: str = "LOW"
    proactive_video: bool = True
    sliding_window_target_tokens: int = 32768
    monitor_fps: float = 0.5
    active_fps: float = 1.0
    # 16:9 aspect-ratio preserving resolution
    frame_size: tuple[int, int] = (1024, 576)
    jpeg_quality: int = 75
    static_mad_threshold: float = 1.5
    heartbeat_interval_s: float = 10.0
    media_resolution: str = "MEDIA_RESOLUTION_LOW"
    turn_coverage: str = "TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO"
    settle_after_video_s: float = 0.3
    max_reconnect_attempts: int = 5


@dataclass(slots=True)
class V2ApiModelsConfig:
    """Patchwork-Use v2 API model routing and tier policy.

    All 4 cloud models (Live 4, Decision 2, Embedding 2, Robotics-ER 2) default
    to free-tier first with automatic paid-tier fallback.
    ``enable_deixis_local`` defaults to ``False`` (optional offline fallback only).
    """

    live_model: str = "gemini-4-live"
    decision_model: str = "gemini-decision-2"
    embedding_model: str = "gemini-embedding-2"
    robotics_model: str = "gemini-robotics-er-2-preview"
    robotics_streaming_model: str = "gemini-robotics-er-2-streaming-preview"
    api_version: str = "v1beta"
    default_tier: Literal["free", "paid"] = "free"
    robotics_tier: Literal["free", "paid"] = "free"
    robotics_fallback_to_paid: bool = True
    enable_deixis_local: bool = False


@dataclass(slots=True)
class PatchworkConfig:
    """Top-level configuration for the Patchwork-Use Computer-Use Arbitrator."""

    zone: str = "default"
    profile: str = "default"
    tier: KeyTier = "free"
    execution_mode: ExecutionMode = "unattended_vdd"
    stage_mode: StageMode = "single_vdd_windowed_16x9"
    env_file: Path = field(default_factory=default_env_file)
    incident_root: Path = field(default_factory=lambda: default_work_home() / "incidents")
    stop_sentinel_path: Path = field(default_factory=lambda: default_work_home() / "STOP")
    vdd_work_root: Path | None = field(default_factory=_default_vdd_root)
    dry_run_input: bool = True
    enable_gm_helper: bool = False
    max_live_explore_steps: int = 25
    max_repair_rounds_per_node: int = 2
    repair_verdict_timeout_s: float = 300.0
    repair_verdict_poll_s: float = 1.0
    budget: CostBudgetConfig = field(default_factory=CostBudgetConfig)
    live_model: LiveModelConfig = field(default_factory=LiveModelConfig)
    v2_models: V2ApiModelsConfig = field(default_factory=V2ApiModelsConfig)

    @property
    def target(self) -> str:
        """Alias for ``zone`` for generic desktop/application contexts."""
        return self.zone

    @target.setter
    def target(self, value: str) -> None:
        self.zone = value

    @property
    def stop_sentinel(self) -> Path:
        """Alias for ``stop_sentinel_path``."""
        return self.stop_sentinel_path

    @stop_sentinel.setter
    def stop_sentinel(self, value: Path) -> None:
        self.stop_sentinel_path = value


LiveAutoloopConfig = PatchworkConfig

__all__ = [
    "ApiKeyResolver",
    "CostBudgetConfig",
    "DEFAULT_ENV_FILE",
    "DEFAULT_INCIDENT_ROOT",
    "DEFAULT_STOP_SENTINEL",
    "DEFAULT_VDD_WORK_ROOT",
    "ExecutionMode",
    "KeyTier",
    "LiveAutoloopConfig",
    "LiveModelConfig",
    "PatchworkConfig",
    "StageMode",
    "V2ApiModelsConfig",
    "default_env_file",
    "default_work_home",
    "load_dotenv_file",
    "mask_key",
    "normalize_proxy_env",
    "resolve_api_key",
    "resolve_local_vlm_url",
]
