"""Tests for ReflexLoopEngine (<50 ms P95, voting, interrupts, stuck, wait) and GameGroundingBridge (L4)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from patchwork_pack_game import (
    GameGroundingBridge,
    GameGroundingConfig,
    InMemoryMockBackend,
    MultiFrameVoter,
    ReflexCondition,
    ReflexInterruptRule,
    ReflexLoopConfig,
    ReflexLoopEngine,
)
from patchwork_use.core.grounding import GroundingResult, RoboticsER2Client
from patchwork_use.core.som_grid_grounder import SoMGridGrounder


# ---------------------------------------------------------------------------
# 1. ReflexLoopEngine & MultiFrameVoter
# ---------------------------------------------------------------------------


def test_reflex_loop_benchmark_p95_under_50ms() -> None:
    """Real timing benchmark proving local reflex loop p95_tick_ms < 50.0."""
    engine = ReflexLoopEngine()
    counter = {"tick": 0}
    img_a = Image.new("RGB", (160, 90), color=(20, 40, 60))
    img_b = Image.new("RGB", (160, 90), color=(40, 80, 120))

    def _grab() -> Image.Image:
        counter["tick"] += 1
        return img_a if (counter["tick"] % 2 == 0) else img_b

    def _state(_img: Image.Image | None) -> dict[str, Any]:
        return {"tick": counter["tick"], "done": counter["tick"] >= 25}

    res = engine.run(
        _grab,
        None,
        state_fn=_state,
        until_predicate=ReflexCondition(state_equals={"done": True}),
        config=ReflexLoopConfig(
            tick_interval_ms=1.0,
            max_duration_s=5.0,
            max_ticks=60,
            vote_window=2,
            vote_min=2,
        ),
    )
    assert res.ok is True
    assert res.stop_reason == "condition_met"
    assert res.ticks >= 25
    assert res.p95_tick_ms < 50.0, f"Expected p95_tick_ms < 50.0, got {res.p95_tick_ms}"


def test_multiframe_voter_suppresses_flicker() -> None:
    voter = MultiFrameVoter(window=3, min_votes=2)
    assert voter.vote("lobby") is None
    # Single-frame flicker to None does not trigger
    assert voter.vote(None) is None
    # Second vote for lobby within window=3 confirms stability
    assert voter.vote("lobby") == "lobby"
    voter.reset()
    assert voter.vote("battle") is None


def test_reflex_priority_interrupt_preemption_before_policy() -> None:
    """Curtain (priority 100) and popup (priority 80) preempt normal policy."""
    backend = InMemoryMockBackend(initial_screen="popup", curtain_ticks=2)
    backend.attach()
    engine = ReflexLoopEngine()
    policy_calls: list[int] = []

    interrupts = [
        ReflexInterruptRule(
            name="curtain_wait",
            priority=100,
            detector=lambda _f, _p, st: st.get("screen") == "curtain",
            action_kind="",
            cooldown_s=0.0,
            max_triggers=50,
        ),
        ReflexInterruptRule(
            name="popup_dismiss",
            priority=80,
            detector=lambda _f, _p, st: st.get("screen") == "popup",
            action_kind="key",
            action_params={"key": "escape"},
            cooldown_s=0.0,
            max_triggers=10,
        ),
    ]

    def _policy(_f: Image.Image | None, _p: Image.Image | None, st: dict[str, Any], tick: int) -> tuple[str, dict[str, Any]] | None:
        # Policy should never run while screen is popup or curtain
        assert st.get("screen") not in ("popup", "curtain")
        policy_calls.append(tick)
        return None

    res = engine.run(
        backend.grab_frame,
        backend.send_input,
        state_fn=lambda _img: {"screen": backend.screen},
        until_predicate=ReflexCondition(state_equals={"screen": "lobby"}),
        policy_fn=_policy,
        interrupts=interrupts,
        config=ReflexLoopConfig(tick_interval_ms=1.0, max_duration_s=5.0, max_ticks=50, vote_window=2, vote_min=2),
    )
    assert res.ok is True
    assert res.stop_reason == "condition_met"
    names = [ev["name"] for ev in res.interrupts_fired]
    assert "popup_dismiss" in names
    assert "curtain_wait" in names
    assert names[0] == "popup_dismiss"


def test_reflex_stuck_loop_auto_stop() -> None:
    """Static identical frames with unchanged state trigger stuck auto-stop."""
    engine = ReflexLoopEngine()
    static_img = Image.new("RGB", (64, 64), color=(50, 50, 50))

    res = engine.run(
        lambda: static_img,
        None,
        state_fn=lambda _img: {"screen": "frozen"},
        until_predicate=ReflexCondition(state_equals={"screen": "lobby"}),
        config=ReflexLoopConfig(
            tick_interval_ms=1.0,
            max_duration_s=5.0,
            max_ticks=50,
            stuck_mad_threshold=0.5,
            stuck_window_ticks=5,
            vote_window=2,
            vote_min=2,
        ),
    )
    assert res.ok is False
    assert res.stop_reason == "stuck"
    assert res.ticks <= 10


def test_reflex_wait_for_state_event_driven_exit() -> None:
    """wait_for_state exits immediately upon state stabilization without blind sleep."""
    engine = ReflexLoopEngine()
    step = {"n": 0}
    img = Image.new("RGB", (32, 32), color=(10, 20, 30))

    def _state(_img: Image.Image | None) -> dict[str, Any]:
        step["n"] += 1
        return {"screen": "lobby" if step["n"] >= 3 else "loading"}

    res = engine.wait_for_state(
        lambda: img,
        None,
        ready_predicate=ReflexCondition(state_equals={"screen": "lobby"}),
        state_fn=_state,
        timeout_s=5.0,
        poll_interval_ms=1.0,
        vote_window=2,
    )
    assert res.ok is True
    assert res.stop_reason == "condition_met"
    assert res.ticks == 4
    assert res.duration_ms < 1000.0


# ---------------------------------------------------------------------------
# 2. GameGroundingBridge (Layer-4 Multi-Tier Grounding Ladder)
# ---------------------------------------------------------------------------


class _CountingRoboticsClient(RoboticsER2Client):
    """Test double counting scarce Robotics-ER 2 VLM calls."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: int = 0

    def is_available(self) -> bool:
        return True

    def ground(
        self,
        image: Image.Image | Path | bytes,
        target_desc: str,
    ) -> GroundingResult:
        del image, target_desc
        self.calls += 1
        return GroundingResult(ok=True, x_norm=333, y_norm=444, tier="robotics_er2", reason="mock_vlm")


