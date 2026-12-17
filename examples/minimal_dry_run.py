"""Zero-key offline demo of the 4-state Arbitrator, SyntheticFrameSource, IncidentBundler, and CostGuard."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile

from patchwork_use import (
    AdapterEvent,
    CostBudgetConfig,
    CostGuard,
    IncidentBundler,
    PatchworkArbitrator,
    PatchworkConfig,
    RepairVerdict,
    SyntheticFrameSource,
    Win32DesktopAdapter,
)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="patchwork_minimal_demo_") as tmp_dir:
        work = Path(tmp_dir)
        cfg = PatchworkConfig(
            zone="demo_app",
            profile="minimal",
            incident_root=work / "incidents",
            stop_sentinel_path=work / "STOP",
            dry_run_input=True,
            budget=CostBudgetConfig(max_session_usd=1.0, max_daily_usd=5.0),
        )
        cost_guard = CostGuard(cfg=cfg.budget, daily_ledger_path=work / "spend.json")
        cost_guard.record_tokens(input_image=512, output_text=48)

        adapter = Win32DesktopAdapter(dry_run=True)
        adapter.attach(dry_run=True)

        bundler = IncidentBundler(
            incident_root=cfg.incident_root,
            session_id="demo_session",
            zone=cfg.zone,
            profile=cfg.profile,
        )
        arb = PatchworkArbitrator(cfg=cfg, adapter=adapter, cost_guard=cost_guard, bundler=bundler)

        src = SyntheticFrameSource(width=1280, height=720, max_frames=2)
        f0 = src.grab()
        f1 = src.grab()
        assert f0 is not None and f1 is not None

        # 1. Deterministic skill mode (MODE_MAA): live input tools are blocked
        arb.update_frame(f0.image, f0.som_boxes)
        arb.switch_to_skill("focus_window", "demo_start")
        blocked = arb.dispatch_live_tool("click_target", {"box_id": "B1"})

        # 2. Adapter reports an error -> MODE_REPAIR + incident_bundle.v2.json
        arb.update_frame(f1.image, f1.som_boxes)
        rep = arb.handle_adapter_event(
            AdapterEvent(
                timestamp_ms=f1.timestamp_ms,
                adapter=adapter.name,
                kind="on_error",
                task_name="focus_window",
                node_name="CheckModal",
                ocr_texts=["ERROR: SERVER TIMEOUT 500"],
            )
        )

        # 3. External repair verdict resumes into MODE_LIVE for grounded SoM click
        verdict = RepairVerdict(
            incident_id=rep["incident_id"],
            decision="REPAIRED_RETEST",
            note="Transient timeout resolved",
        )
        arb.apply_repair_verdict(verdict)
        click_res = arb.dispatch_live_tool("click_target", {"box_id": "B1"})

        # 4. Human kill-switch locks out all automation
        arb.trigger_human_kill_switch("DEMO_COMPLETE")

        summary = {
            "ok": bool(not blocked["ok"] and rep["ok"] and click_res["ok"] and arb.mode == "MODE_HUMAN"),
            "blocked_reason": blocked["reason"],
            "incident_id": rep["incident_id"],
            "resolved_via": click_res.get("resolved_via"),
            "final_mode": arb.mode,
            "transitions": len(arb.transitions),
            "cost": cost_guard.summary(),
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
