"""Standalone E2E demo: real MCP subprocess kill mid-flight + WAL crash-resume reconciliation.

Proves zero duplicate external writes when MCP Subprocess #1 is killed while an
``external_write`` step (``write_artifact``) is ``RUNNING`` in SQLite WAL after
already committing its artifact to disk, and MCP Subprocess #2 resumes the same DB.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from patchwork_use.runtime.task_engine import TaskEngine  # noqa: E402


def _spawn_mcp(db_path: Path, inc_dir: Path) -> subprocess.Popen[str]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{existing_py}" if existing_py else str(_SRC_DIR)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return subprocess.Popen(
        [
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
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(_REPO_ROOT),
    )


def _rpc(proc: subprocess.Popen[str], msg: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None
    assert proc.stdout is not None
    proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        raise RuntimeError(f"MCP subprocess exited unexpectedly: stderr={stderr!r}")
    return json.loads(line)


def _close_gracefully(proc: subprocess.Popen[str]) -> int:
    if proc.stdin is not None and not proc.stdin.closed:
        proc.stdin.close()
    return proc.wait(timeout=10)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pw_mcp_crash_resume_") as tmp_dir:
        root = Path(tmp_dir)
        db_path = root / "tasks.db"
        inc_dir = root / "incidents"
        artifact_path = root / "committed_report.json"

        task_id = "e2e_crash_resume_001"
        artifact_payload = {
            "task_id": task_id,
            "status": "committed",
            "version": "0.1.3",
        }
        artifact_text = json.dumps(artifact_payload, indent=2, ensure_ascii=False)
        expected_sha256 = hashlib.sha256(artifact_text.encode("utf-8")).hexdigest()

        # 1. Launch MCP Subprocess #1 and submit the 3-step durable task
        proc1 = _spawn_mcp(db_path, inc_dir)
        try:
            init1 = _rpc(
                proc1,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                },
            )
            assert "result" in init1

            submit_resp = _rpc(
                proc1,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "task_submit",
                        "arguments": {
                            "task_id": task_id,
                            "goal": "Observe, commit artifact, and verify outcome across crash",
                            "steps": [
                                {
                                    "step_id": "s1_observe",
                                    "action": "computer_observe",
                                    "side_effect": "read_only",
                                },
                                {
                                    "step_id": "s2_write",
                                    "action": "write_artifact",
                                    "side_effect": "external_write",
                                    "params": {
                                        "path": str(artifact_path),
                                        "content": artifact_text,
                                        "expected_sha256": expected_sha256,
                                        "min_bytes": 10,
                                    },
                                },
                                {
                                    "step_id": "s3_verify",
                                    "action": "verify_outcome",
                                    "side_effect": "read_only",
                                    "params": {
                                        "conditions": [
                                            {"kind": "file_exists", "params": {"path": str(artifact_path)}},
                                            {
                                                "kind": "file_nonempty",
                                                "params": {"path": str(artifact_path), "min_bytes": 10},
                                            },
                                            {
                                                "kind": "json_valid",
                                                "params": {
                                                    "path": str(artifact_path),
                                                    "required_keys": ["task_id", "status", "version"],
                                                },
                                            },
                                        ]
                                    },
                                },
                            ],
                            "run_now": False,
                        },
                    },
                },
            )
            assert submit_resp["result"]["isError"] is False

            # Advance step 1 (computer_observe) to SUCCEEDED
            step1_resp = _rpc(
                proc1,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "task_resume",
                        "arguments": {"task_id": task_id, "max_ticks": 1},
                    },
                },
            )
            assert step1_resp["result"]["isError"] is False
            step1_snap = step1_resp["result"]["structuredContent"]["task"]
            assert step1_snap["steps"][0]["status"] == "SUCCEEDED"

            # 2. Simulate mid-flight crash during step 2:
            #    artifact is already written to disk while step 2 remains RUNNING in SQLite WAL
            artifact_path.write_bytes(artifact_text.encode("utf-8"))
            mtime_before_crash = artifact_path.stat().st_mtime_ns
            with TaskEngine(db_path) as crash_eng:
                crash_eng.simulate_mid_step_crash(task_id, "s2_write", crash_status="RUNNING")

            # Hard-kill MCP Subprocess #1
            proc1.kill()
            proc1.wait(timeout=5)
        finally:
            if proc1.poll() is None:
                proc1.kill()
                proc1.wait(timeout=5)

        # 3. Launch MCP Subprocess #2 on the SAME tasks.db and call task_resume
        proc2 = _spawn_mcp(db_path, inc_dir)
        try:
            init2 = _rpc(
                proc2,
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                },
            )
            assert "result" in init2

            resume_resp = _rpc(
                proc2,
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "task_resume",
                        "arguments": {"task_id": task_id, "max_ticks": 20},
                    },
                },
            )
            assert resume_resp["result"]["isError"] is False
            final_task = resume_resp["result"]["structuredContent"]["task"]
            rc2 = _close_gracefully(proc2)
        finally:
            if proc2.poll() is None:
                proc2.kill()
                proc2.wait(timeout=5)

        mtime_after_resume = artifact_path.stat().st_mtime_ns
        step2 = final_task["steps"][1]
        step3 = final_task["steps"][2]
        duplicate_writes = 0 if (mtime_after_resume == mtime_before_crash and step2["attempts"] == 1) else 1
        step3_checks = step3.get("result", {}).get("checks", [])

        ok = (
            final_task["status"] == "SUCCEEDED"
            and step2["status"] == "SUCCEEDED"
            and step2["reconcile_outcome"] == "ALREADY_DONE"
            and duplicate_writes == 0
            and step3["status"] == "SUCCEEDED"
            and len(step3_checks) == 3
            and all(bool(c.get("ok")) for c in step3_checks)
            and rc2 == 0
        )

        report = {
            "ok": ok,
            "task_id": task_id,
            "final_status": final_task["status"],
            "step2_status": step2["status"],
            "step2_reconcile_outcome": step2["reconcile_outcome"],
            "step2_attempts": step2["attempts"],
            "duplicate_writes": duplicate_writes,
            "step3_status": step3["status"],
            "step3_checks_passed": sum(1 for c in step3_checks if c.get("ok")),
            "subprocess2_returncode": rc2,
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
