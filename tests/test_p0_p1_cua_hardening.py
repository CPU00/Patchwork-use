"""Offline & loopback unit/integration tests for P0-P1 CUA & MCP-Core hardening upgrades."""

from __future__ import annotations

import ctypes
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from patchwork_use.adapters.base import SkillAdapter
from patchwork_use.adapters.http_rpc_adapter import HttpRpcAdapter, HttpRpcConfig
from patchwork_use.core import (
    DEFAULT_MAX_TRACKED_INTENTS,
    DEFAULT_PROMOTION_THRESHOLD,
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    ERR_COORDINATE_SPACE_MISMATCH,
    ERR_POLICY_RESTRICTED_TARGET,
    RESTRICTED_EXECUTABLE_STEMS,
    SENSITIVE_IDENTITY_MARKERS,
    ActionGateway,
    ActionIntent,
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterStatus,
    CoordinateMismatchError,
    CoordinateSpace,
    EscapeHatchPromotionTracker,
    FramePacket,
    InvalidStateSourceUrlError,
    LoopbackStateSource,
    PhysicalDpiScope,
    PolicyRuleConfig,
    SecurityPolicyEngine,
    StateHttpStatusError,
    StateInvalidContentTypeError,
    StateInvalidTickError,
    StateNonMonotonicTickError,
    StateResponseTooLargeError,
    StateSchemaMismatchError,
    WorldStateStore,
    compute_intent_fingerprint,
    reject_coordinate_mismatch,
    validate_coordinate_space_match,
    validate_loopback_state_url,
)
from patchwork_use.core.intent_factory import build_authorized_intent
from patchwork_use.core.state_source import HttpRawResponse
from patchwork_use.runtime.facade import execute_catalog_skill
from patchwork_use.skills.schema import SkillStep, VerifiedSkill
from patchwork_use.skills.verifier import OutcomeVerifier

# ---------------------------------------------------------------------------
# 1. P0 Target Identity: RESTRICTED_EXECUTABLE_STEMS & SENSITIVE_IDENTITY_MARKERS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "restricted_target",
    [
        "cmd",
        "cmd.exe",
        r"C:\Windows\System32\cmd.exe",
        "pwsh",
        "powershell",
        "powershell.exe",
        "bash",
        "/usr/bin/bash",
        "sh",
        "wsl",
        "python",
        "pythonw",
        "python3.12",
        "credentialuibroker",
        "CredentialUIBroker.exe",
        "consent",
        "regedit",
        "mmc",
        "taskmgr",
        "native-window",
    ],
)
@pytest.mark.parametrize(
    "capability",
    ["computer.click", "computer.type_text", "desktop.invoke", "input.key"],
)
def test_p0_restricted_executable_stems_blocked_for_gui_actuation(
    restricted_target: str,
    capability: str,
) -> None:
    for stem in ("cmd", "pwsh", "powershell", "bash", "sh", "wsl", "python", "pythonw",
                 "credentialuibroker", "consent", "regedit", "mmc", "taskmgr"):
        assert stem in RESTRICTED_EXECUTABLE_STEMS

    engine = SecurityPolicyEngine()
    gw_default = ActionGateway(dry_run=False, policy_engine=engine)
    gw_strict = ActionGateway(dry_run=False, profile="strict", policy_engine=engine)
    executed = 0

    def _exec() -> dict[str, Any]:
        nonlocal executed
        executed += 1
        return {"ok": True}

    intent = ActionIntent(
        action_id=f"rst_{restricted_target}_{capability}",
        source="agent",
        capability=capability,
        target=restricted_target,
        arguments={"action": "click"},
        trust_level="user",
    )
    pol_dec = engine.evaluate_intent(intent)
    assert pol_dec.allowed is False
    assert pol_dec.reason == ERR_POLICY_RESTRICTED_TARGET
    assert pol_dec.requires_approval is True

    gw_dec = gw_default.dispatch(intent, _exec)
    assert gw_dec.ok is False
    assert gw_dec.executed is False
    assert gw_dec.blocked_reason == ERR_POLICY_RESTRICTED_TARGET

    strict_dec = gw_strict.dispatch(intent, _exec)
    assert strict_dec.ok is False
    assert strict_dec.executed is False
    assert strict_dec.blocked_reason == ERR_POLICY_RESTRICTED_TARGET
    assert executed == 0


