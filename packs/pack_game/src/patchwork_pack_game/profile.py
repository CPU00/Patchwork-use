"""JSON-serializable game profile, backend, telemetry, and journey specifications."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, cast

BackendKind = Literal["maa", "ok_mcp", "rpc_shim", "win32_local", "mock"]
JourneyActionKind = Literal[
    "run_task",
    "click_target",
    "send_key",
    "input_sequence",
    "wait_state",
    "reflex_run",
]

_VALID_BACKEND_KINDS: frozenset[str] = frozenset(
    {"maa", "ok_mcp", "rpc_shim", "win32_local", "mock"}
)
_VALID_JOURNEY_ACTIONS: frozenset[str] = frozenset(
    {"run_task", "click_target", "send_key", "input_sequence", "wait_state", "reflex_run"}
)

DEFAULT_CLIENT_ERROR_PATTERNS: tuple[str, ...] = (
    "NullReferenceException",
    "KeyNotFoundException",
    "InvalidOperationException",
    "OverflowException",
    "Crash!!!",
    "[Critical]",
)

DEFAULT_SERVER_ERROR_PATTERNS: tuple[str, ...] = (
    "ERR_",
    "ERROR",
    "Traceback",
    "500 ",
)


def _to_str_tuple(raw: Any, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if raw is None:
        return default
    if isinstance(raw, (list, tuple)):
        return tuple(str(x) for x in raw)
    return default


def _to_resolution(raw: Any, default: tuple[int, int] = (1920, 1080)) -> tuple[int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return (int(raw[0]), int(raw[1]))
    return default


@dataclass(slots=True)
class BackendConfig:
    """Declarative configuration for a single game automation backend."""

    kind: BackendKind
    name: str
    endpoint_url: str = ""
    bearer_token: str = ""
    resource_dir: str = ""
    overlay_dir: str = ""
    controller_kind: str = "win32"
    window_title: str = ""
    process_name: str = ""
    screencap_mode: str = "background"
    input_mode: str = "post_message"
    timeout_s: float = 10.0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "endpoint_url": self.endpoint_url,
            "bearer_token": self.bearer_token,
            "resource_dir": self.resource_dir,
            "overlay_dir": self.overlay_dir,
            "controller_kind": self.controller_kind,
            "window_title": self.window_title,
            "process_name": self.process_name,
            "screencap_mode": self.screencap_mode,
            "input_mode": self.input_mode,
            "timeout_s": float(self.timeout_s),
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackendConfig:
        raw_kind = str(data.get("kind", "mock")).strip()
        if raw_kind not in _VALID_BACKEND_KINDS:
            raise ValueError(f"Unsupported backend kind: {raw_kind!r}")
        raw_extra = data.get("extra")
        return cls(
            kind=cast(BackendKind, raw_kind),
            name=str(data.get("name", raw_kind)),
            endpoint_url=str(data.get("endpoint_url", "")),
            bearer_token=str(data.get("bearer_token", "")),
            resource_dir=str(data.get("resource_dir", "")),
            overlay_dir=str(data.get("overlay_dir", "")),
            controller_kind=str(data.get("controller_kind", "win32")),
            window_title=str(data.get("window_title", "")),
            process_name=str(data.get("process_name", "")),
            screencap_mode=str(data.get("screencap_mode", "background")),
            input_mode=str(data.get("input_mode", "post_message")),
            timeout_s=float(data.get("timeout_s", 10.0)),
            extra=dict(raw_extra) if isinstance(raw_extra, dict) else {},
        )


@dataclass(slots=True)
class TelemetryConfig:
    """Configuration for SQLite state inspection and client/server log error scanning."""

    sqlite_path: str = ""
    ignored_tables: tuple[str, ...] = ()
    client_log_path: str = ""
    client_error_patterns: tuple[str, ...] = DEFAULT_CLIENT_ERROR_PATTERNS
    server_log_path: str = ""
    server_error_patterns: tuple[str, ...] = DEFAULT_SERVER_ERROR_PATTERNS

    def to_dict(self) -> dict[str, Any]:
        return {
            "sqlite_path": self.sqlite_path,
            "ignored_tables": list(self.ignored_tables),
            "client_log_path": self.client_log_path,
            "client_error_patterns": list(self.client_error_patterns),
            "server_log_path": self.server_log_path,
            "server_error_patterns": list(self.server_error_patterns),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TelemetryConfig:
        return cls(
            sqlite_path=str(data.get("sqlite_path", "")),
            ignored_tables=_to_str_tuple(data.get("ignored_tables"), ()),
            client_log_path=str(data.get("client_log_path", "")),
            client_error_patterns=_to_str_tuple(
                data.get("client_error_patterns"),
                DEFAULT_CLIENT_ERROR_PATTERNS,
            ),
            server_log_path=str(data.get("server_log_path", "")),
            server_error_patterns=_to_str_tuple(
                data.get("server_error_patterns"),
                DEFAULT_SERVER_ERROR_PATTERNS,
            ),
        )


def _default_primary_backend() -> BackendConfig:
    return BackendConfig(kind="mock", name="mock")


@dataclass(slots=True)
class GameProfile:
    """Complete declarative profile for a target game instance."""

    game_id: str
    display_name: str
    target_resolution: tuple[int, int] = (1920, 1080)
    primary_backend: BackendConfig = field(default_factory=_default_primary_backend)
    fallback_backends: tuple[BackendConfig, ...] = ()
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    hotkeys: dict[str, str] = field(default_factory=dict)
    overlay_dismiss_targets: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id,
            "display_name": self.display_name,
            "target_resolution": [int(self.target_resolution[0]), int(self.target_resolution[1])],
            "primary_backend": self.primary_backend.to_dict(),
            "fallback_backends": [b.to_dict() for b in self.fallback_backends],
            "telemetry": self.telemetry.to_dict(),
            "hotkeys": dict(self.hotkeys),
            "overlay_dismiss_targets": list(self.overlay_dismiss_targets),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GameProfile:
        raw_primary = data.get("primary_backend")
        primary = (
            BackendConfig.from_dict(raw_primary)
            if isinstance(raw_primary, dict)
            else _default_primary_backend()
        )
        raw_fallbacks = data.get("fallback_backends")
        fallbacks: list[BackendConfig] = []
        if isinstance(raw_fallbacks, (list, tuple)):
            for item in raw_fallbacks:
                if isinstance(item, dict):
                    fallbacks.append(BackendConfig.from_dict(item))
        raw_tel = data.get("telemetry")
        telemetry = (
            TelemetryConfig.from_dict(raw_tel)
            if isinstance(raw_tel, dict)
            else TelemetryConfig()
        )
        raw_hotkeys = data.get("hotkeys")
        hotkeys = (
            {str(k): str(v) for k, v in raw_hotkeys.items()}
            if isinstance(raw_hotkeys, dict)
            else {}
        )
        raw_meta = data.get("metadata")
        return cls(
            game_id=str(data.get("game_id", "")),
            display_name=str(data.get("display_name", "")),
            target_resolution=_to_resolution(data.get("target_resolution")),
            primary_backend=primary,
            fallback_backends=tuple(fallbacks),
            telemetry=telemetry,
            hotkeys=hotkeys,
            overlay_dismiss_targets=_to_str_tuple(data.get("overlay_dismiss_targets"), ()),
            metadata=dict(raw_meta) if isinstance(raw_meta, dict) else {},
        )


@dataclass(slots=True)
class JourneyStepSpec:
    """Single declarative step inside a :class:`JourneySpec`."""

    step_id: str
    action: JourneyActionKind
    params: dict[str, Any] = field(default_factory=dict)
    expect: dict[str, Any] = field(default_factory=dict)
    timeout_s: float = 30.0
    optional: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action": self.action,
            "params": dict(self.params),
            "expect": dict(self.expect),
            "timeout_s": float(self.timeout_s),
            "optional": bool(self.optional),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JourneyStepSpec:
        raw_action = str(data.get("action", "run_task")).strip()
        if raw_action not in _VALID_JOURNEY_ACTIONS:
            raise ValueError(f"Unsupported journey step action: {raw_action!r}")
        raw_params = data.get("params")
        raw_expect = data.get("expect")
        return cls(
            step_id=str(data.get("step_id", "")),
            action=cast(JourneyActionKind, raw_action),
            params=dict(raw_params) if isinstance(raw_params, dict) else {},
            expect=dict(raw_expect) if isinstance(raw_expect, dict) else {},
            timeout_s=float(data.get("timeout_s", 30.0)),
            optional=bool(data.get("optional", False)),
        )


@dataclass(slots=True)
class JourneySpec:
    """Multi-step user journey specification with expected state mutations and signals."""

    journey_id: str
    title: str
    steps: list[JourneyStepSpec] = field(default_factory=list)
    expected_mutated_tables: list[str] = field(default_factory=list)
    expected_signals: list[str] = field(default_factory=list)
    verify_cold_restart: bool = False
    distill_skill_id: str = ""
    virtual_clock_utc: str = ""
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "journey_id": self.journey_id,
            "title": self.title,
            "steps": [s.to_dict() for s in self.steps],
            "expected_mutated_tables": list(self.expected_mutated_tables),
            "expected_signals": list(self.expected_signals),
            "verify_cold_restart": bool(self.verify_cold_restart),
            "distill_skill_id": self.distill_skill_id,
            "virtual_clock_utc": self.virtual_clock_utc,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JourneySpec:
        raw_steps = data.get("steps")
        steps: list[JourneyStepSpec] = []
        if isinstance(raw_steps, (list, tuple)):
            for item in raw_steps:
                if isinstance(item, dict):
                    steps.append(JourneyStepSpec.from_dict(item))
        return cls(
            journey_id=str(data.get("journey_id", "")),
            title=str(data.get("title", "")),
            steps=steps,
            expected_mutated_tables=[str(x) for x in (data.get("expected_mutated_tables") or [])],
            expected_signals=[str(x) for x in (data.get("expected_signals") or [])],
            verify_cold_restart=bool(data.get("verify_cold_restart", False)),
            distill_skill_id=str(data.get("distill_skill_id", "")),
            virtual_clock_utc=str(data.get("virtual_clock_utc", "")),
            tags=[str(x) for x in (data.get("tags") or [])],
        )


__all__ = [
    "BackendConfig",
    "BackendKind",
    "DEFAULT_CLIENT_ERROR_PATTERNS",
    "DEFAULT_SERVER_ERROR_PATTERNS",
    "GameProfile",
    "JourneyActionKind",
    "JourneySpec",
    "JourneyStepSpec",
    "TelemetryConfig",
]
