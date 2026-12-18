"""P0 tests for CodeModeRunner, Session/PatchworkHost, MCP v2 server/CLI, and N-01/N-02/N-04 regressions."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any


from patchwork_use.agents.mcp_v2 import MCP_V2_TOOL_NAMES, PatchworkMcpV2Server
from patchwork_use.core.gateway import ActionGateway, ActionIntent
from patchwork_use.core.policy import (
    ERR_POLICY_OUTSIDE_WORKSPACE,
    PolicyRuleConfig,
    SecurityPolicyEngine,
)
from patchwork_use.kernel.types import StateEntity
from patchwork_use.runtime.code_mode import CodeModeRunner, PwRuntimeAPI
from patchwork_use.runtime.evidence import ExpectationEvaluator
from patchwork_use.runtime.session import PatchworkHost, Session
from patchwork_use.runtime.task_engine import StepSpec, TaskEngine, TaskSpec
from patchwork_use.spi.decorators import CapabilityContext, capability
from patchwork_use.spi.manifest import PluginManifest
from patchwork_use.spi.pack import DomainPack, observer, recipe, verifier

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
_ENVELOPE_KEYS = {"ok", "status", "summary", "state_delta", "evidence", "artifacts", "cost", "data"}


class _DictSnapshotProvider:
    def __init__(self, backing: dict[str, Any]) -> None:
        self._backing = backing
        self._snaps: dict[str, dict[str, Any]] = {}
        self._counter = 0

    def take_snapshot(self) -> str:
        self._counter += 1
        sid = f"snap_{self._counter}"
        self._snaps[sid] = {"count": self._backing["count"], "items": list(self._backing["items"])}
        return sid

    def restore_snapshot(self, snapshot_id: str) -> bool:
        saved = self._snaps.get(snapshot_id)
        if saved is None:
            return False
        self._backing["count"] = saved["count"]
        self._backing["items"] = list(saved["items"])
        return True


def _make_demo_pack(state: dict[str, Any]) -> DomainPack:
    @capability("demo.add", description="Increment demo counter and append item", side_effect="local_write")
    def _add(ctx: CapabilityContext, label: str = "item") -> dict[str, Any]:
        state["count"] += 1
        state["items"].append(label)
        art_store = ctx.world_state.get("artifact_store")
        art_dict: dict[str, Any] = {}
        if art_store is not None:
            ref = art_store.put_json({"count": state["count"], "label": label}, summary=f"added {label}")
            art_dict = ref.to_dict()
        return {"ok": True, "count": state["count"], "label": label, "artifact": art_dict}

    @capability(
        "demo.publish", description="Commit point publish", side_effect="external_write", commit_point=True
    )
    def _publish(tag: str = "v1") -> dict[str, Any]:
        state["published"] = tag
        return {"ok": True, "published": tag}

    @observer("demo.state", source="native_api")
    def _obs_state() -> list[StateEntity]:
        return [
            StateEntity(
                scope="demo.state",
                entity_id="main",
                kind="demo",
                attributes={"count": state["count"], "items": list(state["items"])},
            )
        ]

    @verifier("count_at_least")
    def _ver_count(ctx: dict[str, Any], min_count: int = 1) -> bool:
        found, val, _ = ctx["world_model"].query("demo.state.count")
        return bool(found and isinstance(val, int) and val >= min_count)

    @recipe("add_batch", description="Add N labeled items")
    def _rec_batch(pw: PwRuntimeAPI, prefix: str = "x", n: int = 2) -> dict[str, Any]:
        for i in range(int(n)):
            pw.act("demo.add", {"label": f"{prefix}_{i}"})
        v = pw.verify([f"count_at_least(min_count={int(n)})"])
        return {"added": int(n), "verified": bool(v.ok)}

    manifest = PluginManifest(
        name="demo-pack",
        version="0.1.0",
        capabilities=["demo.add", "demo.publish"],
        observations=["demo.state"],
        commit_points=["demo.publish"],
        verifiers=["count_at_least"],
        recipes=["add_batch"],
    )
    return DomainPack(
        manifest=manifest,
        capabilities=[_add, _publish],
        observers=[_obs_state],
        verifiers=[_ver_count],
        recipes=[_rec_batch],
        snapshot_provider=_DictSnapshotProvider(state),
    )


def test_code_mode_runner_happy_path_and_sandbox_blocks() -> None:
    state: dict[str, Any] = {"count": 0, "items": []}
    pack = _make_demo_pack(state)
    sess = Session("demo", packs=[pack], profile="fast", dry_run=False)
    runner = CodeModeRunner()

    # Multi-step loop + return + act/observe/verify/wait_until/recipe
    program = """