@pytest.mark.parametrize(
    "window_title",
    [
        "Windows Security",
        "Sign in to GitHub",
        "Enter Password",
        "Credential Manager",
        "Administrator: Command Prompt",
        "Windows PowerShell",
        "Terminal",
        "Authentication Required",
        "User Account Control",
        "Task Manager",
        "Registry Editor",
        "Consent UI",
    ],
)
def test_p0_sensitive_identity_markers_blocked_via_world_state_and_args(
    window_title: str,
) -> None:
    assert "password" in SENSITIVE_IDENTITY_MARKERS
    assert "credential" in SENSITIVE_IDENTITY_MARKERS
    assert "terminal" in SENSITIVE_IDENTITY_MARKERS

    ws = WorldStateStore(dry_run=False)
    ws.update(active_hwnd=4040, active_pid=9001, active_window_title=window_title)
    gw = ActionGateway(dry_run=False, world_state=ws)

    dec_ws = gw.dispatch(
        ActionIntent(
            action_id="ws_sensitive",
            source="agent",
            capability="computer.type_text",
            target="InputBox",
            arguments={"text": "secret"},
            trust_level="user",
        ),
        lambda: {"ok": True},
    )
    assert dec_ws.ok is False
    assert dec_ws.blocked_reason == ERR_POLICY_RESTRICTED_TARGET

    dec_arg = gw.policy_engine.evaluate_intent(
        ActionIntent(
            action_id="arg_sensitive",
            source="agent",
            capability="desktop.set_value",
            arguments={"window_title": window_title, "value": "x"},
            trust_level="user",
        )
    )
    assert dec_arg.allowed is False
    assert dec_arg.reason == ERR_POLICY_RESTRICTED_TARGET


def test_p0_restricted_target_allows_benign_and_readonly_observe_and_elevated_auth() -> None:
    ws = WorldStateStore(dry_run=False)
    ws.update(
        active_hwnd=5050,
        active_pid=777,
        active_app_name="notepad.exe",
        active_window_title="Untitled - Notepad",
    )
    gw = ActionGateway(dry_run=False, world_state=ws)

    benign_dec = gw.dispatch(
        ActionIntent(
            action_id="benign_notepad",
            source="agent",
            capability="computer.click",
            target="Save",
            trust_level="user",
            expected_hwnd=5050,
            expected_pid=777,
        ),
        lambda: {"ok": True},
    )
    assert benign_dec.ok is True

    # Read-only observation against restricted window remains allowed
    ws_cmd = WorldStateStore(dry_run=False)
    ws_cmd.update(
        active_hwnd=6060,
        active_pid=888,
        active_app_name="cmd.exe",
        active_window_title="Command Prompt",
    )
    gw_cmd = ActionGateway(dry_run=False, world_state=ws_cmd)
    obs_dec = gw_cmd.dispatch(
        ActionIntent(
            action_id="obs_cmd",
            source="agent",
            capability="computer.observe",
            side_effect="read_only",
            trust_level="user",
        ),
        lambda: {"ok": True},
    )
    assert obs_dec.ok is True

    # External MCP caller cannot spoof allow_restricted_targets via build_authorized_intent
    spoofed = build_authorized_intent(
        action_id="spoof_mcp",
        source="mcp",
        capability="computer.click",
        target="cmd.exe",
        allow_restricted_targets=True,
    )
    assert spoofed.allow_restricted_targets is False
    assert gw_cmd.dispatch(spoofed, lambda: {"ok": True}).blocked_reason == ERR_POLICY_RESTRICTED_TARGET

    # Untrusted screen/web taint cannot bypass even with allow_restricted_targets=True
    tainted_bypass = ActionIntent(
        action_id="taint_bypass",
        source="agent",
        capability="computer.click",
        target="cmd.exe",
        trust_level="untrusted_screen",
        allow_restricted_targets=True,
    )
    assert gw_cmd.policy_engine.evaluate_intent(tainted_bypass).allowed is False

    # Bound single-use HMAC approval token unlocks once, then fails closed on replay
    tok = gw_cmd.policy_engine.issue_approval_token(
        "computer.click",
        target="RunCmdButton",
        arguments={"x": 100},
    )
    approved_intent = ActionIntent(
        action_id="approved_once",
        source="user",
        capability="computer.click",
        target="RunCmdButton",
        arguments={"x": 100},
        trust_level="user",
        approval_token=tok,
    )
    assert gw_cmd.dispatch(approved_intent, lambda: {"ok": True}).ok is True
    assert (
        gw_cmd.dispatch(approved_intent, lambda: {"ok": True}).blocked_reason
        == ERR_POLICY_RESTRICTED_TARGET
    )

    # Explicit PolicyRuleConfig(allow_restricted_targets=True) permits elevated operators
    gw_elevated = ActionGateway(
        dry_run=False,
        world_state=ws_cmd,
        policy_engine=SecurityPolicyEngine(PolicyRuleConfig(allow_restricted_targets=True)),
    )
    assert (
        gw_elevated.dispatch(
            ActionIntent(
                action_id="elev_cfg",
                source="user",
                capability="computer.click",
                target="Prompt",
                trust_level="user",
            ),
            lambda: {"ok": True},
        ).ok
        is True
    )

    # Direct evaluate_target_identity helper
    pol = SecurityPolicyEngine()
    assert pol.evaluate_target_identity(app_name="pwsh.exe").reason == ERR_POLICY_RESTRICTED_TARGET
    assert pol.evaluate_target_identity(app_name="pwsh.exe", allow_restricted_targets=True).allowed is True


