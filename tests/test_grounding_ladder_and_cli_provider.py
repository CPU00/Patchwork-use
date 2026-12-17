"""Offline tests for multi-model grounding ladder, SoMGridGrounder, and CliAgentProvider."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
import pytest

from patchwork_use import (
    DEFAULT_MODEL_QUOTA_POLICIES,
    AutoCoordinateResolver,
    BudgetController,
    CapabilityRouter,
    CliAgentConfig,
    CliAgentProvider,
    CostBudgetConfig,
    CostGuard,
    GeminiProvider,
    GroundingResult,
    LearnedAnchorCache,
    ModelCapability,
    OpenAICompatConfig,
    OpenAICompatProvider,
    ProviderRequest,
    ProviderResponse,
    SomBox,
    SoMGridGrounder,
    build_grounding_provider_pool,
    make_decision2_choice_selector,
    make_live_choice_selector,
    parse_vlm_grounding_output,
    render_labeled_grid,
    render_som_overlay,
)
from patchwork_use.runtime.budget import ModelQuotaPolicy


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now: float = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeRoboticsClient:
    def __init__(
        self,
        *,
        x_norm: int = 500,
        y_norm: int = 500,
        tier_used: str = "free",
        error: str = "",
        fail_first_n: int = 0,
    ) -> None:
        self.x_norm = x_norm
        self.y_norm = y_norm
        self.last_tier_used = tier_used
        self.error = error
        self.fail_first_n = fail_first_n
        self.calls: int = 0

    def is_available(self) -> bool:
        return True

    def ground(self, image: Any, target_desc: str) -> GroundingResult:
        del image, target_desc
        self.calls += 1
        if self.calls <= self.fail_first_n or self.error:
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="robotics_er2",
                latency_ms=5.0,
                reason=self.error or "HTTP 429: RESOURCE_EXHAUSTED",
            )
        return GroundingResult(
            ok=True,
            x_norm=self.x_norm,
            y_norm=self.y_norm,
            tier="robotics_er2",
            latency_ms=8.0,
            raw_output=f'[{{"point": [{self.y_norm}, {self.x_norm}]}}]',
        )


def test_default_quota_policies_and_multi_model_rpd_spillover(tmp_path: Path) -> None:
    """Scenario 1: robotics-er-2 (20 RPD) -> gemini-4-hydrogen (20 RPD) -> OpenAICompat -> paid -> CliAgent."""
    assert "gemini-4-hydrogen" in DEFAULT_MODEL_QUOTA_POLICIES
    assert DEFAULT_MODEL_QUOTA_POLICIES["gemini-4-hydrogen"].free_rpd_limit == 20
    assert "gemini-2.5-flash" in DEFAULT_MODEL_QUOTA_POLICIES
    assert DEFAULT_MODEL_QUOTA_POLICIES["gemini-2.5-flash"].free_rpd_limit == 250

    clock = _FakeClock(start=2000.0)
    guard = CostGuard(
        cfg=CostBudgetConfig(max_session_usd=0.0007, max_daily_usd=0.01),
        daily_ledger_path=tmp_path / "cost_guard.json",
    )
    budget = BudgetController(
        cost_guard=guard,
        policies={
            "qwen2.5-vl-free": ModelQuotaPolicy(
                model="qwen2.5-vl-free",
                free_rpd_limit=2,
                input_usd_per_1m=0.0,
                output_usd_per_1m=0.0,
            )
        },
        ledger_path=tmp_path / "budget.json",
    )

    er2_client = _FakeRoboticsClient(x_norm=111, y_norm=222, tier_used="free")
    h2_client = _FakeRoboticsClient(x_norm=333, y_norm=444, tier_used="free")
    paid_client = _FakeRoboticsClient(x_norm=555, y_norm=666, tier_used="paid")

    p_er2 = GeminiProvider(
        tier="free",
        name="gemini_free_er2",
        capabilities=frozenset({ModelCapability.UI_GROUNDING}),
        grounding_client=er2_client,  # type: ignore[arg-type]
        grounding_model="gemini-robotics-er-2-preview",
    )
    p_h2 = GeminiProvider(
        tier="free",
        name="gemini_free_hydrogen",
        capabilities=frozenset({ModelCapability.UI_GROUNDING}),
        grounding_client=h2_client,  # type: ignore[arg-type]
        grounding_model="gemini-4-hydrogen",
    )
    assert p_er2.model_for_capability(ModelCapability.UI_GROUNDING) == "gemini-robotics-er-2-preview"
    assert p_h2.model_for_capability(ModelCapability.UI_GROUNDING) == "gemini-4-hydrogen"

    def oai_transport(
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        del url, headers, body, timeout_s
        return 200, {
            "model": "qwen2.5-vl-free",
            "choices": [{"message": {"content": '{"point": [777, 444]}'}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        }

    p_oai = OpenAICompatProvider(
        OpenAICompatConfig(
            name="oai_free_vlm",
            base_url="http://127.0.0.1:18089/v1",
            model="qwen2.5-vl-free",
            is_local=False,
            tier="free",
            capabilities=frozenset({ModelCapability.UI_GROUNDING}),
        ),
        transport=oai_transport,
    )

    p_paid = GeminiProvider(
        tier="paid",
        name="gemini_paid_er2",
        capabilities=frozenset({ModelCapability.UI_GROUNDING}),
        grounding_client=paid_client,  # type: ignore[arg-type]
        grounding_model="gemini-robotics-er-2-preview",
    )

    cli_calls: list[list[str]] = []

    def cli_runner(cmd: list[str], prompt: str, timeout_s: float) -> tuple[int, str, str]:
        del prompt, timeout_s
        cli_calls.append(cmd)
        return 0, '{"x_norm": 888, "y_norm": 999}', ""

    p_cli = CliAgentProvider(
        CliAgentConfig(
            name="cli_agent_fallback",
            cli_kind="gemini",
            enabled=True,
            tier="fallback",
            min_interval_s=10.0,
            max_calls_per_minute=4,
        ),
        runner=cli_runner,
        clock=clock,
    )

    router = CapabilityRouter(
        [p_er2, p_h2, p_oai, p_paid, p_cli],
        budget=budget,
        clock=clock,
    )
    img = Image.new("RGB", (100, 100), (20, 20, 20))
    req = ProviderRequest(
        capability=ModelCapability.UI_GROUNDING,
        prompt="Start button",
        image=img,
        payload={"purpose": "cold_explore"},
    )

    # First 42 calls exhaust all free RPD pools (20 er2 + 20 hydrogen + 2 oai_free_vlm).
    free_counts: dict[str, int] = {}
    for _ in range(42):
        resp = router.invoke(req)
        assert resp.ok is True
        assert resp.tier_used == "free"
        free_counts[resp.provider] = free_counts.get(resp.provider, 0) + 1
        if resp.provider == "oai_free_vlm":
            assert resp.data["x_norm"] == 444
            assert resp.data["y_norm"] == 777
            assert resp.data["not_found"] is False

    assert free_counts == {
        "gemini_free_er2": 20,
        "gemini_free_hydrogen": 20,
        "oai_free_vlm": 2,
    }
    assert er2_client.calls == 20
    assert h2_client.calls == 20

    # Call 43 spills over to paid GeminiProvider ($0.0005 within $0.0007 cap).
    resp_paid = router.invoke(req)
    assert resp_paid.ok is True
    assert resp_paid.provider == "gemini_paid_er2"
    assert resp_paid.tier_used == "paid"
    assert paid_client.calls == 1

    # Call 44: paid cap ($0.0005 + $0.0005 > $0.0007) blocks paid -> falls back to opt-in CliAgentProvider!
    resp_cli = router.invoke(req)
    assert resp_cli.ok is True
    assert resp_cli.provider == "cli_agent_fallback"
    assert resp_cli.tier_used == "fallback"
    assert resp_cli.data["x_norm"] == 888
    assert resp_cli.data["y_norm"] == 999
    assert len(cli_calls) == 1

    summary = budget.summary()
    assert summary["free_rpd_used"]["gemini-robotics-er-2-preview"] == 20
    assert summary["free_rpd_used"]["gemini-4-hydrogen"] == 20
    assert summary["free_rpd_used"]["qwen2.5-vl-free"] == 2
    assert summary["paid_calls"]["gemini-robotics-er-2-preview"] == 1


def test_429_cooldown_failover_and_recovery_in_grounding_pool() -> None:
    """Scenario 2: HTTP 429 puts primary grounding model in cooldown, fails over to secondary, then recovers."""
    clock = _FakeClock(start=500.0)
    er2_client = _FakeRoboticsClient(x_norm=120, y_norm=340, fail_first_n=1)
    h2_client = _FakeRoboticsClient(x_norm=560, y_norm=780)

    p_er2 = GeminiProvider(
        tier="free",
        name="gemini_free_er2",
        capabilities=frozenset({ModelCapability.UI_GROUNDING}),
        grounding_client=er2_client,  # type: ignore[arg-type]
        grounding_model="gemini-robotics-er-2-preview",
    )
    p_h2 = GeminiProvider(
        tier="free",
        name="gemini_free_hydrogen",
        capabilities=frozenset({ModelCapability.UI_GROUNDING}),
        grounding_client=h2_client,  # type: ignore[arg-type]
        grounding_model="gemini-4-hydrogen",
    )
    router = CapabilityRouter([p_er2, p_h2], cooldown_s=30.0, clock=clock)
    req = ProviderRequest(
        capability=ModelCapability.UI_GROUNDING,
        prompt="Inventory icon",
        image=Image.new("RGB", (64, 64), (10, 10, 10)),
    )

    # Call 1: er2 hits 429 -> fails over to hydrogen, er2 enters 30s cooldown.
    r1 = router.invoke(req)
    assert r1.ok is True
    assert r1.provider == "gemini_free_hydrogen"
    assert er2_client.calls == 1
    assert h2_client.calls == 1

    # Call 2 during cooldown: er2 is skipped completely.
    clock.advance(15.0)
    r2 = router.invoke(req)
    assert r2.ok is True
    assert r2.provider == "gemini_free_hydrogen"
    assert er2_client.calls == 1
    assert h2_client.calls == 2

    # Call 3 after cooldown: er2 recovers (lower success rate puts hydrogen first until tie,
    # so force hydrogen unavailable or check metrics show er2 is no longer cooling down).
    clock.advance(20.0)
    metrics = router.get_metrics()
    assert metrics["gemini_free_er2"]["cooling_down"] is False


def test_som_grid_grounder_box_choice_failover_and_none() -> None:
    """Scenario 3: SoMGridGrounder discrete box selection (decision-2 -> live failover + NONE)."""
    img = Image.new("RGB", (1000, 1000), (30, 30, 40))
    boxes = [
        SomBox("B1", "Cancel", 100, 200, 300, 400, coord_space="norm"),
        SomBox("B2", "Deploy", 600, 500, 800, 700, coord_space="norm"),
    ]

    overlay = render_som_overlay(img, boxes)
    assert overlay.size == img.size
    assert overlay is not img

    # 3a: Decision 2 succeeds directly via GeminiDecision2Engine adapter
    class _FakeDecisionEngine:
        def classify_frame(self, jpeg_bytes: bytes, **kwargs: Any) -> dict[str, Any]:
            assert len(jpeg_bytes) > 0
            assert "som_choice" in kwargs["extra_questions"]
            return {
                "ok": True,
                "answers": {"som_choice": {"choice": "2"}},
                "screen_state": "menu_ui",
            }

    grounder_d2 = SoMGridGrounder(
        decision_selector=make_decision2_choice_selector(_FakeDecisionEngine())
    )
    assert grounder_d2.is_available() is True
    res_d2 = grounder_d2.ground(img, "Deploy", som_boxes=boxes)
    assert res_d2.ok is True
    assert res_d2.tier == "som_choice_decision2"
    assert (res_d2.x_norm, res_d2.y_norm) == (700, 600)

    # 3b: Decision 2 raises / returns None -> falls back to live_selector
    def failing_d2(
        image: Image.Image, target: str, choices: Sequence[str], meta: dict[str, Any]
    ) -> str | None:
        del image, target, choices, meta
        raise RuntimeError("decision2_down")

    live_sel = make_live_choice_selector(
        lambda image, target, choices, meta: "1"
    )
    grounder_fb = SoMGridGrounder(decision_selector=failing_d2, live_selector=live_sel)
    res_fb = grounder_fb.ground(img, "Cancel", som_boxes=boxes)
    assert res_fb.ok is True
    assert res_fb.tier == "som_choice_live"
    assert (res_fb.x_norm, res_fb.y_norm) == (200, 300)

    # 3c: Model returns "NONE" -> ok=False, not_found=True
    grounder_none = SoMGridGrounder(
        decision_selector=lambda image, target, choices, meta: "NONE"
    )
    res_none = grounder_none.ground(img, "Nonexistent Button", som_boxes=boxes)
    assert res_none.ok is False
    assert res_none.not_found is True
    assert res_none.x_norm is None and res_none.y_norm is None
    assert res_none.tier == "som_choice_decision2"


def test_som_grid_grounder_2pass_4x4_grid_zoom_accuracy_zero_uia() -> None:
    """Scenario 4: 2-pass 4x4 labeled grid zoom achieves <40 norm unit error on synthetic zero-UIA canvas."""
    w, h = 1000, 1000
    target_x, target_y = 735, 315  # bright magenta beacon on dark canvas
    canvas = Image.new("RGB", (w, h), (15, 20, 30))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([target_x - 8, target_y - 8, target_x + 8, target_y + 8], fill=(255, 0, 255))

    grid_preview, bounds = render_labeled_grid(canvas, rows=4, cols=4)
    assert grid_preview.size == (w, h)
    assert len(bounds) == 16
    assert "A1" in bounds and "D4" in bounds

    # Oracle selector locates the magenta beacon inside each cropped grid image and returns its cell label.
    def oracle_grid_selector(
        grid_img: Image.Image,
        target_desc: str,
        choices: Sequence[str],
        meta: dict[str, Any],
    ) -> str | None:
        del target_desc, choices, meta
        gw, gh = grid_img.size
        pix = grid_img.load()
        assert pix is not None
        xs: list[int] = []
        ys: list[int] = []
        for yy in range(gh):
            for xx in range(gw):
                r, g, b = pix[xx, yy]  # type: ignore[misc]
                if r > 220 and g < 40 and b > 220:
                    xs.append(xx)
                    ys.append(yy)
        if not xs:
            return "NONE"
        cx = sum(xs) / len(xs)
        cy = sum(ys) / len(ys)
        col_idx = min(3, max(0, int((cx / gw) * 4)))
        row_idx = min(3, max(0, int((cy / gh) * 4)))
        return f"{chr(ord('A') + row_idx)}{col_idx + 1}"

    grounder = SoMGridGrounder(
        decision_selector=oracle_grid_selector,
        grid_rows=4,
        grid_cols=4,
        zoom_passes=2,
        zoom_padding_frac=0.10,
    )
    res = grounder.ground(canvas, "Magenta beacon button")
    assert res.ok is True
    assert res.tier == "grid_choice_decision2"
    assert res.x_norm is not None and res.y_norm is not None
    assert abs(res.x_norm - target_x) < 40
    assert abs(res.y_norm - target_y) < 40


def test_auto_coordinate_resolver_full_ladder_and_anchor_promotion(tmp_path: Path) -> None:
    """Scenario 5: SoMGridGrounder resolves with 0 robotics calls, escalates on miss, promotes verified anchor."""
    img = Image.new("RGB", (640, 360), (25, 35, 45))
    draw = ImageDraw.Draw(img)
    draw.rectangle([400, 200, 480, 240], fill=(220, 180, 40))

    cache = LearnedAnchorCache(store_dir=tmp_path / "anchors")
    robotics = _FakeRoboticsClient(x_norm=900, y_norm=900)

    # 5a: SoMGridGrounder resolves before scarce VLM -> robotics_calls == 0
    grid_calls = 0

    def hit_selector(
        image: Image.Image, target: str, choices: Sequence[str], meta: dict[str, Any]
    ) -> str | None:
        nonlocal grid_calls
        del image, target, choices, meta
        grid_calls += 1
        return "C3"

    router_stub_client = _FakeRoboticsClient(x_norm=688, y_norm=611)
    router = CapabilityRouter(
        [
            GeminiProvider(
                tier="free",
                name="router_gemini",
                capabilities=frozenset({ModelCapability.UI_GROUNDING}),
                grounding_client=router_stub_client,  # type: ignore[arg-type]
                grounding_model="gemini-4-hydrogen",
            )
        ]
    )

    resolver = AutoCoordinateResolver(
        anchor_cache=cache,
        som_grid_grounder=SoMGridGrounder(decision_selector=hit_selector, zoom_passes=1),
        capability_router=router,
        robotics_client=robotics,  # type: ignore[arg-type]
    )
    res1 = resolver.resolve(image=img, target_desc="Gold Action Button")
    assert res1.ok is True
    assert res1.tier == "grid_choice_decision2"
    assert robotics.calls == 0
    assert router_stub_client.calls == 0
    assert grid_calls == 1

    # Promote verified candidate -> subsequent lookup hits Tier 0 anchor_cache with 0 model calls!
    promoted = resolver.confirm_and_promote(verified=True)
    assert promoted is not None
    res_cached = resolver.resolve(image=img, target_desc="Gold Action Button")
    assert res_cached.ok is True
    assert res_cached.tier == "anchor_cache"
    assert grid_calls == 1
    assert robotics.calls == 0

    # 5b: On SoMGridGrounder miss ("NONE"), escalates to capability_router!
    resolver_miss = AutoCoordinateResolver(
        anchor_cache=cache,
        som_grid_grounder=SoMGridGrounder(
            decision_selector=lambda image, target, choices, meta: "NONE",
            zoom_passes=1,
        ),
        capability_router=router,
        robotics_client=robotics,  # type: ignore[arg-type]
    )
    res_esc = resolver_miss.resolve(image=img, target_desc="Unseen Settings Gear")
    assert res_esc.ok is True
    assert res_esc.tier == "capability_router"
    assert (res_esc.x_norm, res_esc.y_norm) == (688, 611)
    assert res_esc.reason == "router_gemini:gemini-4-hydrogen"
    assert router_stub_client.calls == 1
    assert robotics.calls == 0

    # Also verify build_grounding_provider_pool constructs a valid CapabilityRouter
    pool = build_grounding_provider_pool(
        free_gemini_models=("gemini-robotics-er-2-preview", "gemini-4-hydrogen"),
        paid_gemini_model="gemini-robotics-er-2-preview",
        cli_agent_config=CliAgentConfig(enabled=False),
    )
    names = [p.name for p in pool.list_providers()]
    assert names == [
        "gemini_free_gemini-robotics-er-2-preview",
        "gemini_free_gemini-4-hydrogen",
        "gemini_paid_gemini-robotics-er-2-preview",
        "cli_agent_fallback",
    ]


def test_cli_agent_provider_guards_rate_limits_privacy_and_json_parsing() -> None:
    """Scenario 6: CliAgentProvider opt-in, purpose guard, rate limit, local_only block, and JSON parsing."""
    clock = _FakeClock(start=100.0)
    seen_image_paths: list[Path] = []
    stdout_queue: list[str] = [
        '{"x_norm": 420, "y_norm": 630, "box_id": 3}',
        '{"x": 1440, "y": 540}',
        '{"point": [250, 750], "cell": "B4"}',
        '{"not_found": true}',
    ]

    def mock_runner(cmd: list[str], prompt: str, timeout_s: float) -> tuple[int, str, str]:
        del prompt, timeout_s
        if "--image" in cmd:
            p = Path(cmd[cmd.index("--image") + 1])
            assert p.is_file()
            seen_image_paths.append(p)
        return 0, stdout_queue.pop(0), ""

    # 6a: Opt-in default (enabled=False) blocks invocation
    disabled_cli = CliAgentProvider(CliAgentConfig(), runner=mock_runner, clock=clock)
    assert disabled_cli.is_available() is False
    r_disabled = disabled_cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Click OK",
            payload={"purpose": "cold_explore"},
        )
    )
    assert r_disabled.ok is False
    assert "CLI_AGENT_DISABLED" in r_disabled.error

    # 6b: Enabled CLI enforces allowed_purposes
    cli = CliAgentProvider(
        CliAgentConfig(
            enabled=True,
            cli_kind="gemini",
            max_calls_per_minute=2,
            min_interval_s=10.0,
        ),
        runner=mock_runner,
        clock=clock,
    )
    assert cli.is_available() is True

    r_no_purpose = cli.invoke(
        ProviderRequest(capability=ModelCapability.UI_GROUNDING, prompt="Click OK")
    )
    assert r_no_purpose.ok is False
    assert "CLI_AGENT_PURPOSE_DISALLOWED" in r_no_purpose.error

    r_bad_purpose = cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Click OK",
            payload={"purpose": "high_freq_loop"},
        )
    )
    assert r_bad_purpose.ok is False
    assert "CLI_AGENT_PURPOSE_DISALLOWED" in r_bad_purpose.error

    # 6c: First valid call succeeds, cleans up temp PNG in finally, and parses x_norm/y_norm/box_id
    img = Image.new("RGB", (1920, 1080), (50, 60, 70))
    r1 = cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Click OK",
            image=img,
            payload={"purpose": "cold_explore"},
        )
    )
    assert r1.ok is True
    assert r1.data["x_norm"] == 420
    assert r1.data["y_norm"] == 630
    assert r1.data["box_id"] == 3
    assert len(seen_image_paths) == 1
    assert not seen_image_paths[0].exists()  # cleaned up in finally

    # 6d: min_interval_s rate limit blocks immediate second call
    clock.advance(5.0)
    r_rl_interval = cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Click OK",
            payload={"purpose": "cold_explore"},
        )
    )
    assert r_rl_interval.ok is False
    assert "CLI_AGENT_RATE_LIMITED" in r_rl_interval.error

    # 6e: After min_interval_s, second call succeeds and normalizes pixel {x, y} with image_size
    clock.advance(6.0)
    r2 = cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Click Center",
            payload={"purpose": "drift_self_heal", "image_size": (1920, 1080)},
        )
    )
    assert r2.ok is True
    assert r2.data["x_norm"] == 750
    assert r2.data["y_norm"] == 500

    # 6f: Third call within 60s window hits max_calls_per_minute=2
    clock.advance(15.0)
    r_rl_rpm = cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Click Again",
            payload={"purpose": "cold_explore"},
        )
    )
    assert r_rl_rpm.ok is False
    assert "CLI_AGENT_RATE_LIMITED" in r_rl_rpm.error

    # 6g: After 60s window expires, parses {"point": [y, x], "cell": "B4"} and {"not_found": true}
    clock.advance(50.0)
    r3 = cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Click B4",
            payload={"purpose": "som_selection"},
        )
    )
    assert r3.ok is True
    assert r3.data["x_norm"] == 750
    assert r3.data["y_norm"] == 250
    assert r3.data["cell"] == "B4"

    clock.advance(15.0)
    r4 = cli.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Missing icon",
            payload={"purpose": "cold_explore"},
        )
    )
    assert r4.ok is True
    assert r4.data["not_found"] is True
    assert r4.data["x_norm"] is None

    # 6h: CapabilityRouter local_only privacy mode strictly blocks CliAgentProvider (is_local=False)
    router = CapabilityRouter([cli], clock=clock)
    clock.advance(65.0)
    blocked = router.invoke(
        ProviderRequest(
            capability=ModelCapability.UI_GROUNDING,
            prompt="Private screen",
            privacy_mode="local_only",
            payload={"purpose": "cold_explore"},
        )
    )
    assert blocked.ok is False
    assert "blocked_by_local_only" in blocked.error

    # 6i: parse_vlm_grounding_output direct unit checks
    assert (parse_vlm_grounding_output('{"x_norm": 123, "y_norm": 456}').x_norm) == 123
    assert (parse_vlm_grounding_output('{"point": [200, 800]}').x_norm) == 800
    assert (parse_vlm_grounding_output('{"point": [200, 800]}').y_norm) == 200
    assert (parse_vlm_grounding_output('{"not_found": true}').not_found) is True
