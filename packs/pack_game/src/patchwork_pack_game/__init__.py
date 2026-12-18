"""Patchwork-Use Domain Pack for generic game automation, local reflex loops, and QA verification."""

from __future__ import annotations

from .backends import (
    BackendTaskResult,
    GameBackendProtocol,
    GenericRpcShimBackend,
    InMemoryMockBackend,
    MaaFrameworkBackend,
    OkMcpBackend,
    Win32LocalBackend,
    build_backend_from_config,
    parse_mcp_http_body,
)
from .capabilities import build_capabilities
from .capture import (
    FrameRingBuffer,
    FrameSourceProtocol,
    SyntheticFrameSource,
    TimestampedFrame,
    Win32WindowCaptureSource,
)
from .grounding import GameGroundingBridge, GameGroundingConfig
from .observers import build_observers
from .pack import GamePackBridge, create_game_bundle, create_game_pack
from .profile import (
    BackendConfig,
    BackendKind,
    DEFAULT_CLIENT_ERROR_PATTERNS,
    DEFAULT_SERVER_ERROR_PATTERNS,
    GameProfile,
    JourneyActionKind,
    JourneySpec,
    JourneyStepSpec,
    TelemetryConfig,
)
from .recipes import build_recipes
from .reflex import (
    MultiFrameVoter,
    ReflexCondition,
    ReflexInterruptRule,
    ReflexLoopConfig,
    ReflexLoopEngine,
    ReflexLoopResult,
    roi_mad,
    roi_mean_rgb,
    template_ncc_score,
)
from .verifiers import build_verifiers

__version__ = "0.1.0"

__all__ = [
    "BackendConfig",
    "BackendKind",
    "BackendTaskResult",
    "DEFAULT_CLIENT_ERROR_PATTERNS",
    "DEFAULT_SERVER_ERROR_PATTERNS",
    "FrameRingBuffer",
    "FrameSourceProtocol",
    "GameBackendProtocol",
    "GameGroundingBridge",
    "GameGroundingConfig",
    "GamePackBridge",
    "GameProfile",
    "GenericRpcShimBackend",
    "InMemoryMockBackend",
    "JourneyActionKind",
    "JourneySpec",
    "JourneyStepSpec",
    "MaaFrameworkBackend",
    "MultiFrameVoter",
    "OkMcpBackend",
    "ReflexCondition",
    "ReflexInterruptRule",
    "ReflexLoopConfig",
    "ReflexLoopEngine",
    "ReflexLoopResult",
    "SyntheticFrameSource",
    "TelemetryConfig",
    "TimestampedFrame",
    "Win32LocalBackend",
    "Win32WindowCaptureSource",
    "__version__",
    "build_backend_from_config",
    "build_capabilities",
    "build_observers",
    "build_recipes",
    "build_verifiers",
    "create_game_bundle",
    "create_game_pack",
    "parse_mcp_http_body",
    "roi_mad",
    "roi_mean_rgb",
    "template_ncc_score",
]
