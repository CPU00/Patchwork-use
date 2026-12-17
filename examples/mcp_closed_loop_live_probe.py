"""Real OS subprocess stdio MCP closed-loop live probe for ``patchwork-use``.

Spawns ``python -B -X utf8 -m patchwork_use.cli mcp`` over real OS stdin/stdout
pipes and verifies a 9-step end-to-end closed loop covering MCP handshake,
tool-name compliance, security policy enforcement, perception-fusion conflict
blocking, durable SQLite WAL tasks, bundled catalog skill execution, and
incident verdict persistence.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from patchwork_use.core.policy import (
    ERR_PERCEPTION_FUSION_CONFLICT,
    ERR_POLICY_TAINT_ESCALATION,
)
from patchwork_use.core.repair_bridge import IncidentBundler

_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _send_rpc(
    proc: subprocess.Popen[str],
    payload: dict[str, Any],
    *,
    expect_response: bool = True,
) -> dict[str, Any] | None:
    assert proc.stdin is not None
    assert proc.stdout is not None
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    if not expect_response:
        return None
    line = proc.stdout.readline()
    if not line:
        stderr_text = proc.stderr.read() if proc.stderr is not None else ""
        raise RuntimeError(f"MCP subprocess closed stdout prematurely. stderr={stderr_text!r}")
    return json.loads(line)


def _call_tool(
    proc: subprocess.Popen[str],
    req_id: int,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    resp = _send_rpc(
        proc,
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        expect_response=True,
    )
    assert resp is not None
    if "error" in resp:
        raise AssertionError(f"Unexpected JSON-RPC error for {name}: {resp['error']}")
    return resp["result"]


def run_probe() -> dict[str, Any]:
    """Execute the full 9-step real-subprocess MCP closed-loop probe."""
    with tempfile.TemporaryDirectory(prefix="pw_mcp_probe_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_path = tmp_path / "tasks.db"
        inc_dir = tmp_path / "incidents"

        # Seed a real incident_bundle.v2.json for step 9
        bundler = IncidentBundler(incident_root=inc_dir, session_id="probe_sess", zone="desktop_app")
        _, bundle = bundler.emit_bundle(
            trigger_source="mcp_live_probe",
            mode_before_incident="MODE_LIVE",
            symptom="Dialog confirmation stalled",
            expected="Dialog closes and saves document",
        )
        incident_id = str(bundle["incident_id"])

        env = dict(os.environ)
        existing_py = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{_SRC_DIR}{os.pathsep}{existing_py}" if existing_py else str(_SRC_DIR)
        )
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUTF8"] = "1"

        cmd = [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "patchwork_use.cli",
            "mcp",
            "--db",
            str(db_path),
            "--incident-dir",
            str(inc_dir),
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(_REPO_ROOT),
        )

        try:
            # Step 1: initialize + notifications/initialized
            init_resp = _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "mcp-closed-loop-probe", "version": "1.0.0"},
                    },
                },
            )
            assert init_resp is not None
            init_res = init_resp["result"]
            assert init_res["protocolVersion"] == "2025-03-26", init_res
            assert init_res["serverInfo"]["name"] == "patchwork-use"
            _send_rpc(
                proc,
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                expect_response=False,
            )

            # Step 2: tools/list (all 11 canonical tools match ^[a-zA-Z0-9_-]{1,64}$)
            list_resp = _send_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert list_resp is not None
            tools = list_resp["result"]["tools"]
            tool_names = [str(t["name"]) for t in tools]
            assert len(tool_names) == 11, f"Expected 11 tools, got {len(tool_names)}: {tool_names}"
            assert all(_TOOL_NAME_RE.fullmatch(name) is not None for name in tool_names), tool_names

            # Step 3: policy_inspect
            pol_res = _call_tool(proc, 3, "policy_inspect", {})
            assert pol_res["isError"] is False
            pol_sc = pol_res["structuredContent"]
            assert pol_sc["ok"] is True
            active_rules = pol_sc["policy"]["active_rules"]
            assert "taint_isolation" in active_rules
            assert "perception_fusion_conflict_guard" in active_rules

            # Step 4: computer_observe & skill_list
            obs_res = _call_tool(proc, 4, "computer_observe", {})
            assert obs_res["isError"] is False
            assert obs_res["structuredContent"]["ok"] is True

            slist_res = _call_tool(proc, 5, "skill_list", {})
            assert slist_res["isError"] is False
            slist_sc = slist_res["structuredContent"]
            assert slist_sc["ok"] is True
            skill_ids = {str(item.get("skill_id", "")) for item in slist_sc["skills"]}
            assert "desktop_save_as_document" in skill_ids, skill_ids

            # Step 5: Security block over real MCP pipe (taint escalation)
            taint_res = _call_tool(
                proc,
                6,
                "computer_execute",
                {
                    "action": "click",
                    "params": {"x_norm": 500, "y_norm": 500},
                    "trust_level": "untrusted_web",
                    "side_effect": "external_write",
                },
            )
            assert taint_res["isError"] is True
            taint_sc = taint_res["structuredContent"]
            assert taint_sc["ok"] is False
            assert taint_sc["blocked_reason"] == ERR_POLICY_TAINT_ESCALATION

            # Step 6: Perception-Fusion conflict block over real MCP pipe
            conflict_res = _call_tool(
                proc,
                7,
                "computer_execute",
                {
                    "action": "click",
                    "params": {"x_norm": 150, "y_norm": 125},
                    "structured_box_norm": [100, 100, 200, 150],
                    "visual_box_norm": [800, 700, 900, 760],
                },
            )
            assert conflict_res["isError"] is True
            conflict_sc = conflict_res["structuredContent"]
            assert conflict_sc["ok"] is False
            assert conflict_sc["blocked_reason"] == ERR_PERCEPTION_FUSION_CONFLICT

            # Step 7: task_submit + task_status (durable SQLite WAL)
            sub_res = _call_tool(
                proc,
                8,
                "task_submit",
                {
                    "task_id": "probe_task_001",
                    "goal": "Verify durable SQLite WAL task over live MCP stdio pipe",
                    "steps": [{"step_id": "s1", "action": "observe_state"}],
                },
            )
            assert sub_res["isError"] is False
            assert sub_res["structuredContent"]["task"]["status"] == "PENDING"

            st_res = _call_tool(proc, 9, "task_status", {"task_id": "probe_task_001"})
            assert st_res["isError"] is False
            assert st_res["structuredContent"]["task"]["task_id"] == "probe_task_001"
            assert db_path.is_file()

            # Step 8: skill_run("desktop_save_as_document") dry-run gated execution
            srun_res = _call_tool(
                proc,
                10,
                "skill_run",
                {"skill_id": "desktop_save_as_document", "params": {"filename": "probe.txt"}},
            )
            assert srun_res["isError"] is False
            srun_sc = srun_res["structuredContent"]
            assert srun_sc["ok"] is True
            assert srun_sc["dry_run"] is True
            assert srun_sc["executed"] is False

            # Step 9: incident_inspect (read bundle + write validated RepairVerdict)
            inc_res = _call_tool(
                proc,
                11,
                "incident_inspect",
                {
                    "incident_id": incident_id,
                    "verdict": {
                        "decision": "REPAIRED_RETEST",
                        "note": "Validated repair over live MCP stdio pipe",
                        "patch_files": ["src/patchwork_use/agents/mcp_server.py"],
                    },
                },
            )
            assert inc_res["isError"] is False
            inc_sc = inc_res["structuredContent"]
            assert inc_sc["ok"] is True
            assert inc_sc["verdict"]["decision"] == "REPAIRED_RETEST"

            # Cleanly terminate subprocess
            assert proc.stdin is not None
            proc.stdin.close()
            returncode = proc.wait(timeout=10)
            stderr_output = proc.stderr.read() if proc.stderr is not None else ""
            assert returncode == 0, f"MCP server exited with {returncode}: {stderr_output}"

            return {
                "ok": True,
                "protocol_version": init_res["protocolVersion"],
                "server_info": init_res["serverInfo"],
                "tool_count": len(tool_names),
                "tools": tool_names,
                "active_rules_count": len(active_rules),
                "catalog_skills_count": slist_sc["count"],
                "taint_block_reason": taint_sc["blocked_reason"],
                "perception_conflict_reason": conflict_sc["blocked_reason"],
                "task_id": st_res["structuredContent"]["task"]["task_id"],
                "skill_run_dry_run": srun_sc["dry_run"],
                "incident_id": incident_id,
                "verdict_decision": inc_sc["verdict"]["decision"],
                "subprocess_returncode": returncode,
            }
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def main() -> int:
    report = run_probe()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