# ---------------------------------------------------------------------------
# 2. P0 Gateway Step 5 STALE_WINDOW & trace_id Propagation
# ---------------------------------------------------------------------------


def test_p0_step5_stale_window_pid_hwnd_epoch_and_metadata_complete() -> None:
    ws = WorldStateStore(dry_run=False)
    snap0 = ws.update(
        active_hwnd=1001,
        active_pid=4242,
        active_app_name="editor.exe",
        active_window_title="Editor",
        metadata_complete=True,
    )
    assert snap0.observation_epoch == 1
    gw = ActionGateway(dry_run=False, world_state=ws)
    gw_default = ActionGateway(dry_run=False, profile="default", world_state=ws)

    # Matching pid + hwnd + observation_epoch passes
    ok_intent = ActionIntent(
        action_id="win_ok",
        source="user",
        capability="computer.click",
        target="Save",
        expected_hwnd=1001,
        expected_pid=4242,
        observation_epoch=1,
        trust_level="user",
    )
    assert gw.dispatch(ok_intent, lambda: {"ok": True}).ok is True
    assert gw_default.dispatch(ok_intent, lambda: {"ok": True}).ok is True

    # Mismatched expected_pid rejected
    bad_pid = ActionIntent(
        action_id="win_bad_pid",
        source="user",
        capability="computer.click",
        target="Save",
        expected_hwnd=1001,
        expected_pid=9999,
        observation_epoch=1,
        trust_level="user",
    )
    dec_pid = gw.dispatch(bad_pid, lambda: {"ok": True})
    assert dec_pid.ok is False and dec_pid.blocked_reason == "STALE_WINDOW"
    assert gw_default.dispatch(bad_pid, lambda: {"ok": True}).blocked_reason == "STALE_WINDOW"

    # Unresolved active_pid (0) fails closed when expected_pid is specified
    ws_no_pid = WorldStateStore(dry_run=False)
    ws_no_pid.update(active_hwnd=1001, active_pid=0, active_app_name="editor.exe")
    gw_no_pid = ActionGateway(dry_run=False, world_state=ws_no_pid)
    assert (
        gw_no_pid.dispatch(
            ActionIntent(
                action_id="no_pid",
                source="user",
                capability="computer.click",
                expected_pid=4242,
                trust_level="user",
            ),
            lambda: {"ok": True},
        ).blocked_reason
        == "STALE_WINDOW"
    )

    # ABA focus switch (1001 -> 2002 -> 1001) advances observation_epoch monotonically
    ws.update(active_hwnd=2002, active_pid=5151, active_app_name="decoy.exe")
    ws.update(active_hwnd=1001, active_pid=4242, active_app_name="editor.exe")
    assert ws.observation_epoch == 3
    dec_aba = gw.dispatch(ok_intent, lambda: {"ok": True})
    assert dec_aba.ok is False
    assert dec_aba.blocked_reason == "STALE_WINDOW"
    assert dec_aba.detail["current_observation_epoch"] == 3

    # Decreasing observation_epoch on WorldStateStore rejected monotonically
    with pytest.raises(ValueError, match="monotonic"):
        ws.update(observation_epoch=2)

    # advance_observation_epoch bumps cleanly
    assert ws.advance_observation_epoch() == 4

    # metadata_complete=False on WorldState fails closed
    ws.update(metadata_complete=False)
    dec_meta_ws = gw.dispatch(
        ActionIntent(
            action_id="meta_ws_false",
            source="user",
            capability="computer.click",
            target="Save",
            trust_level="user",
        ),
        lambda: {"ok": True},
    )
    assert dec_meta_ws.ok is False
    assert dec_meta_ws.blocked_reason in ("STALE_WINDOW", ERR_POLICY_RESTRICTED_TARGET)

    # metadata_complete=False on ActionIntent fails closed even if WorldState is complete
    ws.update(metadata_complete=True, observation_epoch=5)
    dec_meta_intent = gw_default.dispatch(
        ActionIntent(
            action_id="meta_intent_false",
            source="user",
            capability="computer.click",
            target="Save",
            metadata_complete=False,
            trust_level="user",
        ),
        lambda: {"ok": True},
    )
    assert dec_meta_intent.ok is False
    assert dec_meta_intent.blocked_reason == "STALE_WINDOW"


