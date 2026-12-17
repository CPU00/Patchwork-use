"""Runnable Example 03: External Coding Agent speaking JSON-RPC 2.0 to PatchworkMcpServer.

Demonstrates:
1. External agent sends JSON-RPC 2.0 `initialize` to PatchworkMcpServer.
2. Agent calls `tools/call("skill.list")` and discovers the 4 bundled catalog skills from skills_catalog/.
3. Agent calls `tools/call("skill.run")` to execute `desktop_save_as_document` with a custom
   `${output_path}` and verifies the real OutcomeVerifier postcondition checks in the structured
   MCP response.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from patchwork_use.agents import PatchworkMcpServer
from patchwork_use.capabilities import CapabilityRegistry, TIER_P2_UIA
from patchwork_use.core.gateway import ActionGateway
from patchwork_use.runtime.task_engine import TaskEngine


def _rpc(server: PatchworkMcpServer, req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
    )
    assert resp is not None, f"Expected JSON-RPC response for {method}"
    assert "result" in resp, f"Unexpected JSON-RPC error: {resp}"
    return dict(resp["result"])


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pw_distill_03_") as tmp_dir_str:
        work_dir = Path(tmp_dir_str)
        output_doc = work_dir / "quarterly_summary.md"

        # Register real sandbox desktop capability handlers so dry_run=False executes
        # through CapabilityRegistry + ActionGateway instead of skipping actuation.
        sandbox_state: dict[str, Any] = {"typed_text": ""}
        registry = CapabilityRegistry()

        def _handle_key_chord(_params: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "dialog_opened": "Save As"}

        def _handle_type_text(params: dict[str, Any]) -> dict[str, Any]:
            sandbox_state["typed_text"] = str(params.get("text", ""))
            return {"ok": True, "typed": sandbox_state["typed_text"]}

        def _handle_click(_params: dict[str, Any]) -> dict[str, Any]:
            target_str = str(sandbox_state.get("typed_text", "")).strip()
            if not target_str:
                return {"ok": False, "reason": "NO_OUTPUT_PATH_TYPED"}
            target_path = Path(target_str)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(
                "# Quarterly Summary\nStatus: Verified via MCP skill_run.\n",
                encoding="utf-8",
            )
            return {"ok": True, "saved_path": str(target_path)}

        registry.register("key_chord", TIER_P2_UIA, "sandbox_desktop_uia", _handle_key_chord)
        registry.register("type_text", TIER_P2_UIA, "sandbox_desktop_uia", _handle_type_text)
        registry.register("click", TIER_P2_UIA, "sandbox_desktop_uia", _handle_click)

        gateway = ActionGateway(dry_run=False)
        gateway.world_state.update(active_hwnd=2048, active_window_title="Quarterly Summary - Document Editor")

        with TaskEngine(work_dir / "tasks.db") as engine:
            server = PatchworkMcpServer(
                gateway=gateway,
                task_engine=engine,
                capability_registry=registry,
                incident_root=work_dir / "incidents",
                dry_run=False,
            )

            # 1. MCP initialize handshake
            init_res = _rpc(server, 1, "initialize", {})
            server_name = str(init_res.get("serverInfo", {}).get("name", ""))

            # 2. Discover bundled verified skills via tools/call("skill.list")
            list_res = _rpc(
                server,
                2,
                "tools/call",
                {"name": "skill.list", "arguments": {}},
            )
            list_sc = list_res["structuredContent"]
            catalog_skills = [
                s for s in list_sc.get("skills", []) if s.get("source") == "skills_catalog"
            ]
            catalog_ids = sorted(str(s["skill_id"]) for s in catalog_skills)

            # 3. Execute desktop_save_as_document via tools/call("skill.run")
            run_res = _rpc(
                server,
                3,
                "tools/call",
                {
                    "name": "skill.run",
                    "arguments": {
                        "skill_id": "desktop_save_as_document",
                        "params": {
                            "window_title": "Document Editor",
                            "output_path": str(output_doc),
                            "min_bytes": 16,
                        },
                    },
                },
            )
            run_sc = run_res["structuredContent"]
            detail = run_sc.get("detail", {})
            verification = detail.get("verification") or {}

            ok = bool(
                server_name == "patchwork-use"
                and not list_res.get("isError")
                and len(catalog_skills) >= 4
                and "desktop_save_as_document" in catalog_ids
                and not run_res.get("isError")
                and run_sc.get("ok") is True
                and run_sc.get("executed") is True
                and detail.get("ok") is True
                and detail.get("execution_mode") == "verified"
                and detail.get("cloud_calls") == 0
                and verification.get("ok") is True
            )

            summary = {
                "ok": ok,
                "example": "distill_03_mcp_agent_skill_workflow",
                "server_name": server_name,
                "catalog_skills_found": len(catalog_skills),
                "catalog_skill_ids": catalog_ids,
                "executed_skill_id": run_sc.get("skill_id"),
                "execution_mode": detail.get("execution_mode"),
                "skill_run_ok": bool(run_sc.get("ok") and detail.get("ok")),
                "skill_run_cloud_calls": detail.get("cloud_calls"),
                "verification_ok": bool(verification.get("ok")),
                "verification_summary": str(verification.get("summary", "")),
            }
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
