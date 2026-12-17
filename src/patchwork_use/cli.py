"""CLI entrypoint for ``patchwork-use``.

Subcommands:
  check-api    Verify Gemini API keys & run a 1-frame gemini-4-live WebSocket smoke test
  dry-run      Run full offline 4-state FSM + synthetic frame + incident_bundle.v2.json simulation
  live-replay  Feed local frames (or synthetic frames) into real gemini-4-live with DryRunInputBackend
  stage-check  Inspect virtual display (VDD) stage topology & optional read-only live VDD status
  selftest     Quick offline invariant check across core, live, adapters, and VDD stage plan
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from .adapters.base import AdapterEvent
from .adapters.win32_desktop import Win32DesktopAdapter
from .core.arbitrator import PatchworkArbitrator
from .core.config import KeyTier, PatchworkConfig, StageMode
from .core.cost_guard import CostGuard
from .core.stage_vdd import VddStageManager
from .live.frame_pipeline import ReplayFrameSource, SyntheticFrameSource, prepare_jpeg_frame
from .live.gemini_driver import GeminiLiveDriver
from .live.prompts import build_tool_declarations


def cmd_dry_run(args: argparse.Namespace) -> int:
    inc_root = (
        Path(args.incident_root)
        if args.incident_root
        else Path(tempfile.gettempdir()) / "patchwork_use_dry_run" / "incidents"
    )
    stop_path = inc_root.parent / "STOP"
    cfg = PatchworkConfig(
        zone=args.target,
        profile=args.profile,
        incident_root=inc_root,
        stop_sentinel_path=stop_path,
        dry_run_input=True,
    )
    adapter = Win32DesktopAdapter(dry_run=True)
    adapter.attach(dry_run=True)
    arb = PatchworkArbitrator(cfg=cfg, adapter=adapter)

    src = SyntheticFrameSource(max_frames=3)
    f1 = src.grab()
    assert f1 is not None
    arb.update_frame(f1.image, f1.som_boxes)

    skills = adapter.list_skills()
    first_skill = skills[0] if skills else "focus_window"
    r1 = arb.switch_to_skill(first_skill, "dry_run_start")
    denied = arb.dispatch_live_tool("click_target", {"box_id": "B1"})
    assert not denied["ok"], "click_target must be denied in MODE_MAA"

    f_err = src.grab()
    assert f_err is not None
    arb.update_frame(f_err.image, f_err.som_boxes)
    ev = AdapterEvent(
        timestamp_ms=f_err.timestamp_ms,
        adapter=adapter.name,
        kind="on_error",
        task_name=first_skill,
        node_name="WaitResponse",
        ocr_texts=["ERROR: SERVER TIMEOUT 500"],
    )
    rep = arb.handle_adapter_event(ev)

    live_sw = arb.switch_to_live("post_repair_explore")
    click_ok = arb.dispatch_live_tool("click_target", {"box_id": "B1"})
    af_ok = arb.dispatch_live_tool("invoke_autofight", {"timeout_s": 30})
    ks_ok = arb.trigger_human_kill_switch("DOUBLE_ESC")

    out = {
        "ok": bool(
            r1["ok"]
            and not denied["ok"]
            and rep["ok"]
            and live_sw["ok"]
            and click_ok["ok"]
            and af_ok["ok"]
            and ks_ok["ok"]
        ),
        "target": cfg.target,
        "adapter": adapter.name,
        "skill_mode_denied_live_tool": denied["reason"],
        "incident_id": rep["incident_id"],
        "bundle_path": rep["bundle_path"],
        "task_name_captured_before_stop": rep.get("task_name_captured", ""),
        "final_mode": arb.mode,
        "transitions": len(arb.transitions),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out["ok"] else 1


def cmd_check_api(args: argparse.Namespace) -> int:
    tiers: list[KeyTier] = ["free", "paid"] if args.tier == "both" else [args.tier]
    results: list[dict[str, Any]] = []
    all_ok = True
    for tier in tiers:
        cfg = PatchworkConfig(tier=tier, dry_run_input=True)
        adapter = Win32DesktopAdapter(dry_run=True)
        arb = PatchworkArbitrator(cfg=cfg, adapter=adapter)
        driver = GeminiLiveDriver(
            cfg=cfg,
            cost_guard=arb.cost_guard,
            tool_dispatcher=arb.dispatch_live_tool,
        )
        res = asyncio.run(driver.check_api_connectivity(tier=tier))
        results.append(res)
        if not (res.get("models_list_ok") and res.get("has_gemini_4_live") and res.get("ws_smoke_ok")):
            all_ok = False
    print(json.dumps({"ok": all_ok, "results": results}, indent=2, ensure_ascii=False))
    return 0 if all_ok else 1


def cmd_live_replay(args: argparse.Namespace) -> int:
    cfg = PatchworkConfig(zone=args.target, tier=args.tier, dry_run_input=True)
    adapter = Win32DesktopAdapter(dry_run=True)
    adapter.attach(dry_run=True)
    arb = PatchworkArbitrator(cfg=cfg, adapter=adapter)
    driver = GeminiLiveDriver(
        cfg=cfg,
        cost_guard=arb.cost_guard,
        tool_dispatcher=arb.dispatch_live_tool,
    )
    if args.active:
        arb.switch_to_live("live_replay_active")
    if args.frames_dir:
        source: Any = ReplayFrameSource(Path(args.frames_dir))
    else:
        source = SyntheticFrameSource(max_frames=args.max_frames)
    prompt = args.prompt or (
        "Inspect the application frame. If an error dialog is visible, call emit_incident_bundle; "
        "otherwise click the primary button using click_target."
        if args.active
        else "Monitor this frame. If you see an error dialog, call report_visual_anomaly with severity HIGH."
    )
    res = asyncio.run(
        driver.stream_frame_source(
            source,
            active_mode=bool(args.active),
            max_frames=args.max_frames,
            prompt_text=prompt,
            listen_tail_s=args.listen_tail_s,
            test_context_update=bool(args.test_context_update),
            on_frame=lambda f: arb.update_frame(f.image, f.som_boxes),
            mode_provider=lambda: arb.mode,
            available_skills_provider=arb.skill_router.list_skills,
        )
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def cmd_stage_check(args: argparse.Namespace) -> int:
    mode: StageMode = args.stage_mode
    vdd_root = Path(args.vdd_root) if args.vdd_root else None
    mgr = VddStageManager(vdd_root=vdd_root, stage_mode=mode) if vdd_root else VddStageManager(stage_mode=mode)
    out: dict[str, Any] = {
        "ok": True,
        "available": mgr.is_available(),
        "plan": mgr.plan_stage(mode),
        "config_and_state": mgr.read_config_and_state(),
    }
    if args.live_vdd:
        out["vdd_status"] = mgr.status()
        out["vdd_screens"] = mgr.screens()
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def cmd_selftest(_args: argparse.Namespace) -> int:
    cg = CostGuard()
    cg.record_tokens(input_image=258, output_text=32)
    summary = cg.summary()
    src = SyntheticFrameSource(max_frames=1)
    frame = src.grab()
    assert frame is not None
    jpg = prepare_jpeg_frame(frame.image, target_size=(1024, 576), som_boxes=frame.som_boxes)
    tools_maa = len(build_tool_declarations("MODE_MAA"))
    tools_live = len(build_tool_declarations("MODE_LIVE"))
    tools_rep = len(build_tool_declarations("MODE_REPAIR"))
    adapter = Win32DesktopAdapter(dry_run=True)
    attach_res = adapter.attach(dry_run=True)
    vdd_plan = VddStageManager().plan_stage()
    ok = (
        0 < summary["session_usd"] < 0.01
        and jpg[:2] == b"\xff\xd8"
        and tools_maa == 3
        and tools_live == 6
        and tools_rep == 0
        and bool(attach_res.get("ok"))
        and len(vdd_plan["steps"]) == 2
    )
    print(
        json.dumps(
            {
                "ok": ok,
                "cost_selftest": summary,
                "jpeg_bytes": len(jpg),
                "tool_counts": {"MODE_MAA": tools_maa, "MODE_LIVE": tools_live, "MODE_REPAIR": tools_rep},
                "adapter": adapter.name,
                "vdd_plan_steps": len(vdd_plan["steps"]),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="patchwork-use",
        description="Patchwork-Use Multi-Model Computer-Use Orchestration CLI",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_api = sub.add_parser("check-api", help="Verify Gemini API keys & 1-frame gemini-4-live WebSocket smoke")
    p_api.add_argument("--tier", choices=["free", "paid", "both"], default="free")
    p_api.set_defaults(func=cmd_check_api)

    p_dry = sub.add_parser("dry-run", help="Run full offline FSM + incident_bundle.v2.json simulation")
    p_dry.add_argument("--target", default="desktop_app")
    p_dry.add_argument("--profile", default="default")
    p_dry.add_argument("--incident-root", default="")
    p_dry.set_defaults(func=cmd_dry_run)

    p_rep = sub.add_parser("live-replay", help="Replay local/synthetic frames to real gemini-4-live (dry-run input)")
    p_rep.add_argument("--target", default="desktop_app")
    p_rep.add_argument("--tier", choices=["free", "paid"], default="free")
    p_rep.add_argument("--frames-dir", default="")
    p_rep.add_argument("--max-frames", type=int, default=2)
    p_rep.add_argument("--active", action="store_true")
    p_rep.add_argument("--prompt", default="")
    p_rep.add_argument("--listen-tail-s", type=float, default=6.0)
    p_rep.add_argument("--test-context-update", action="store_true")
    p_rep.set_defaults(func=cmd_live_replay)

    p_stage = sub.add_parser("stage-check", help="Inspect virtual display (VDD) stage topology & status (read-only)")
    p_stage.add_argument(
        "--stage-mode",
        choices=["single_vdd_windowed_16x9", "single_vdd_1080p_exclusive", "multi_vdd_headless"],
        default="single_vdd_windowed_16x9",
    )
    p_stage.add_argument("--vdd-root", default="")
    p_stage.add_argument("--live-vdd", action="store_true", help="Also run read-only vdd status & verify")
    p_stage.set_defaults(func=cmd_stage_check)

    p_st = sub.add_parser("selftest", help="Quick offline invariant check")
    p_st.set_defaults(func=cmd_selftest)

    ns = ap.parse_args(argv)
    return int(ns.func(ns))


if __name__ == "__main__":
    sys.exit(main())