def test_p0_trace_id_minted_and_preserved_across_gateway_and_profiles() -> None:
    auto_intent = ActionIntent(action_id="tr_auto", source="user", capability="doc.ping", side_effect="read_only")
    assert auto_intent.trace_id.startswith("tr_")
    assert len(auto_intent.trace_id) >= 10

    custom_trace = "trace-req-987654"
    passed_intent = ActionIntent(
        action_id="tr_custom",
        source="user",
        capability="doc.ping",
        side_effect="read_only",
        trace_id=custom_trace,
    )
    assert passed_intent.trace_id == custom_trace

    for prof in (None, "fast", "default", "strict"):
        gw = ActionGateway(dry_run=False, profile=prof)
        dec_auto = gw.dispatch(auto_intent, lambda: {"ok": True})
        assert dec_auto.trace_id == auto_intent.trace_id

        dec_pass = gw.dispatch(passed_intent, lambda: {"ok": True})
        assert dec_pass.trace_id == custom_trace

        # Blocked path also preserves trace_id
        gw.cancel_call("tr_cancel")
        cancel_intent = ActionIntent(
            action_id="tr_cancel",
            source="user",
            capability="doc.ping",
            side_effect="read_only",
            trace_id="trace-blocked-01",
        )
        dec_blk = gw.dispatch(cancel_intent, lambda: {"ok": True})
        assert dec_blk.ok is False
        assert dec_blk.trace_id == "trace-blocked-01"

    # Dry-run & executor-exception paths preserve trace_id and log trace_id in WorldState events
    gw_dry = ActionGateway(dry_run=True)
    dec_dry = gw_dry.dispatch(passed_intent, lambda: {"ok": True})
    assert dec_dry.trace_id == custom_trace
    assert gw_dry.world_state.snapshot().recent_events[-1]["payload"]["trace_id"] == custom_trace

    gw_err = ActionGateway(dry_run=False)

    def _boom() -> dict[str, Any]:
        raise RuntimeError("boom")

    dec_err = gw_err.dispatch(passed_intent, _boom)
    assert dec_err.ok is False
    assert dec_err.trace_id == custom_trace


# ---------------------------------------------------------------------------
# 3. P0 CoordinateSpace, PhysicalDpiScope & Mismatch Rejection
# ---------------------------------------------------------------------------


