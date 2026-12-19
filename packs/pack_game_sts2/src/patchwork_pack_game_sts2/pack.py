"""Read-only mode boundaries and Patchwork SPI. No input capability is registered."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from http.client import HTTPException
from typing import Any, Literal

from patchwork_use.spi.decorators import CapabilityContext, capability
from patchwork_use.spi.manifest import PluginManifest
from patchwork_use.spi.pack import DomainPack

from .native import normalize
from .vision import ScreenEvidence

Mode = Literal["native", "visual", "hybrid"]
Policy = Literal["shadow", "require_marker"]


class Probe:
    """The host owns the sources and the policy. No raw images enter the bridge."""

    def __init__(
        self,
        mode: Mode,
        *,
        snapshot: Callable[[], dict[str, Any]] | None = None,
        visual: ScreenEvidence | None = None,
        policy: Policy = "shadow",
        clock_ns: Callable[[], int] = time.time_ns,
        max_skew_ms: int = 200,
    ):
        if mode not in ("native", "visual", "hybrid"):
            raise ValueError("unknown mode")
        if (snapshot is not None) != (mode != "visual") or (visual is not None) != (mode != "native"):
            raise ValueError("bind exactly the sources for this mode")
        if policy != "shadow" and (mode != "hybrid" or policy != "require_marker"):
            raise ValueError("invalid visual policy")
        if type(max_skew_ms) is not int or max_skew_ms <= 0:
            raise ValueError("invalid max_skew_ms")
        self.mode, self.policy = mode, policy
        self._snapshot, self._visual = snapshot, visual
        self._now, self._max_skew = clock_ns, max_skew_ms * 1_000_000

    def observe(self) -> dict[str, Any]:
        """Return observations and hypothetical choices only. Never submit a move."""
        started = self._now()
        out: dict[str, Any] = {"mode": self.mode, "candidates": [], "read_only": True}
        if self._snapshot is not None:
            try:
                native = normalize(self._snapshot())
            except (OSError, HTTPException, ValueError, TypeError, KeyError) as exc:
                native = {"reason": "bridge_unavailable_or_invalid", "error": type(exc).__name__}
            out["native"] = native
            out["reason"] = native["reason"]
            # One authoritative list. Consumers should not read an alternate list around a veto.
            out["candidates"] = native.pop("candidates", [])
        if self._visual is None:
            return out
        now = self._now()
        evidence = self._visual.read(now)
        out["visual"] = evidence
        if self.mode == "visual":
            return {**out, "reason": "screen_evidence_only"}
        out["policy"] = self.policy
        # The server sample time falls somewhere within the request interval.
        # Require proximity to BOTH endpoints; don't guess based on response time alone.
        captured = evidence.get("timestamp_ns")
        if evidence["kind"] == "unknown" or not isinstance(captured, int):
            audit = "unknown"
        elif started > now or max(abs(captured - started), abs(captured - now)) > self._max_skew:
            audit = "unaligned"
        elif evidence["kind"] == "blocker":
            audit = "conflict" if out["candidates"] else "blocker_observed"
        else:
            audit = "marker_observed"
        out["audit"] = audit
        if self.policy == "require_marker" and out["candidates"] and audit != "marker_observed":
            out.update(candidates=[], reason="visual_hold")
        return out


def create_sts2_pack(
    probe: Probe,
    *,
    audits: deque[dict[str, Any]] | None = None,
) -> DomainPack:
    """Create one pack per window. The host must explicitly bind a data source."""

    @capability(
        "sts2.inspect",
        side_effect="read_only",
        tier=2 if probe.mode == "visual" else 0,
        adapter_name="sts2_screen" if probe.mode == "visual" else "sts2_snapshot",
        description="Inspect a single STS2 decision point. Read-only, no move execution.",
    )
    def inspect(ctx: CapabilityContext) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {"ok": True, "dry_run": True, "mode": probe.mode, "candidates": []}
        observation = probe.observe()
        if probe.mode == "hybrid":
            # Do not put an unverified signal in the decision model's context.
            audit = {k: observation.pop(k) for k in ("audit", "visual", "policy")}
            audit["request_id"] = observation["native"].get("request_id")
            if audits is not None:
                audits.append(audit)
            if probe.policy == "shadow":
                observation["mode"] = "native"
        return {"ok": True, "observation": observation}

    return DomainPack(
        manifest=PluginManifest(name="pack-game-sts2", version="0.1.0", capabilities=["sts2.inspect"]),
        capabilities=[inspect],
    )
