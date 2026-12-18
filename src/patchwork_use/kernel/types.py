"""Stdlib-only core protocol and domain types for Patchwork-Use L0 kernel."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
import time
from typing import Any, Literal

ExecutionProfile = Literal["fast", "default", "strict"]
EnvelopeStatus = Literal["ok", "failed", "blocked", "needs_confirmation", "conflict"]
DetailLevel = Literal["semantic", "ui", "visual"]


class ChannelTier(IntEnum):
    """Priority-ordered execution/observation channel ladder (lower is faster & more deterministic)."""

    P0_NATIVE_API = 0
    P1_STRUCTURED_UI = 1
    P2_LOCAL_CV_OCR = 2
    P3_LOCAL_VLM = 3
    P4_CLOUD_VLM = 4


_CHANNEL_TIER_LABELS: dict[int, str] = {
    int(ChannelTier.P0_NATIVE_API): "P0_NATIVE_API",
    int(ChannelTier.P1_STRUCTURED_UI): "P1_STRUCTURED_UI",
    int(ChannelTier.P2_LOCAL_CV_OCR): "P2_LOCAL_CV_OCR",
    int(ChannelTier.P3_LOCAL_VLM): "P3_LOCAL_VLM",
    int(ChannelTier.P4_CLOUD_VLM): "P4_CLOUD_VLM",
}


def channel_tier_label(tier: int) -> str:
    """Return a readable label for a :class:`ChannelTier` integer value."""
    return _CHANNEL_TIER_LABELS.get(int(tier), f"P{int(tier)}")


@dataclass(slots=True)
class ArtifactRef:
    """Compact handle referencing a stored artifact kept out of LLM context until requested."""

    handle: str
    media_type: str
    size_bytes: int
    sha256: str
    summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_ns: int = field(default_factory=time.time_ns)

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "media_type": self.media_type,
            "size_bytes": int(self.size_bytes),
            "sha256": self.sha256,
            "summary": self.summary,
            "metadata": dict(self.metadata),
            "created_ns": int(self.created_ns),
        }


@dataclass(slots=True)
class Evidence:
    """Typed observation or verification evidence emitted by a channel or verifier."""

    source: str
    kind: str
    value: Any
    confidence: float = 1.0
    reliability: float = 1.0
    timestamp_ns: int = field(default_factory=time.time_ns)
    artifact_ref: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "kind": self.kind,
            "value": self.value,
            "confidence": float(self.confidence),
            "reliability": float(self.reliability),
            "timestamp_ns": int(self.timestamp_ns),
            "artifact_ref": self.artifact_ref,
            "detail": self.detail,
        }


@dataclass(slots=True)
class StateEntity:
    """Typed entity stored in :class:`WorldModel` with per-source provenance and confidence."""

    scope: str
    entity_id: str
    kind: str
    attributes: dict[str, Any] = field(default_factory=dict)
    source: str = "native_api"
    confidence: float = 1.0
    attr_sources: dict[str, str] = field(default_factory=dict)
    attr_confidences: dict[str, float] = field(default_factory=dict)
    revision: int = 0
    updated_ns: int = field(default_factory=time.time_ns)

    def get(self, key: str, default: Any = None) -> Any:
        return self.attributes.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "entity_id": self.entity_id,
            "kind": self.kind,
            "attributes": dict(self.attributes),
            "source": self.source,
            "confidence": float(self.confidence),
            "attr_sources": dict(self.attr_sources),
            "attr_confidences": dict(self.attr_confidences),
            "revision": int(self.revision),
            "updated_ns": int(self.updated_ns),
        }


@dataclass(slots=True)
class ObservationSnapshot:
    """Point-in-time snapshot of matching entities in :class:`WorldModel`."""

    revision: int
    scope: str | None
    detail: str
    entities: dict[str, StateEntity] = field(default_factory=dict)
    artifacts: list[ArtifactRef] = field(default_factory=list)
    timestamp_ns: int = field(default_factory=time.time_ns)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "snapshot",
            "revision": int(self.revision),
            "scope": self.scope,
            "detail": self.detail,
            "entities": {k: v.to_dict() for k, v in self.entities.items()},
            "artifacts": [a.to_dict() for a in self.artifacts],
            "timestamp_ns": int(self.timestamp_ns),
        }


@dataclass(slots=True)
class ObservationDelta:
    """Incremental state delta between ``from_revision`` and ``to_revision``."""

    from_revision: int
    to_revision: int
    scope: str | None
    detail: str
    added: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated: dict[str, dict[str, Any]] = field(default_factory=dict)
    removed: list[str] = field(default_factory=list)
    artifacts: list[ArtifactRef] = field(default_factory=list)
    full_resync: bool = False

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.updated or self.removed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "delta",
            "from_revision": int(self.from_revision),
            "to_revision": int(self.to_revision),
            "scope": self.scope,
            "detail": self.detail,
            "has_changes": self.has_changes,
            "full_resync": bool(self.full_resync),
            "added": dict(self.added),
            "updated": dict(self.updated),
            "removed": list(self.removed),
            "artifacts": [a.to_dict() for a in self.artifacts],
        }


@dataclass(slots=True)
class CommitPointSpec:
    """Declarative domain commit point requiring explicit confirmation even in ``fast`` profile."""

    capability: str
    reason: str = ""
    requires_report: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "reason": self.reason,
            "requires_report": bool(self.requires_report),
        }


@dataclass(slots=True)
class Expectation:
    """Declarative post-action expectation evaluated locally against state/result/evidence."""

    target: str
    op: str = "=="
    expected: Any = None
    min_confidence: float = 0.0
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "op": self.op,
            "expected": self.expected,
            "min_confidence": float(self.min_confidence),
            "description": self.description,
        }


@dataclass(slots=True)
class ExpectationCheckResult:
    """Single evaluated expectation or verifier assertion result."""

    expression: str
    ok: bool
    actual: Any = None
    expected: Any = None
    confidence: float = 1.0
    conflict: bool = False
    evidence: list[Evidence] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "expression": self.expression,
            "ok": bool(self.ok),
            "actual": self.actual,
            "expected": self.expected,
            "confidence": float(self.confidence),
            "conflict": bool(self.conflict),
            "evidence": [ev.to_dict() for ev in self.evidence],
            "detail": self.detail,
        }


@dataclass(slots=True)
class VerificationReport:
    """Aggregated outcome of evaluating one or more expectations/verifiers."""

    ok: bool
    summary: str
    checks: list[ExpectationCheckResult] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "summary": self.summary,
            "confidence": float(self.confidence),
            "conflicts": list(self.conflicts),
            "checks": [chk.to_dict() for chk in self.checks],
        }


@dataclass(slots=True)
class ActionOutcome:
    """Structured outcome of executing a single routed capability action."""

    ok: bool
    capability: str
    status: EnvelopeStatus
    result: dict[str, Any] = field(default_factory=dict)
    chosen_tier: int | None = None
    chosen_provider: str = ""
    latency_ms: float = 0.0
    confidence: float = 1.0
    verification: VerificationReport | None = None
    rollback_applied: bool = False
    error: str = ""
    evidence: list[Evidence] = field(default_factory=list)
    artifacts: list[ArtifactRef] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "capability": self.capability,
            "status": self.status,
            "result": dict(self.result),
            "chosen_tier": self.chosen_tier,
            "chosen_provider": self.chosen_provider,
            "latency_ms": float(self.latency_ms),
            "confidence": float(self.confidence),
            "verification": self.verification.to_dict() if self.verification is not None else None,
            "rollback_applied": bool(self.rollback_applied),
            "error": self.error,
            "evidence": [ev.to_dict() for ev in self.evidence],
            "artifacts": [a.to_dict() for a in self.artifacts],
        }


@dataclass(slots=True)
class RunProgramResult:
    """Structured result returned by the Code Mode restricted Python executor."""

    ok: bool
    status: EnvelopeStatus
    return_value: Any = None
    steps_executed: int = 0
    actions_executed: int = 0
    elapsed_ms: float = 0.0
    summary: str = ""
    state_delta: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    trace: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "status": self.status,
            "return_value": self.return_value,
            "steps_executed": int(self.steps_executed),
            "actions_executed": int(self.actions_executed),
            "elapsed_ms": float(self.elapsed_ms),
            "summary": self.summary,
            "state_delta": self.state_delta,
            "verification": self.verification,
            "artifacts": list(self.artifacts),
            "error": self.error,
            "trace": list(self.trace),
        }


@dataclass(slots=True)
class ResponseEnvelope:
    """Unified response envelope exposed across Session SDK and MCP v2 meta-tools."""

    status: EnvelopeStatus
    summary: str
    state_delta: dict[str, Any] = field(default_factory=dict)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    cost: dict[str, Any] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "summary": self.summary,
            "state_delta": dict(self.state_delta),
            "evidence": list(self.evidence),
            "artifacts": list(self.artifacts),
            "cost": dict(self.cost),
            "data": dict(self.data),
        }


__all__ = [
    "ActionOutcome",
    "ArtifactRef",
    "ChannelTier",
    "CommitPointSpec",
    "DetailLevel",
    "EnvelopeStatus",
    "Evidence",
    "ExecutionProfile",
    "Expectation",
    "ExpectationCheckResult",
    "ObservationDelta",
    "ObservationSnapshot",
    "ResponseEnvelope",
    "RunProgramResult",
    "StateEntity",
    "VerificationReport",
    "channel_tier_label",
]
