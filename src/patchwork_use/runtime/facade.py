"""Stable thin 8-verb public SDK facade (:class:`PatchworkRuntime`).

Wires together :class:`CrossProcessLeaseStore`, :class:`ActionGateway`,
:class:`TaskEngine`, :class:`OutcomeVerifier`, bundled ``skills_catalog/``,
and default closed-loop task handlers behind 8 ergonomic methods:
``observe``, ``inspect``, ``execute``, ``verify``, ``run_skill``,
``submit_task``, ``resume_task``, and ``cancel``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import tempfile
from typing import Any, Literal, cast
import uuid

from ..adapters.base import SkillAdapter
from ..adapters.win32_desktop import Win32DesktopAdapter
from ..capabilities.cli_pack import CliCapabilityAdapter
from ..core.gateway import ActionGateway, ActionIntent, GatewayDecision, PRIORITY_HUMAN
from ..core.policy import ActionSideEffect, SecurityPolicyEngine, TrustLevel
from ..core.protocol import ActionSpec
from ..skills.compiler import SkillExecutor, SkillRegistry
from ..skills.schema import ConditionSpec, ResolverSpec, SkillStep, VerifiedSkill
from ..skills.verifier import OutcomeVerificationReport, OutcomeVerifier
from .cross_process_lease import CrossProcessLeaseStore
from .default_handlers import bind_default_task_handlers, parse_condition_specs
from .task_engine import SideEffectKind, StepSpec, TaskEngine, TaskSnapshot, TaskSpec

_VALID_STEP_SIDE_EFFECTS: frozenset[str] = frozenset({"read_only", "local_write", "external_write"})


def _default_catalog_dir() -> Path:
    candidate = Path(__file__).resolve().parents[3] / "skills_catalog"
    if candidate.is_dir():
        return candidate
    return Path.cwd() / "skills_catalog"


class _RuntimeCatalogSkillProvider:
    """Bundled ``skills_catalog/`` provider used by :class:`PatchworkRuntime`."""

    def __init__(
        self,
        catalog_dir: Path,
        registry_dir: Path,
        adapter: SkillAdapter,
        gateway: ActionGateway,
    ) -> None:
        self.catalog_dir = catalog_dir
        self.adapter = adapter
        self.gateway = gateway
        self.registry = SkillRegistry(registry_dir)
        self.registry.load_catalog_dir(catalog_dir)

    def list_skills(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for skill in self.registry.list_skills():
            seen.add(skill.skill_id)
            data = skill.to_dict()
            data["source"] = "skills_catalog"
            items.append(data)
        for name in self.adapter.list_skills():
            if name not in seen:
                seen.add(name)
                items.append({"skill_id": name, "name": name, "source": "builtin_adapter"})
        return items

    def run_skill(self, skill_id: str, params: dict[str, Any]) -> dict[str, Any]:
        skill: VerifiedSkill | None = self.registry.get(skill_id)
        if skill is None:
            res = self.adapter.run_skill(skill_id, params)
            return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

        snap = self.gateway.world_state.snapshot()
        resolved = skill.resolve_parameter_values(params)
        exec_ctx: dict[str, Any] = {
            "window_title": snap.active_window_title or str(resolved.get("window_title", "")),
            "exit_code": 0,
            "visible_selectors": {"body"},
        }
        raw_ctx = params.get("_context")
        if isinstance(raw_ctx, dict):
            exec_ctx.update(raw_ctx)

        executed_steps: list[dict[str, Any]] = []

        def _resolve_det(
            _step: SkillStep,
            resolver: ResolverSpec,
            _ctx: dict[str, Any],
        ) -> dict[str, Any] | None:
            if resolver.type in {"uia", "dom", "template", "ocr", "direct"}:
                return {"resolver": resolver.type, **dict(resolver.params)}
            return None

        def _run_step(
            step: SkillStep,
            target: dict[str, Any] | None,
            _ctx: dict[str, Any],
        ) -> bool:
            executed_steps.append(
                {
                    "step_id": step.step_id,
                    "action": step.action,
                    "resolver": target.get("resolver") if isinstance(target, dict) else "direct",
                }
            )
            return True

        executor = SkillExecutor(step_runner=_run_step, resolver_fn=_resolve_det)
        exec_res = executor.execute(skill, params=params, context=exec_ctx, allow_self_heal=False)
        return {
            "ok": exec_res.ok,
            "provider": "skills_catalog",
            "skill_id": skill.skill_id,
            "version": skill.version,
            "steps_executed": exec_res.steps_executed,
            "executed_steps": executed_steps,
            "reason": exec_res.reason,
        }


class PatchworkRuntime:
    """Thin 8-verb public SDK facade over gateway, durable tasks, skills, and verification."""

    def __init__(
        self,
        *,
        db_path: Path | str = ":memory:",
        dry_run: bool = True,
        policy_engine: SecurityPolicyEngine | None = None,
        adapter: SkillAdapter | None = None,
        incident_root: Path | None = None,
        enable_cross_process_lease: bool = True,
    ) -> None:
        self.db_path: Path | str = db_path
        self.dry_run: bool = bool(dry_run)
        self.incident_root: Path = (
            Path(incident_root)
            if incident_root is not None
            else Path(tempfile.gettempdir()) / "patchwork_use" / "incidents"
        )
        self.cross_process_lease: CrossProcessLeaseStore | None = None
        if str(db_path) != ":memory:" and enable_cross_process_lease:
            self.cross_process_lease = CrossProcessLeaseStore(Path(db_path).parent / "leases.db")

        self.gateway: ActionGateway = ActionGateway(
            dry_run=self.dry_run,
            policy_engine=policy_engine,
            cross_process_lease=self.cross_process_lease,
        )
        self.task_engine: TaskEngine = TaskEngine(db_path)
        self.outcome_verifier: OutcomeVerifier = OutcomeVerifier()
        self.adapter: SkillAdapter = (
            adapter if adapter is not None else Win32DesktopAdapter(dry_run=self.dry_run)
        )
        self.cli_adapter: CliCapabilityAdapter = CliCapabilityAdapter(
            dry_run=self.dry_run,
            policy_engine=self.gateway.policy_engine,
        )

        catalog_dir = _default_catalog_dir()
        if catalog_dir.is_dir():
            self.skill_provider: Any = _RuntimeCatalogSkillProvider(
                catalog_dir=catalog_dir,
                registry_dir=self.incident_root.parent / "skills_registry",
                adapter=self.adapter,
                gateway=self.gateway,
            )
        else:
            self.skill_provider = None

        bind_default_task_handlers(
            self.task_engine,
            self.gateway,
            adapter=self.adapter,
            skill_provider=self.skill_provider,
            outcome_verifier=self.outcome_verifier,
            dry_run=self.dry_run,
            cli_adapter=self.cli_adapter,
            overwrite=False,
        )

    def observe(self) -> dict[str, Any]:
        """1/8: Return current world state, adapter status, and lease info."""
        status = self.adapter.get_status()
        out: dict[str, Any] = {
            "ok": True,
            "world_state": self.gateway.world_state.to_dict(),
            "adapter_status": {
                "adapter": status.adapter,
                "state": status.state,
                "active_task": status.active_task,
                "last_node": status.last_node,
                "supports_background": status.supports_background,
                "pid": status.pid,
            },
            "active_owner": self.gateway.lease_manager.active_owner(),
            "lease_epoch": self.gateway.lease_manager.epoch,
            "dry_run": self.dry_run or self.gateway.dry_run,
        }
        if self.cross_process_lease is not None:
            out["cross_process_lease"] = self.cross_process_lease.snapshot()
        return out

    def inspect(self, window_title: str = "", *, max_events: int = 20) -> dict[str, Any]:
        """2/8: Capture frame/SoM boxes from the adapter and recent gateway events."""
        if window_title:
            self.gateway.world_state.update(active_window_title=str(window_title))
        snap = self.gateway.world_state.snapshot()
        frame = self.adapter.grab_frame_som()
        frame_info: dict[str, Any] | None = None
        som_boxes: list[dict[str, Any]] = []
        if frame is not None:
            frame_info = {
                "timestamp_ms": frame.timestamp_ms,
                "source_label": frame.source_label,
                "width": frame.width,
                "height": frame.height,
            }
            som_boxes = [box.to_dict() for box in frame.som_boxes]
        limit = max(1, min(200, int(max_events)))
        return {
            "ok": True,
            "active_hwnd": snap.active_hwnd,
            "active_window_title": snap.active_window_title,
            "world_revision": snap.revision,
            "frame": frame_info,
            "som_boxes": som_boxes,
            "recent_events": [dict(ev) for ev in snap.recent_events[-limit:]],
        }

    def execute(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        target: str = "",
        action_id: str | None = None,
        side_effect: ActionSideEffect = "read_only",
        trust_level: TrustLevel = "system",
        approval_token: str | None = None,
        context_texts: list[str] | None = None,
        lease_id: str | None = None,
        lease_epoch: int | None = None,
        expected_hwnd: int | None = None,
        dry_run: bool | None = None,
        structured_box_norm: tuple[int, int, int, int] | None = None,
        visual_box_norm: tuple[int, int, int, int] | None = None,
    ) -> GatewayDecision:
        """3/8: Execute a desktop action strictly gated through :class:`ActionGateway`."""
        action_params = dict(params or {})
        eff_dry: bool | None = True if (self.dry_run or bool(dry_run)) else None
        intent = ActionIntent(
            action_id=action_id or f"rt_{uuid.uuid4().hex[:10]}",
            source="runtime_facade",
            capability=f"computer.{action}",
            target=target,
            arguments=action_params,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            expected_hwnd=expected_hwnd,
            dry_run=eff_dry,
            trust_level=trust_level,
            side_effect=side_effect,
            approval_token=approval_token,
            context_texts=list(context_texts or []),
            structured_box_norm=structured_box_norm,
            visual_box_norm=visual_box_norm,
        )

        def _exec() -> dict[str, Any]:
            res = self.adapter.send_input(ActionSpec(kind=cast(Any, action), params=action_params))
            return {
                "ok": res.ok,
                "kind": res.kind,
                "detail": dict(res.detail),
                "dry_run": res.dry_run,
            }

        return self.gateway.dispatch(intent, _exec)

    def verify(
        self,
        conditions: Sequence[ConditionSpec | dict[str, Any]],
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> OutcomeVerificationReport:
        """4/8: Evaluate machine-verifiable outcome conditions via :class:`OutcomeVerifier`."""
        parsed = parse_condition_specs(conditions)
        ctx = dict(context or {})
        ctx.setdefault("window_title", self.gateway.world_state.snapshot().active_window_title)
        return self.outcome_verifier.verify_all(parsed, params=params, context=ctx)

    def run_skill(
        self,
        skill_id: str,
        params: dict[str, Any] | None = None,
        dry_run: bool | None = None,
        *,
        side_effect: ActionSideEffect = "read_only",
        trust_level: TrustLevel = "system",
        approval_token: str | None = None,
        context_texts: list[str] | None = None,
        lease_id: str | None = None,
        lease_epoch: int | None = None,
    ) -> GatewayDecision:
        """5/8: Execute a catalog or adapter skill gated through :class:`ActionGateway`."""
        skill_params = dict(params or {})
        eff_dry: bool | None = True if (self.dry_run or bool(dry_run)) else None
        intent = ActionIntent(
            action_id=f"rt_skill_{uuid.uuid4().hex[:10]}",
            source="runtime_facade",
            capability="skill.run",
            target=skill_id,
            arguments=skill_params,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            dry_run=eff_dry,
            trust_level=trust_level,
            side_effect=side_effect,
            approval_token=approval_token,
            context_texts=list(context_texts or []),
        )

        def _exec() -> dict[str, Any]:
            if self.skill_provider is not None and hasattr(self.skill_provider, "run_skill"):
                res = self.skill_provider.run_skill(skill_id, skill_params)
            else:
                res = self.adapter.run_skill(skill_id, skill_params)
            return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

        return self.gateway.dispatch(intent, _exec)

    def submit_task(
        self,
        goal: str,
        steps: Sequence[StepSpec | dict[str, Any]],
        *,
        task_id: str | None = None,
        mission_id: str = "default",
        metadata: dict[str, Any] | None = None,
        run_now: bool = False,
    ) -> TaskSnapshot:
        """6/8: Submit a durable multi-step task to SQLite WAL :class:`TaskEngine`."""
        tid = task_id or f"task_{uuid.uuid4().hex[:10]}"
        parsed_steps: list[StepSpec] = []
        for idx, item in enumerate(steps):
            if isinstance(item, StepSpec):
                parsed_steps.append(item)
            else:
                se_raw = str(item.get("side_effect", "read_only"))
                se: SideEffectKind = (
                    cast(SideEffectKind, se_raw) if se_raw in _VALID_STEP_SIDE_EFFECTS else "read_only"
                )
                parsed_steps.append(
                    StepSpec(
                        step_id=str(item.get("step_id") or f"step_{idx + 1}"),
                        action=str(item["action"]),
                        params=dict(item["params"]) if isinstance(item.get("params"), dict) else {},
                        operation_id=str(item.get("operation_id", "")),
                        side_effect=se,
                        preconditions=[str(p) for p in (item.get("preconditions") or [])],
                        postconditions=[str(p) for p in (item.get("postconditions") or [])],
                        max_attempts=int(item.get("max_attempts", 2)),
                        reconcile_before_retry=bool(item.get("reconcile_before_retry", True)),
                    )
                )
        snap = self.task_engine.submit(
            TaskSpec(
                task_id=tid,
                goal=goal,
                steps=parsed_steps,
                mission_id=mission_id,
                metadata=dict(metadata or {}),
            )
        )
        if run_now:
            snap = self.task_engine.resume(tid)
        return snap

    def resume_task(self, task_id: str, *, max_ticks: int = 100) -> TaskSnapshot:
        """7/8: Resume a persisted durable task from its latest SQLite WAL checkpoint."""
        return self.task_engine.resume(task_id, max_ticks=max_ticks)

    def cancel(
        self,
        target_id: str,
        kind: Literal["task", "call"] = "task",
        reason: str = "CANCELLED_BY_CALLER",
    ) -> dict[str, Any]:
        """8/8: Cancel a durable task or an in-flight gateway call token."""
        if kind == "call":
            was_registered = self.gateway.cancel_call(target_id)
            return {
                "ok": True,
                "kind": "call",
                "target_id": target_id,
                "was_registered": was_registered,
                "reason": reason,
            }
        snap = self.task_engine.cancel(target_id, reason=reason)
        revoked = self.gateway.lease_manager.revoke_all_below(PRIORITY_HUMAN)
        self.gateway.cancel_call(target_id)
        return {
            "ok": True,
            "kind": "task",
            "task": snap.to_dict(),
            "revoked_leases": revoked,
            "lease_epoch": self.gateway.lease_manager.epoch,
        }

    def close(self) -> None:
        """Close owned SQLite WAL handles cleanly."""
        self.task_engine.close()
        if self.cross_process_lease is not None:
            self.cross_process_lease.close()

    def __enter__(self) -> PatchworkRuntime:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


__all__ = [
    "PatchworkRuntime",
]