def test_p0_coordinate_space_physical_dpi_scope_and_mismatch_rejection() -> None:
    cs_150 = CoordinateSpace(
        png_width=1280,
        png_height=720,
        source_rect=(100, 50, 1920, 1080),
        window_dpi=144,
        capture_generation=7,
        hwnd=555,
    )
    assert cs_150.dpi_scale == pytest.approx(1.5)
    assert cs_150.is_scaled is True

    # PNG center (640, 360) -> physical screen center (100 + 960, 50 + 540) = (1060, 590)
    screen_pt = cs_150.image_point_to_screen(640, 360)
    assert (screen_pt.x, screen_pt.y) == (1060, 590)
    back_x, back_y = cs_150.screen_point_to_image(1060, 590)
    assert back_x == pytest.approx(640.0)
    assert back_y == pytest.approx(360.0)

    tx = cs_150.to_coord_transform()
    assert tx.dpi_scale == pytest.approx(1.5)
    assert tx.window_rect == (100, 50, 1920, 1080)

    # Matching check
    assert cs_150.matches(CoordinateSpace(1280, 720, (100, 50, 1920, 1080), 144)) is True

    # PNG dimensions mismatch
    ok_dim, msg_dim = validate_coordinate_space_match(
        cs_150,
        CoordinateSpace(1920, 1080, (100, 50, 1920, 1080), 144),
    )
    assert ok_dim is False and "PNG dimensions mismatch" in msg_dim

    # source_rect drift beyond tolerance rejected
    with pytest.raises(CoordinateMismatchError) as exc_rect:
        reject_coordinate_mismatch(
            cs_150,
            CoordinateSpace(1280, 720, (105, 50, 1920, 1080), 144),
            tolerance_px=2,
        )
    assert exc_rect.value.reason == f"{ERR_COORDINATE_SPACE_MISMATCH}:SOURCE_RECT"

    # Within tolerance passes
    assert (
        reject_coordinate_mismatch(
            cs_150,
            CoordinateSpace(1280, 720, (101, 51, 1920, 1080), 144),
            tolerance_px=2,
            point_px=(640, 360),
        )
        is not None
    )

    # window_dpi mismatch rejected
    with pytest.raises(CoordinateMismatchError) as exc_dpi:
        reject_coordinate_mismatch(
            cs_150,
            CoordinateSpace(1280, 720, (100, 50, 1920, 1080), 96),
        )
    assert exc_dpi.value.reason == f"{ERR_COORDINATE_SPACE_MISMATCH}:WINDOW_DPI"

    # Out-of-bounds PNG coordinate rejected
    with pytest.raises(CoordinateMismatchError) as exc_oob:
        reject_coordinate_mismatch(cs_150, cs_150, point_px=(1280, 100))
    assert exc_oob.value.reason == f"{ERR_COORDINATE_SPACE_MISMATCH}:OUT_OF_BOUNDS"

    # ActionGateway Step 5 rejects CoordinateSpace mismatch between intent & world_state
    ws = WorldStateStore(dry_run=False)
    ws.update(active_hwnd=555, active_pid=123, coordinate_space=cs_150)
    gw = ActionGateway(dry_run=False, world_state=ws)
    dec_cs = gw.dispatch(
        ActionIntent(
            action_id="cs_mismatch",
            source="user",
            capability="computer.click",
            target="Button",
            expected_hwnd=555,
            expected_pid=123,
            coordinate_space=CoordinateSpace(1280, 720, (100, 50, 1920, 1080), 96),
            trust_level="user",
        ),
        lambda: {"ok": True},
    )
    assert dec_cs.ok is False
    assert dec_cs.blocked_reason == ERR_COORDINATE_SPACE_MISMATCH

    # PhysicalDpiScope context manager (safe fallback + mocked Win32 setter verification)
    calls: list[Any] = []

    def _fake_setter(ctx_val: Any) -> int:
        calls.append(getattr(ctx_val, "value", ctx_val))
        return 999

    with PhysicalDpiScope(_setter=_fake_setter) as scope:
        assert scope.active is True
    assert scope.active is False
    assert calls[0] == ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2).value
    assert calls[1] == 999

    # Native PhysicalDpiScope never raises on any OS
    with PhysicalDpiScope():
        pass


# ---------------------------------------------------------------------------
# 4. P1 Escape-Hatch Promotion Telemetry
# ---------------------------------------------------------------------------


