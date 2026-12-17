"""Priority-ordered OS capability registry with automatic tier fallback reporting."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import threading
from typing import Any

from ..adapters.base import SkillAdapter

TIER_P0_API_CLI: int = 0
TIER_P1_BROWSER: int = 1
TIER_P2_UIA: int = 2
TIER_P3_VERIFIED_SKILL: int = 3
TIER_P4_CV_OCR: int = 4
TIER_P5_VLM: int = 5
TIER_P6_RAW_INPUT: int = 6

TIER_LABELS: dict[int, str] = {
    TIER_P0_API_CLI: "P0_API_CLI",
    TIER_P1_BROWSER: "P1_BROWSER",
    TIER_P2_UIA: "P2_UIA",
    TIER_P3_VERIFIED_SKILL: "P3_VERIFIED_SKILL",
    TIER_P4_CV_OCR: "P4_CV_OCR",
    TIER_P5_VLM: "P5_VLM",
    TIER_P6_RAW_INPUT: "P6_RAW_INPUT",
}


def tier_label(tier: int) -> str:
    """Return a human-readable label for a capability tier."""
    return TIER_LABELS.get(int(tier), f"P{int(tier)}")


def _norm_capability(capability: str) -> str:
    return capability.strip().lower()


@dataclass(slots=True)
class CapabilityProviderEntry:
    """Single capability provider registered at a specific priority tier."""

    capability: str
    tier: int
    adapter_name: str
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    description: str = ""


class CapabilityRegistry:
    """Thread-safe capability routing table preferring lower-tier deterministic execution."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, list[CapabilityProviderEntry]] = {}

    def register(
        self,
        capability: str,
        tier: int,
        adapter_name: str,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        description: str = "",
    ) -> CapabilityProviderEntry:
        """Register a handler for ``capability`` at ``tier`` (lower tier = higher priority)."""
        cap_key = _norm_capability(capability)
        if not cap_key:
            raise ValueError("capability must be a non-empty string")
        entry = CapabilityProviderEntry(
            capability=cap_key,
            tier=int(tier),
            adapter_name=adapter_name.strip() or "unknown",
            handler=handler,
            description=description,
        )
        with self._lock:
            bucket = self._entries.setdefault(cap_key, [])
            bucket.append(entry)
            bucket.sort(key=lambda e: (e.tier, e.adapter_name))
        return entry

    def register_adapter(
        self,
        adapter: SkillAdapter,
        tier: int,
        *,
        description_prefix: str = "",
    ) -> list[CapabilityProviderEntry]:
        """Register every capability advertised by ``adapter`` at ``tier``."""
        registered: list[CapabilityProviderEntry] = []
        for cap in adapter.capabilities():
            cap_name = cap.strip()
            if not cap_name:
                continue

            def _make_handler(
                target_adapter: SkillAdapter, target_cap: str
            ) -> Callable[[dict[str, Any]], dict[str, Any]]:
                def _invoke(params: dict[str, Any]) -> dict[str, Any]:
                    return target_adapter.run_skill(target_cap, params)

                return _invoke

            desc = (
                f"{description_prefix}{cap_name}"
                if description_prefix
                else f"{adapter.name}:{cap_name}"
            )
            registered.append(
                self.register(
                    capability=cap_name,
                    tier=tier,
                    adapter_name=adapter.name,
                    handler=_make_handler(adapter, cap_name),
                    description=desc,
                )
            )
        return registered

    def resolve(self, capability: str) -> list[CapabilityProviderEntry]:
        """Return all providers for ``capability`` sorted ascending by ``tier``."""
        cap_key = _norm_capability(capability)
        with self._lock:
            entries = self._entries.get(cap_key, [])
            return sorted(entries, key=lambda e: (e.tier, e.adapter_name))

    def invoke(
        self,
        capability: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke ``capability`` via the highest-priority available tier with fallback."""
        cap_key = _norm_capability(capability)
        entries = self.resolve(cap_key)
        if not entries:
            return {
                "ok": False,
                "capability": cap_key,
                "reason": f"CAPABILITY_NOT_FOUND:{cap_key}",
                "chosen_tier": None,
                "chosen_tier_label": "",
                "chosen_adapter": "",
                "fallback_chain": [],
            }

        payload = dict(params or {})
        fallback_chain: list[dict[str, Any]] = []
        last_reason = f"ALL_TIERS_FAILED:{cap_key}"

        for entry in entries:
            t_label = tier_label(entry.tier)
            try:
                raw_res = entry.handler(dict(payload))
                res = dict(raw_res) if isinstance(raw_res, dict) else {"ok": True, "value": raw_res}
            except Exception as exc:  # noqa: BLE001
                err_reason = f"PROVIDER_ERROR:{type(exc).__name__}:{exc}"
                last_reason = err_reason
                fallback_chain.append(
                    {
                        "tier": entry.tier,
                        "tier_label": t_label,
                        "adapter_name": entry.adapter_name,
                        "ok": False,
                        "reason": err_reason,
                    }
                )
                continue

            ok = bool(res.get("ok", True))
            reason = str(res.get("reason", "")) if not ok else ""
            fallback_chain.append(
                {
                    "tier": entry.tier,
                    "tier_label": t_label,
                    "adapter_name": entry.adapter_name,
                    "ok": ok,
                    "reason": reason,
                }
            )
            if ok:
                return {
                    "ok": True,
                    "capability": cap_key,
                    "chosen_tier": entry.tier,
                    "chosen_tier_label": t_label,
                    "chosen_adapter": entry.adapter_name,
                    "result": res,
                    "fallback_chain": fallback_chain,
                }
            last_reason = reason or f"TIER_FAILED:{t_label}:{entry.adapter_name}"

        return {
            "ok": False,
            "capability": cap_key,
            "reason": last_reason,
            "chosen_tier": None,
            "chosen_tier_label": "",
            "chosen_adapter": "",
            "fallback_chain": fallback_chain,
        }

    def list_capabilities(self) -> dict[str, list[dict[str, Any]]]:
        """Return all registered capabilities and their tier-ordered providers."""
        with self._lock:
            out: dict[str, list[dict[str, Any]]] = {}
            for cap_key in sorted(self._entries.keys()):
                entries = sorted(self._entries[cap_key], key=lambda e: (e.tier, e.adapter_name))
                out[cap_key] = [
                    {
                        "tier": e.tier,
                        "tier_label": tier_label(e.tier),
                        "adapter_name": e.adapter_name,
                        "description": e.description,
                    }
                    for e in entries
                ]
            return out


__all__ = [
    "CapabilityProviderEntry",
    "CapabilityRegistry",
    "TIER_LABELS",
    "TIER_P0_API_CLI",
    "TIER_P1_BROWSER",
    "TIER_P2_UIA",
    "TIER_P3_VERIFIED_SKILL",
    "TIER_P4_CV_OCR",
    "TIER_P5_VLM",
    "TIER_P6_RAW_INPUT",
    "tier_label",
]
