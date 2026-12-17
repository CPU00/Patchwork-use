"""Core provider abstractions, request/response contracts, and runtime metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from pathlib import Path
import time
from typing import Any, Literal, Protocol, runtime_checkable

PrivacyMode = Literal["cloud_allowed", "local_only"]
ProviderTier = Literal["local", "free", "paid", "fallback"]


class ModelCapability(str, Enum):
    """Canonical model capabilities routed by ``CapabilityRouter``."""

    REALTIME_AUDIO = "realtime_audio"
    REALTIME_VIDEO = "realtime_video"
    FAST_CLASSIFICATION = "fast_classification"
    UI_GROUNDING = "ui_grounding"
    VIDEO_AUDIT = "video_audit"
    EMBEDDING = "embedding"
    LONG_HORIZON_PLANNING = "long_horizon_planning"
    SKILL_GENERATION = "skill_generation"


@dataclass(slots=True)
class ProviderRequest:
    """Unified invocation request routed to a capability-compatible provider."""

    capability: ModelCapability
    prompt: str = ""
    image: Any = None
    video_path: Path | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    deadline_ms: int = 15_000
    max_cost_usd: float | None = None
    privacy_mode: PrivacyMode = "cloud_allowed"
    has_side_effects: bool = False


@dataclass(slots=True)
class ProviderResponse:
    """Normalized response returned by any ``ModelProvider`` implementation."""

    ok: bool
    provider: str
    model: str
    tier_used: ProviderTier = "free"
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "model": self.model,
            "tier_used": self.tier_used,
            "latency_ms": round(self.latency_ms, 2),
            "cost_usd": round(self.cost_usd, 6),
            "data": dict(self.data),
            "text": self.text,
            "error": self.error,
        }


@dataclass(slots=True)
class ProviderMetrics:
    """Rolling health, latency percentile, and 429 cooldown metrics for one provider."""

    total_calls: int = 0
    successes: int = 0
    failures: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    cooldown_until_mono: float = 0.0
    max_samples: int = 200

    @property
    def success_rate(self) -> float:
        if self.total_calls <= 0:
            return 1.0
        return self.successes / self.total_calls

    def _percentile(self, pct: float) -> float:
        if not self.latencies_ms:
            return 0.0
        ordered = sorted(self.latencies_ms)
        n = len(ordered)
        if n == 1:
            return float(ordered[0])
        clamped = max(0.0, min(100.0, pct))
        pos = (clamped / 100.0) * (n - 1)
        lo = int(math.floor(pos))
        hi = int(math.ceil(pos))
        if lo == hi:
            return float(ordered[lo])
        frac = pos - lo
        return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)

    @property
    def p50_ms(self) -> float:
        return self._percentile(50.0)

    @property
    def p95_ms(self) -> float:
        return self._percentile(95.0)

    def is_cooling_down(self, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else float(now_mono)
        return now < self.cooldown_until_mono

    def record_call(self, *, ok: bool, latency_ms: float) -> None:
        self.total_calls += 1
        if ok:
            self.successes += 1
        else:
            self.failures += 1
        sample = max(0.0, float(latency_ms))
        self.latencies_ms.append(sample)
        if self.max_samples > 0 and len(self.latencies_ms) > self.max_samples:
            del self.latencies_ms[: -self.max_samples]

    def set_cooldown(self, duration_s: float, now_mono: float | None = None) -> None:
        now = time.monotonic() if now_mono is None else float(now_mono)
        until = now + max(0.0, float(duration_s))
        if until > self.cooldown_until_mono:
            self.cooldown_until_mono = until

    def to_dict(self, now_mono: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        remaining = max(0.0, self.cooldown_until_mono - now)
        return {
            "total_calls": self.total_calls,
            "successes": self.successes,
            "failures": self.failures,
            "success_rate": round(self.success_rate, 4),
            "p50_ms": round(self.p50_ms, 2),
            "p95_ms": round(self.p95_ms, 2),
            "cooling_down": remaining > 0.0,
            "cooldown_remaining_s": round(remaining, 2),
        }


@runtime_checkable
class ModelProvider(Protocol):
    """Protocol implemented by all cloud and local model providers."""

    name: str
    is_local: bool
    tier: ProviderTier

    def supported_capabilities(self) -> frozenset[ModelCapability]: ...

    def estimated_cost_usd(self, req: ProviderRequest) -> float: ...

    def is_available(self) -> bool: ...

    def invoke(self, req: ProviderRequest) -> ProviderResponse: ...


def is_rate_limit_error(error: str) -> bool:
    """Return True if an error message indicates HTTP 429 / quota / rate limiting."""
    lowered = error.lower()
    return any(
        token in lowered
        for token in (
            "429",
            "rate limit",
            "rate_limit",
            "too many requests",
            "resource_exhausted",
            "quota exceeded",
            "overloaded",
        )
    )


__all__ = [
    "ModelCapability",
    "ModelProvider",
    "PrivacyMode",
    "ProviderMetrics",
    "ProviderRequest",
    "ProviderResponse",
    "ProviderTier",
    "is_rate_limit_error",
]
