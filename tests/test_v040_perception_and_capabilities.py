"""Tests for v0.4.0 adaptive perception routing, 3-channel interruption, and OS capability packs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image
import pytest

from patchwork_use.capabilities import (
    CapabilityRegistry,
    CliCapabilityAdapter,
    DesktopUiaCapabilityAdapter,
    TIER_P0_API_CLI,
    TIER_P1_BROWSER,
    TIER_P2_UIA,
    TIER_P3_VERIFIED_SKILL,
    TIER_P5_VLM,
)
from patchwork_use.core.gateway import (
    ActionGateway,
    ActionIntent,
    PRIORITY_LIVE,
)
from patchwork_use.core.protocol import FramePacket
from patchwork_use.perception import (
    AdaptiveFrameRouter,
    AdaptiveSamplingConfig,
    InteractionMode,
    InterruptionController,
    MODE_CAN_ACTUATE,
)


def _make_frame(color: tuple[int, int, int], ts_ms: int, label: str = "sim") -> FramePacket:
    img = Image.new("RGB", (64, 64), color)
    return FramePacket(
        image=img,
        timestamp_ms=ts_ms,
        source_label=label,
        width=64,
        height=64,
    )


# ---------------------------------------------------------------------------
# 1. AdaptiveFrameRouter tests
# ---------------------------------------------------------------------------


def test_adaptive_frame_router_idle_browsing_ui_change_and_burst() -> None:
    cv_frames: list[FramePacket] = []
    rec_frames: list[FramePacket] = []
    cloud_frames: list[FramePacket] = []

    cfg = AdaptiveSamplingConfig(
        idle_fps=0.2,        # 5.0s interval
        browsing_fps=1.0,    # 1.0s interval
        ui_change_fps=3.0,   # ~0.333s interval
        mad_change_threshold=3.0,
        ring_buffer_size=5,
        recorder_fps=5.0,    # 0.2s interval
    )
    router = AdaptiveFrameRouter(
        cfg,
        local_cv_sink=cv_frames.append,
        recorder_sink=rec_frames.append,
        cloud_sink=cloud_frames.append,
    )

    # t=0.0s: initial frame emitted to all 3 sinks
    d0 = router.route(_make_frame((10, 10, 10), 0), now_s=0.0)
    assert d0.emit_local_cv is True
    assert d0.emit_recorder is True
    assert d0.emit_cloud is True
    assert d0.reason == "initial_frame"

    # t=1.0s: identical frame -> idle regime (0.2 FPS = 5s), cloud throttled, CV & recorder emit
    d1 = router.route(_make_frame((10, 10, 10), 1000), now_s=1.0)
    assert d1.regime == "idle"
    assert d1.mad == 0.0
    assert d1.emit_local_cv is True
    assert d1.emit_recorder is True
    assert d1.emit_cloud is False

    # t=5.0s: identical frame after 5.0s -> idle heartbeat emits to cloud
    d2 = router.route(_make_frame((10, 10, 10), 5000), now_s=5.0)
    assert d2.regime == "idle"
    assert d2.emit_cloud is True

    # t=6.0s: identical frame with user_active=True -> browsing regime (1.0 FPS = 1.0s)
    d3 = router.route(_make_frame((10, 10, 10), 6000), now_s=6.0, user_active=True)
    assert d3.regime == "browsing"
    assert d3.emit_cloud is True

    # t=6.35s: large visual change -> ui_change regime (3.0 FPS = 0.333s) -> emits immediately
    d4 = router.route(_make_frame((220, 220, 220), 6350), now_s=6.35)
    assert d4.regime == "ui_change"
    assert d4.mad >= 3.0
    assert d4.emit_cloud is True

    # t=6.45s: another visual change only 0.1s later -> ui_change throttled
    d5 = router.route(_make_frame((40, 40, 40), 6450), now_s=6.45)
    assert d5.regime == "ui_change"
    assert d5.emit_cloud is False
    assert d5.emit_local_cv is True

    # t=6.46s: explicit burst overrides throttling immediately
    router.trigger_burst("user_question")
    d6 = router.route(_make_frame((40, 40, 40), 6460), now_s=6.46)
    assert d6.regime == "burst"
    assert d6.emit_cloud is True
    assert d6.emit_recorder is True
    assert d6.reason == "burst:user_question"

    # Local CV received all 7 frames
    assert len(cv_frames) == 7
    assert len(cloud_frames) == 5
    stats = router.stats()
    assert stats["total_frames"] == 7
    assert stats["local_cv_emitted"] == 7
    assert stats["bursts_emitted"] == 1


def test_adaptive_frame_router_ring_buffer_bounded_snapshot() -> None:
    cfg = AdaptiveSamplingConfig(ring_buffer_size=4, recorder_fps=5.0)
    router = AdaptiveFrameRouter(cfg)

    for i in range(10):
        # 0.25s spacing exceeds recorder_fps=5.0 (0.2s), so every frame enters recorder ring
        router.route(_make_frame((i * 20, i * 20, i * 20), i * 250, label=f"f{i}"), now_s=i * 0.25)

    snap = router.snapshot_incident_ring()
    assert len(snap) == 4
    assert [f.source_label for f in snap] == ["f6", "f7", "f8", "f9"]


# ---------------------------------------------------------------------------
# 2. InterruptionController & InteractionMode tests
# ---------------------------------------------------------------------------


def test_interruption_controller_three_independent_channels() -> None:
    gw = ActionGateway(dry_run=False)
    lease = gw.lease_manager.acquire("live_agent", PRIORITY_LIVE)
    tok = gw.register_cancel_token("act_1")

    speaking_reasons: list[str] = []
    thinking_reasons: list[str] = []

    ctrl = InterruptionController(
        gateway=gw,
        mode="autopilot",
        on_stop_speaking=speaking_reasons.append,
        on_stop_thinking=thinking_reasons.append,
    )

    # Channel 1: stop_speaking does NOT revoke acting lease or cancel gateway token or thinking
    res_speak = ctrl.stop_speaking("user_barge_in")
    assert res_speak["ok"] is True
    assert res_speak["channel"] == "speaking"
    assert res_speak["revoked_leases"] is False
    assert speaking_reasons == ["user_barge_in"]
    assert ctrl.speaking_cancel_event.is_set() is True
    assert ctrl.thinking_cancel_event.is_set() is False
    assert ctrl.acting_cancel_event.is_set() is False
    assert tok.is_set() is False
    assert gw.lease_manager.is_valid(lease.lease_id, lease.epoch) == (True, "")

    # Channel 2: stop_thinking does NOT revoke acting lease or cancel gateway token
    res_think = ctrl.stop_thinking("replan")
    assert res_think["ok"] is True
    assert res_think["channel"] == "thinking"
    assert res_think["revoked_leases"] is False
    assert thinking_reasons == ["replan"]
    assert ctrl.thinking_cancel_event.is_set() is True
    assert tok.is_set() is False
    assert gw.lease_manager.is_valid(lease.lease_id, lease.epoch) == (True, "")

    # Channel 3: stop_acting DOES immediately revoke lease & cancel all gateway tokens
    res_act = ctrl.stop_acting("human_takeover")
    assert res_act["ok"] is True
    assert res_act["channel"] == "acting"
    assert res_act["revoked_leases"] is True
    assert res_act["cancelled_calls"] == 1
    assert tok.is_set() is True
    assert gw.lease_manager.human_locked is True
    assert gw.lease_manager.is_valid(lease.lease_id, lease.epoch)[0] is False

    # Verify 0 queued OS clicks can fire through ActionGateway after stop_acting
    fired = False

    def _os_click() -> dict[str, Any]:
        nonlocal fired
        fired = True
        return {"ok": True}

    intent = ActionIntent(
        action_id="act_1",
        source="live_agent",
        capability="click",
        lease_id=lease.lease_id,
        lease_epoch=lease.epoch,
    )
    decision = gw.dispatch(intent, _os_click)
    assert decision.ok is False
    assert decision.executed is False
    assert fired is False


@pytest.mark.parametrize(
    ("mode", "expected_actuate"),
    [
        ("observe", False),
        ("coach", False),
        ("teach", False),
        ("copilot", True),
        ("autopilot", True),
    ],
)
def test_interaction_mode_actuation_permissions(
    mode: InteractionMode,
    expected_actuate: bool,
) -> None:
    assert MODE_CAN_ACTUATE[mode] is expected_actuate
    gw = ActionGateway(dry_run=True)
    lease = gw.lease_manager.acquire("agent", PRIORITY_LIVE)
    ctrl = InterruptionController(gateway=gw, mode=mode)
    assert ctrl.can_actuate() is expected_actuate

    intent = ActionIntent(
        action_id="act_mode",
        source="agent",
        capability="click",
        lease_id=lease.lease_id,
        lease_epoch=lease.epoch,
    )
    ok, reason = ctrl.guard_intent(intent)
    if expected_actuate:
        assert ok is True
        assert reason == ""
    else:
        assert ok is False
        assert reason == "MODE_ACTUATION_DENIED"


def test_set_mode_to_non_actuating_revokes_leases_immediately() -> None:
    gw = ActionGateway(dry_run=True)
    lease = gw.lease_manager.acquire("agent", PRIORITY_LIVE)
    ctrl = InterruptionController(gateway=gw, mode="autopilot")
    assert gw.lease_manager.is_valid(lease.lease_id, lease.epoch) == (True, "")

    res = ctrl.set_mode("coach")
    assert res["ok"] is True
    assert res["can_actuate"] is False
    assert res["reason"] == "MODE_ACTUATION_DENIED"
    assert res["revoked_leases"] == 1
    assert gw.lease_manager.is_valid(lease.lease_id, lease.epoch) == (False, "LEASE_REVOKED")


# ---------------------------------------------------------------------------
# 3. CapabilityRegistry + CLI & Desktop UIA Packs tests
# ---------------------------------------------------------------------------


def test_capability_registry_priority_order_and_fallback() -> None:
    reg = CapabilityRegistry()

    # Register intentionally out of priority order
    reg.register("ui.submit", TIER_P5_VLM, "vlm_fallback", lambda p: {"ok": True, "via": "vlm"})
    reg.register("ui.submit", TIER_P3_VERIFIED_SKILL, "verified_skill", lambda p: {"ok": True, "via": "skill"})
    reg.register("ui.submit", TIER_P2_UIA, "desktop_uia", lambda p: {"ok": True, "via": "uia"})
    reg.register("ui.submit", TIER_P1_BROWSER, "playwright", lambda p: {"ok": True, "via": "browser"})
    reg.register("ui.submit", TIER_P0_API_CLI, "cli_api", lambda p: {"ok": True, "via": "cli"})

    resolved = reg.resolve("ui.submit")
    assert [e.tier for e in resolved] == [
        TIER_P0_API_CLI,
        TIER_P1_BROWSER,
        TIER_P2_UIA,
        TIER_P3_VERIFIED_SKILL,
        TIER_P5_VLM,
    ]

    # Direct invocation picks highest priority (P0 CLI)
    res = reg.invoke("ui.submit", {"id": 1})
    assert res["ok"] is True
    assert res["chosen_tier"] == TIER_P0_API_CLI
    assert res["chosen_adapter"] == "cli_api"
    assert res["result"]["via"] == "cli"
    assert len(res["fallback_chain"]) == 1

    # Fallback chain when P0 fails -> cleanly falls back to P1 Playwright
    reg2 = CapabilityRegistry()
    reg2.register(
        "ui.open",
        TIER_P0_API_CLI,
        "cli_api",
        lambda p: {"ok": False, "reason": "NO_CLI_ENDPOINT"},
    )
    reg2.register(
        "ui.open",
        TIER_P1_BROWSER,
        "playwright",
        lambda p: {"ok": True, "via": "playwright", "url": p.get("url")},
    )
    reg2.register(
        "ui.open",
        TIER_P5_VLM,
        "vlm_fallback",
        lambda p: {"ok": True, "via": "vlm"},
    )

    fb = reg2.invoke("ui.open", {"url": "https://example.invalid"})
    assert fb["ok"] is True
    assert fb["chosen_tier"] == TIER_P1_BROWSER
    assert fb["chosen_adapter"] == "playwright"
    assert len(fb["fallback_chain"]) == 2
    assert fb["fallback_chain"][0]["ok"] is False
    assert fb["fallback_chain"][0]["reason"] == "NO_CLI_ENDPOINT"
    assert fb["fallback_chain"][1]["ok"] is True

    listing = reg2.list_capabilities()
    assert "ui.open" in listing
    assert [item["tier"] for item in listing["ui.open"]] == [
        TIER_P0_API_CLI,
        TIER_P1_BROWSER,
        TIER_P5_VLM,
    ]


def test_cli_capability_adapter_whitelist_dry_run_and_csv(tmp_path: Path) -> None:
    adapter = CliCapabilityAdapter(allowed_commands=["echo", "python"], dry_run=True, max_read_bytes=16)
    assert adapter.capabilities() == ["terminal.run", "file.exists", "file.read", "file.csv_inspect"]

    attach_res = adapter.attach(dry_run=True)
    assert attach_res["ok"] is True
    assert attach_res["dry_run"] is True

    # Whitelisted command simulates without spawning subprocess
    ok_cmd = adapter.run_skill("terminal.run", {"command": ["echo", "hello"]})
    assert ok_cmd["ok"] is True
    assert ok_cmd["simulated"] is True
    assert ok_cmd["dry_run"] is True

    # Non-whitelisted command rejected even in dry_run=True
    bad_cmd = adapter.run_skill("terminal.run", {"command": "rm -rf /"})
    assert bad_cmd["ok"] is False
    assert bad_cmd["reason"] == "COMMAND_NOT_ALLOWED:rm"

    # Real file.exists, file.read (bounded), and file.csv_inspect
    csv_file = tmp_path / "metrics.csv"
    csv_file.write_text("name,score,grade\nalice,98,A\nbob,85,B\ncharlie,91,A\n", encoding="utf-8")

    ex = adapter.run_skill("file.exists", {"path": str(csv_file)})
    assert ex["ok"] is True
    assert ex["exists"] is True
    assert ex["is_file"] is True

    rd = adapter.run_skill("file.read", {"path": str(csv_file), "max_bytes": 10})
    assert rd["ok"] is True
    assert rd["bytes_read"] == 10
    assert rd["truncated"] is True
    assert rd["content"] == "name,score"

    insp = adapter.run_skill("file.csv_inspect", {"path": str(csv_file), "sample_rows": 2})
    assert insp["ok"] is True
    assert insp["headers"] == ["name", "score", "grade"]
    assert insp["column_count"] == 3
    assert insp["row_count"] == 3
    assert len(insp["sample_rows"]) == 2
    assert insp["sample_rows"][0] == ["alice", "98", "A"]


class _MockUiaProvider:
    def __init__(self) -> None:
        self.invoked: list[dict[str, Any]] = []
        self.values: dict[str, str] = {}

    def find_window(self, options: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "windows": [{"hwnd": 4242, "title": options.get("title", "MockApp"), "pid": 999}],
        }

    def inspect_ui(self, options: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "window_title": options.get("window_title", "MockApp"),
            "controls": [{"control_id": "btn_save", "control_type": "Button", "name": "Save"}],
        }

    def invoke(self, options: dict[str, Any]) -> dict[str, Any]:
        self.invoked.append(dict(options))
        return {"ok": True, "invoked": options.get("control_id") or options.get("name")}

    def set_value(self, options: dict[str, Any]) -> dict[str, Any]:
        key = str(options.get("control_id") or options.get("name"))
        self.values[key] = str(options.get("value", ""))
        return {"ok": True, "control_id": key, "value": self.values[key]}


def test_desktop_uia_capability_adapter_dry_run_and_mock_provider() -> None:
    # 1. Dry-run mode: zero external deps, simulated clipboard roundtrip
    dry_adapter = DesktopUiaCapabilityAdapter(dry_run=True)
    assert dry_adapter.capabilities() == [
        "desktop.find_window",
        "desktop.inspect_ui",
        "desktop.invoke",
        "desktop.set_value",
        "clipboard.get_set",
    ]
    assert dry_adapter.attach(dry_run=True)["ok"] is True

    fw = dry_adapter.run_skill("desktop.find_window", {"title": "Notepad"})
    assert fw["ok"] is True and fw["simulated"] is True
    ui = dry_adapter.run_skill("desktop.inspect_ui", {"window_title": "Notepad"})
    assert ui["ok"] is True and len(ui["controls"]) >= 1
    inv = dry_adapter.run_skill("desktop.invoke", {"control_id": "btn_ok"})
    assert inv["ok"] is True and inv["simulated"] is True
    sv = dry_adapter.run_skill("desktop.set_value", {"control_id": "input_search", "value": "hello"})
    assert sv["ok"] is True and sv["value_len"] == 5

    cb_set = dry_adapter.run_skill("clipboard.get_set", {"action": "set", "text": "patchwork"})
    assert cb_set["ok"] is True and cb_set["text"] == "patchwork"
    cb_get = dry_adapter.run_skill("clipboard.get_set", {"action": "get"})
    assert cb_get["ok"] is True and cb_get["text"] == "patchwork"

    # 2. Live mode with injected mock UIA provider
    mock_uia = _MockUiaProvider()
    live_adapter = DesktopUiaCapabilityAdapter(dry_run=False, uia_provider=mock_uia)
    assert live_adapter.attach(dry_run=False)["backend"] == "injected_uia_provider"

    fw_live = live_adapter.run_skill("desktop.find_window", {"title": "Editor"})
    assert fw_live["ok"] is True and fw_live["windows"][0]["hwnd"] == 4242
    inv_live = live_adapter.run_skill("desktop.invoke", {"control_id": "btn_save"})
    assert inv_live["ok"] is True and len(mock_uia.invoked) == 1
    sv_live = live_adapter.run_skill("desktop.set_value", {"control_id": "edit_1", "value": "abc"})
    assert sv_live["ok"] is True and mock_uia.values["edit_1"] == "abc"

    # 3. Graceful degradation when pywinauto is unavailable
    missing_adapter = DesktopUiaCapabilityAdapter(dry_run=False, _force_missing_uia=True)
    att = missing_adapter.attach(dry_run=False)
    assert att["ok"] is False
    assert "UIA_UNAVAILABLE" in att["reason"]
    fail_fw = missing_adapter.run_skill("desktop.find_window", {"title": "Any"})
    assert fail_fw["ok"] is False
    assert "UIA_UNAVAILABLE" in fail_fw["reason"]