for i in range(inputs.n):
    pw.act("demo.add", {"label": f"loop_{i}"})
snap = pw.observe("demo.state")
w = pw.wait_until(lambda s: s.count >= inputs.n, timeout_s=1.0, scope="demo.state")
rec = pw.recipe("add_batch", {"prefix": "r", "n": 1})
ver = pw.verify({"demo.state.count": inputs.n + 1})
return {"final_count": snap.count + 1, "waited": w.ok, "recipe_ok": rec.ok, "verified": ver.ok}
"""
    pw = PwRuntimeAPI(sess, max_steps=50)
    res = runner.run(program, pw, inputs={"n": 2})
    assert res.ok is True
    assert res.status == "ok"
    assert res.return_value == {"final_count": 3, "waited": True, "recipe_ok": True, "verified": True}
    assert res.actions_executed == 2

    # Disallowed syntax & identifiers
    forbidden_programs = [
        "import os\nreturn 1",
        "from sys import exit\nreturn 1",
        "return ().__class__.__bases__",
        'return open("x")',
        'return eval("1")',
        'return exec("1")',
    ]
    for bad in forbidden_programs:
        bad_res = runner.run(bad, PwRuntimeAPI(sess, max_steps=10))
        assert bad_res.ok is False, f"Expected security block for: {bad!r}"
        assert bad_res.status == "blocked"
        assert bad_res.error.startswith("CODE_MODE_SECURITY:")

    # Infinite loop blocked by max_loop_iters
    loop_res = runner.run("while True:\n    x = 1", PwRuntimeAPI(sess, max_steps=10), max_loop_iters=25)
    assert loop_res.ok is False
    assert loop_res.status == "blocked"
    assert "max_loop_iters" in loop_res.error

    # max_steps overflow
    steps_res = runner.run(
        "for _ in range(10):\n    pw.observe('demo.state')",
        PwRuntimeAPI(sess, max_steps=3),
    )
    assert steps_res.ok is False
    assert steps_res.status == "blocked"
    assert "max_steps" in steps_res.error


def test_session_and_host_envelopes_rollback_recipe_artifact_search() -> None:
    state: dict[str, Any] = {"count": 0, "items": []}
    pack = _make_demo_pack(state)
    host = PatchworkHost(packs=[pack], default_profile="fast", default_dry_run=False)
    assert len(host.list_packs()) == 1

    sess = host.open_session("demo")
    assert host.get_session(sess.session_id) is sess

    # Uniform ResponseEnvelope keys across all operations
    info = sess.session_info()
    assert set(info.to_dict().keys()) == _ENVELOPE_KEYS
    assert info.ok is True

    search_env = sess.capability_search("demo")
    assert set(search_env.to_dict().keys()) == _ENVELOPE_KEYS
    assert search_env.data["count"] == 2

    obs_env = sess.observe("demo.state")
    assert set(obs_env.to_dict().keys()) == _ENVELOPE_KEYS
    assert obs_env.ok is True

    # act + artifact_get
    act_env = sess.act("demo.add", {"label": "first"}, expect={"demo.state.count": "+1"})
    assert set(act_env.to_dict().keys()) == _ENVELOPE_KEYS
    assert act_env.ok is True
    assert state["count"] == 1
    assert len(act_env.artifacts) == 1
    art_handle = act_env.artifacts[0]["handle"]

    art_env = sess.artifact_get(art_handle, format="json")
    assert set(art_env.to_dict().keys()) == _ENVELOPE_KEYS
    assert art_env.ok is True
    assert art_env.data["content"] == {"count": 1, "label": "first"}

    # Rollback when act(..., expect=...) fails
    bad_act = sess.act("demo.add", {"label": "should_rollback"}, expect={"demo.state.count": 999})
    assert bad_act.ok is False
    assert bad_act.data["rollback_applied"] is True
    assert state["count"] == 1
    assert state["items"] == ["first"]

    # recipe()
    rec_env = sess.recipe("add_batch", {"prefix": "b", "n": 2})
    assert set(rec_env.to_dict().keys()) == _ENVELOPE_KEYS
    assert rec_env.ok is True
    assert state["count"] == 3

    host.close_all()
    assert host.get_session(sess.session_id) is None


def test_mcp_v2_server_lifecycle_and_stdio_e2e() -> None:
    state: dict[str, Any] = {"count": 0, "items": []}
    pack = _make_demo_pack(state)

    with PatchworkMcpV2Server(packs=[pack], profile="fast", dry_run=False) as srv:
        # initialize & protocol negotiation
        init_resp = srv.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}
        )
        assert init_resp is not None
        assert init_resp["result"]["protocolVersion"] == "2025-11-25"
        assert srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

        # tools/list exposes exactly 8 canonical tools
        list_resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        tool_names = tuple(t["name"] for t in list_resp["result"]["tools"])
        assert len(tool_names) == 8
        assert tool_names == MCP_V2_TOOL_NAMES

        def _call(req_id: int, name: str, args: dict[str, Any]) -> dict[str, Any]:
            resp = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                }
            )
            assert resp is not None
            assert resp["result"]["isError"] is False, resp
            return dict(resp["result"]["structuredContent"])

        s_open = _call(3, "session_open", {"domain": "demo", "profile": "fast", "dry_run": False})
        sid = s_open["data"]["session_id"]

        s_caps = _call(4, "capability_search", {"session_id": sid, "query": "demo"})
        assert s_caps["data"]["count"] == 2

        s_obs = _call(5, "observe", {"session_id": sid, "scope": "demo.state"})
        assert s_obs["ok"] is True

        s_act = _call(
            6,
            "act",
            {
                "session_id": sid,
                "capability": "demo.add",
                "args": {"label": "m1"},
                "expect": {"demo.state.count": "+1"},
            },
        )
        art_handle = s_act["artifacts"][0]["handle"]

        s_run = _call(
            7,
            "run",
            {
                "session_id": sid,
                "program": 'pw.act("demo.add", {"label": "m2"})\nreturn pw.observe("demo.state").count',
            },
        )
        assert s_run["data"]["return_value"] == 2

        s_rec = _call(
            8, "recipe", {"session_id": sid, "name": "add_batch", "params": {"prefix": "r", "n": 1}}
        )
        assert s_rec["ok"] is True

        s_ver = _call(9, "verify", {"session_id": sid, "assertions": ["count_at_least(min_count=3)"]})
        assert s_ver["ok"] is True

        s_art = _call(10, "artifact_get", {"session_id": sid, "handle": art_handle, "format": "json"})
        assert s_art["data"]["content"]["label"] == "m1"

    # Subprocess stdio E2E via CLI: python -m patchwork_use.cli mcp --v2 --profile fast
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "session_open", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "run", "arguments": {"program": "return 2 + 2"}},
        },
    ]
    stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
    env = {"PYTHONPATH": str(_SRC_DIR)}
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "patchwork_use.cli", "mcp", "--v2", "--profile", "fast"],
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=20,
        env={**dict(__import__("os").environ), **env},
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 4
    assert lines[0]["result"]["protocolVersion"] == "2025-11-25"
    assert tuple(t["name"] for t in lines[1]["result"]["tools"]) == MCP_V2_TOOL_NAMES
    assert lines[2]["result"]["structuredContent"]["ok"] is True
    assert lines[3]["result"]["structuredContent"]["data"]["return_value"] == 4


def test_regression_n01_unc_path_rejected_fast_without_smb_hang(tmp_path: Path) -> None:
    unc = r"\\192.0.2.10\share\a.txt"
    pe = SecurityPolicyEngine(PolicyRuleConfig(allowed_write_roots=[tmp_path]))
    gw = ActionGateway(dry_run=False, profile="default", write_roots=[tmp_path])
    ev = ExpectationEvaluator()

    t0 = time.perf_counter()
    dec_pe = pe.evaluate_path(unc, is_write=True)
    dec_gw = gw.dispatch(
        ActionIntent(
            action_id="n01",
            source="session",
            capability="file.write",
            arguments={"path": unc},
            dry_run=False,
            side_effect="local_write",
        ),
        lambda: {"ok": True},
    )
    rep_ev = ev.evaluate([f"file:{unc} exists"])
    elapsed = time.perf_counter() - t0

    assert dec_pe.allowed is False
    assert dec_gw.ok is False and dec_gw.blocked_reason == ERR_POLICY_OUTSIDE_WORKSPACE
    assert rep_ev.ok is False
    assert elapsed < 0.05, f"UNC rejection took {elapsed:.4f}s (>= 0.05s)"


def test_regression_n02_task_engine_heartbeat_and_stale_claim_fencing(tmp_path: Path) -> None:
    db_path = tmp_path / "n02_heartbeat.db"
    eng1 = TaskEngine(db_path, step_lease_ttl_s=1.0)
    eng2 = TaskEngine(db_path, step_lease_ttl_s=1.0)

    executions = 0
    exec_lock = threading.Lock()
    entered = threading.Event()

    def _slow_handler(_step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal executions
        with exec_lock:
            executions += 1
        entered.set()
        # Exceed step_lease_ttl_s (1.0s) so heartbeat MUST renew lease to prevent duplicate execution
        time.sleep(1.35)
        return {"ok": True, "done": True}

    eng1.register_handler("slow_op", _slow_handler)
    eng2.register_handler("slow_op", _slow_handler)

    spec = TaskSpec(
        task_id="task_n02_hb",
        goal="heartbeat test",
        steps=[StepSpec(step_id="s1", action="slow_op", side_effect="local_write", max_attempts=3)],
    )
    eng1.submit(spec)

    t1 = threading.Thread(target=lambda: eng1.resume("task_n02_hb"), daemon=True)
    t1.start()
    assert entered.wait(timeout=2.0)

    # Wait until after initial lease TTL would have expired without heartbeat, then attempt concurrent resume
    time.sleep(1.1)
    eng2.resume("task_n02_hb")
    t1.join(timeout=5.0)

    snap = eng1.status("task_n02_hb")
    assert snap.status == "SUCCEEDED"
    assert executions == 1, f"Slow handler executed {executions} times instead of 1"
    eng1.close()
    eng2.close()

    # Part 2: Stale claim_owner commit is fenced and emits step.claim_lost
    db_path2 = tmp_path / "n02_fence.db"
    eng3 = TaskEngine(db_path2, step_lease_ttl_s=2.0)
    in_handler = threading.Event()
    proceed = threading.Event()

    def _fenced_handler(_step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        in_handler.set()
        proceed.wait(timeout=3.0)
        return {"ok": True}

    eng3.register_handler("fenced_op", _fenced_handler)
    eng3.submit(
        TaskSpec(
            task_id="task_n02_fence",
            goal="fence test",
            steps=[StepSpec(step_id="s1", action="fenced_op", side_effect="local_write", max_attempts=2)],
        )
    )

    t3 = threading.Thread(target=lambda: eng3.run_step("task_n02_fence"), daemon=True)
    t3.start()
    assert in_handler.wait(timeout=2.0)

    # Steal claim_owner directly in SQLite to simulate another active worker taking ownership
    raw_conn = sqlite3.connect(str(db_path2), timeout=10.0)
    try:
        future_exp = time.time_ns() + 60_000_000_000
        raw_conn.execute(
            "UPDATE steps SET claim_owner = 'other_worker', lease_expires_ns = ? "
            "WHERE task_id = 'task_n02_fence' AND step_id = 's1'",
            (future_exp,),
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    proceed.set()
    t3.join(timeout=5.0)

    events = eng3.event_store.query(stream_id="task:task_n02_fence")
    event_types = [e.kind for e in events]
    assert "step.claim_lost" in event_types
    snap2 = eng3.status("task_n02_fence")
    assert snap2.status != "SUCCEEDED"
    eng3.close()


def test_regression_n04_gui_label_allowed_while_outside_file_write_blocked(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "elsewhere" / "secret.txt"

    pe = SecurityPolicyEngine(PolicyRuleConfig(allowed_write_roots=[workspace]))

    gui_intent = ActionIntent(
        action_id="n04_gui",
        source="session",
        capability="computer.execute",
        target="File/Save As",
        arguments={"action": "click"},
        side_effect="local_write",
        trust_level="user",
    )
    dec_gui = pe.evaluate_intent(gui_intent)
    assert dec_gui.allowed is True, f"Expected GUI label allowed, got: {dec_gui.to_dict()}"

    write_intent = ActionIntent(
        action_id="n04_write",
        source="session",
        capability="file.write",
        target=str(outside),
        arguments={"path": str(outside), "content": "x"},
        side_effect="local_write",
        trust_level="user",
    )
    dec_write = pe.evaluate_intent(write_intent)
    assert dec_write.allowed is False
    assert dec_write.reason == ERR_POLICY_OUTSIDE_WORKSPACE