def test_p1_escape_hatch_promotion_tracker_lru_and_gateway_telemetry() -> None:
    assert DEFAULT_MAX_TRACKED_INTENTS == 256
    assert DEFAULT_PROMOTION_THRESHOLD == 3

    # Normalized SHA-256 fingerprint invariance across volatile keys & whitespace
    fp1 = compute_intent_fingerprint(
        "cli.run",
        target="  Run   Build ",
        arguments={"command": "pytest -q", "action_id": "a1", "trace_id": "t1"},
    )
    fp2 = compute_intent_fingerprint(
        "cli_run",
        target="run build",
        arguments={"command": "pytest  -q", "action_id": "a2", "trace_id": "t2", "nonce": "x"},
    )
    assert fp1 == fp2 and len(fp1) == 64

    # Bounded LRU eviction at small bound and default 256 cap
    small_tracker = EscapeHatchPromotionTracker(max_tracked=3, promotion_threshold=3)
    assert small_tracker.record("cli.run", "t1", {"cmd": "1"}) is None
    assert small_tracker.record("cli.run", "t2", {"cmd": "2"}) is None
    assert small_tracker.record("cli.run", "t3", {"cmd": "3"}) is None
    # Touch t1 to keep it MRU, then insert t4 -> evicts t2 (LRU)
    assert small_tracker.record("cli.run", "t1", {"cmd": "1"}) is None
    assert small_tracker.record("cli.run", "t4", {"cmd": "4"}) is None
    assert small_tracker.tracked_count() == 3
    fp_t1 = compute_intent_fingerprint("cli.run", "t1", {"cmd": "1"})
    fp_t2 = compute_intent_fingerprint("cli.run", "t2", {"cmd": "2"})
    assert small_tracker.get_count(fp_t1) == 2
    assert small_tracker.get_count(fp_t2) == 0

    default_tracker = EscapeHatchPromotionTracker()
    for idx in range(300):
        default_tracker.record("computer.click", f"btn_{idx}", {"x": idx})
    assert default_tracker.tracked_count() == 256

    # Gateway integration: threshold=3 on cli.run, computer.*, and CAPABILITY_UNAVAILABLE
    gw = ActionGateway(dry_run=False)
    for run_idx in range(1, 5):
        dec_cli = gw.dispatch(
            ActionIntent(
                action_id=f"cli_{run_idx}",
                source="user",
                capability="cli.run",
                target="echo ok",
                arguments={"command": ["echo", "ok"]},
                trust_level="user",
                approval_token=None,
                side_effect="local_write",
            ),
            lambda: {"ok": True},
        )
        # Note: cli.run escalates to system_exec via policy unless approved, so let's supply approval_token
        assert dec_cli.blocked_reason == "ERR_POLICY_APPROVAL_REQUIRED"

    # Authorized repeated cli.run and computer.click emit skill_promotion_hint once count >= 3
    pol = SecurityPolicyEngine(PolicyRuleConfig(require_approval_for=frozenset()))
    gw_promo = ActionGateway(dry_run=False, policy_engine=pol)

    for step in range(1, 4):
        dec_c = gw_promo.dispatch(
            ActionIntent(
                action_id=f"c_{step}",
                source="user",
                capability="cli.run",
                target="build_step",
                arguments={"command": "echo ok"},
                trust_level="user",
            ),
            lambda: {"ok": True},
        )
        assert dec_c.ok is True
        if step < 3:
            assert dec_c.skill_promotion_hint is None
            assert "skill_promotion_hint" not in dec_c.detail
        else:
            assert dec_c.skill_promotion_hint is not None
            assert dec_c.skill_promotion_hint["count"] == 3
            assert dec_c.skill_promotion_hint["trigger_kind"] == "escape_hatch"
            assert dec_c.detail["skill_promotion_hint"] == dec_c.skill_promotion_hint

    # Repeated computer.click emits hint on 3rd call
    for step in range(1, 4):
        dec_gui = gw_promo.dispatch(
            ActionIntent(
                action_id=f"g_{step}",
                source="user",
                capability="computer.click",
                target="ToolbarSave",
                arguments={"x": 120, "y": 40},
                trust_level="user",
            ),
            lambda: {"ok": True},
        )
        if step < 3:
            assert dec_gui.skill_promotion_hint is None
        else:
            assert dec_gui.skill_promotion_hint is not None
            assert dec_gui.skill_promotion_hint["count"] == 3

    # Repeated CAPABILITY_UNAVAILABLE fallback via ActionGateway & execute_catalog_skill
    for step in range(1, 4):
        dec_unavail = gw_promo.dispatch(
            ActionIntent(
                action_id=f"u_{step}",
                source="user",
                capability="erp.export_invoice",
                target="INV-100",
                arguments={"id": 100},
                trust_level="user",
            ),
            lambda: {"ok": False, "reason": "CAPABILITY_UNAVAILABLE", "required_capability": "erp.export"},
        )
        assert dec_unavail.ok is False
        assert dec_unavail.blocked_reason == "CAPABILITY_UNAVAILABLE"
        if step < 3:
            assert dec_unavail.skill_promotion_hint is None
        else:
            assert dec_unavail.skill_promotion_hint is not None
            assert dec_unavail.skill_promotion_hint["trigger_kind"] == "capability_unavailable"
            assert dec_unavail.skill_promotion_hint["count"] == 3

    # Catalog skill missing capability emits hint on 3rd fallback
    class _EmptyAdapter(SkillAdapter):
        name = "empty_adapter"

        def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
            return {"ok": True, "dry_run": dry_run}

        def list_skills(self) -> list[str]:
            return []

        def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
            _ = (skill_name, options)
            return {"ok": False}

        def stop_skill(self) -> dict[str, Any]:
            return {"ok": True}

        def grab_frame_som(self) -> FramePacket | None:
            return None

        def send_input(self, action: ActionSpec) -> ActionResult:
            return ActionResult(ok=False, kind=action.kind, dry_run=False)

        def poll_events(self) -> list[AdapterEvent]:
            return []

        def get_status(self) -> AdapterStatus:
            return AdapterStatus(adapter=self.name, state="IDLE", active_task="", last_node="")

        def tail_logs(self, lines: int = 80) -> list[str]:
            _ = lines
            return []

    skill = VerifiedSkill(
        skill_id="missing_cap_skill",
        name="Missing Cap",
        status="verified",
        steps=[SkillStep(step_id="s1", action="custom.missing_cap")],
    )
    for step in range(1, 4):
        out = execute_catalog_skill(
            skill=skill,
            skill_id="missing_cap_skill",
            params={},
            adapter=_EmptyAdapter(),
            gateway=gw_promo,
            capability_registry=None,
            verifier=OutcomeVerifier(),
            dry_run=False,
        )
        assert out["reason"] == "CAPABILITY_UNAVAILABLE"
        if step < 3:
            assert "skill_promotion_hint" not in out
        else:
            assert out["skill_promotion_hint"]["trigger_kind"] == "capability_unavailable"
            assert out["skill_promotion_hint"]["count"] == 3


