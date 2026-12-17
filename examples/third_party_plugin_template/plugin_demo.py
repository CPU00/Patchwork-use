"""Runnable third-party plugin template demonstrating the Patchwork-Use v0.1.4 SPI."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from patchwork_use import (  # noqa: E402
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterStatus,
    CapabilityContext,
    PatchworkRuntime,
    ReconcileOutcome,
    SkillAdapter,
    StepSpec,
    capability,
    load_plugin_manifest,
    run_adapter_conformance,
)


class NotesPluginAdapter(SkillAdapter):
    """Minimal compliant third-party SkillAdapter for conformance verification."""

    name = "acme_notes_adapter"

    def __init__(self) -> None:
        self._dry_run = True
        self._state: Any = "IDLE"
        self._active_task = ""
        self._logs: list[str] = []

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        self._dry_run = bool(dry_run)
        self._state = "IDLE"
        self._logs.append(f"attach(dry_run={self._dry_run})")
        return {"ok": True, "adapter": self.name, "dry_run": self._dry_run}

    def list_skills(self) -> list[str]:
        return ["notes.flush_cache"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        _ = options
        if skill_name not in self.list_skills():
            return {"ok": False, "skill": skill_name, "reason": f"UNKNOWN_SKILL:{skill_name}"}
        self._active_task = skill_name
        self._logs.append(f"run_skill:{skill_name}")
        return {"ok": True, "skill": skill_name, "dry_run": self._dry_run}

    def stop_skill(self) -> dict[str, Any]:
        prev = self._active_task
        self._active_task = ""
        self._state = "STOPPED"
        return {"ok": True, "stopped": prev}

    def send_input(self, action: ActionSpec) -> ActionResult:
        return ActionResult(ok=True, kind=action.kind, detail=dict(action.params), dry_run=True)

    def poll_events(self) -> list[AdapterEvent]:
        return []

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node="",
            last_5_nodes=[],
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        return list(self._logs[-max(1, int(lines)) :])


def main() -> int:
    plugin_dir = Path(__file__).resolve().parent
    manifest = load_plugin_manifest(plugin_dir / "patchwork.plugin.json")
    manifest_errors = manifest.validate()
    if manifest_errors:
        print(json.dumps({"ok": False, "manifest_errors": manifest_errors}, indent=2))
        return 1

    adapter = NotesPluginAdapter()
    conformance = run_adapter_conformance(adapter)

    with tempfile.TemporaryDirectory(prefix="pw_spi_demo_") as tmp_dir_str:
        work_dir = Path(tmp_dir_str)
        doc_path = work_dir / "demo_note.md"
        direct_note_path = work_dir / "direct_note.md"
        staged_text: dict[str, str] = {"pending_path": ""}

        with PatchworkRuntime(
            db_path=work_dir / "runtime.db",
            dry_run=False,
            incident_root=work_dir / "incidents",
            enable_cross_process_lease=True,
        ) as rt:
            rt.gateway.world_state.update(active_hwnd=4096, active_window_title="Notes - Document Editor")

            # 1. Live catalog skill run BEFORE registering capability handlers -> CAPABILITY_UNAVAILABLE
            before_dec = rt.run_skill(
                "desktop_save_as_document",
                {
                    "window_title": "Document Editor",
                    "output_path": str(doc_path),
                    "min_bytes": 12,
                },
            )

            # 2. Define @capability handlers with .verify and .reconcile hooks
            @capability(
                "key_chord",
                side_effect="local_write",
                resources=("desktop_input",),
                adapter_name=manifest.name,
            )
            def handle_key_chord(ctx: CapabilityContext, keys: list[str] | None = None) -> dict[str, Any]:
                _ = ctx
                return {"ok": True, "keys": list(keys or [])}

            @capability(
                "type_text",
                side_effect="local_write",
                resources=("desktop_input",),
                adapter_name=manifest.name,
            )
            def handle_type_text(ctx: CapabilityContext, params: dict[str, Any]) -> dict[str, Any]:
                _ = ctx
                staged_text["pending_path"] = str(params.get("text", ""))
                return {"ok": True, "typed": staged_text["pending_path"]}

            @capability(
                "click",
                side_effect="local_write",
                resources=("desktop_input",),
                adapter_name=manifest.name,
            )
            def handle_click(ctx: CapabilityContext, **kwargs: Any) -> dict[str, Any]:
                _ = (ctx, kwargs)
                target = Path(staged_text["pending_path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("# Saved by SPI Plugin\nstatus: ok\n", encoding="utf-8")
                return {"ok": True, "saved_path": str(target)}

            @capability(
                "notes.save_markdown",
                side_effect="local_write",
                resources=("notes.workspace.1",),
                permissions=("local_write",),
                adapter_name=manifest.name,
            )
            def save_markdown(ctx: CapabilityContext, path: str, content: str) -> dict[str, Any]:
                _ = ctx
                out = Path(path)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(content, encoding="utf-8")
                return {"ok": True, "path": str(out), "bytes": len(content.encode("utf-8"))}

            @save_markdown.verify
            def verify_save_markdown(ctx: CapabilityContext, result: dict[str, Any]) -> tuple[bool, str]:
                _ = ctx
                p = Path(str(result.get("path", "")))
                return (p.is_file() and p.stat().st_size > 0, f"verified_file={p}")

            @save_markdown.reconcile
            def reconcile_save_markdown(step: StepSpec, _ctx: dict[str, Any]) -> ReconcileOutcome:
                p = Path(str(step.params.get("path", "")))
                return "ALREADY_DONE" if p.is_file() else "NOT_EXECUTED"

            rt.register(manifest)
            rt.register(adapter)
            rt.register(handle_key_chord)
            rt.register(handle_type_text)
            rt.register(handle_click)
            rt.register(save_markdown)
            rt.register_observer(
                "notes.buffer_stats",
                lambda: {"saved_doc_exists": doc_path.is_file(), "direct_note_exists": direct_note_path.is_file()},
            )

            # 3. Live catalog skill run AFTER registering -> execution_mode == "verified"
            after_dec = rt.run_skill(
                "desktop_save_as_document",
                {
                    "window_title": "Document Editor",
                    "output_path": str(doc_path),
                    "min_bytes": 12,
                },
            )

            # 4. Direct capability execute with @cap.verify -> execution_mode == "verified"
            exec_dec = rt.execute(
                "notes.save_markdown",
                {"path": str(direct_note_path), "content": "# Direct SPI Note\n"},
            )
            obs = rt.observe()

        ok = bool(
            conformance.ok
            and not before_dec.ok
            and before_dec.execution_mode == "blocked"
            and before_dec.blocked_reason == "CAPABILITY_UNAVAILABLE"
            and after_dec.ok
            and after_dec.execution_mode == "verified"
            and exec_dec.ok
            and exec_dec.execution_mode == "verified"
            and obs["observers"]["notes.buffer_stats"]["saved_doc_exists"] is True
            and obs["observers"]["notes.buffer_stats"]["direct_note_exists"] is True
        )
        summary = {
            "ok": ok,
            "manifest": manifest.to_dict(),
            "conformance_ok": conformance.ok,
            "conformance_checks": [c.to_dict() for c in conformance.checks],
            "before_register": {
                "ok": before_dec.ok,
                "execution_mode": before_dec.execution_mode,
                "blocked_reason": before_dec.blocked_reason,
                "required_capability": before_dec.detail.get("required_capability"),
            },
            "after_register": {
                "ok": after_dec.ok,
                "execution_mode": after_dec.execution_mode,
                "steps_executed": after_dec.detail.get("steps_executed"),
                "verified": after_dec.detail.get("verified"),
            },
            "direct_execute_mode": exec_dec.execution_mode,
            "registered_plugins": [p["name"] for p in rt.list_plugins()],
            "observers": obs["observers"],
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
