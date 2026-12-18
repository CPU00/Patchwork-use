"""L0 stdlib-only Patchwork-Use kernel: protocol types, WorldModel, ArtifactStore, and contracts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .artifacts import ArtifactStore
    from .contracts import (
        BridgeTransportProtocol,
        MiddlewareProtocol,
        ObserverProtocol,
        RecipeProtocol,
        SnapshotProviderProtocol,
        VerifierProtocol,
    )
    from .paths import is_unc_or_device_path, safe_resolve_local_path
    from .types import (
        ActionOutcome,
        ArtifactRef,
        ChannelTier,
        CommitPointSpec,
        DetailLevel,
        EnvelopeStatus,
        Evidence,
        ExecutionProfile,
        Expectation,
        ExpectationCheckResult,
        ObservationDelta,
        ObservationSnapshot,
        ResponseEnvelope,
        RunProgramResult,
        StateEntity,
        VerificationReport,
        channel_tier_label,
    )
    from .world_model import WorldModel

_EXPORTS: dict[str, tuple[str, str]] = {
    "ActionOutcome": (".types", "ActionOutcome"),
    "ArtifactRef": (".types", "ArtifactRef"),
    "ArtifactStore": (".artifacts", "ArtifactStore"),
    "BridgeTransportProtocol": (".contracts", "BridgeTransportProtocol"),
    "ChannelTier": (".types", "ChannelTier"),
    "CommitPointSpec": (".types", "CommitPointSpec"),
    "DetailLevel": (".types", "DetailLevel"),
    "EnvelopeStatus": (".types", "EnvelopeStatus"),
    "Evidence": (".types", "Evidence"),
    "ExecutionProfile": (".types", "ExecutionProfile"),
    "Expectation": (".types", "Expectation"),
    "ExpectationCheckResult": (".types", "ExpectationCheckResult"),
    "MiddlewareProtocol": (".contracts", "MiddlewareProtocol"),
    "ObservationDelta": (".types", "ObservationDelta"),
    "ObservationSnapshot": (".types", "ObservationSnapshot"),
    "ObserverProtocol": (".contracts", "ObserverProtocol"),
    "RecipeProtocol": (".contracts", "RecipeProtocol"),
    "ResponseEnvelope": (".types", "ResponseEnvelope"),
    "RunProgramResult": (".types", "RunProgramResult"),
    "SnapshotProviderProtocol": (".contracts", "SnapshotProviderProtocol"),
    "StateEntity": (".types", "StateEntity"),
    "VerificationReport": (".types", "VerificationReport"),
    "VerifierProtocol": (".contracts", "VerifierProtocol"),
    "WorldModel": (".world_model", "WorldModel"),
    "channel_tier_label": (".types", "channel_tier_label"),
    "is_unc_or_device_path": (".paths", "is_unc_or_device_path"),
    "safe_resolve_local_path": (".paths", "safe_resolve_local_path"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "ActionOutcome",
    "ArtifactRef",
    "ArtifactStore",
    "BridgeTransportProtocol",
    "ChannelTier",
    "CommitPointSpec",
    "DetailLevel",
    "EnvelopeStatus",
    "Evidence",
    "ExecutionProfile",
    "Expectation",
    "ExpectationCheckResult",
    "MiddlewareProtocol",
    "ObservationDelta",
    "ObservationSnapshot",
    "ObserverProtocol",
    "RecipeProtocol",
    "ResponseEnvelope",
    "RunProgramResult",
    "SnapshotProviderProtocol",
    "StateEntity",
    "VerificationReport",
    "VerifierProtocol",
    "WorldModel",
    "channel_tier_label",
    "is_unc_or_device_path",
    "safe_resolve_local_path",
]
