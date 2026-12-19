"""CLI entrypoint for ``patchwork-use``.

Subcommands:
  check-api    Verify Gemini API keys & run a 1-frame gemini-4-live WebSocket smoke test
  dry-run      Run full offline 4-state FSM + synthetic frame + incident_bundle.v2.json simulation
  live-replay  Feed local frames (or synthetic frames) into real gemini-4-live with DryRunInputBackend
  stage-check  Inspect virtual display (VDD) stage topology & optional read-only live VDD status
  selftest     Quick offline invariant check across core, live, adapters, and VDD stage plan
  mcp          Start the JSON-RPC 2.0 stdio MCP server
  task         Manage durable SQLite WAL tasks (submit|status|resume|cancel|list)
  skill        Inspect, search, run, or export skills (list|search|run|export-maa)
  incident     Inspect v2 incident bundles and repair verdicts (inspect)
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, cast
import uuid

from .adapters.base import AdapterEvent
from .adapters.win32_desktop import Win32DesktopAdapter
from .agents.mcp_server import (
    PatchworkMcpServer,
    _DefaultCatalogSkillProvider,
    default_skills_catalog_dir,
)
from .core.arbitrator import PatchworkArbitrator
from .core.config import KeyTier, PatchworkConfig, StageMode, default_work_home
from .core.cost_guard import CostGuard
from .core.gateway import ActionGateway
from .core.input_guard import KillSwitchPoller
from .core.intent_factory import build_authorized_intent
from .core.policy import PolicyRuleConfig, SecurityPolicyEngine
from .core.stage_vdd import VddStageManager
from .live.frame_pipeline import ReplayFrameSource, SyntheticFrameSource, prepare_jpeg_frame
from .live.gemini_driver import GeminiLiveDriver
from .live.prompts import build_tool_declarations
from .runtime.cross_process_lease import CrossProcessLeaseStore
from .runtime.default_handlers import bind_default_task_handlers
from .runtime.task_engine import SideEffectKind, StepSpec, TaskEngine, TaskSpec, TaskStatus
from .skills.compiler import SkillCompiler
from .skills.schema import VerifiedSkill

_VALID_SIDE_EFFECTS: frozenset[str] = frozenset({"read_only", "local_write", "external_write"})
_VALID_TASK_STATUSES: frozenset[str] = frozenset(
    {
        "PENDING",
        "RUNNING",
        "WAITING",
        "VERIFYING",
        "RETRYING",
        "BLOCKED",
        "RECOVERING",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    }
)


def _default_runtime_dir() -> Path:
    return Path(tempfile.gettempdir()) / "patchwork_use"


def _resolve_db_path(args: argparse.Namespace) -> Path:
    raw = str(getattr(args, "db_sub", "") or getattr(args, "db", "") or "").strip()
    if raw:
        return Path(raw)
    return _default_runtime_dir() / "tasks.db"


def _resolve_catalog_dir(args: argparse.Namespace) -> Path | None:
    raw = str(getattr(args, "catalog_dir_sub", "") or getattr(args, "catalog_dir", "") or "").strip()
    if raw:
        return Path(raw)
    default_dir = default_skills_catalog_dir()
    return default_dir if default_dir.is_dir() else None


def _resolve_incident_dir(args: argparse.Namespace) -> Path:
    raw = str(getattr(args, "incident_dir_sub", "") or getattr(args, "incident_dir", "") or "").strip()
    if raw:
        return Path(raw)
    return _default_runtime_dir() / "incidents"


def _resolve_write_roots(args: argparse.Namespace) -> list[Path]:
    raw_entries: list[str] = []
    for attr in ("write_root", "write_root_sub"):
        vals = getattr(args, attr, None)
        if isinstance(vals, (list, tuple)):
            raw_entries.extend(str(v) for v in vals)
    return [Path(item.strip()) for item in raw_entries if item and item.strip()]


def _create_cli_gateway(
    db_path: Path,
    dry_run: bool = True,
    write_roots: Sequence[Path | str] | None = None,
) -> tuple[ActionGateway, CrossProcessLeaseStore | None]:
    """Build unified ActionGateway, PolicyRuleConfig write jail, and CrossProcessLeaseStore."""
    xlease_store: CrossProcessLeaseStore | None = None
    if str(db_path) != ":memory:":
        xlease_store = CrossProcessLeaseStore(db_path.parent / "leases.db")
        default_root = db_path.parent / "artifacts"
    else:
        default_root = default_work_home() / "artifacts"

    resolved_roots = [Path(str(r).strip()) for r in (write_roots or ()) if str(r).strip()]
    if not resolved_roots:
        resolved_roots = [default_root]

    policy_engine = SecurityPolicyEngine(PolicyRuleConfig(allowed_write_roots=resolved_roots))
    gateway = ActionGateway(
        dry_run=dry_run,
        policy_engine=policy_engine,
        cross_process_lease=xlease_store,
    )
    return gateway, xlease_store


def _start_kill_switch_poller(
    gateway: ActionGateway,
    xlease_store: CrossProcessLeaseStore | None,
) -> KillSwitchPoller:
    def _on_trigger(reason: str) -> None:
        gateway.lease_manager.force_human_takeover(reason)
        if xlease_store is not None:
            xlease_store.force_human_takeover(reason, resource_key="desktop_input")

    poller = KillSwitchPoller(on_trigger=_on_trigger)
    poller.start()
    return poller


def _load_cli_skills(
    catalog_dir: Path | None,
    *,
    include_builtin_adapter: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, VerifiedSkill]]:
    skills: list[dict[str, Any]] = []
    verified_map: dict[str, VerifiedSkill] = {}
    seen: set[str] = set()

    if catalog_dir is not None and catalog_dir.exists():
        skill_files = sorted(catalog_dir.rglob("*.skill.json"))
        for spath in skill_files:
            try:
                vskill = VerifiedSkill.from_json_file(spath)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not vskill.skill_id or vskill.skill_id in seen:
                continue
            seen.add(vskill.skill_id)
            verified_map[vskill.skill_id] = vskill
            item = vskill.to_dict()
            item["source"] = str(spath.name)
            skills.append(item)

        if not skill_files:
            for jpath in sorted(catalog_dir.rglob("*.json")):
                if jpath.name.endswith(".maa.json"):
                    continue
                try:
                    parsed = json.loads(jpath.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                entries = parsed if isinstance(parsed, list) else [parsed]
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    sid = str(entry.get("skill_id") or entry.get("id") or entry.get("name") or "").strip()
                    if not sid or sid in seen:
                        continue
                    seen.add(sid)
                    item = dict(entry)
                    item.setdefault("skill_id", sid)
                    item.setdefault("name", sid)
                    item.setdefault("source", str(jpath.name))
                    skills.append(item)

    if include_builtin_adapter:
        adapter = Win32DesktopAdapter(dry_run=True)
        for name in adapter.list_skills():
            if name not in seen:
                seen.add(name)
                skills.append(
                    {
                        "skill_id": name,
                        "name": name,
                        "adapter": adapter.name,
                        "source": "builtin_adapter",
                    }
                )
    return skills, verified_map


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


def cmd_mcp(args: argparse.Namespace) -> int:
    dry_run = not bool(args.allow_live_input)
    if bool(getattr(args, "v2", False)):
        from .agents.mcp_v2 import PatchworkMcpV2Server

        profile_raw = str(getattr(args, "profile", "fast") or "fast").strip().lower()
        profile: Any = profile_raw if profile_raw in ("fast", "default", "strict") else "fast"
        raw_packs = list(getattr(args, "pack", []) or [])
        with PatchworkMcpV2Server(
            packs=raw_packs,
            profile=profile,
            dry_run=dry_run,
        ) as server_v2:
            server_v2.serve_stdio()
        return 0

    db_path = Path(args.db) if args.db else _default_runtime_dir() / "tasks.db"
    inc_root = Path(args.incident_dir) if args.incident_dir else _default_runtime_dir() / "incidents"
    write_roots = _resolve_write_roots(args)
    gateway, xlease_store = _create_cli_gateway(
        db_path=db_path,
        dry_run=dry_run,
        write_roots=write_roots,
    )
    poller: KillSwitchPoller | None = None
    try:
        if not dry_run:
            poller = _start_kill_switch_poller(gateway, xlease_store)
        with TaskEngine(db_path) as engine:
            with PatchworkMcpServer(
                gateway=gateway,
                task_engine=engine,
                incident_root=inc_root,
                dry_run=dry_run,
                cross_process_lease=xlease_store,
            ) as server:
                server.serve_stdio()
    finally:
        if poller is not None:
            poller.stop()
        if xlease_store is not None:
            xlease_store.close()
    return 0


def cmd_task(args: argparse.Namespace) -> int:
    db_path = _resolve_db_path(args)
    action = str(args.task_cmd)
    allow_live = bool(getattr(args, "allow_live_input", False)) or bool(
        getattr(args, "allow_live_input_sub", False)
    )
    dry_run = not allow_live
    write_roots = _resolve_write_roots(args)

    xlease_store: CrossProcessLeaseStore | None = None
    poller: KillSwitchPoller | None = None
    try:
        with TaskEngine(db_path) as engine:
            if action in ("submit", "resume"):
                gateway, xlease_store = _create_cli_gateway(
                    db_path=db_path,
                    dry_run=dry_run,
                    write_roots=write_roots,
                )
                if not dry_run:
                    poller = _start_kill_switch_poller(gateway, xlease_store)
                adapter = Win32DesktopAdapter(dry_run=dry_run)
                catalog_dir = default_skills_catalog_dir()
                skill_provider: Any = None
                if catalog_dir.is_dir():
                    skill_provider = _DefaultCatalogSkillProvider(
                        catalog_dir=catalog_dir,
                        registry_dir=db_path.parent / "skills_registry",
                        adapter=adapter,
                        gateway=gateway,
                    )
                bind_default_task_handlers(
                    engine,
                    gateway,
                    adapter=adapter,
                    skill_provider=skill_provider,
                    dry_run=dry_run,
                    overwrite=False,
                )

            if action == "submit":
                task_id = str(args.task_id or f"task_{uuid.uuid4().hex[:10]}")
                goal = str(args.goal).strip()
                mission_id = str(args.mission_id or "default")
                steps: list[StepSpec] = []
                if args.steps_json:
                    try:
                        raw_steps = json.loads(args.steps_json)
                    except json.JSONDecodeError as exc:
                        print(json.dumps({"ok": False, "error": f"INVALID_STEPS_JSON:{exc.msg}"}, indent=2))
                        return 1
                    if not isinstance(raw_steps, list):
                        print(json.dumps({"ok": False, "error": "STEPS_JSON_MUST_BE_LIST"}, indent=2))
                        return 1
                    for idx, item in enumerate(raw_steps):
                        if not isinstance(item, dict) or not item.get("action"):
                            print(json.dumps({"ok": False, "error": f"INVALID_STEP_AT_{idx}"}, indent=2))
                            return 1
                        se = str(item.get("side_effect", "read_only"))
                        if se not in _VALID_SIDE_EFFECTS:
                            print(json.dumps({"ok": False, "error": f"INVALID_SIDE_EFFECT:{se}"}, indent=2))
                            return 1
                        steps.append(
                            StepSpec(
                                step_id=str(item.get("step_id") or f"step_{idx + 1}"),
                                action=str(item["action"]),
                                params=dict(item["params"]) if isinstance(item.get("params"), dict) else {},
                                operation_id=str(item.get("operation_id", "")),
                                side_effect=cast(SideEffectKind, se),
                                max_attempts=int(item.get("max_attempts", 2)),
                                reconcile_before_retry=bool(item.get("reconcile_before_retry", True)),
                            )
                        )
                metadata: dict[str, Any] = {}
                if args.metadata_json:
                    try:
                        raw_meta = json.loads(args.metadata_json)
                        if isinstance(raw_meta, dict):
                            metadata = raw_meta
                    except json.JSONDecodeError as exc:
                        print(json.dumps({"ok": False, "error": f"INVALID_METADATA_JSON:{exc.msg}"}, indent=2))
                        return 1

                snap = engine.submit(
                    TaskSpec(
                        task_id=task_id,
                        goal=goal,
                        steps=steps,
                        mission_id=mission_id,
                        metadata=metadata,
                    )
                )
                if bool(getattr(args, "run_now", False)):
                    snap = engine.resume(task_id)
                print(json.dumps({"ok": True, "db": str(db_path), "task": snap.to_dict()}, indent=2, ensure_ascii=False))
                return 0

            if action == "status":
                try:
                    snap = engine.status(str(args.task_id))
                except KeyError:
                    print(json.dumps({"ok": False, "error": f"TASK_NOT_FOUND:{args.task_id}"}, indent=2))
                    return 1
                print(json.dumps({"ok": True, "db": str(db_path), "task": snap.to_dict()}, indent=2, ensure_ascii=False))
                return 0

            if action == "resume":
                try:
                    snap = engine.resume(str(args.task_id), max_ticks=max(1, int(args.max_ticks)))
                except KeyError:
                    print(json.dumps({"ok": False, "error": f"TASK_NOT_FOUND:{args.task_id}"}, indent=2))
                    return 1
                print(json.dumps({"ok": True, "db": str(db_path), "task": snap.to_dict()}, indent=2, ensure_ascii=False))
                return 0

            if action == "cancel":
                try:
                    snap = engine.cancel(str(args.task_id), reason=str(args.reason or "CANCELLED_VIA_CLI"))
                except KeyError:
                    print(json.dumps({"ok": False, "error": f"TASK_NOT_FOUND:{args.task_id}"}, indent=2))
                    return 1
                print(json.dumps({"ok": True, "db": str(db_path), "task": snap.to_dict()}, indent=2, ensure_ascii=False))
                return 0

            if action == "list":
                status_filter: TaskStatus | None = None
                if args.status:
                    st = str(args.status).upper()
                    if st not in _VALID_TASK_STATUSES:
                        print(json.dumps({"ok": False, "error": f"INVALID_STATUS:{st}"}, indent=2))
                        return 1
                    status_filter = cast(TaskStatus, st)
                mission_filter = str(args.mission_id) if args.mission_id else None
                snaps = engine.list_tasks(status=status_filter, mission_id=mission_filter)
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "db": str(db_path),
                            "count": len(snaps),
                            "tasks": [s.to_dict() for s in snaps],
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
                return 0

        print(json.dumps({"ok": False, "error": f"UNKNOWN_TASK_ACTION:{action}"}, indent=2))
        return 1
    finally:
        if poller is not None:
            poller.stop()
        if xlease_store is not None:
            xlease_store.close()


def cmd_skill(args: argparse.Namespace) -> int:
    explicit_catalog = bool(str(getattr(args, "catalog_dir_sub", "") or getattr(args, "catalog_dir", "") or "").strip())
    catalog_dir = _resolve_catalog_dir(args)
    action = str(args.skill_cmd)
    skills, verified_map = _load_cli_skills(catalog_dir, include_builtin_adapter=not explicit_catalog)

    if action == "list":
        print(
            json.dumps(
                {
                    "ok": True,
                    "catalog_dir": str(catalog_dir) if catalog_dir is not None else "",
                    "count": len(skills),
                    "skills": skills,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if action == "search":
        query = str(getattr(args, "query", "") or getattr(args, "query_pos", "") or "").strip()
        needle = query.casefold()
        matched = (
            [s for s in skills if needle in json.dumps(s, ensure_ascii=False).casefold()]
            if needle
            else skills
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "query": query,
                    "count": len(matched),
                    "skills": matched,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if action == "run":
        skill_id = str(getattr(args, "skill_id", "") or getattr(args, "skill_pos", "") or "").strip()
        if not skill_id:
            print(json.dumps({"ok": False, "error": "MISSING_SKILL_ID"}, indent=2))
            return 1
        params: dict[str, Any] = {}
        if args.params_json:
            try:
                parsed = json.loads(args.params_json)
                if not isinstance(parsed, dict):
                    print(json.dumps({"ok": False, "error": "PARAMS_JSON_MUST_BE_OBJECT"}, indent=2))
                    return 1
                params = parsed
            except json.JSONDecodeError as exc:
                print(json.dumps({"ok": False, "error": f"INVALID_PARAMS_JSON:{exc.msg}"}, indent=2))
                return 1

        dry_run = not bool(args.allow_live_input)
        gateway = ActionGateway(dry_run=dry_run)
        adapter = Win32DesktopAdapter(dry_run=dry_run)
        intent = build_authorized_intent(
            action_id=f"cli_skill_{uuid.uuid4().hex[:8]}",
            source="cli",
            capability="skill.run",
            target=skill_id,
            arguments=params,
            dry_run=dry_run,
        )
        decision = gateway.dispatch(intent, lambda: adapter.run_skill(skill_id, params))
        out = {
            "ok": decision.ok,
            "skill_id": skill_id,
            "executed": decision.executed,
            "dry_run": decision.dry_run,
            "blocked_reason": decision.blocked_reason,
            "detail": dict(decision.detail),
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if decision.ok else 1

    if action == "export-maa":
        wanted = str(getattr(args, "skill_id", "") or getattr(args, "skill_pos", "") or "").strip()
        compiler = SkillCompiler()
        pipeline: dict[str, Any] = {}
        if wanted and wanted in verified_map:
            pipeline = compiler.export_to_maa_pipeline(verified_map[wanted])
        else:
            selected = [s for s in skills if not wanted or str(s.get("skill_id")) == wanted]
            for item in selected:
                sid = str(item.get("skill_id", "skill"))
                if sid in verified_map:
                    exported = compiler.export_to_maa_pipeline(verified_map[sid])
                    for node_name, node_body in exported.items():
                        pipeline[f"{sid}.{node_name}" if not wanted else node_name] = node_body
                else:
                    pipeline[sid] = {
                        "recognition": "DirectHit",
                        "action": "Custom",
                        "custom_action": sid,
                        "custom_action_param": dict(item.get("params", {})) if isinstance(item.get("params"), dict) else {},
                    }
        output_path = ""
        if args.output:
            out_file = Path(args.output)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(json.dumps(pipeline, indent=2, ensure_ascii=False), encoding="utf-8")
            output_path = str(out_file.resolve())
        print(
            json.dumps(
                {
                    "ok": True,
                    "skill_id": wanted,
                    "count": len(pipeline),
                    "output_path": output_path,
                    "pipeline": pipeline,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    print(json.dumps({"ok": False, "error": f"UNKNOWN_SKILL_ACTION:{action}"}, indent=2))
    return 1


def cmd_incident(args: argparse.Namespace) -> int:
    inc_dir = _resolve_incident_dir(args)
    action = str(args.incident_cmd)
    if action != "inspect":
        print(json.dumps({"ok": False, "error": f"UNKNOWN_INCIDENT_ACTION:{action}"}, indent=2))
        return 1

    call_args: dict[str, Any] = {"limit": max(1, int(args.limit))}
    if args.incident_id:
        call_args["incident_id"] = str(args.incident_id)

    with PatchworkMcpServer(incident_root=inc_dir, dry_run=True) as server:
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "incident.inspect", "arguments": call_args},
            }
        )
    assert resp is not None
    result = resp.get("result", {})
    payload = result.get("structuredContent", {"ok": False, "error": "INTERNAL_ERROR"})
    is_error = bool(result.get("isError", True))
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if not is_error else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="patchwork-use",
        description="Patchwork-Use Multi-Model Computer-Use Orchestration CLI",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    from .preflight import add_doctor

    add_doctor(sub)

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

    # --- v0.2.0 MCP Server subcommand ---
    p_mcp = sub.add_parser("mcp", help="Start the JSON-RPC 2.0 stdio MCP server")
    p_mcp.add_argument("--v2", action="store_true", help="Start MCP v2 8-tool server with Code Mode")
    p_mcp.add_argument(
        "--profile",
        choices=["fast", "default", "strict"],
        default="fast",
        help="Execution middleware profile for MCP v2 (default: fast)",
    )
    p_mcp.add_argument(
        "--pack",
        action="append",
        default=[],
        help="DomainPack path or module:factory to load in MCP v2 (repeatable)",
    )
    p_mcp.add_argument("--allow-live-input", action="store_true", help="Allow live input actions (default dry-run)")
    p_mcp.add_argument("--db", default="", help="Path to SQLite WAL TaskEngine DB")
    p_mcp.add_argument("--incident-dir", default="", help="Root directory for incident_bundle.v2.json files")
    p_mcp.add_argument(
        "--write-root",
        action="append",
        default=[],
        help="Allowed write root directory (repeatable; defaults to <db_dir>/artifacts)",
    )
    p_mcp.set_defaults(func=cmd_mcp)

    # --- v0.2.0 Task subcommands ---
    p_task = sub.add_parser("task", help="Manage durable SQLite WAL tasks")
    p_task.add_argument("--db", default="", help="Path to SQLite WAL TaskEngine DB")
    p_task.add_argument(
        "--allow-live-input",
        action="store_true",
        help="Allow live side-effect execution (default dry-run)",
    )
    p_task.add_argument(
        "--write-root",
        action="append",
        default=[],
        help="Allowed write root directory (repeatable; defaults to <db_dir>/artifacts)",
    )
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)

    p_task_submit = task_sub.add_parser("submit", help="Submit a new durable task")
    p_task_submit.add_argument("--db", dest="db_sub", default="", help="Path to SQLite WAL TaskEngine DB")
    p_task_submit.add_argument("--goal", required=True, help="Task goal description")
    p_task_submit.add_argument("--task-id", default="", help="Optional explicit task_id")
    p_task_submit.add_argument("--mission-id", default="default", help="Mission identifier")
    p_task_submit.add_argument("--steps-json", default="", help="Optional JSON array of step specs")
    p_task_submit.add_argument("--metadata-json", default="", help="Optional JSON object of metadata")
    p_task_submit.add_argument("--run-now", action="store_true", help="Execute submitted task immediately")
    p_task_submit.add_argument(
        "--allow-live-input",
        dest="allow_live_input_sub",
        action="store_true",
        help="Allow live side-effect execution (default dry-run)",
    )
    p_task_submit.add_argument(
        "--write-root",
        dest="write_root_sub",
        action="append",
        default=[],
        help="Allowed write root directory (repeatable; defaults to <db_dir>/artifacts)",
    )
    p_task_submit.set_defaults(func=cmd_task)

    p_task_status = task_sub.add_parser("status", help="Query a single task status")
    p_task_status.add_argument("--db", dest="db_sub", default="", help="Path to SQLite WAL TaskEngine DB")
    p_task_status.add_argument("--task-id", required=True, help="Task ID to query")
    p_task_status.set_defaults(func=cmd_task)

    p_task_resume = task_sub.add_parser("resume", help="Resume a persisted task")
    p_task_resume.add_argument("--db", dest="db_sub", default="", help="Path to SQLite WAL TaskEngine DB")
    p_task_resume.add_argument("--task-id", required=True, help="Task ID to resume")
    p_task_resume.add_argument("--max-ticks", type=int, default=100)
    p_task_resume.add_argument(
        "--allow-live-input",
        dest="allow_live_input_sub",
        action="store_true",
        help="Allow live side-effect execution (default dry-run)",
    )
    p_task_resume.add_argument(
        "--write-root",
        dest="write_root_sub",
        action="append",
        default=[],
        help="Allowed write root directory (repeatable; defaults to <db_dir>/artifacts)",
    )
    p_task_resume.set_defaults(func=cmd_task)

    p_task_cancel = task_sub.add_parser("cancel", help="Cancel a task")
    p_task_cancel.add_argument("--db", dest="db_sub", default="", help="Path to SQLite WAL TaskEngine DB")
    p_task_cancel.add_argument("--task-id", required=True, help="Task ID to cancel")
    p_task_cancel.add_argument("--reason", default="CANCELLED_VIA_CLI")
    p_task_cancel.set_defaults(func=cmd_task)

    p_task_list = task_sub.add_parser("list", help="List persisted tasks")
    p_task_list.add_argument("--db", dest="db_sub", default="", help="Path to SQLite WAL TaskEngine DB")
    p_task_list.add_argument("--status", default="", help="Optional TaskStatus filter")
    p_task_list.add_argument("--mission-id", default="", help="Optional mission_id filter")
    p_task_list.set_defaults(func=cmd_task)

    # --- v0.2.0 Skill subcommands ---
    p_skill = sub.add_parser("skill", help="List, search, run, or export skills")
    p_skill.add_argument("--catalog-dir", default="", help="Optional directory containing JSON skill definitions")
    skill_sub = p_skill.add_subparsers(dest="skill_cmd", required=True)

    p_skill_list = skill_sub.add_parser("list", help="List available skills")
    p_skill_list.add_argument("--catalog-dir", dest="catalog_dir_sub", default="")
    p_skill_list.set_defaults(func=cmd_skill)

    p_skill_search = skill_sub.add_parser("search", help="Search skills by query substring")
    p_skill_search.add_argument("--catalog-dir", dest="catalog_dir_sub", default="")
    p_skill_search.add_argument("--query", default="")
    p_skill_search.add_argument("query_pos", nargs="?", default="")
    p_skill_search.set_defaults(func=cmd_skill)

    p_skill_run = skill_sub.add_parser("run", help="Run a skill gated through ActionGateway")
    p_skill_run.add_argument("--catalog-dir", dest="catalog_dir_sub", default="")
    p_skill_run.add_argument("--skill-id", default="")
    p_skill_run.add_argument("skill_pos", nargs="?", default="")
    p_skill_run.add_argument("--params-json", default="")
    p_skill_run.add_argument("--allow-live-input", action="store_true")
    p_skill_run.set_defaults(func=cmd_skill)

    p_skill_export = skill_sub.add_parser("export-maa", help="Export skills as MAA pipeline JSON")
    p_skill_export.add_argument("--catalog-dir", dest="catalog_dir_sub", default="")
    p_skill_export.add_argument("--skill-id", default="")
    p_skill_export.add_argument("skill_pos", nargs="?", default="")
    p_skill_export.add_argument("--output", default="")
    p_skill_export.set_defaults(func=cmd_skill)

    # --- v0.2.0 Incident subcommands ---
    p_inc = sub.add_parser("incident", help="Inspect v2 incident bundles and verdicts")
    p_inc.add_argument("--incident-dir", default="", help="Root directory containing incident bundles")
    inc_sub = p_inc.add_subparsers(dest="incident_cmd", required=True)

    p_inc_inspect = inc_sub.add_parser("inspect", help="Inspect incident bundles under incident-dir")
    p_inc_inspect.add_argument("--incident-dir", dest="incident_dir_sub", default="")
    p_inc_inspect.add_argument("--incident-id", default="")
    p_inc_inspect.add_argument("--limit", type=int, default=20)
    p_inc_inspect.set_defaults(func=cmd_incident)

    ns = ap.parse_args(argv)
    return int(ns.func(ns))


if __name__ == "__main__":
    sys.exit(main())