def _make_textured_frame(seed_color: tuple[int, int, int]) -> Image.Image:
    img = Image.new("RGB", (640, 360), color=seed_color)
    draw = ImageDraw.Draw(img)
    for x in range(0, 640, 32):
        draw.line([x, 0, x, 360], fill=(240, 200, 60), width=2)
    for y in range(0, 360, 32):
        draw.line([0, y, 640, y], fill=(20, 40, 180), width=2)
    draw.rectangle([30, 20, 150, 90], fill=(220, 80, 40), outline=(255, 255, 255), width=3)
    return img


def test_l4_grounding_som_grid_precedes_scarce_vlm_and_anchor_cache_replays(tmp_path: Path) -> None:
    """SoMGridGrounder runs BEFORE scarce RoboticsER2Client; confirmed anchor replays at $0."""
    som_calls = {"count": 0}

    def _fake_decision_selector(
        _img: Image.Image,
        _prompt: str,
        choices: Sequence[str],
        _meta: dict[str, Any],
    ) -> str | None:
        som_calls["count"] += 1
        return choices[0] if choices else None

    som_grounder = SoMGridGrounder(decision_selector=_fake_decision_selector, grid_rows=4, grid_cols=4, zoom_passes=1)
    robotics = _CountingRoboticsClient()

    bridge = GameGroundingBridge(
        GameGroundingConfig(
            anchor_dir=tmp_path / "anchors",
            prefer_som_grid_before_scarce_vlm=True,
            auto_promote_anchor=True,
            scarce_vlm_budget_per_session=5,
        ),
        som_grid_grounder=som_grounder,
        robotics_client=robotics,
    )

    ladder = bridge.enforce_multitier_ladder()
    assert ladder["ok"] is True
    assert ladder["prefer_som_grid_before_scarce_vlm"] is True
    assert ladder["has_auto_resolver"] is True
    assert ladder["has_som_grid_grounder"] is True

    before_img = _make_textured_frame((25, 45, 65))
    after_img = _make_textured_frame((180, 60, 40))

    # First locate: SoMGridGrounder succeeds, scarce RoboticsER2Client is NOT called
    loc1 = bridge.locate(before_img, target_key="start_btn", target_desc="Start Button")
    assert loc1["ok"] is True
    assert som_calls["count"] >= 1
    assert robotics.calls == 0
    assert bridge.scarce_vlm_calls_used == 0

    # Promote into LearnedAnchorCache
    promoted = bridge.confirm_and_promote(
        "start_btn",
        before_img,
        after_img,
        int(loc1["x_norm"]),
        int(loc1["y_norm"]),
        target_desc="Start Button",
    )
    assert promoted is True

    # Second locate on same visual frame: replays locally from anchor_cache ($0)
    prev_som_calls = som_calls["count"]
    loc2 = bridge.locate(before_img, target_key="start_btn", target_desc="Start Button")
    assert loc2["ok"] is True
    assert loc2["tier"] == "anchor_cache"
    assert som_calls["count"] == prev_som_calls
    assert robotics.calls == 0


def test_l4_grounding_scarce_vlm_budget_cap(tmp_path: Path) -> None:
    """Once scarce_vlm_budget_per_session is reached, RoboticsER2Client is blocked."""
    # SoMGridGrounder with no selectors -> unavailable -> falls through to scarce RoboticsER2Client
    empty_som = SoMGridGrounder(decision_selector=None, live_selector=None)
    robotics = _CountingRoboticsClient()
    bridge = GameGroundingBridge(
        GameGroundingConfig(
            anchor_dir=tmp_path / "anchors_budget",
            prefer_som_grid_before_scarce_vlm=True,
            scarce_vlm_budget_per_session=2,
        ),
        som_grid_grounder=empty_som,
        robotics_client=robotics,
    )
    img = Image.new("RGB", (120, 80), color=(30, 30, 30))

    r1 = bridge.locate(img, target_key="t1", target_desc="Target 1", fallback_norm=(100, 100))
    r2 = bridge.locate(img, target_key="t2", target_desc="Target 2", fallback_norm=(200, 200))
    r3 = bridge.locate(img, target_key="t3", target_desc="Target 3", fallback_norm=(300, 300))

    assert r1["tier"] == "robotics_er2"
    assert r2["tier"] == "robotics_er2"
    assert robotics.calls == 2
    assert bridge.scarce_vlm_calls_used == 2
    # Third call exceeds budget -> falls back to direct fallback_norm without calling scarce VLM
    assert r3["ok"] is True
    assert r3["tier"] == "direct"
    assert (r3["x_norm"], r3["y_norm"]) == (300, 300)
    assert robotics.calls == 2
