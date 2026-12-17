"""Demonstrates registering a custom ``SkillAdapter`` and ``TelemetryProvider`` for any vertical domain."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
from typing import Any

from PIL import Image

from patchwork_use import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterStatus,
    FramePacket,
    PatchworkArbitrator,
    PatchworkConfig,
    SkillAdapter,
    SomBox,
    TelemetryProvider,
    TelemetrySlice,
)


class InvoiceAppAdapter(SkillAdapter):
    """Example custom domain adapter with deterministic skills and Set-of-Mark UI boxes."""

    name = "invoice_app"

    def __init__(self) -> None:
        self._state: Any = "IDLE"
        self._active_task = ""
        self._history: list[str] = []

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        return {"ok": True, "adapter": self.name, "dry_run": dry_run}

    def list_skills(self) -> list[str]:
        return ["export_ledger", "approve_pending", "reconcile_batch"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        self._state = "RUNNING"
        self._active_task = skill_name
        self._history.append(skill_name)
        return {"ok": True, "skill": skill_name, "options": dict(options or {})}

    def stop_skill(self) -> dict[str, Any]:
        prev = self._active_task
        self._active_task = ""
        self._state = "STOPPED"
        return {"ok": True, "stopped": prev}

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        return {"ok": True, "mode": "batch_approve", "timeout_s": timeout_s, "exit_nodes": exit_nodes or []}

    def grab_frame_som(self) -> FramePacket:
        img = Image.new("RGB", (1280, 720), (245, 247, 250))
        return FramePacket(
            image=img,
            timestamp_ms=int(time.time() * 1000),
            source_label=self.name,
            width=1280,
            height=720,
            som_boxes=[SomBox("B1", "Approve Invoice", 900, 600, 1180, 660)],
        )

    def send_input(self, action: ActionSpec) -> ActionResult:
        return ActionResult(ok=True, kind=action.kind, detail=dict(action.params), dry_run=True)

    def poll_events(self) -> list[AdapterEvent]:
        return []

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._history[-1] if self._history else "",
            last_5_nodes=self._history[-5:],
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        return [f"invoice_app history={self._history}"][:lines]


class InvoiceAuditTelemetry(TelemetryProvider):
    """Example custom telemetry provider reporting backend audit rows."""

    name = "invoice_audit"

    def query_tail(self, *, window_lines: int = 25, window_s: float = 5.0) -> TelemetrySlice:
        return TelemetrySlice(
            source=self.name,
            window_s=window_s,
            lines=["[INFO] batch=2026-04 status=ready"][:window_lines],
            summary={"pending_invoices": 3},
        )

    def slice_incident(
        self,
        out_dir: Path,
        *,
        center_ts_us: int | None = None,
        window_s: float = 5.0,
    ) -> dict[str, Any]:
        del center_ts_us, window_s
        out_file = out_dir / "invoice_audit.json"
        payload = {"source": self.name, "pending_invoices": 3}
        out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return payload

    def check_action_hit(self, since_ms: int) -> dict[str, Any]:
        return {"hit": True, "since_ms": since_ms, "source": self.name}


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="patchwork_custom_demo_") as tmp_dir:
        work = Path(tmp_dir)
        cfg = PatchworkConfig(
            zone="invoice_portal",
            incident_root=work / "incidents",
            stop_sentinel_path=work / "STOP",
            dry_run_input=True,
        )
        adapter = InvoiceAppAdapter()
        telemetry = InvoiceAuditTelemetry()
        arb = PatchworkArbitrator(cfg=cfg, adapter=adapter, telemetry_providers=[telemetry])

        pkt = adapter.grab_frame_som()
        arb.update_frame(pkt.image, pkt.som_boxes)

        arb.switch_to_live("inspect_invoice_queue")
        click_res = arb.dispatch_live_tool("click_target", {"label": "Approve Invoice"})
        tail_res = arb.dispatch_live_tool("query_truth_snapshot", {"window_lines": 10})
        skill_res = arb.dispatch_live_tool("run_deterministic_skill", {"skill_name": "export_ledger"})

        print(
            json.dumps(
                {
                    "ok": bool(click_res["ok"] and tail_res["ok"] and skill_res["ok"]),
                    "click_resolved_via": click_res.get("resolved_via"),
                    "telemetry_providers": list(tail_res.get("providers", {}).keys()),
                    "mode_after_skill": arb.mode,
                    "active_task": adapter.get_status().active_task,
                },
                indent=2,
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
