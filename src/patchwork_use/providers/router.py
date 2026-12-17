"""Capability-based multi-provider router with privacy, budget, cooldown, and side-effect guards."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import threading
import time
from typing import Any

from ..runtime.budget import BudgetController, TierName
from .base import (
    ModelCapability,
    ModelProvider,
    ProviderMetrics,
    ProviderRequest,
    ProviderResponse,
    ProviderTier,
    is_rate_limit_error,
)


def _provider_model_key(
    provider: ModelProvider,
    capability: ModelCapability | None = None,
) -> str:
    if capability is not None:
        resolver = getattr(provider, "model_for_capability", None)
        if callable(resolver):
            resolved = resolver(capability)
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
    model = getattr(provider, "model", "")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return provider.name


class CapabilityRouter:
    """Routes ``ProviderRequest`` across registered providers by capability, tier, health, and policy."""

    def __init__(
        self,
        providers: Sequence[ModelProvider] | None = None,
        *,
        budget: BudgetController | None = None,
        cooldown_s: float = 30.0,
        tier_order: tuple[ProviderTier, ...] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.budget: BudgetController | None = budget
        self.cooldown_s: float = max(0.0, float(cooldown_s))
        self._tier_order: tuple[ProviderTier, ...] | None = tier_order
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._lock = threading.RLock()
        self._providers: list[ModelProvider] = []
        self._metrics: dict[str, ProviderMetrics] = {}
        if providers:
            for provider in providers:
                self.register(provider)

    def register(self, provider: ModelProvider) -> None:
        """Register or replace a provider by ``provider.name``."""
        with self._lock:
            for idx, existing in enumerate(self._providers):
                if existing.name == provider.name:
                    self._providers[idx] = provider
                    self._metrics.setdefault(provider.name, ProviderMetrics())
                    return
            self._providers.append(provider)
            self._metrics.setdefault(provider.name, ProviderMetrics())

    def list_providers(self) -> list[ModelProvider]:
        """Return registered providers in registration order."""
        with self._lock:
            return list(self._providers)

    def _tier_rank(self, tier: ProviderTier) -> int:
        if self._tier_order is not None:
            try:
                return self._tier_order.index(tier)
            except ValueError:
                return len(self._tier_order)
        # Default policy: local / free first -> paid -> fallback (e.g. opt-in CLI agent).
        if tier in ("local", "free"):
            return 0
        if tier == "paid":
            return 1
        return 2

    def _select_candidates(
        self,
        req: ProviderRequest,
        now_mono: float,
    ) -> tuple[list[ModelProvider], list[str]]:
        eligible: list[tuple[tuple[int, float, float, int], ModelProvider]] = []
        skipped: list[str] = []

        with self._lock:
            snapshot = list(enumerate(self._providers))
            metrics_map = dict(self._metrics)

        for reg_idx, provider in snapshot:
            if req.capability not in provider.supported_capabilities():
                continue

            if req.privacy_mode == "local_only" and not provider.is_local:
                skipped.append(f"{provider.name}:blocked_by_local_only")
                continue

            if not provider.is_available():
                skipped.append(f"{provider.name}:unavailable")
                continue

            metrics = metrics_map.get(provider.name)
            if metrics is not None and metrics.is_cooling_down(now_mono):
                skipped.append(f"{provider.name}:cooling_down")
                continue

            est_cost = max(0.0, float(provider.estimated_cost_usd(req)))
            if req.max_cost_usd is not None and est_cost > req.max_cost_usd:
                skipped.append(
                    f"{provider.name}:cost_exceeds_max({est_cost:.6f}>{req.max_cost_usd:.6f})"
                )
                continue

            if self.budget is not None and not provider.is_local:
                pref_tier: TierName = "paid" if provider.tier == "paid" else "free"
                auth = self.budget.authorize_call(
                    _provider_model_key(provider, req.capability),
                    preferred_tier=pref_tier,
                    estimated_usd=est_cost,
                )
                if not auth.allowed:
                    skipped.append(f"{provider.name}:budget_denied({auth.reason})")
                    continue
                if provider.tier == "free" and auth.recommended_tier == "paid":
                    skipped.append(f"{provider.name}:free_rpd_exhausted({auth.reason})")
                    continue

            success_rate = metrics.success_rate if metrics is not None else 1.0
            p50_ms = metrics.p50_ms if metrics is not None else 0.0
            sort_key = (
                self._tier_rank(provider.tier),
                -success_rate,
                p50_ms,
                reg_idx,
            )
            eligible.append((sort_key, provider))

        eligible.sort(key=lambda item: item[0])
        return [provider for _, provider in eligible], skipped

    def _record_budget_usage(
        self,
        provider: ModelProvider,
        resp: ProviderResponse,
        capability: ModelCapability | None = None,
    ) -> None:
        if self.budget is None or provider.is_local:
            return
        if resp.tier_used not in ("free", "paid"):
            return
        usage = resp.data.get("usage")
        in_tok = 0
        out_tok = 0
        if isinstance(usage, dict):
            in_tok = int(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0)
            out_tok = int(usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0)
        tier_for_budget: TierName = "paid" if resp.tier_used == "paid" else "free"
        self.budget.record_usage(
            resp.model or _provider_model_key(provider, capability),
            tier_used=tier_for_budget,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=resp.cost_usd if tier_for_budget == "paid" else None,
        )

    def invoke(self, req: ProviderRequest) -> ProviderResponse:
        """Route and execute ``req`` across eligible providers with safety and failover rules."""
        now_mono = self._clock()
        candidates, skipped = self._select_candidates(req, now_mono)

        if not candidates:
            detail = "; ".join(skipped) if skipped else f"no provider supports {req.capability.value}"
            return ProviderResponse(
                ok=False,
                provider="router",
                model="",
                tier_used="local" if req.privacy_mode == "local_only" else "free",
                error=f"no_eligible_provider: {detail}",
            )

        # Side-effect safety rule: execute AT MOST 1 provider; never blindly retry across fallbacks.
        execution_list = candidates[:1] if req.has_side_effects else candidates
        last_response: ProviderResponse | None = None

        for provider in execution_list:
            t0 = time.perf_counter()
            try:
                resp = provider.invoke(req)
            except Exception as exc:  # noqa: BLE001
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                resp = ProviderResponse(
                    ok=False,
                    provider=provider.name,
                    model=_provider_model_key(provider, req.capability),
                    tier_used=provider.tier,
                    latency_ms=round(elapsed_ms, 2),
                    error=f"{type(exc).__name__}: {exc}",
                )

            latency_ms = resp.latency_ms if resp.latency_ms > 0.0 else (time.perf_counter() - t0) * 1000.0
            if resp.latency_ms <= 0.0:
                resp.latency_ms = round(latency_ms, 2)

            with self._lock:
                metrics = self._metrics.setdefault(provider.name, ProviderMetrics())
                metrics.record_call(ok=resp.ok, latency_ms=latency_ms)
                if not resp.ok and is_rate_limit_error(resp.error):
                    metrics.set_cooldown(self.cooldown_s, now_mono=self._clock())

            if resp.ok:
                self._record_budget_usage(provider, resp, req.capability)
                return resp

            last_response = resp

        assert last_response is not None
        return last_response

    def get_metrics(self) -> dict[str, dict[str, Any]]:
        """Return a snapshot of metrics for all registered providers."""
        now_mono = self._clock()
        with self._lock:
            return {
                name: metrics.to_dict(now_mono=now_mono)
                for name, metrics in self._metrics.items()
            }


__all__ = ["CapabilityRouter"]