# ---------------------------------------------------------------------------
# 5. P1 Read-Only Loopback StateSource Contract
# ---------------------------------------------------------------------------


def test_p1_loopback_state_source_url_validation_and_error_contracts() -> None:
    assert validate_loopback_state_url("http://127.0.0.1:8080/state").startswith("http://127.0.0.1")
    assert validate_loopback_state_url("http://localhost:9000/state").startswith("http://localhost")
    assert validate_loopback_state_url("http://[::1]:9000/state").startswith("http://[::1]")

    for bad_url in (
        "https://127.0.0.1:8080/state",
        "http://example.com:8080/state",
        "http://192.168.1.50:8080/state",
        "http://169.254.169.254/latest/meta-data",
        "http://user:pass@127.0.0.1:8080/state",
        "http://127.0.0.1:8080/state#frag",
        "file:///etc/passwd",
        "",
    ):
        with pytest.raises(InvalidStateSourceUrlError):
            LoopbackStateSource(bad_url)

    # Wrong content-type, schema mismatch, invalid tick, oversized body via mocked transport
    def _make_source(
        resp: HttpRawResponse,
        *,
        expected_schema: str = "1.0",
        max_bytes: int = 1024,
    ) -> LoopbackStateSource:
        return LoopbackStateSource(
            "http://127.0.0.1:18888/state",
            expected_schema_version=expected_schema,
            max_response_bytes=max_bytes,
            transport=lambda _u, _h, _t: resp,
        )

    with pytest.raises(StateInvalidContentTypeError):
        _make_source(HttpRawResponse(200, {"Content-Type": "text/plain"}, b"{}")).poll()

    with pytest.raises(StateSchemaMismatchError):
        _make_source(
            HttpRawResponse(
                200,
                {"Content-Type": "application/json"},
                b'{"schemaVersion":"2.0","tickId":1}',
            )
        ).poll()

    for bad_tick_payload in (
        b'{"schemaVersion":"1.0","tickId":"not_int"}',
        b'{"schemaVersion":"1.0","tickId":true}',
        b'{"schemaVersion":"1.0","tickId":-5}',
    ):
        with pytest.raises(StateInvalidTickError):
            _make_source(
                HttpRawResponse(200, {"Content-Type": "application/json"}, bad_tick_payload)
            ).poll()

    with pytest.raises(StateResponseTooLargeError):
        _make_source(
            HttpRawResponse(
                200,
                {"Content-Type": "application/json", "Content-Length": "9999"},
                b'{"schemaVersion":"1.0","tickId":1}',
            ),
            max_bytes=128,
        ).poll()


