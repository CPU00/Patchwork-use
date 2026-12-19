"""Tests for v0.1.4 strict cross-process leases, skill-to-capability wiring, and SPI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from patchwork_use import (
    ActionGateway,
    ActionIntent,
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterStatus,
    CapabilityContext,
    CrossProcessLeaseStore,
    PatchworkMcpServer,
    PatchworkRuntime,
    PluginManifest,
    ReconcileOutcome,
    SkillAdapter,
    StepSpec,
    __version__,
    capability,
    discover_plugins,
    load_plugin_manifest,
    run_adapter_conformance,
)
from patchwork_use.skills.schema import ConditionSpec, SkillStep, VerifiedSkill
from patchwork_use.skills.verifier import OutcomeVerifier

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"


def _subproc_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{existing}" if existing else str(_SRC_DIR)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def _spawn_lease_holder(db_path: Path, resource_key: str, owner: str = "proc_a") -> subprocess.Popen[str]:
    code = "\n".join(
        [
            "import sys",
            "from patchwork_use import CrossProcessLeaseStore",
            "db, rk, own = sys.argv[1], sys.argv[2], sys.argv[3]",
            "store = CrossProcessLeaseStore(db)",
            "lease = store.acquire(own, priority=600, ttl_s=30.0, resource_key=rk)",
            "assert lease.granted, lease",
            "print('ACQUIRED:' + lease.lease_id, flush=True)",
            "line = sys.stdin.readline().strip()",
            "if line == 'RELEASE':",
            "    store.release(lease.lease_id, resource_key=rk)",
            "store.close()",
            "print('RELEASED', flush=True)",
        ]
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-X", "utf8", "-c", code, str(db_path), resource_key, owner],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=_subproc_env(),
        cwd=str(_REPO_ROOT),
    )
    assert proc.stdout is not None
    ready = proc.stdout.readline().strip()
    assert ready.startswith("ACQUIRED:"), f"Holder failed to start: {ready!r}, stderr={proc.stderr.read() if proc.stderr else ''!r}"
    return proc


def _release_holder(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.write("RELEASE\n")
            proc.stdin.flush()
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.readline()
        rc = proc.wait(timeout=10)
        assert rc == 0, f"Holder exited with {rc}: {proc.stderr.read() if proc.stderr else ''!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_version_and_spi_exports() -> None:
    assert tuple(int(p) for p in __version__.split(".")[:3]) >= (0, 1, 4)
    for sym in (
        PluginManifest,
        capability,
        load_plugin_manifest,
        discover_plugins,
        run_adapter_conformance,
    ):
        assert sym is not None


# ---------------------------------------------------------------------------
# 1. Real 2-process contention when Process B omits lease_id
# ---------------------------------------------------------------------------


def test_real_two_process_lease_contention_omitted_lease_id(tmp_path: Path) -> None:
    lease_db = tmp_path / "leases.db"
    holder = _spawn_lease_holder(lease_db, "desktop_input", owner="proc_a")
    try:
        with CrossProcessLeaseStore(lease_db) as store_b:
            # Same-process same-owner renewal succeeds; different pid or different owner denied
            own_lease = store_b.acquire("local_worker", priority=600, ttl_s=10.0, resource_key="other_res")
            assert own_lease.granted is True
            renewed = store_b.acquire("local_worker", priority=600, ttl_s=10.0, resource_key="other_res")
            assert renewed.granted is True
            assert renewed.epoch > own_lease.epoch
            denied_diff_owner = store_b.acquire("other_worker", priority=600, ttl_s=10.0, resource_key="other_res")
            assert denied_diff_owner.granted is False
            assert denied_diff_owner.reason == "HELD_BY_OTHER_PROCESS"
            assert store_b.release(renewed.lease_id, resource_key="other_res") is True

            gw_b = ActionGateway(dry_run=False, cross_process_lease=store_b)
            exec_calls = 0

            def _exec() -> dict[str, Any]:
                nonlocal exec_calls
                exec_calls += 1
                return {"ok": True, "calls": exec_calls}

            # Process B omits lease_id on non-read_only intent -> strictly blocked!
            blocked = gw_b.dispatch(
                ActionIntent(
                    action_id="b_write_without_lease",
                    source="mcp",
                    capability="computer.click",
                    side_effect="local_write",
                ),
                _exec,
            )
            assert blocked.ok is False
            assert blocked.executed is False
            assert blocked.execution_mode == "blocked"
            assert blocked.blocked_reason == "HELD_BY_OTHER_PROCESS"
            assert exec_calls == 0

            # Read-only observation without human/estop lock still allowed
            read_ok = gw_b.dispatch(
                ActionIntent(
                    action_id="b_read",
                    source="mcp",
                    capability="computer.observe",
                    side_effect="read_only",
                ),
                lambda: {"ok": True, "observed": True},
            )
            assert read_ok.ok is True
            assert read_ok.executed is True
            assert read_ok.execution_mode == "executed"

            _release_holder(holder)

            # After Process A releases desktop_input, Process B succeeds and cleans up ephemeral lease
            after_rel = gw_b.dispatch(
                ActionIntent(
                    action_id="b_write_after_release",
                    source="mcp",
                    capability="computer.click",
                    side_effect="local_write",
                ),
                _exec,
            )
            assert after_rel.ok is True
            assert after_rel.executed is True
            assert after_rel.execution_mode == "executed"
            assert exec_calls == 1
            assert store_b.snapshot(resource_key="desktop_input")["active"] is False
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


# ---------------------------------------------------------------------------
# 2. Custom multi-resource parallel lock isolation & atomic acquire_many
# ---------------------------------------------------------------------------


def test_custom_multi_resource_parallel_lock_isolation(tmp_path: Path) -> None:
    lease_db = tmp_path / "multi_leases.db"
    holder = _spawn_lease_holder(lease_db, "photoshop.instance.1", owner="ps_worker")
    try:
        with CrossProcessLeaseStore(lease_db) as store_b:
            # Atomic acquire_many on (browser.context.1, photoshop.instance.1) fails with NO partial lock!
            acq_ok, acq_reason, acq_leases = store_b.acquire_many(
                "worker_b",
                ["photoshop.instance.1", "browser.context.1"],
                priority=600,
                ttl_s=15.0,
            )
            assert acq_ok is False
            assert acq_reason == "HELD_BY_OTHER_PROCESS"
            assert acq_leases == []
            assert store_b.snapshot(resource_key="browser.context.1")["active"] is False

            gw_b = ActionGateway(dry_run=False, cross_process_lease=store_b)

            # Distinct resource key ("browser.context.1") succeeds in parallel!
            browser_dec = gw_b.dispatch(
                ActionIntent(
                    action_id="browser_act",
                    source="mcp",
                    capability="browser.click",
                    side_effect="local_write",
                    resources=("browser.context.1",),
                ),
                lambda: {"ok": True, "browser": True},
            )
            assert browser_dec.ok is True
            assert browser_dec.executed is True
            assert browser_dec.execution_mode == "executed"
            assert store_b.snapshot(resource_key="browser.context.1")["active"] is False

            # Same resource key ("photoshop.instance.1") is blocked!
            ps_blocked = gw_b.dispatch(
                ActionIntent(
                    action_id="ps_act",
                    source="mcp",
                    capability="ps.brush",
                    side_effect="local_write",
                    resources=("photoshop.instance.1",),
                ),
                lambda: {"ok": True},
            )
            assert ps_blocked.ok is False
            assert ps_blocked.execution_mode == "blocked"
            assert ps_blocked.blocked_reason == "HELD_BY_OTHER_PROCESS"

            # Multi-resource intent touching both is blocked cleanly with zero leftover lock on browser
            multi_blocked = gw_b.dispatch(
                ActionIntent(
                    action_id="multi_act",
                    source="mcp",
                    capability="bridge.sync",
                    side_effect="local_write",
                    resources=("photoshop.instance.1", "browser.context.1"),
                ),
                lambda: {"ok": True},
            )
            assert multi_blocked.ok is False
            assert multi_blocked.blocked_reason == "HELD_BY_OTHER_PROCESS"
            assert store_b.snapshot(resource_key="browser.context.1")["active"] is False

            _release_holder(holder)

            # After release, multi-resource dispatch succeeds and releases both
            multi_ok = gw_b.dispatch(
                ActionIntent(
                    action_id="multi_act_ok",
                    source="mcp",
                    capability="bridge.sync",
                    side_effect="local_write",
                    resources=("photoshop.instance.1", "browser.context.1"),
                ),
                lambda: {"ok": True, "synced": True},
            )
            assert multi_ok.ok is True
            assert multi_ok.executed is True
            assert multi_ok.execution_mode == "executed"
            assert store_b.snapshot(resource_key="photoshop.instance.1")["active"] is False
            assert store_b.snapshot(resource_key="browser.context.1")["active"] is False
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


# ---------------------------------------------------------------------------
# 3. Catalog skill: simulated (dry-run) vs CAPABILITY_UNAVAILABLE vs verified
# ---------------------------------------------------------------------------


def test_catalog_skill_simulated_vs_capability_unavailable_vs_verified(tmp_path: Path) -> None:
    out_doc = tmp_path / "saved_report.txt"

    # (a) Dry-run returns simulated (never masquerades as executed)
    with PatchworkRuntime(
        db_path=tmp_path / "dry.db",
        dry_run=True,
        incident_root=tmp_path / "inc_dry",
    ) as rt_dry:
        rt_dry.gateway.world_state.update(active_hwnd=100, active_window_title="Document Editor")
        sim_dec = rt_dry.run_skill(
            "desktop_save_as_document",
            {"window_title": "Document Editor", "output_path": str(out_doc), "min_bytes": 8},
        )
        assert sim_dec.ok is True
        assert sim_dec.dry_run is True
        assert sim_dec.executed is False
        assert sim_dec.execution_mode == "simulated"
        assert sim_dec.detail["simulated"] is True
        assert sim_dec.detail["verified"] is False
        assert sim_dec.detail["steps_executed"] == 3
        assert not out_doc.exists()

    # (b) Live WITHOUT registered capability executors -> CAPABILITY_UNAVAILABLE
    with PatchworkRuntime(
        db_path=tmp_path / "live.db",
        dry_run=False,
        incident_root=tmp_path / "inc_live",
    ) as rt_live:
        rt_live.gateway.world_state.update(active_hwnd=200, active_window_title="Document Editor")
        unavail_dec = rt_live.run_skill(
            "desktop_save_as_document",
            {"window_title": "Document Editor", "output_path": str(out_doc), "min_bytes": 8},
        )
        assert unavail_dec.ok is False
        assert unavail_dec.executed is False
        assert unavail_dec.execution_mode == "blocked"
        assert unavail_dec.blocked_reason == "CAPABILITY_UNAVAILABLE"
        assert unavail_dec.detail["required_capability"] == "key_chord"
        assert unavail_dec.detail["step_id"] == "trigger_save_dialog"
        assert unavail_dec.detail["steps_executed"] == 0

        # Also test MCP server in live mode returns identical CAPABILITY_UNAVAILABLE
        with PatchworkMcpServer(
            gateway=rt_live.gateway,
            incident_root=tmp_path / "inc_mcp",
            dry_run=False,
        ) as mcp_srv:
            mcp_resp = mcp_srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "skill_run",
                        "arguments": {
                            "skill_id": "desktop_save_as_document",
                            "params": {
                                "window_title": "Document Editor",
                                "output_path": str(out_doc),
                                "min_bytes": 8,
                            },
                        },
                    },
                }
            )
            assert mcp_resp is not None
            mcp_res = mcp_resp["result"]
            assert mcp_res["isError"] is True
            assert mcp_res["structuredContent"]["execution_mode"] == "blocked"
            assert mcp_res["structuredContent"]["blocked_reason"] == "CAPABILITY_UNAVAILABLE"

        # (c) Register @capability executors for all 3 steps, then test postcondition failure -> executed
        staged: dict[str, str] = {"path": ""}

        @capability("key_chord", side_effect="local_write", resources=("desktop_input",))
        def cap_key_chord(ctx: CapabilityContext, keys: list[str] | None = None) -> dict[str, Any]:
            _ = ctx
            return {"ok": True, "keys": list(keys or [])}

        @capability("type_text", side_effect="local_write", resources=("desktop_input",))
        def cap_type_text(ctx: CapabilityContext, text: str = "") -> dict[str, Any]:
            _ = ctx
            staged["path"] = text
            return {"ok": True, "text": text}

        should_write = {"enabled": False}

        @capability("click", side_effect="local_write", resources=("desktop_input",))
        def cap_click(ctx: CapabilityContext, button: str = "left") -> dict[str, Any]:
            _ = ctx
            if should_write["enabled"]:
                Path(staged["path"]).write_text("Quarterly Report OK", encoding="utf-8")
            return {"ok": True, "button": button}

        rt_live.register(cap_key_chord)
        rt_live.register(cap_type_text)
        rt_live.register(cap_click)

        # Postconditions fail -> ok=False, execution_mode="executed"
        post_fail_dec = rt_live.run_skill(
            "desktop_save_as_document",
            {"window_title": "Document Editor", "output_path": str(out_doc), "min_bytes": 8},
        )
        assert post_fail_dec.ok is False
        assert post_fail_dec.executed is True
        assert post_fail_dec.execution_mode == "executed"
        assert post_fail_dec.detail["steps_executed"] == 3
        assert post_fail_dec.detail["verified"] is False

        # Enable file write -> postconditions pass -> execution_mode="verified"
        should_write["enabled"] = True
        verified_dec = rt_live.run_skill(
            "desktop_save_as_document",
            {"window_title": "Document Editor", "output_path": str(out_doc), "min_bytes": 8},
        )
        assert verified_dec.ok is True
        assert verified_dec.executed is True
        assert verified_dec.execution_mode == "verified"
        assert verified_dec.detail["verified"] is True
        assert verified_dec.detail["steps_executed"] == 3
        assert out_doc.is_file()

        # Custom skill with NO postconditions -> execution_mode="executed"
        no_post_skill = VerifiedSkill(
            skill_id="no_post_skill",
            name="No Postconditions",
            status="verified",
            steps=[SkillStep(step_id="s1", action="key_chord", params={"keys": ["esc"]})],
            postconditions=[],
        )
        rt_live.skill_provider.registry.save(no_post_skill)
        no_post_dec = rt_live.run_skill("no_post_skill", {})
        assert no_post_dec.ok is True
        assert no_post_dec.executed is True
        assert no_post_dec.execution_mode == "executed"
        assert no_post_dec.detail["verified"] is False

    # (d) Direct OutcomeVerifier check on ConditionSpec
    rep = OutcomeVerifier().verify_all(
        [ConditionSpec(kind="file_exists", params={"path": str(out_doc)})]
    )
    assert rep.ok is True

    # (e) Legacy custom skill_provider(skill_id, params) without dry_run kwarg works cleanly
    class _LegacyProvider:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def list_skills(self) -> list[dict[str, Any]]:
            return [{"skill_id": "legacy.ping", "name": "Legacy Ping"}]

        def run_skill(self, skill_id: str, params: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((skill_id, dict(params)))
            return {"ok": True, "legacy": True, "skill_id": skill_id}

    legacy = _LegacyProvider()
    with PatchworkMcpServer(
        gateway=ActionGateway(dry_run=False),
        skill_provider=legacy,
        incident_root=tmp_path / "inc_legacy",
        dry_run=False,
    ) as leg_srv:
        leg_resp = leg_srv.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "skill_run", "arguments": {"skill_id": "legacy.ping", "params": {"n": 1}}},
            }
        )
        assert leg_resp is not None
        leg_res = leg_resp["result"]
        assert leg_res["isError"] is False
        assert leg_res["structuredContent"]["execution_mode"] == "executed"
        assert legacy.calls == [("legacy.ping", {"n": 1})]


# ---------------------------------------------------------------------------
# 4. @capability + .verify + .reconcile + register_observer
# ---------------------------------------------------------------------------


def test_spi_capability_verify_reconcile_and_observer(tmp_path: Path) -> None:
    note_path = tmp_path / "spi_note.txt"
    exec_count = 0

    @capability(
        "notes.write_file",
        side_effect="local_write",
        resources=("notes.workspace.1",),
        permissions=("local_write",),
        description="Write a UTF-8 note atomically.",
    )
    def write_note(ctx: CapabilityContext, path: str, content: str) -> dict[str, Any]:
        nonlocal exec_count
        exec_count += 1
        assert ctx.runtime_dry_run is False
        p = Path(path)
        p.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(p), "bytes": len(content.encode("utf-8"))}

    @write_note.verify
    def verify_note(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
        _ = ctx
        p = Path(str(result.get("path", "")))
        ok = p.is_file() and p.stat().st_size > 0
        return ok, f"exists={ok}"

    @write_note.reconcile
    def reconcile_note(step: StepSpec, _ctx: dict[str, Any]) -> ReconcileOutcome:
        p = Path(str(step.params.get("path", "")))
        return "ALREADY_DONE" if p.is_file() else "NOT_EXECUTED"

    # Also test (**kwargs) and (ctx, params_dict) ergonomic handler styles
    @capability("math.add_kwargs", side_effect="read_only")
    def add_kwargs(a: int, b: int) -> dict[str, Any]:
        return {"ok": True, "sum": a + b}

    @capability("math.echo_dict", side_effect="read_only")
    def echo_dict(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "dry": ctx.runtime_dry_run, "echo": dict(params)}

    assert add_kwargs(a=2, b=5) == {"ok": True, "sum": 7}
    assert echo_dict(CapabilityContext(runtime_dry_run=True), {"x": 1}) == {
        "ok": True,
        "dry": True,
        "echo": {"x": 1},
    }

    with PatchworkRuntime(
        db_path=tmp_path / "spi_rt.db",
        dry_run=False,
        incident_root=tmp_path / "inc",
    ) as rt:
        rt.register(write_note)
        rt.register(add_kwargs)
        rt.register(echo_dict)
        rt.register_observer(
            "notes_state",
            lambda: {"note_exists": note_path.is_file(), "exec_count": exec_count},
        )

        # Resource lock check: if Process A holds notes.workspace.1, rt.execute("notes.write_file") blocks!
        assert rt.cross_process_lease is not None
        ext_lease = rt.cross_process_lease.acquire(
            "other_actor",
            priority=600,
            ttl_s=15.0,
            resource_key="notes.workspace.1",
            pid=os.getpid() + 999,
        )
        assert ext_lease.granted is True
        blocked_exec = rt.execute("notes.write_file", {"path": str(note_path), "content": "hi"})
        assert blocked_exec.ok is False
        assert blocked_exec.execution_mode == "blocked"
        assert blocked_exec.blocked_reason == "HELD_BY_OTHER_PROCESS"
        assert exec_count == 0
        assert rt.cross_process_lease.release(ext_lease.lease_id, resource_key="notes.workspace.1") is True

        # Now execute succeeds with verified mode!
        dec = rt.execute("notes.write_file", {"path": str(note_path), "content": "hello spi"})
        assert dec.ok is True
        assert dec.executed is True
        assert dec.execution_mode == "verified"
        assert dec.detail["verified"] is True
        assert exec_count == 1

        # Add kwargs & dict handlers execute cleanly
        dec_add = rt.execute("math.add_kwargs", {"a": 10, "b": 20})
        assert dec_add.ok is True
        assert dec_add.execution_mode == "executed"
        assert dec_add.detail["sum"] == 30

        dec_dict = rt.execute("math.echo_dict", {"k": "v"})
        assert dec_dict.ok is True
        assert dec_dict.detail["echo"] == {"k": "v"}

        # Observer is surfaced in observe() & capabilities listed
        obs = rt.observe()
        assert obs["observers"]["notes_state"] == {"note_exists": True, "exec_count": 1}
        caps = rt.list_capabilities()
        assert "notes.write_file" in caps
        assert caps["notes.write_file"][0]["has_verifier"] is True
        assert caps["notes.write_file"][0]["has_reconciler"] is True
        assert caps["notes.write_file"][0]["resources"] == ["notes.workspace.1"]

        # Durable TaskEngine crash-resume uses @cap.reconcile (zero duplicate write!)
        rt.submit_task(
            goal="Write note durably",
            steps=[
                StepSpec(
                    step_id="s_write",
                    action="notes.write_file",
                    params={"path": str(note_path), "content": "hello spi"},
                    side_effect="external_write",
                    operation_id="op_write_spi_note",
                )
            ],
            task_id="task_spi_reconcile",
            run_now=False,
        )
        rt.task_engine.simulate_mid_step_crash("task_spi_reconcile", "s_write", crash_status="RUNNING")
        resumed = rt.resume_task("task_spi_reconcile")
        assert resumed.status == "SUCCEEDED"
        assert resumed.steps[0].reconcile_outcome == "ALREADY_DONE"
        assert exec_count == 1  # No duplicate execution!


# ---------------------------------------------------------------------------
# 5. PluginManifest + run_adapter_conformance (compliant vs faulty)
# ---------------------------------------------------------------------------


class _CompliantAdapter(SkillAdapter):
    name = "compliant_demo"

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        return {"ok": True, "dry_run": dry_run}

    def list_skills(self) -> list[str]:
        return ["demo.ping"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        _ = options
        if skill_name not in self.list_skills():
            return {"ok": False, "reason": f"UNKNOWN_SKILL:{skill_name}"}
        return {"ok": True, "skill": skill_name, "dry_run": True}

    def stop_skill(self) -> dict[str, Any]:
        return {"ok": True}

    def send_input(self, action: ActionSpec) -> ActionResult:
        return ActionResult(ok=True, kind=action.kind, detail=dict(action.params), dry_run=True)

    def poll_events(self) -> list[AdapterEvent]:
        return []

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(adapter=self.name, state="IDLE")

    def tail_logs(self, lines: int = 80) -> list[str]:
        _ = lines
        return []


class _SilentSwallowFaultyAdapter(_CompliantAdapter):
    """Faulty adapter that silently returns ok=True for unknown skills."""

    name = "silent_swallow_faulty"

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        _ = options
        return {"ok": True, "skill": skill_name}


def test_plugin_manifest_discovery_and_adapter_conformance(tmp_path: Path) -> None:
    template_dir = _REPO_ROOT / "examples" / "third_party_plugin_template"
    manifest = load_plugin_manifest(template_dir / "patchwork.plugin.json")
    assert manifest.validate() == []
    assert manifest.name == "acme-notes-plugin"
    assert "notes.save_markdown" in manifest.capabilities

    discovered = discover_plugins([template_dir])
    assert len(discovered) == 1
    assert discovered[0].name == manifest.name

    # Invalid manifest validation
    bad_manifest = PluginManifest(name="bad name!", version="", capabilities=[], observations=[])
    errors = bad_manifest.validate()
    assert len(errors) >= 3

    with PatchworkRuntime(db_path=tmp_path / "manifest.db", dry_run=True) as rt:
        rt.register(manifest)
        assert len(rt.list_plugins()) == 1
        assert rt.list_plugins()[0]["name"] == "acme-notes-plugin"

        try:
            rt.register(bad_manifest)
            raise AssertionError("Expected ValueError for invalid manifest")
        except ValueError as exc:
            assert "Invalid PluginManifest" in str(exc)

        # Compliant adapter passes all 6 conformance checks
        good_report = run_adapter_conformance(_CompliantAdapter(), gateway=rt.gateway)
        assert good_report.ok is True
        assert [c.name for c in good_report.checks] == [
            "name_nonempty",
            "capabilities_and_skills_listed",
            "idempotent_stop",
            "dry_run_safe_execution",
            "unknown_skill_error_propagation",
            "gateway_block_honored",
        ]
        assert all(c.ok for c in good_report.checks)

        # Faulty silent-swallow adapter fails unknown_skill_error_propagation
        bad_report = run_adapter_conformance(_SilentSwallowFaultyAdapter(), gateway=rt.gateway)
        assert bad_report.ok is False
        by_name = {c.name: c for c in bad_report.checks}
        assert by_name["unknown_skill_error_propagation"].ok is False


# ---------------------------------------------------------------------------
# 6. Subprocess run of examples/third_party_plugin_template/plugin_demo.py
# ---------------------------------------------------------------------------


def test_third_party_plugin_template_demo_subprocess() -> None:
    script = _REPO_ROOT / "examples" / "third_party_plugin_template" / "plugin_demo.py"
    assert script.is_file()
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(script)],
        cwd=str(_REPO_ROOT),
        env=_subproc_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["conformance_ok"] is True
    assert payload["before_register"]["execution_mode"] == "blocked"
    assert payload["before_register"]["blocked_reason"] == "CAPABILITY_UNAVAILABLE"
    assert payload["before_register"]["required_capability"] == "key_chord"
    assert payload["after_register"]["ok"] is True
    assert payload["after_register"]["execution_mode"] == "verified"
    assert payload["after_register"]["verified"] is True
    assert payload["direct_execute_mode"] == "verified"
    assert "acme-notes-plugin" in payload["registered_plugins"]
