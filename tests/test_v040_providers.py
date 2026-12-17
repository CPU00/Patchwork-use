"""Offline unit tests for v0.4.0 multi-provider abstractions and CapabilityRouter."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image
import pytest

from patchwork_use.core.config import CostBudgetConfig
from patchwork_use.core.cost_guard import CostGuard
from patchwork_use.core.grounding import GroundingResult
from patchwork_use.live.decision_engine import VideoAuditReport
from patchwork_use.providers import (
    AnthropicConfig,
    AnthropicProvider,
    CapabilityRouter,
    GeminiProvider,
    ModelCapability,
    ModelProvider,
    OpenAICompatConfig,
    OpenAICompatProvider,
    ProviderMetrics,
    ProviderRequest,
    ProviderResponse,
    ProviderTier,
)
from patchwork_use.runtime.budget import BudgetController, ModelQuotaPolicy


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now: float = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _StubProvider:
    def __init__(
        self,
        *,
        name: str,
        model: str = "stub-model",
        is_local: bool = False,
        tier: ProviderTier = "free",
        capabilities: frozenset[ModelCapability] | None = None,
        cost_usd: float = 0.0,
        available: bool = True,
        handler: Callable[[ProviderRequest], ProviderResponse] | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self.is_local = is_local
        self.tier: ProviderTier = tier
        self._caps = (
            capabilities
            if capabilities is not None
            else frozenset({ModelCapability.FAST_CLASSIFICATION, ModelCapability.UI_GROUNDING})
        )
        self._cost = cost_usd
        self._available = available
        self._handler = handler
        self.calls: list[ProviderRequest] = []

    def supported_capabilities(self) -> frozenset[ModelCapability]:
        return self._caps

    def estimated_cost_usd(self, req: ProviderRequest) -> float:
        del req
        return self._cost

    def is_available(self) -> bool:
        return self._available

    def invoke(self, req: ProviderRequest) -> ProviderResponse:
        self.calls.append(req)
        if self._handler is not None:
            return self._handler(req)
        return ProviderResponse(
            ok=True,
            provider=self.name,
            model=self.model,
            tier_used=self.tier,
            latency_ms=12.5,
            cost_usd=self._cost,
            text=f"ok:{self.name}",
        )


def test_provider_metrics_percentiles_and_cooldown() -> None:
    metrics = ProviderMetrics()
    assert metrics.success_rate == 1.0
    assert metrics.p50_ms == 0.0
    assert metrics.p95_ms == 0.0
    assert not metrics.is_cooling_down(100.0)

    for latency in (10.0, 20.0, 30.0, 40.0, 50.0):
        metrics.record_call(ok=True, latency_ms=latency)
    metrics.record_call(ok=False, latency_ms=100.0)

    assert metrics.total_calls == 6
    assert metrics.successes == 5
    assert metrics.failures == 1
    assert metrics.success_rate == pytest.approx(5.0 / 6.0)
    # Sorted: [10, 20, 30, 40, 50, 100], p50 at idx 2.5 -> 35.0; p95 at idx 4.75 -> 87.5
    assert metrics.p50_ms == pytest.approx(35.0)
    assert metrics.p95_ms == pytest.approx(87.5)

    metrics.set_cooldown(25.0, now_mono=200.0)
    assert metrics.is_cooling_down(210.0)
    assert metrics.is_cooling_down(224.9)
    assert not metrics.is_cooling_down(225.0)

    snap = metrics.to_dict(now_mono=210.0)
    assert snap["cooling_down"] is True
    assert snap["cooldown_remaining_s"] == pytest.approx(15.0)


def test_router_multi_provider_failover_free_to_paid_to_local() -> None:
    order: list[str] = []

    def fail_free(req: ProviderRequest) -> ProviderResponse:
        del req
        order.append("cloud_free")
        return ProviderResponse(
            ok=False,
            provider="cloud_free",
            model="m-free",
            tier_used="free",
            latency_ms=15.0,
            error="HTTP 500: upstream error",
        )

    def fail_paid(req: ProviderRequest) -> ProviderResponse:
        del req
        order.append("cloud_paid")
        return ProviderResponse(
            ok=False,
            provider="cloud_paid",
            model="m-paid",
            tier_used="paid",
            latency_ms=22.0,
            error="HTTP 503: service unavailable",
        )

    def ok_local(req: ProviderRequest) -> ProviderResponse:
        del req
        order.append("local_vlm")
        return ProviderResponse(
            ok=True,
            provider="local_vlm",
            model="qwen2.5-vl",
            tier_used="local",
            latency_ms=40.0,
            text="local_answer",
        )

    free_p = _StubProvider(name="cloud_free", tier="free", is_local=False, handler=fail_free)
    paid_p = _StubProvider(
        name="cloud_paid", tier="paid", is_local=False, cost_usd=0.01, handler=fail_paid
    )
    local_p = _StubProvider(name="local_vlm", tier="local", is_local=True, handler=ok_local)

    router = CapabilityRouter(
        [paid_p, local_p, free_p],
        tier_order=("free", "paid", "local"),
    )
    assert isinstance(free_p, ModelProvider)
    assert len(router.list_providers()) == 3

    resp = router.invoke(
        ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION, prompt="classify")
    )
    assert resp.ok is True
    assert resp.provider == "local_vlm"
    assert resp.tier_used == "local"
    assert resp.text == "local_answer"
    assert order == ["cloud_free", "cloud_paid", "local_vlm"]

    metrics = router.get_metrics()
    assert metrics["cloud_free"]["failures"] == 1
    assert metrics["cloud_paid"]["failures"] == 1
    assert metrics["local_vlm"]["successes"] == 1


def test_router_default_tier_prefers_free_and_local_before_paid() -> None:
    paid_p = _StubProvider(name="paid_first_reg", tier="paid", is_local=False, cost_usd=0.02)
    free_p = _StubProvider(name="free_second_reg", tier="free", is_local=False)

    router = CapabilityRouter([paid_p, free_p])
    resp = router.invoke(ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION))
    assert resp.ok is True
    assert resp.provider == "free_second_reg"
    assert len(paid_p.calls) == 0


def test_router_429_cooldown_skipping_and_recovery() -> None:
    clock = _FakeClock(start=500.0)
    free_attempts = 0

    def rate_limited_then_ok(req: ProviderRequest) -> ProviderResponse:
        nonlocal free_attempts
        del req
        free_attempts += 1
        if free_attempts == 1:
            return ProviderResponse(
                ok=False,
                provider="cloud_free",
                model="m-free",
                tier_used="free",
                latency_ms=8.0,
                error="HTTP 429: RESOURCE_EXHAUSTED rate limit",
            )
        return ProviderResponse(
            ok=True,
            provider="cloud_free",
            model="m-free",
            tier_used="free",
            latency_ms=9.0,
            text="recovered",
        )

    free_p = _StubProvider(name="cloud_free", tier="free", handler=rate_limited_then_ok)
    paid_p = _StubProvider(name="cloud_paid", tier="paid", cost_usd=0.005)
    router = CapabilityRouter([free_p, paid_p], cooldown_s=30.0, clock=clock)

    # First call hits 429 on free -> fails over to paid, places free into 30s cooldown.
    r1 = router.invoke(ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION))
    assert r1.ok is True
    assert r1.provider == "cloud_paid"
    assert free_attempts == 1

    # Second call during cooldown skips cloud_free completely.
    clock.advance(10.0)
    r2 = router.invoke(ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION))
    assert r2.ok is True
    assert r2.provider == "cloud_paid"
    assert free_attempts == 1

    # After cooldown expires, cloud_free is eligible again (free tier still preferred over paid).
    clock.advance(25.0)
    r3 = router.invoke(ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION))
    assert r3.ok is True
    assert r3.provider == "cloud_free"
    assert r3.text == "recovered"
    assert free_attempts == 2


def test_router_privacy_local_only_strictly_blocks_cloud() -> None:
    cloud_free = _StubProvider(name="cloud_free", tier="free", is_local=False)
    cloud_paid = _StubProvider(name="cloud_paid", tier="paid", is_local=False, cost_usd=0.01)
    local_p = _StubProvider(name="local_vlm", tier="local", is_local=True)

    # Even with cloud providers registered, local_only ONLY invokes local_p.
    router = CapabilityRouter([cloud_free, cloud_paid, local_p])
    resp = router.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="click submit",
            privacy_mode="local_only",
        )
    )
    assert resp.ok is True
    assert resp.provider == "local_vlm"
    assert len(cloud_free.calls) == 0
    assert len(cloud_paid.calls) == 0

    # If no local provider is registered, local_only MUST fail and NEVER call cloud.
    cloud_only_router = CapabilityRouter([cloud_free, cloud_paid])
    blocked = cloud_only_router.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="click submit",
            privacy_mode="local_only",
        )
    )
    assert blocked.ok is False
    assert "blocked_by_local_only" in blocked.error
    assert len(cloud_free.calls) == 0
    assert len(cloud_paid.calls) == 0


def test_router_has_side_effects_refuses_blind_retry() -> None:
    def failing_primary(req: ProviderRequest) -> ProviderResponse:
        del req
        return ProviderResponse(
            ok=False,
            provider="primary_free",
            model="m1",
            tier_used="free",
            error="timeout after commit",
        )

    primary = _StubProvider(name="primary_free", tier="free", handler=failing_primary)
    fallback = _StubProvider(name="fallback_paid", tier="paid", cost_usd=0.01)
    router = CapabilityRouter([primary, fallback])

    resp = router.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="execute irreversible action",
            has_side_effects=True,
        )
    )
    assert resp.ok is False
    assert resp.provider == "primary_free"
    assert len(primary.calls) == 1
    assert len(fallback.calls) == 0


def test_router_budget_controller_cap_rejection_and_free_rpd_exhaustion(tmp_path: Path) -> None:
    guard = CostGuard(
        cfg=CostBudgetConfig(max_session_usd=0.05, max_daily_usd=0.10),
        daily_ledger_path=tmp_path / "cost_guard.json",
    )
    budget = BudgetController(
        cost_guard=guard,
        policies={
            "m-cap": ModelQuotaPolicy(
                model="m-cap",
                free_rpd_limit=1,
                input_usd_per_1m=1.0,
                output_usd_per_1m=1.0,
            )
        },
        ledger_path=tmp_path / "budget.json",
    )

    free_p = _StubProvider(name="p_free", model="m-cap", tier="free", cost_usd=0.0)
    paid_ok = _StubProvider(name="p_paid", model="m-cap", tier="paid", cost_usd=0.04)
    paid_too_expensive = _StubProvider(
        name="p_paid_huge", model="m-cap", tier="paid", cost_usd=0.20
    )

    router = CapabilityRouter([free_p, paid_ok, paid_too_expensive], budget=budget)

    # Call 1 uses free_p (1/1 free RPD).
    r1 = router.invoke(ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION))
    assert r1.ok is True
    assert r1.provider == "p_free"

    # Call 2: free RPD exhausted -> skips p_free, skips p_paid_huge (exceeds 0.05 cap), uses p_paid ($0.04).
    r2 = router.invoke(ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION))
    assert r2.ok is True
    assert r2.provider == "p_paid"
    assert len(paid_too_expensive.calls) == 0

    # Call 3: session spend is now $0.04; another $0.04 call breaches $0.05 session cap -> denied.
    r3 = router.invoke(ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION))
    assert r3.ok is False
    assert "budget_denied" in r3.error


def test_openai_compat_provider_chat_vision_embeddings_and_429() -> None:
    captured: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def mock_transport(
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        del timeout_s
        captured.append((url, headers, body))
        if url.endswith("/embeddings"):
            return 200, {
                "model": "nomic-embed-text",
                "data": [{"embedding": [0.1, 0.2, 0.3]}],
                "usage": {"prompt_tokens": 5},
            }
        if body["messages"][-1]["content"] == "trigger_429":
            return 429, {"error": {"message": "Rate limit exceeded"}}
        return 200, {
            "model": "qwen2.5-vl",
            "choices": [{"message": {"content": '{"x": 512, "y": 320}'}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 14},
        }

    cfg = OpenAICompatConfig(
        name="local_qwen",
        base_url="http://127.0.0.1:18089/v1",
        model="qwen2.5-vl",
        api_key="test-token",
        is_local=True,
    )
    provider = OpenAICompatProvider(cfg, transport=mock_transport)
    assert provider.is_available() is True
    assert provider.tier == "local"

    img = Image.new("RGB", (32, 32), color=(20, 40, 60))
    resp = provider.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="locate login button",
            image=img,
        )
    )
    assert resp.ok is True
    assert resp.text == '{"x": 512, "y": 320}'
    assert captured[-1][0] == "http://127.0.0.1:18089/v1/chat/completions"
    assert captured[-1][1]["Authorization"] == "Bearer test-token"
    user_content = captured[-1][2]["messages"][0]["content"]
    assert isinstance(user_content, list)
    assert user_content[1]["type"] == "image_url"

    emb_resp = provider.invoke(
        ProviderRequest(capability=ModelCapability.EMBEDDING, prompt="hello world")
    )
    assert emb_resp.ok is True
    assert emb_resp.data["embedding"] == [0.1, 0.2, 0.3]
    assert emb_resp.data["dim"] == 3

    err_resp = provider.invoke(
        ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION, prompt="trigger_429")
    )
    assert err_resp.ok is False
    assert "HTTP 429" in err_resp.error


def test_anthropic_provider_messages_vision_and_429() -> None:
    captured: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def mock_transport(
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        del timeout_s
        captured.append((url, headers, body))
        text_block = body["messages"][0]["content"][-1]["text"]
        if text_block == "trigger_429":
            return 429, {"error": {"message": "Too many requests"}}
        return 200, {
            "model": "claude-sonnet-4-20250514",
            "content": [{"type": "text", "text": "plan: step 1 -> step 2"}],
            "usage": {"input_tokens": 200, "output_tokens": 50},
        }

    cfg = AnthropicConfig(
        name="anthropic_main",
        model="claude-sonnet-4-20250514",
        api_key="sk-ant-test-key",
    )
    provider = AnthropicProvider(cfg, transport=mock_transport)
    assert provider.is_available() is True
    assert provider.is_local is False
    assert provider.tier == "paid"

    img = Image.new("RGB", (16, 16), color=(100, 120, 140))
    resp = provider.invoke(
        ProviderRequest(
            capability=ModelCapability.LONG_HORIZON_PLANNING,
            prompt="plan workflow",
            image=img,
            payload={"system_prompt": "Be concise."},
        )
    )
    assert resp.ok is True
    assert resp.text == "plan: step 1 -> step 2"
    assert resp.data["usage"]["input_tokens"] == 200
    assert captured[-1][0] == "https://api.anthropic.com/v1/messages"
    assert captured[-1][1]["x-api-key"] == "sk-ant-test-key"
    assert captured[-1][1]["anthropic-version"] == "2023-06-01"
    assert captured[-1][2]["system"] == "Be concise."
    assert captured[-1][2]["messages"][0]["content"][0]["type"] == "image"

    # Unsupported capability (EMBEDDING) returns ok=False cleanly without transport call.
    unsup = provider.invoke(ProviderRequest(capability=ModelCapability.EMBEDDING, prompt="x"))
    assert unsup.ok is False
    assert "unsupported_capability" in unsup.error

    # 429 response maps cleanly.
    rl = provider.invoke(
        ProviderRequest(capability=ModelCapability.SKILL_GENERATION, prompt="trigger_429")
    )
    assert rl.ok is False
    assert "HTTP 429" in rl.error


def test_gemini_provider_wraps_all_capabilities_with_mocks(tmp_path: Path) -> None:
    class _FakeDecisionEngine:
        def classify_frame(self, jpeg_bytes: bytes, **kwargs: Any) -> dict[str, Any]:
            del jpeg_bytes, kwargs
            return {
                "ok": True,
                "tier_used": "free",
                "latency_ms": 11.2,
                "screen_state": "menu_ui",
                "visual_quality": 0.9,
                "flags": {},
                "answers": {},
                "error": "",
            }

        def audit_video_clip(self, packet: Any, **kwargs: Any) -> VideoAuditReport:
            del kwargs
            return VideoAuditReport(
                segment_id=packet.segment_id,
                stage_id=packet.stage_id,
                clip_path=str(packet.clip_path),
                tier_used="free",
                fallback_reason="",
                latency_ms=33.0,
                answers={},
                anomalies=[],
                visual_score=0.95,
                passed=True,
                error="",
            )

    class _FakeEmbeddingMemory:
        def embed_text(self, text: str, *, dry_run: bool = False) -> tuple[list[float], dict[str, Any]]:
            del text, dry_run
            return [0.5, 0.5], {"tier_used": "free", "latency_ms": 7.5}

    class _FakeGroundingClient:
        last_tier_used: str = "paid"

        def ground(self, image: Any, target_desc: str) -> GroundingResult:
            del image, target_desc
            return GroundingResult(
                ok=True,
                x_norm=420,
                y_norm=610,
                tier="robotics_er2",
                latency_ms=19.0,
                raw_output='[{"point":[610,420]}]',
            )

    free_gemini = GeminiProvider(
        tier="free",
        decision_engine=_FakeDecisionEngine(),  # type: ignore[arg-type]
        embedding_memory=_FakeEmbeddingMemory(),  # type: ignore[arg-type]
    )
    paid_gemini = GeminiProvider(
        tier="paid",
        grounding_client=_FakeGroundingClient(),  # type: ignore[arg-type]
    )

    assert free_gemini.name == "gemini_free"
    assert paid_gemini.name == "gemini_paid"
    assert free_gemini.estimated_cost_usd(
        ProviderRequest(capability=ModelCapability.FAST_CLASSIFICATION)
    ) == 0.0
    assert paid_gemini.estimated_cost_usd(
        ProviderRequest(capability=ModelCapability.UI_GROUNDING)
    ) > 0.0

    # FAST_CLASSIFICATION
    r_cls = free_gemini.invoke(
        ProviderRequest(
            capability=ModelCapability.FAST_CLASSIFICATION,
            prompt="check state",
            image=b"\xff\xd8\xff\xd9",
        )
    )
    assert r_cls.ok is True
    assert r_cls.text == "menu_ui"

    # VIDEO_AUDIT
    clip = tmp_path / "slice.mp4"
    clip.write_bytes(b"fake-mp4")
    r_vid = free_gemini.invoke(
        ProviderRequest(capability=ModelCapability.VIDEO_AUDIT, video_path=clip, prompt="goal")
    )
    assert r_vid.ok is True
    assert r_vid.text == "passed"

    # EMBEDDING
    r_emb = free_gemini.invoke(
        ProviderRequest(capability=ModelCapability.EMBEDDING, prompt="state summary")
    )
    assert r_emb.ok is True
    assert r_emb.data["embedding"] == [0.5, 0.5]

    # UI_GROUNDING
    r_grd = paid_gemini.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="confirm button",
            image=b"\xff\xd8\xff\xd9",
        )
    )
    assert r_grd.ok is True
    assert r_grd.data["x_norm"] == 420
    assert r_grd.data["y_norm"] == 610
    assert r_grd.cost_usd > 0.0

    # REALTIME_VIDEO metadata
    r_live = free_gemini.invoke(ProviderRequest(capability=ModelCapability.REALTIME_VIDEO))
    assert r_live.ok is True
    assert r_live.data["model"] == "gemini-4-live"