def test_p1_loopback_state_source_real_http_etag_304_monotonicity_and_rpc_adapter(
    tmp_path: Path,
) -> None:
    _ = tmp_path
    state_box: dict[str, Any] = {
        "mode": "normal",
        "tick": 10,
        "etag": '"v10"',
        "hp": 100,
        "if_none_match_seen": [],
    }
    lock = threading.Lock()

    class _StateHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with lock:
                inm = self.headers.get("If-None-Match")
                if inm is not None:
                    state_box["if_none_match_seen"].append(inm)
                mode = state_box["mode"]
                cur_etag = state_box["etag"]
                tick = state_box["tick"]
                hp = state_box["hp"]

            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://example.com/evil")
                self.end_headers()
                return

            if mode == "oversized":
                body = json.dumps({"schemaVersion": "1.0", "tickId": tick, "pad": "x" * 2048}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if inm is not None and inm == cur_etag and mode == "normal":
                self.send_response(304)
                self.send_header("ETag", cur_etag)
                self.end_headers()
                return

            body = json.dumps({"schemaVersion": "1.0", "tickId": tick, "hp": hp}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("ETag", cur_etag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StateHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        src = LoopbackStateSource(
            f"http://127.0.0.1:{port}/state",
            source_id="arena",
            tick_pointer="/tickId",
            schema_version_pointer="/schemaVersion",
            expected_schema_version="1.0",
            max_response_bytes=512,
        )

        # 1. First poll -> 200 OK, tick 10
        r1 = src.poll()
        assert r1.status == "changed" and r1.modified is True
        assert r1.etag == '"v10"'
        assert r1.observation is not None
        assert r1.observation.tick == 10
        assert r1.observation.state["hp"] == 100

        # 2. Second poll sends If-None-Match: "v10" -> 304 Not Modified
        r2 = src.poll()
        assert r2.status == "not_modified" and r2.modified is False
        assert r2.etag == '"v10"'
        assert r2.observation is not None and r2.observation.tick == 10
        assert '"v10"' in state_box["if_none_match_seen"]

        # 3. Third poll with advancing tick=11 & new ETag -> 200 OK
        with lock:
            state_box["tick"] = 11
            state_box["etag"] = '"v11"'
            state_box["hp"] = 85
        r3 = src.poll()
        assert r3.status == "changed" and r3.modified is True
        assert r3.observation is not None and r3.observation.tick == 11
        assert src.last_tick == 11

        # 4. Non-monotonic tick regression (11 -> 9) rejected cleanly
        with lock:
            state_box["tick"] = 9
            state_box["etag"] = '"v9"'
        with pytest.raises(StateNonMonotonicTickError) as exc_mono:
            src.poll()
        assert exc_mono.value.previous_tick == 11
        assert exc_mono.value.actual_tick == 9

        # 5. Equal tick on 200 OK (new ETag but same tick 11) also rejected
        with lock:
            state_box["tick"] = 11
            state_box["etag"] = '"v11b"'
        with pytest.raises(StateNonMonotonicTickError):
            src.poll()

        # 6. Oversized payload rejected (> max_response_bytes=512)
        with lock:
            state_box["mode"] = "oversized"
            state_box["tick"] = 12
        with pytest.raises(StateResponseTooLargeError):
            src.poll()

        # 7. Redirect SSRF attempt rejected
        redir_src = LoopbackStateSource(f"http://127.0.0.1:{port}/redirect")
        with pytest.raises(StateHttpStatusError):
            redir_src.poll()

        # 8. HttpRpcAdapter optional StateSource integration (dry-run and live)
        with lock:
            state_box["mode"] = "normal"
            state_box["tick"] = 20
            state_box["etag"] = '"v20"'
        rpc = HttpRpcAdapter(
            HttpRpcConfig(
                endpoint_url=f"http://127.0.0.1:{port}/rpc",
                state_url=f"http://127.0.0.1:{port}/state",
                max_state_bytes=512,
            )
        )
        dry_state = rpc.poll_state()
        assert dry_state is not None and dry_state.observation is not None
        assert dry_state.observation.state["dry_run"] is True

        rpc._dry_run = False
        live_state = rpc.poll_state()
        assert live_state is not None and live_state.observation is not None
        assert live_state.observation.tick == 20
    finally:
        server.shutdown()
        server.server_close()
