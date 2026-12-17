"""Tests for v0.1.3 runtime closed-loop handlers, cross-process lease, and PatchworkRuntime facade."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from patchwork_use import (
    ActionGateway,
    ActionIntent,
    CrossProcessLease,
    CrossProcessLeaseStore,
    ERR_POLICY_APPROVAL_REQUIRED,
    ERR_POLICY_SENSITIVE_PATH,
    ERR_POLICY_TAINT_ESCALATION,
    PatchworkMcpServer,
    PatchworkRuntime,
    PolicyRuleConfig,
    SecurityPolicyEngine,
    __version__,
    bind_default_task_handlers,
)
from patchwork_use.cli import main as cli_main
from patchwork_use.runtime.task_engine import StepSpec, TaskEngine, TaskSpec

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"


def _call_tool(server: PatchworkMcpServer, req_id: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert resp is not None
    assert "result" in resp, f"Unexpected JSON-RPC error: {resp}"
    return resp["result"]


def test_version_and_exports() -> None:
    assert tuple(int(part) for part in __version__.split(".")[:3]) >= (0, 1, 3)
    assert CrossProcessLease is not None
    assert CrossProcessLeaseStore is not None
    assert PatchworkRuntime is not None
    assert bind_default_task_handlers is not None


def test_mcp_out_of_the_box_task_submit_run_now(tmp_path: Path) -> None:
    """MCP server enforces dry-run isolation and executes/reconciles live writes within allowed_write_roots."""
    dry_artifact = tmp_path / "mcp_dry_out.json"
    artifact = tmp_path / "mcp_out.json"
    content = json.dumps({"ok": True, "source": "mcp_oob"})

    # (a) Under dry_run=True, write_artifact with allow_in_dry_run=True MUST NOT write to disk
    with TaskEngine(tmp_path / "mcp_dry_oob.db") as dry_engine:
        with PatchworkMcpServer(
            task_engine=dry_engine,
            incident_root=tmp_path / "incidents_dry",
            dry_run=True,
        ) as dry_server:
            dry_res = _call_tool(
                dry_server,
                1,
                "task_submit",
                {
                    "task_id": "oob_dry_task_1",
                    "goal": "Dry-run write_artifact remains simulated",
                    "steps": [
                        {"step_id": "s1", "action": "computer_observe"},
                        {
                            "step_id": "s2",
                            "action": "write_artifact",
                            "side_effect": "local_write",
                            "params": {
                                "path": str(dry_artifact),
                                "content": content,
                                "allow_in_dry_run": True,
                            },
                        },
                        {"step_id": "s3", "action": "noop", "params": {"tag": "done"}},
                    ],
                    "run_now": True,
                },
            )
            assert dry_res["isError"] is False
            dry_task = dry_res["structuredContent"]["task"]
            assert dry_task["status"] == "SUCCEEDED"
            assert dry_task["steps"][1]["result"]["written"] is False
            assert dry_task["steps"][1]["result"]["dry_run"] is True
            assert not dry_artifact.exists()

    # (b) In live mode with allowed_write_roots=[tmp_path], write_artifact writes, reconciles, and verifies
    policy = SecurityPolicyEngine(PolicyRuleConfig(allowed_write_roots=[tmp_path]))
    live_gateway = ActionGateway(dry_run=False, policy_engine=policy)
    with TaskEngine(tmp_path / "mcp_oob.db") as engine:
        with PatchworkMcpServer(
            gateway=live_gateway,
            task_engine=engine,
            incident_root=tmp_path / "incidents",
            dry_run=False,
        ) as server:
            res = _call_tool(
                server,
                2,
                "task_submit",
                {
                    "task_id": "oob_task_1",
                    "goal": "Observe, write sandbox artifact, and verify",
                    "steps": [
                        {"step_id": "s1", "action": "computer_observe"},
                        {
                            "step_id": "s2",
                            "action": "write_artifact",
                            "side_effect": "local_write",
                            "params": {
                                "path": str(artifact),
                                "content": content,
                            },
                        },
                        {
                            "step_id": "s3",
                            "action": "verify_outcome",
                            "params": {
                                "conditions": [
                                    {"kind": "file_exists", "params": {"path": str(artifact)}},
                                    {"kind": "file_nonempty", "params": {"path": str(artifact), "min_bytes": 5}},
                                    {
                                        "kind": "json_valid",
                                        "params": {"path": str(artifact), "required_keys": ["ok", "source"]},
                                    },
                                ]
                            },
                        },
                        {"step_id": "s4", "action": "noop", "params": {"tag": "done"}},
                    ],
                    "run_now": True,
                },
            )
            assert res["isError"] is False
            task = res["structuredContent"]["task"]
            assert task["status"] == "SUCCEEDED"
            assert all(s["status"] == "SUCCEEDED" for s in task["steps"])
            assert task["steps"][1]["result"]["written"] is True
            assert artifact.is_file()

            engine.simulate_mid_step_crash("oob_task_1", "s2", crash_status="RUNNING")
            reconciled = _call_tool(server, 3, "task_resume", {"task_id": "oob_task_1"})
            assert reconciled["isError"] is False
            rec_task = reconciled["structuredContent"]["task"]
            assert rec_task["status"] == "SUCCEEDED"
            assert rec_task["steps"][1]["reconcile_outcome"] == "ALREADY_DONE"


def test_default_handlers_do_not_clobber_custom_handlers(tmp_path: Path) -> None:
    called: list[str] = []
    with TaskEngine(tmp_path / "custom.db") as engine:
        engine.register_handler("noop", lambda step, _ctx: {"custom": called.append(step.step_id) or True})
        gw = ActionGateway(dry_run=True)
        registered = bind_default_task_handlers(engine, gw, dry_run=True, overwrite=False)
        assert "noop" not in registered
        assert "computer_observe" in registered

        engine.submit(TaskSpec(task_id="t_custom", goal="Custom noop", steps=[StepSpec("s1", "noop")]))
        snap = engine.resume("t_custom")
        assert snap.status == "SUCCEEDED"
        assert called == ["s1"]
        assert snap.steps[0].result.get("custom") is True


def test_cli_task_submit_run_now_and_resume(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "cli_closed_loop.db"
    dry_artifact = tmp_path / "artifacts" / "cli_dry_artifact.json"
    artifact = tmp_path / "cli_artifact.json"
    payload = json.dumps({"cli": True})

    # 1a. Default dry-run submit --run-now ignores allow_in_dry_run and writes nothing to disk
    rc_dry = cli_main(
        [
            "task",
            "submit",
            "--db",
            str(db_file),
            "--task-id",
            "cli_dry_1",
            "--goal",
            "Dry-run via CLI writes nothing",
            "--steps-json",
            json.dumps(
                [
                    {"step_id": "s1", "action": "computer_observe"},
                    {
                        "step_id": "s2",
                        "action": "write_artifact",
                        "side_effect": "local_write",
                        "params": {
                            "path": str(dry_artifact),
                            "content": payload,
                            "allow_in_dry_run": True,
                        },
                    },
                ]
            ),
            "--run-now",
        ]
    )
    assert rc_dry == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["ok"] is True
    assert out_dry["task"]["status"] == "SUCCEEDED"
    assert out_dry["task"]["steps"][1]["result"]["written"] is False
    assert out_dry["task"]["steps"][1]["result"]["dry_run"] is True
    assert not dry_artifact.exists()

    # 1b. Live submit --allow-live-input --write-root tmp_path --run-now writes, verifies, and reconciles
    rc_sub = cli_main(
        [
            "task",
            "submit",
            "--db",
            str(db_file),
            "--task-id",
            "cli_run_now_1",
            "--goal",
            "Run immediately via CLI",
            "--allow-live-input",
            "--write-root",
            str(tmp_path),
            "--steps-json",
            json.dumps(
                [
                    {"step_id": "s1", "action": "computer_observe"},
                    {
                        "step_id": "s2",
                        "action": "write_artifact",
                        "side_effect": "local_write",
                        "params": {
                            "path": str(artifact),
                            "content": payload,
                        },
                    },
                    {
                        "step_id": "s3",
                        "action": "verify_outcome",
                        "params": {
                            "conditions": [
                                {"kind": "file_exists", "params": {"path": str(artifact)}},
                                {"kind": "json_valid", "params": {"path": str(artifact), "required_keys": ["cli"]}},
                            ]
                        },
                    },
                ]
            ),
            "--run-now",
        ]
    )
    assert rc_sub == 0
    out_sub = json.loads(capsys.readouterr().out)
    assert out_sub["ok"] is True
    assert out_sub["task"]["status"] == "SUCCEEDED"
    assert out_sub["task"]["steps"][1]["result"]["written"] is True
    assert artifact.is_file()

    with TaskEngine(db_file) as eng:
        eng.simulate_mid_step_crash("cli_run_now_1", "s2", crash_status="RUNNING")
    rc_rec = cli_main(
        [
            "task",
            "resume",
            "--db",
            str(db_file),
            "--task-id",
            "cli_run_now_1",
            "--allow-live-input",
            "--write-root",
            str(tmp_path),
        ]
    )
    assert rc_rec == 0
    out_rec = json.loads(capsys.readouterr().out)
    assert out_rec["ok"] is True
    assert out_rec["task"]["status"] == "SUCCEEDED"
    assert out_rec["task"]["steps"][1]["reconcile_outcome"] == "ALREADY_DONE"

    # 2. submit (PENDING) then resume via CLI
    rc_sub2 = cli_main(
        [
            "task",
            "submit",
            "--db",
            str(db_file),
            "--task-id",
            "cli_resume_2",
            "--goal",
            "Submit pending then resume",
            "--steps-json",
            json.dumps([{"step_id": "s1", "action": "computer_observe"}, {"step_id": "s2", "action": "noop"}]),
        ]
    )
    assert rc_sub2 == 0
    out_sub2 = json.loads(capsys.readouterr().out)
    assert out_sub2["task"]["status"] == "PENDING"

    rc_res = cli_main(["task", "resume", "--db", str(db_file), "--task-id", "cli_resume_2"])
    assert rc_res == 0
    out_res = json.loads(capsys.readouterr().out)
    assert out_res["ok"] is True
    assert out_res["task"]["status"] == "SUCCEEDED"


def test_examples_mcp_crash_resume_e2e_script() -> None:
    script = _REPO_ROOT / "examples" / "mcp_crash_resume_e2e.py"
    assert script.is_file()

    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{existing_py}" if existing_py else str(_SRC_DIR)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"

    completed = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(_REPO_ROOT),
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, f"stderr={completed.stderr}\nstdout={completed.stdout}"
    data = json.loads(completed.stdout)
    assert data["ok"] is True
    assert data["final_status"] == "SUCCEEDED"
    assert data["step2_reconcile_outcome"] == "ALREADY_DONE"
    assert data["duplicate_writes"] == 0
    assert data["step3_checks_passed"] == 3


def test_cross_process_lease_contention_and_human_takeover(tmp_path: Path) -> None:
    lease_db = tmp_path / "leases.db"

    with CrossProcessLeaseStore(lease_db) as store_a, CrossProcessLeaseStore(lease_db) as store_b:
        # Process A acquires lease
        lease_a = store_a.acquire("worker_a", priority=600, ttl_s=30.0, pid=10001)
        assert lease_a.granted is True
        assert lease_a.lease_id.startswith("xlease_")
        assert lease_a.epoch == 1

        # Process B with equal priority is denied
        denied_b = store_b.acquire("worker_b", priority=600, ttl_s=30.0, pid=10002)
        assert denied_b.granted is False
        assert denied_b.reason == "HELD_BY_OTHER_PROCESS"

        # Heartbeat succeeds for A
        assert store_a.heartbeat(lease_a.lease_id, ttl_s=30.0) is True
        assert store_b.validate(lease_a.lease_id, expected_epoch=lease_a.epoch) == (True, "")

        # ActionGateway wired to store_a accepts A's cross-process lease
        gw_a = ActionGateway(dry_run=False, cross_process_lease=store_a)
        intent_ok = ActionIntent(
            action_id="act_xlease_1",
            source="worker_a",
            capability="computer.click",
            lease_id=lease_a.lease_id,
            lease_epoch=lease_a.epoch,
        )
        dec_ok = gw_a.dispatch(intent_ok, lambda: {"ok": True, "clicked": True})
        assert dec_ok.ok is True
        assert dec_ok.executed is True

        # Process B triggers cross-process human takeover -> gw_a is immediately blocked!
        new_epoch = store_b.force_human_takeover("operator_clicked_mouse")
        assert new_epoch > lease_a.epoch

        dec_blocked = gw_a.dispatch(intent_ok, lambda: {"ok": True})
        assert dec_blocked.ok is False
        assert dec_blocked.executed is False
        assert dec_blocked.blocked_reason == "HUMAN_LOCKED"

        # Even an intent without xlease_id is blocked by global HUMAN_LOCKED
        dec_global = gw_a.dispatch(
            ActionIntent(action_id="act_global_1", source="worker_a", capability="computer.click"),
            lambda: {"ok": True},
        )
        assert dec_global.ok is False
        assert dec_global.blocked_reason == "HUMAN_LOCKED"

        # Release human takeover -> old lease_a is now LEASE_REVOKED, new lease succeeds
        rel_epoch = store_b.release_human_takeover()
        assert rel_epoch > new_epoch
        assert store_a.validate(lease_a.lease_id) == (False, "LEASE_REVOKED")

        lease_b = store_b.acquire("worker_b", priority=600, ttl_s=30.0, pid=10002)
        assert lease_b.granted is True
        assert store_b.release(lease_b.lease_id) is True


def test_patchwork_runtime_all_eight_verbs_and_gate0_policy(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime.db"
    artifact = tmp_path / "rt_output.json"
    policy = SecurityPolicyEngine(PolicyRuleConfig(allowed_write_roots=[tmp_path]))

    with PatchworkRuntime(
        db_path=db_path,
        dry_run=True,
        policy_engine=policy,
        incident_root=tmp_path / "incidents",
        enable_cross_process_lease=True,
    ) as rt:
        # 1. observe
        obs = rt.observe()
        assert obs["ok"] is True
        assert obs["dry_run"] is True
        assert "cross_process_lease" in obs

        # 2. inspect
        insp = rt.inspect(window_title="Patchwork Studio")
        assert insp["ok"] is True
        assert insp["active_window_title"] == "Patchwork Studio"

        # 3. execute (dry_run allowed + Gate 0 taint escalation blocked)
        exec_ok = rt.execute("click", {"x_norm": 500, "y_norm": 500})
        assert exec_ok.ok is True
        assert exec_ok.dry_run is True

        exec_taint = rt.execute(
            "click",
            {"x_norm": 500, "y_norm": 500},
            trust_level="untrusted_web",
            side_effect="external_write",
        )
        assert exec_taint.ok is False
        assert exec_taint.blocked_reason == ERR_POLICY_TAINT_ESCALATION

        # 4. verify
        artifact.write_text(json.dumps({"ready": True}), encoding="utf-8")
        vrep = rt.verify(
            [
                {"kind": "file_exists", "params": {"path": str(artifact)}},
                {"kind": "json_valid", "params": {"path": str(artifact), "required_keys": ["ready"]}},
                {"kind": "window_title_contains", "params": {"substring": "Patchwork"}},
            ]
        )
        assert vrep.ok is True
        assert len(vrep.checks) == 3

        # 5. run_skill (dry_run + Gate 0 sensitive path block)
        skill_ok = rt.run_skill("focus_window", {"title": "Patchwork"})
        assert skill_ok.ok is True
        assert skill_ok.dry_run is True

        skill_blocked = rt.run_skill("focus_window", {"path": "/home/user/.ssh/id_rsa"})
        assert skill_blocked.ok is False
        assert skill_blocked.blocked_reason == ERR_POLICY_SENSITIVE_PATH

        # 6 & 7. submit_task + resume_task
        t_pending = rt.submit_task(
            goal="Durable runtime task",
            steps=[
                {"step_id": "s1", "action": "computer_observe"},
                {"step_id": "s2", "action": "noop"},
            ],
            task_id="rt_t1",
            run_now=False,
        )
        assert t_pending.status == "PENDING"

        t_done = rt.resume_task("rt_t1")
        assert t_done.status == "SUCCEEDED"

        # Gate 0 cli_run approval requirement inside task
        t_cli_blocked = rt.submit_task(
            goal="Blocked cli_run without approval",
            steps=[{"step_id": "c1", "action": "cli_run", "params": {"command": ["echo", "hi"]}, "max_attempts": 1}],
            task_id="rt_cli_blocked",
            run_now=True,
        )
        assert t_cli_blocked.status == "FAILED"
        assert ERR_POLICY_APPROVAL_REQUIRED in t_cli_blocked.last_error

        # 8. cancel (both task and call)
        t_cancel = rt.submit_task(
            goal="Task to cancel",
            steps=[{"step_id": "s1", "action": "noop"}],
            task_id="rt_t2",
            run_now=False,
        )
        assert t_cancel.status == "PENDING"
        can_task = rt.cancel("rt_t2", kind="task", reason="test_cancel")
        assert can_task["ok"] is True
        assert can_task["task"]["status"] == "CANCELLED"

        can_call = rt.cancel("call_999", kind="call", reason="abort_call")
        assert can_call["ok"] is True
        assert can_call["kind"] == "call"
