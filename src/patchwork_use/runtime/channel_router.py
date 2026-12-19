"""Tiered ChannelRouter with confidence gating, latency budget, TTL cache, and automatic fallback."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..capabilities.registry import CapabilityRegistry
from ..kernel.types import ChannelTier, channel_tier_label


def _norm_cap(name: str) -> str:
    return name.strip().lower()


def _cache_key(capability: str, provider_name: str, params: dict[str, Any]) -> str:
    encoded = json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return f"{capability}|{provider_name}|{encoded}"


@dataclass(slots=True)
class ChannelProvider:
    """Single execution or observation channel for a logical capability."""

    capability: str
    tier: int
    provider_name: str
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    reliability: float = 1.0
    estimated_latency_ms: float = 10.0
    cost_weight: float = 0.0
    description: str = ""
    cache_ttl_s: float = 0.0
    side_effect: str = "local_write"
    commit_point: bool = False
    params_schema: dict[str, Any] = field(default_factory=dict)

    def to_summary(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "tier": int(self.tier),
            "tier_label": channel_tier_label(self.tier),
            "provider_name": self.provider_name,
            "reliability": float(self.reliability),
            "estimated_latency_ms": float(self.estimated_latency_ms),
            "side_effect": self.side_effect,
            "commit_point": bool(self.commit_point),
            "description": self.description,
            "params_schema": dict(self.params_schema),
        }


@dataclass(slots=True)
class _ProviderStats:
    calls: int = 0
    successes: int = 0
    failures: int = 0
    ema_latency_ms: float = 0.0
    last_confidence: float = 1.0

    def record(self, *, ok: bool, latency_ms: float, confidence: float) -> None:
        self.calls += 1
        if ok:
            self.successes += 1
        else:
            self.failures += 1
        if self.calls == 1:
            self.ema_latency_ms = latency_ms
        else:
            self.ema_latency_ms = 0.3 * latency_ms + 0.7 * self.ema_latency_ms
        self.last_confidence = confidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "successes": self.successes,
            "failures": self.failures,
            "success_rate": (self.successes / self.calls) if self.calls else 1.0,
            "ema_latency_ms": round(self.ema_latency_ms, 3),
            "last_confidence": round(self.last_confidence, 4),
        }


@dataclass(slots=True)
class ChannelRouteResult:
    """Structured result returned by :meth:`ChannelRouter.route`."""

    ok: bool
    capability: str
    result: dict[str, Any] = field(default_factory=dict)
    chosen_tier: int | None = None
    chosen_tier_label: str = ""
    chosen_provider: str = ""
    confidence: float = 0.0
    latency_ms: float = 0.0
    from_cache: bool = False
    attempts: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "capability": self.capability,
            "result": dict(self.result),
            "chosen_tier": self.chosen_tier,
            "chosen_tier_label": self.chosen_tier_label,
            "chosen_provider": self.chosen_provider,
            "confidence": float(self.confidence),
            "latency_ms": round(float(self.latency_ms), 3),
            "from_cache": bool(self.from_cache),
            "attempts": list(self.attempts),
            "reason": self.reason,
        }


class ChannelRouter:
    """Routes capabilities across tiered providers with confidence gating, budget, and fallback."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, list[ChannelProvider]] = {}
        self._stats: dict[tuple[str, str], _ProviderStats] = {}
        self._cache: dict[str, tuple[float, dict[str, Any], float]] = {}

    def register(
        self,
        capability: str,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        tier: int = int(ChannelTier.P0_NATIVE_API),
        provider_name: str = "default",
        reliability: float = 1.0,
        estimated_latency_ms: float = 10.0,
        cost_weight: float = 0.0,
        description: str = "",
        cache_ttl_s: float = 0.0,
        side_effect: str = "local_write",
        commit_point: bool = False,
        params_schema: dict[str, Any] | None = None,
    ) -> ChannelProvider:
        cap_key = _norm_cap(capability)
        if not cap_key:
            raise ValueError("capability must be a non-empty string")
        prov = ChannelProvider(
            capability=cap_key,
            tier=int(tier),
            provider_name=provider_name.strip() or "default",
            handler=handler,
            reliability=max(0.0, min(1.0, float(reliability))),
            estimated_latency_ms=max(0.0, float(estimated_latency_ms)),
            cost_weight=max(0.0, float(cost_weight)),
            description=description,
            cache_ttl_s=max(0.0, float(cache_ttl_s)),
            side_effect=side_effect,
            commit_point=bool(commit_point),
            params_schema=dict(params_schema or {}),
        )
        with self._lock:
            bucket = self._providers.setdefault(cap_key, [])
            bucket.append(prov)
            bucket.sort(key=lambda p: (p.tier, p.estimated_latency_ms, p.provider_name))
            self._stats.setdefault((cap_key, prov.provider_name), _ProviderStats())
        return prov

    def register_from_registry(self, registry: CapabilityRegistry) -> int:
        """Bridge all providers from an existing v0.1.4 :class:`CapabilityRegistry`."""
        count = 0
        for cap_name in registry.list_capabilities():
            for entry in registry.resolve(cap_name):
                self.register(
                    capability=entry.capability,
                    handler=entry.handler,
                    tier=entry.tier,
                    provider_name=entry.adapter_name,
                    reliability=max(0.5, 1.0 - 0.08 * entry.tier),
                    estimated_latency_ms=10.0 * (entry.tier + 1),
                    description=entry.description,
                )
                count += 1
        return count

    def resolve(self, capability: str) -> list[ChannelProvider]:
        cap_key = _norm_cap(capability)
        with self._lock:
            return list(self._providers.get(cap_key, ()))

    def has_capability(self, capability: str) -> bool:
        return bool(self.resolve(capability))

    def get_primary_provider(self, capability: str) -> ChannelProvider | None:
        providers = self.resolve(capability)
        return providers[0] if providers else None

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def stats(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {f"{cap}:{prov}": st.to_dict() for (cap, prov), st in sorted(self._stats.items())}

    def search(self, query: str = "", *, limit: int = 20) -> list[dict[str, Any]]:
        """Progressive capability discovery matching query substring against name/description/provider."""
        needle = query.strip().casefold()
        out: list[dict[str, Any]] = []
        with self._lock:
            for cap_key in sorted(self._providers.keys()):
                providers = self._providers[cap_key]
                if not providers:
                    continue
                primary = providers[0]
                if needle:
                    haystack = " ".join(
                        [cap_key, primary.description, *(p.provider_name for p in providers)]
                    ).casefold()
                    if needle not in haystack:
                        continue
                out.append(
                    {
                        "capability": cap_key,
                        "description": primary.description,
                        "best_tier": primary.tier,
                        "best_tier_label": channel_tier_label(primary.tier),
                        "side_effect": primary.side_effect,
                        "commit_point": any(p.commit_point for p in providers),
                        "params_schema": dict(primary.params_schema),
                        "providers": [
                            {
                                "provider_name": p.provider_name,
                                "tier": p.tier,
                                "tier_label": channel_tier_label(p.tier),
                                "reliability": p.reliability,
                                "estimated_latency_ms": p.estimated_latency_ms,
                            }
                            for p in providers
                        ],
                    }
                )
                if len(out) >= max(1, int(limit)):
                    break
        return out

    def route(
        self,
        capability: str,
        params: dict[str, Any] | None = None,
        *,
        min_confidence: float = 0.7,
        latency_budget_ms: float | None = None,
        max_tier: int | None = None,
        use_cache: bool = True,
    ) -> ChannelRouteResult:
        """Route ``capability`` across providers ordered by tier with confidence & latency gating."""
        cap_key = _norm_cap(capability)
        providers = self.resolve(cap_key)
        if not providers:
            return ChannelRouteResult(
                ok=False,
                capability=cap_key,
                reason=f"CAPABILITY_NOT_FOUND:{cap_key}",
            )

        # Session authorizes the primary provider's effect. Never switch effect
        # classes during budget reordering or fallback.
        effect = providers[0].side_effect
        if any(p.side_effect != effect for p in providers):
            return ChannelRouteResult(
                ok=False, capability=cap_key, reason=f"MIXED_SIDE_EFFECTS:{cap_key}"
            )
        read_only = effect == "read_only"
        use_cache = use_cache and read_only

        if max_tier is not None:
            providers = [p for p in providers if p.tier <= int(max_tier)]
            if not providers:
                return ChannelRouteResult(
                    ok=False,
                    capability=cap_key,
                    reason=f"NO_CHANNEL_WITHIN_MAX_TIER:{max_tier}",
                )

        # Prefer providers whose estimated/observed latency fits within latency_budget_ms.
        if latency_budget_ms is not None:
            budget = float(latency_budget_ms)
            within: list[ChannelProvider] = []
            over: list[ChannelProvider] = []
            with self._lock:
                for prov in providers:
                    st = self._stats.get((cap_key, prov.provider_name))
                    est = (
                        st.ema_latency_ms if (st is not None and st.calls > 0) else prov.estimated_latency_ms
                    )
                    if est <= budget:
                        within.append(prov)
                    else:
                        over.append(prov)
            providers = within + over if within else over

        payload = dict(params or {})
        attempts: list[dict[str, Any]] = []
        best_low_conf: tuple[ChannelProvider, dict[str, Any], float, float] | None = None
        last_reason = f"ALL_CHANNELS_FAILED:{cap_key}"

        uncertain_write: tuple[ChannelProvider, str, float] | None = None
        for prov in providers:
            t_label = channel_tier_label(prov.tier)

            # Check TTL cache for cacheable providers
            if use_cache and prov.cache_ttl_s > 0.0:
                ck = _cache_key(cap_key, prov.provider_name, payload)
                with self._lock:
                    cached = self._cache.get(ck)
                if cached is not None:
                    exp_mono, cached_res, cached_conf = cached
                    if time.monotonic() <= exp_mono and cached_conf >= float(min_confidence):
                        attempts.append(
                            {
                                "provider": prov.provider_name,
                                "tier": prov.tier,
                                "tier_label": t_label,
                                "ok": True,
                                "confidence": cached_conf,
                                "latency_ms": 0.0,
                                "from_cache": True,
                            }
                        )
                        return ChannelRouteResult(
                            ok=True,
                            capability=cap_key,
                            result=dict(cached_res),
                            chosen_tier=prov.tier,
                            chosen_tier_label=t_label,
                            chosen_provider=prov.provider_name,
                            confidence=cached_conf,
                            latency_ms=0.0,
                            from_cache=True,
                            attempts=attempts,
                        )

            t0 = time.perf_counter()
            try:
                raw_res = prov.handler(dict(payload))
                res = dict(raw_res) if isinstance(raw_res, dict) else {"ok": True, "value": raw_res}
            except Exception as exc:  # noqa: BLE001
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                err_reason = f"PROVIDER_ERROR:{type(exc).__name__}:{exc}"
                last_reason = err_reason
                with self._lock:
                    self._stats.setdefault((cap_key, prov.provider_name), _ProviderStats()).record(
                        ok=False, latency_ms=elapsed_ms, confidence=0.0
                    )
                attempts.append(
                    {
                        "provider": prov.provider_name,
                        "tier": prov.tier,
                        "tier_label": t_label,
                        "ok": False,
                        "confidence": 0.0,
                        "latency_ms": round(elapsed_ms, 3),
                        "reason": err_reason,
                    }
                )
                if not read_only:
                    uncertain_write = (prov, t_label, elapsed_ms)
                    break
                continue

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            ok = bool(res.get("ok", True))
            try:
                conf = float(res.get("confidence", prov.reliability if ok else 0.0))
                if not 0.0 <= conf <= 1.0:
                    raise ValueError
            except (ValueError, TypeError, OverflowError):
                ok, conf = False, 0.0
                res["reason"] = "INVALID_CONFIDENCE"
            conf = max(0.0, min(1.0, conf))

            with self._lock:
                self._stats.setdefault((cap_key, prov.provider_name), _ProviderStats()).record(
                    ok=ok, latency_ms=elapsed_ms, confidence=conf
                )

            if ok and conf >= float(min_confidence):
                if use_cache and prov.cache_ttl_s > 0.0:
                    ck = _cache_key(cap_key, prov.provider_name, payload)
                    with self._lock:
                        self._cache[ck] = (time.monotonic() + prov.cache_ttl_s, dict(res), conf)
                attempts.append(
                    {
                        "provider": prov.provider_name,
                        "tier": prov.tier,
                        "tier_label": t_label,
                        "ok": True,
                        "confidence": conf,
                        "latency_ms": round(elapsed_ms, 3),
                    }
                )
                return ChannelRouteResult(
                    ok=True,
                    capability=cap_key,
                    result=res,
                    chosen_tier=prov.tier,
                    chosen_tier_label=t_label,
                    chosen_provider=prov.provider_name,
                    confidence=conf,
                    latency_ms=elapsed_ms,
                    from_cache=False,
                    attempts=attempts,
                )

            # A provider may decline before dispatch. No other failure or
            # low-confidence response authorizes a second mutation.
            if not read_only and not (
                res.get("ok") is False and res.get("execution_status") == "not_applied"
            ):
                uncertain_write = (prov, t_label, elapsed_ms)
                last_reason = str(res.get("reason") or ("LOW_CONFIDENCE" if ok else "CHANNEL_FAILED"))
                attempts.append({
                    "provider": prov.provider_name, "tier": prov.tier, "tier_label": t_label,
                    "ok": False, "confidence": conf, "latency_ms": elapsed_ms, "reason": last_reason,
                })
                break

            if ok and conf < float(min_confidence):
                reason = f"LOW_CONFIDENCE:{conf:.3f}<{float(min_confidence):.3f}"
                last_reason = reason
                if best_low_conf is None or conf > best_low_conf[2]:
                    best_low_conf = (prov, res, conf, elapsed_ms)
                attempts.append(
                    {
                        "provider": prov.provider_name,
                        "tier": prov.tier,
                        "tier_label": t_label,
                        "ok": False,
                        "confidence": conf,
                        "latency_ms": round(elapsed_ms, 3),
                        "reason": reason,
                    }
                )
                continue

            reason = str(res.get("reason", "") or res.get("error", "") or f"CHANNEL_FAILED:{t_label}")
            last_reason = reason
            attempts.append(
                {
                    "provider": prov.provider_name,
                    "tier": prov.tier,
                    "tier_label": t_label,
                    "ok": False,
                    "confidence": conf,
                    "latency_ms": round(elapsed_ms, 3),
                    "reason": reason,
                }
            )

        if uncertain_write is not None:
            u_prov, u_tier_label, u_elapsed_ms = uncertain_write
            return ChannelRouteResult(
                ok=False,
                capability=cap_key,
                chosen_provider=u_prov.provider_name,
                chosen_tier=u_prov.tier,
                chosen_tier_label=u_tier_label,
                latency_ms=u_elapsed_ms,
                attempts=attempts,
                reason=f"WRITE_OUTCOME_UNKNOWN:{last_reason}",
                result={"requires_reconciliation": True},
            )

        if best_low_conf is not None:
            prov, res, conf, elapsed_ms = best_low_conf
            return ChannelRouteResult(
                ok=False,
                capability=cap_key,
                result=res,
                chosen_tier=prov.tier,
                chosen_tier_label=channel_tier_label(prov.tier),
                chosen_provider=prov.provider_name,
                confidence=conf,
                latency_ms=elapsed_ms,
                attempts=attempts,
                reason=last_reason,
            )

        return ChannelRouteResult(
            ok=False,
            capability=cap_key,
            attempts=attempts,
            reason=last_reason,
        )


__all__ = [
    "ChannelProvider",
    "ChannelRouteResult",
    "ChannelRouter",
]
