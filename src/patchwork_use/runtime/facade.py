"""Stable thin 8-verb public SDK facade (:class:`PatchworkRuntime`).

Wires together :class:`CrossProcessLeaseStore`, :class:`ActionGateway`,
:class:`TaskEngine`, :class:`OutcomeVerifier`, :class:`CapabilityRegistry`,
bundled ``skills_catalog/``, SPI ``@capability``/``PluginManifest``/``ObserverHook``,
and default closed-loop task handlers behind 8 ergonomic methods:
``observe``, ``inspect``, ``execute``, ``verify``, ``run_skill``,
``submit_task``, ``resume_task``, and ``cancel``.
"""

from __future__ import annotations

import inspect
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, Self, cast

from ..adapters.base import SkillAdapter
from ..adapters.win32_desktop import Win32DesktopAdapter
from ..capabilities.cli_pack import CliCapabilityAdapter
from ..capabilities.registry import (
    TIER_P3_VERIFIED_SKILL,
    CapabilityProviderEntry,
    CapabilityRegistry,
)
from ..core.gateway import PRIORITY_HUMAN, ActionGateway, ActionIntent, GatewayDecision
from ..core.policy import ActionSideEffect, SecurityPolicyEngine, TrustLevel
from ..core.protocol import ActionSpec
from ..kernel.paths import is_unc_or_device_path
from ..skills.compiler import SkillRegistry
from ..skills.schema import SkillStep, VerifiedSkill, render_params
from ..skills.verifier import OutcomeVerificationReport, OutcomeVerifier
from ..spi.decorators import (
    CapabilityCallable,
    CapabilityContext,
    CapabilitySpec,
    ObserverHook,
    invoke_capability_handler,
    invoke_capability_verifier,
)
from ..spi.manifest import PluginManifest
from .cross_process_lease import CrossProcessLeaseStore
from .default_handlers import bind_default_task_handlers, parse_condition_specs
from .task_engine import ReconcileOutcome, SideEffectKind, StepSpec, TaskEngine, TaskSnapshot, TaskSpec

_VALID_STEP_SIDE_EFFECTS: frozenset[str] = frozenset({"read_only", "local_write", "external_write"})
_BUILTIN_TASK_ACTIONS: frozenset[str] = frozenset(
    {
        "computer_observe",
        "computer_execute",
        "skill_run",
        "cli_run",
        "verify_outcome",
        "write_artifact",
        "wait",
        "noop",
    }
)


def _default_catalog_dir() -> Path:
    candidate = Path(__file__).resolve().parents[3] / "skills_catalog"
    if candidate.is_dir():
        return candidate
    return Path.cwd() / "skills_catalog"


def serialize_verification_report(report: OutcomeVerificationReport | None) -> dict[str, Any] | None:
    """Convert an :class:`OutcomeVerificationReport` into a JSON-serializable dict."""
    if report is None:
        return None
    return {
        "ok": report.ok,
        "summary": report.summary,
        "checks": [
            {
                "kind": chk.kind,
                "ok": chk.ok,
                "detail": chk.detail,
                "evidence": dict(chk.evidence),
            }
            for chk in report.checks
        ],
    }


def invoke_skill_provider_compat(
    provider: Any,
    skill_id: str,
    params: dict[str, Any],
    *,
    dry_run: bool,
    trust_level: TrustLevel = "system",
    approval_token: str | None = None,
    context_texts: Sequence[str] = (),
    lease_id: str | None = None,
    lease_epoch: int | None = None,
) -> Any:
    """Call ``provider.run_skill`` passing ``dry_run``/context kwargs only when accepted."""
    fn = provider.run_skill
    optional_kwargs: dict[str, Any] = {
        "dry_run": dry_run,
        "trust_level": trust_level,
        "approval_token": approval_token,
        "context_texts": list(context_texts),
        "lease_id": lease_id,
        "lease_epoch": lease_epoch,
    }
    accepted: dict[str, Any] = {}
    try:
        sig = inspect.signature(fn)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if has_var_kw:
            accepted = optional_kwargs
        else:
            for k, v in optional_kwargs.items():
                if k in sig.parameters:
                    accepted[k] = v
    except (TypeError, ValueError):
        accepted = {}
    return fn(skill_id, params, **accepted)


def _step_resolver_label(step: SkillStep) -> str:
    if step.target is not None and step.target.resolvers:
        for r in step.target.resolvers:
            if r.type in {"uia", "dom", "template", "ocr", "direct"}:
                return r.type
        return step.target.resolvers[0].type
    return "direct"


def _merge_step_context(exec_ctx: dict[str, Any], payload: Any) -> None:
    if not isinstance(payload, dict):
        return
    for key in ("window_title", "exit_code", "visible_selectors", "db_changed_tables", "frame_before", "frame_after"):
        if key in payload:
            exec_ctx[key] = payload[key]
    if (
        "exit_code" not in payload
        and "returncode" in payload
        and not payload.get("simulated")
        and not payload.get("dry_run")
    ):
        rc = payload["returncode"]
        if isinstance(rc, int) and not isinstance(rc, bool):
            exec_ctx["exit_code"] = rc
    nested_res = payload.get("result")
    if isinstance(nested_res, dict):
        _merge_step_context(exec_ctx, nested_res)


_FILE_CONDITION_KINDS: frozenset[str] = frozenset(
    {"file_exists", "file_nonempty", "json_valid", "csv_columns"}
)


def _snapshot_postcondition_file_states(
    conditions: Sequence[Any],
    resolved_params: dict[str, Any],
) -> dict[str, tuple[int, int] | None]:
    states: dict[str, tuple[int, int] | None] = {}
    for cond in conditions:
        if getattr(cond, "kind", "") not in _FILE_CONDITION_KINDS:
            continue
        rendered = render_params(getattr(cond, "params", {}), resolved_params)
        if not isinstance(rendered, dict):
            continue
        raw_p = str(rendered.get("path", "")).strip()
        if not raw_p or is_unc_or_device_path(raw_p):
            continue
        p_obj = Path(raw_p)
        p_key = str(p_obj.resolve(strict=False))
        if p_obj.is_file():
            try:
                st = p_obj.stat()
                states[p_key] = (int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                states[p_key] = None
        else:
            states[p_key] = None
    return states


def _find_matching_spec(
    entries: list[CapabilityProviderEntry],
    chosen_adapter: Any,
    chosen_tier: Any,
) -> CapabilitySpec | None:
    for entry in entries:
        if entry.adapter_name == chosen_adapter and entry.tier == chosen_tier:
            spec = getattr(entry.handler, "_capability_spec", None)
            if isinstance(spec, CapabilitySpec):
                return spec
    if entries:
        spec = getattr(entries[0].handler, "_capability_spec", None)
        if isinstance(spec, CapabilitySpec):
            return spec
    return None


def execute_catalog_skill(
    *,
    skill: VerifiedSkill | None,
    skill_id: str,
    params: dict[str, Any],
    adapter: SkillAdapter,
    gateway: ActionGateway,
    capability_registry: CapabilityRegistry | None,
    verifier: OutcomeVerifier,
    dry_run: bool | None = None,
    trust_level: TrustLevel = "system",
    approval_token: str | None = None,
    context_texts: Sequence[str] = (),
    lease_id: str | None = None,
    lease_epoch: int | None = None,
) -> dict[str, Any]:
    """Execute a catalog :class:`VerifiedSkill` or capability/adapter skill without fake bypasses."""
    effective_dry_run = bool(gateway.dry_run or (bool(dry_run) if dry_run is not None else False))

    if skill is None:
        if capability_registry is not None:
            cap_entries = capability_registry.resolve(skill_id)
            if cap_entries:
                if effective_dry_run:
                    return {
                        "ok": True,
                        "execution_mode": "simulated",
                        "simulated": True,
                        "executed": False,
                        "verified": False,
                        "provider": "capability_registry",
                        "skill_id": skill_id,
                    }
                top_spec = getattr(cap_entries[0].handler, "_capability_spec", None)
                se: ActionSideEffect = (
                    top_spec.side_effect if isinstance(top_spec, CapabilitySpec) else "local_write"
                )
                res_keys: tuple[str, ...] = (
                    top_spec.resources if isinstance(top_spec, CapabilitySpec) else ()
                )
                act_id = f"cap_skill_{uuid.uuid4().hex[:10]}"

                def _invoke_cap() -> dict[str, Any]:
                    inv = capability_registry.invoke(skill_id, dict(params))
                    if not inv.get("ok", False):
                        return {
                            "ok": False,
                            "execution_mode": "executed",
                            "reason": inv.get("reason", "CAPABILITY_FAILED"),
                            **inv,
                        }
                    matched = _find_matching_spec(
                        cap_entries,
                        inv.get("chosen_adapter"),
                        inv.get("chosen_tier"),
                    )
                    inner = inv.get("result")
                    inner_dict = dict(inner) if isinstance(inner, dict) else {"ok": True, "result": inner}
                    if matched is not None and matched.verifier is not None:
                        ctx_obj = CapabilityContext(
                            runtime_dry_run=False,
                            world_state=gateway.world_state.to_dict(),
                            action_id=act_id,
                            params=dict(params),
                        )
                        v_ok, v_detail = invoke_capability_verifier(matched.verifier, ctx_obj, inner_dict)
                        return {
                            **inv,
                            "result": inner_dict,
                            "ok": v_ok,
                            "verified": v_ok,
                            "verification_detail": v_detail,
                            "reason": "" if v_ok else (v_detail or "CAPABILITY_VERIFICATION_FAILED"),
                            "execution_mode": "verified" if v_ok else "executed",
                        }
                    return {**inv, "execution_mode": "executed"}

                dec = gateway.dispatch(
                    ActionIntent(
                        action_id=act_id,
                        source="skill_provider",
                        capability=skill_id,
                        target=skill_id,
                        arguments=dict(params),
                        lease_id=lease_id,
                        lease_epoch=lease_epoch,
                        trust_level=trust_level,
                        side_effect=se,
                        approval_token=approval_token,
                        context_texts=list(context_texts),
                        resources=res_keys,
                    ),
                    _invoke_cap,
                )
                out_detail = dict(dec.detail)
                out_detail.setdefault("ok", dec.ok)
                out_detail.setdefault("execution_mode", dec.execution_mode)
                return out_detail

        res = adapter.run_skill(skill_id, params)
        return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

    if effective_dry_run:
        sim_steps: list[dict[str, Any]] = [
            {
                "step_id": step.step_id,
                "action": step.action,
                "resolver": _step_resolver_label(step),
                "simulated": True,
            }
            for step in skill.steps
        ]
        return {
            "ok": True,
            "execution_mode": "simulated",
            "simulated": True,
            "executed": False,
            "verified": False,
            "provider": "skills_catalog",
            "skill_id": skill.skill_id,
            "version": skill.version,
            "status": skill.status,
            "steps_executed": len(sim_steps),
            "executed_steps": sim_steps,
            "cloud_calls": 0,
            "verification": None,
            "reason": "Simulated in dry_run mode.",
        }

    # Live execution path
    snap = gateway.world_state.snapshot()
    initial_window_title = snap.active_window_title
    resolved = skill.resolve_parameter_values(params)
    exec_ctx: dict[str, Any] = {
        "window_title": initial_window_title,
    }
    t0 = time.perf_counter()
    if skill.preconditions:
        pre_report = verifier.verify_all(skill.preconditions, params=resolved, context=exec_ctx)
        if not pre_report.ok:
            return {
                "ok": False,
                "execution_mode": "blocked",
                "simulated": False,
                "executed": False,
                "verified": False,
                "provider": "skills_catalog",
                "skill_id": skill.skill_id,
                "version": skill.version,
                "status": skill.status,
                "steps_executed": 0,
                "executed_steps": [],
                "cloud_calls": 0,
                "verification": serialize_verification_report(pre_report),
                "reason": f"Preconditions failed: {pre_report.summary}",
            }

    started_at_ns = time.time_ns()
    preexisting_file_states = _snapshot_postcondition_file_states(skill.postconditions, resolved)

    executed_steps: list[dict[str, Any]] = []
    adapter_caps = set(adapter.capabilities()) | set(adapter.list_skills())

    for step in skill.steps:
        rendered = render_params(step.params, resolved)
        step_params = dict(rendered) if isinstance(rendered, dict) else {}

        entries = capability_registry.resolve(step.action) if capability_registry is not None else []
        in_adapter = step.action in adapter_caps

        if not entries and not in_adapter:
            out_unavail: dict[str, Any] = {
                "ok": False,
                "execution_mode": "blocked",
                "reason": "CAPABILITY_UNAVAILABLE",
                "required_capability": step.action,
                "step_id": step.step_id,
                "skill_id": skill.skill_id,
                "steps_executed": len(executed_steps),
                "executed_steps": executed_steps,
            }
            tracker = getattr(gateway, "promotion_tracker", None)
            if tracker is not None:
                hint = tracker.record_intent(
                    capability=step.action,
                    target=skill.skill_id,
                    arguments=step_params,
                    blocked_reason="CAPABILITY_UNAVAILABLE",
                    detail=out_unavail,
                )
                if hint is not None:
                    out_unavail["skill_promotion_hint"] = hint.to_dict()
            return out_unavail

        step_action_id = f"skill_{skill.skill_id}_{step.step_id}_{uuid.uuid4().hex[:8]}"
        if entries:
            assert capability_registry is not None
            top_spec = getattr(entries[0].handler, "_capability_spec", None)
            step_side_effect: ActionSideEffect = (
                top_spec.side_effect if isinstance(top_spec, CapabilitySpec) else "local_write"
            )
            step_resources: tuple[str, ...] = (
                top_spec.resources if isinstance(top_spec, CapabilitySpec) else ()
            )

            def _run_registry_step(
                *,
                _action: str = step.action,
                _params: dict[str, Any] = step_params,
                _entries: list[CapabilityProviderEntry] = entries,
                _aid: str = step_action_id,
            ) -> dict[str, Any]:
                assert capability_registry is not None
                inv = capability_registry.invoke(_action, dict(_params))
                if not inv.get("ok", False):
                    return {
                        "ok": False,
                        "reason": str(inv.get("reason", "CAPABILITY_FAILED")),
                        **inv,
                    }
                matched_spec = _find_matching_spec(
                    _entries,
                    inv.get("chosen_adapter"),
                    inv.get("chosen_tier"),
                )
                inner = inv.get("result")
                inner_dict = dict(inner) if isinstance(inner, dict) else {"ok": True, "result": inner}
                if matched_spec is not None and matched_spec.verifier is not None:
                    ctx_obj = CapabilityContext(
                        runtime_dry_run=False,
                        world_state=gateway.world_state.to_dict(),
                        action_id=_aid,
                        params=dict(_params),
                    )
                    v_ok, v_detail = invoke_capability_verifier(matched_spec.verifier, ctx_obj, inner_dict)
                    if not v_ok:
                        return {
                            "ok": False,
                            "reason": v_detail or "CAPABILITY_VERIFICATION_FAILED",
                            "verified": False,
                            "verification_detail": v_detail,
                            "chosen_tier": inv.get("chosen_tier"),
                            "chosen_adapter": inv.get("chosen_adapter"),
                            "result": inner_dict,
                        }
                return {
                    "ok": True,
                    "provider": "capability_registry",
                    "chosen_tier": inv.get("chosen_tier"),
                    "chosen_adapter": inv.get("chosen_adapter"),
                    "result": inner_dict,
                }

            step_executor = _run_registry_step
        else:
            step_side_effect = "local_write"
            step_resources = ()

            def _run_adapter_step(
                *,
                _action: str = step.action,
                _params: dict[str, Any] = step_params,
            ) -> dict[str, Any]:
                raw_res = adapter.run_skill(_action, dict(_params))
                return dict(raw_res) if isinstance(raw_res, dict) else {"ok": True, "result": raw_res}

            step_executor = _run_adapter_step

        step_intent = ActionIntent(
            action_id=step_action_id,
            source="skill_step",
            capability=step.action,
            target=step.target.target_id if step.target is not None else step.step_id,
            arguments=step_params,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            dry_run=None,
            trust_level=trust_level,
            side_effect=step_side_effect,
            approval_token=approval_token,
            context_texts=list(context_texts),
            resources=step_resources,
        )
        step_decision = gateway.dispatch(step_intent, step_executor)
        if not step_decision.ok:
            is_blocked = (not step_decision.executed) or step_decision.execution_mode == "blocked"
            return {
                "ok": False,
                "execution_mode": "blocked" if is_blocked else "executed",
                "reason": step_decision.blocked_reason or "STEP_FAILED",
                "skill_id": skill.skill_id,
                "step_id": step.step_id,
                "steps_executed": len(executed_steps),
                "executed_steps": executed_steps,
                "detail": dict(step_decision.detail),
            }

        _merge_step_context(exec_ctx, step_decision.detail)
        executed_steps.append(
            {
                "step_id": step.step_id,
                "action": step.action,
                "executed": True,
                "chosen_adapter": step_decision.detail.get("chosen_adapter", adapter.name if in_adapter else ""),
                "chosen_tier": step_decision.detail.get("chosen_tier"),
            }
        )

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    if skill.postconditions:
        if exec_ctx.get("window_title") == initial_window_title:
            latest_title = gateway.world_state.snapshot().active_window_title
            if latest_title:
                exec_ctx["window_title"] = latest_title
        post_ctx: dict[str, Any] = {
            **exec_ctx,
            "started_at_ns": started_at_ns,
            "_preexisting_file_states": preexisting_file_states,
        }
        ver_report = verifier.verify_all(skill.postconditions, params=resolved, context=post_ctx)
        ver_dict = serialize_verification_report(ver_report)
        if ver_report.ok:
            ok = True
            execution_mode: Literal["simulated", "executed", "verified", "blocked"] = "verified"
            verified = True
            reason = ver_report.summary
        else:
            ok = False
            execution_mode = "executed"
            verified = False
            reason = f"Postconditions failed: {ver_report.summary}"
    else:
        ver_dict = None
        ok = True
        execution_mode = "executed"
        verified = False
        reason = "Executed all steps (no postconditions)."

    return {
        "ok": ok,
        "execution_mode": execution_mode,
        "simulated": False,
        "executed": True,
        "verified": verified,
        "provider": "skills_catalog",
        "skill_id": skill.skill_id,
        "version": skill.version,
        "status": skill.status,
        "steps_executed": len(executed_steps),
        "executed_steps": executed_steps,
        "cloud_calls": 0,
        "latency_ms": latency_ms,
        "verification": ver_dict,
        "reason": reason,
    }


class _RuntimeCatalogSkillProvider:
    """Bundled ``skills_catalog/`` provider used by :class:`PatchworkRuntime`."""

    def __init__(
        self,
        catalog_dir: Path,
        registry_dir: Path,
        adapter: SkillAdapter,
        gateway: ActionGateway,
        capability_registry: CapabilityRegistry | None = None,
    ) -> None:
        self.catalog_dir = catalog_dir
        self.adapter = adapter
        self.gateway = gateway
        self.capability_registry: CapabilityRegistry = (
            capability_registry if capability_registry is not None else CapabilityRegistry()
        )
        self.verifier = OutcomeVerifier()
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

    def search_skills(self, query: str) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return self.list_skills()
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for skill in self.registry.search(q):
            seen.add(skill.skill_id)
            data = skill.to_dict()
            data["source"] = "skills_catalog"
            items.append(data)
        needle = q.casefold()
        for name in self.adapter.list_skills():
            if name not in seen and needle in name.casefold():
                seen.add(name)
                items.append({"skill_id": name, "name": name, "source": "builtin_adapter"})
        return items

    def run_skill(
        self,
        skill_id: str,
        params: dict[str, Any],
        *,
        dry_run: bool | None = None,
        trust_level: TrustLevel = "system",
        approval_token: str | None = None,
        context_texts: Sequence[str] = (),
        lease_id: str | None = None,
        lease_epoch: int | None = None,
    ) -> dict[str, Any]:
        skill: VerifiedSkill | None = self.registry.get(skill_id)
        return execute_catalog_skill(
            skill=skill,
            skill_id=skill_id,
            params=params,
            adapter=self.adapter,
            gateway=self.gateway,
            capability_registry=self.capability_registry,
            verifier=self.verifier,
            dry_run=dry_run,
            trust_level=trust_level,
            approval_token=approval_token,
            context_texts=context_texts,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
        )


class PatchworkRuntime:
    """Thin 8-verb public SDK facade over gateway, durable tasks, skills, SPI, and verification."""

    def __init__(
        self,
        *,
        db_path: Path | str = ":memory:",
        dry_run: bool = True,
        policy_engine: SecurityPolicyEngine | None = None,
        adapter: SkillAdapter | None = None,
        incident_root: Path | None = None,
        enable_cross_process_lease: bool = True,
        capability_registry: CapabilityRegistry | None = None,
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
        self.capability_registry: CapabilityRegistry = (
            capability_registry if capability_registry is not None else CapabilityRegistry()
        )
        self._registered_specs: dict[str, CapabilitySpec] = {}
        self._observers: dict[str, Callable[[], dict[str, Any]]] = {}
        self._plugins: list[PluginManifest] = []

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
                capability_registry=self.capability_registry,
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

    def register(self, item: Any, *, tier: int | None = None) -> Any:
        """Register a ``@capability``, ``SkillAdapter``, ``PluginManifest``, or ``ObserverHook``."""
        if isinstance(item, (CapabilityCallable, CapabilitySpec)):
            spec = item.spec if isinstance(item, CapabilityCallable) else item
            eff_tier = int(tier) if tier is not None else int(spec.tier)
            cap_key = spec.name.strip().lower()
            if not cap_key:
                raise ValueError("CapabilitySpec.name must be a non-empty string")
            self._registered_specs[cap_key] = spec

            def _cap_handler(call_params: dict[str, Any]) -> dict[str, Any]:
                ctx = CapabilityContext(
                    runtime_dry_run=bool(self.dry_run or self.gateway.dry_run),
                    world_state=self.gateway.world_state.to_dict(),
                    action_id=f"cap_{uuid.uuid4().hex[:10]}",
                    params=dict(call_params),
                )
                if isinstance(item, CapabilityCallable):
                    return item.invoke_with_context(ctx, call_params)
                return invoke_capability_handler(spec.handler, ctx, call_params)

            _cap_handler._capability_spec = spec  # type: ignore[attr-defined]
            entry = self.capability_registry.register(
                capability=spec.name,
                tier=eff_tier,
                adapter_name=spec.adapter_name,
                handler=_cap_handler,
                description=spec.description,
            )

            if spec.name not in _BUILTIN_TASK_ACTIONS:
                def _step_handler(
                    step: StepSpec,
                    _ctx: dict[str, Any],
                    *,
                    _cap_name: str = spec.name,
                    _spec: CapabilitySpec = spec,
                ) -> dict[str, Any]:
                    dec = self.execute(
                        _cap_name,
                        dict(step.params),
                        action_id=f"task_{step.step_id}_{uuid.uuid4().hex[:8]}",
                        side_effect=_spec.side_effect,
                        resources=_spec.resources,
                    )
                    if not dec.ok:
                        raise RuntimeError(f"ACTION_BLOCKED:{dec.blocked_reason}")
                    return {
                        "ok": True,
                        "executed": dec.executed,
                        "dry_run": dec.dry_run,
                        "execution_mode": dec.execution_mode,
                        "detail": dict(dec.detail),
                    }

                self.task_engine.register_handler(spec.name, _step_handler)
                if spec.reconciler is not None:
                    reconciler_fn = spec.reconciler

                    def _step_reconciler(
                        step: StepSpec,
                        ctx: dict[str, Any],
                        *,
                        _rec: Callable[..., Any] = reconciler_fn,
                    ) -> ReconcileOutcome:
                        try:
                            sig = inspect.signature(_rec)
                            pos = [
                                p
                                for p in sig.parameters.values()
                                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                            ]
                            if len(pos) == 1 and pos[0].name.lower() in {"ctx", "context", "cap_ctx"}:
                                cap_ctx = CapabilityContext(
                                    runtime_dry_run=bool(self.dry_run or self.gateway.dry_run),
                                    world_state=self.gateway.world_state.to_dict(),
                                    action_id=step.operation_id,
                                    params=dict(step.params),
                                )
                                raw_out = _rec(cap_ctx)
                            elif len(pos) == 1 and pos[0].name.lower() in {"params", "payload", "options"}:
                                raw_out = _rec(dict(step.params))
                            elif len(pos) == 0:
                                raw_out = _rec()
                            else:
                                raw_out = _rec(step, ctx)
                        except (TypeError, ValueError):
                            raw_out = _rec(step, ctx)
                        val = str(raw_out)
                        if val in ("ALREADY_DONE", "NOT_EXECUTED", "AMBIGUOUS"):
                            return cast(ReconcileOutcome, val)
                        return "AMBIGUOUS"

                    self.task_engine.register_reconciler(spec.name, _step_reconciler)

            return entry

        if isinstance(item, SkillAdapter):
            eff_tier = int(tier) if tier is not None else TIER_P3_VERIFIED_SKILL
            return self.capability_registry.register_adapter(item, eff_tier)

        if isinstance(item, PluginManifest):
            errors = item.validate()
            if errors:
                raise ValueError(f"Invalid PluginManifest {item.name!r}: {'; '.join(errors)}")
            self._plugins = [p for p in self._plugins if p.name != item.name]
            self._plugins.append(item)
            return item

        if isinstance(item, ObserverHook):
            return self.register_observer(item.name, item.fn)

        raise TypeError(f"Unsupported SPI registration object: {type(item).__name__}")

    def register_observer(self, name: str, fn: Callable[[], dict[str, Any]]) -> ObserverHook:
        """Register a read-only external state observer surfaced inside :meth:`observe`."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("observer name must be a non-empty string")
        if not callable(fn):
            raise TypeError("observer fn must be callable")
        self._observers[clean_name] = fn
        return ObserverHook(name=clean_name, fn=fn)

    def list_plugins(self) -> list[dict[str, Any]]:
        """Return serialized manifests of all plugins registered on this runtime."""
        return [p.to_dict() for p in self._plugins]

    def list_capabilities(self) -> dict[str, list[dict[str, Any]]]:
        """Return all registered capabilities with tier order and SPI metadata."""
        raw = self.capability_registry.list_capabilities()
        out: dict[str, list[dict[str, Any]]] = {}
        for cap_key, entries in raw.items():
            spec = self._registered_specs.get(cap_key)
            enriched: list[dict[str, Any]] = []
            for entry in entries:
                item = dict(entry)
                if spec is not None and entry.get("adapter_name") == spec.adapter_name:
                    item["side_effect"] = spec.side_effect
                    item["resources"] = list(spec.resources)
                    item["permissions"] = list(spec.permissions)
                    item["has_verifier"] = spec.verifier is not None
                    item["has_reconciler"] = spec.reconciler is not None
                enriched.append(item)
            out[cap_key] = enriched
        return out

    def observe(self) -> dict[str, Any]:
        """1/8: Return current world state, adapter status, observers, and lease info."""
        status = self.adapter.get_status()
        observers_out: dict[str, Any] = {}
        for obs_name, obs_fn in self._observers.items():
            try:
                raw_obs = obs_fn()
                observers_out[obs_name] = (
                    dict(raw_obs) if isinstance(raw_obs, dict) else {"ok": True, "value": raw_obs}
                )
            except Exception as exc:  # noqa: BLE001
                observers_out[obs_name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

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
            "observers": observers_out,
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
        side_effect: ActionSideEffect | None = None,
        trust_level: TrustLevel = "system",
        approval_token: str | None = None,
        context_texts: list[str] | None = None,
        lease_id: str | None = None,
        lease_epoch: int | None = None,
        expected_hwnd: int | None = None,
        dry_run: bool | None = None,
        structured_box_norm: tuple[int, int, int, int] | None = None,
        visual_box_norm: tuple[int, int, int, int] | None = None,
        resources: Sequence[str] | None = None,
    ) -> GatewayDecision:
        """3/8: Execute a registered capability or desktop action gated through :class:`ActionGateway`."""
        action_params = dict(params or {})
        cap_key = action.strip().lower()
        spec = self._registered_specs.get(cap_key)
        cap_entries = self.capability_registry.resolve(action) if spec is None else []

        eff_side_effect: ActionSideEffect = (
            side_effect
            if side_effect is not None
            else (spec.side_effect if spec is not None else "read_only")
        )
        eff_resources = tuple(
            str(r).strip()
            for r in (resources if resources is not None else (spec.resources if spec is not None else ()))
            if r and str(r).strip()
        )
        eff_capability = spec.name if spec is not None else (action if cap_entries else f"computer.{action}")
        eff_dry: bool | None = True if (self.dry_run or bool(dry_run)) else None
        act_id = action_id or f"rt_{uuid.uuid4().hex[:10]}"

        intent = ActionIntent(
            action_id=act_id,
            source="runtime_facade",
            capability=eff_capability,
            target=target,
            arguments=action_params,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            expected_hwnd=expected_hwnd,
            dry_run=eff_dry,
            trust_level=trust_level,
            side_effect=eff_side_effect,
            approval_token=approval_token,
            context_texts=list(context_texts or []),
            structured_box_norm=structured_box_norm,
            visual_box_norm=visual_box_norm,
            resources=eff_resources,
        )

        def _exec() -> dict[str, Any]:
            if spec is not None:
                inv = self.capability_registry.invoke(spec.name, dict(action_params))
                if not inv.get("ok", False):
                    return {
                        "ok": False,
                        "execution_mode": "executed",
                        "reason": str(inv.get("reason", "CAPABILITY_FAILED")),
                        **inv,
                    }
                inner = inv.get("result")
                inner_dict = dict(inner) if isinstance(inner, dict) else {"ok": True, "result": inner}
                if spec.verifier is not None:
                    ctx = CapabilityContext(
                        runtime_dry_run=False,
                        world_state=self.gateway.world_state.to_dict(),
                        action_id=act_id,
                        params=dict(action_params),
                    )
                    ver_ok, ver_detail = invoke_capability_verifier(spec.verifier, ctx, inner_dict)
                    if ver_ok:
                        return {
                            **inner_dict,
                            "ok": True,
                            "verified": True,
                            "verification_detail": ver_detail,
                            "execution_mode": "verified",
                            "chosen_tier": inv.get("chosen_tier"),
                            "chosen_adapter": inv.get("chosen_adapter"),
                        }
                    return {
                        **inner_dict,
                        "ok": False,
                        "verified": False,
                        "verification_detail": ver_detail,
                        "reason": ver_detail or "CAPABILITY_VERIFICATION_FAILED",
                        "execution_mode": "executed",
                        "chosen_tier": inv.get("chosen_tier"),
                        "chosen_adapter": inv.get("chosen_adapter"),
                    }
                return {
                    **inner_dict,
                    "ok": bool(inner_dict.get("ok", True)),
                    "execution_mode": "executed",
                    "chosen_tier": inv.get("chosen_tier"),
                    "chosen_adapter": inv.get("chosen_adapter"),
                }

            if cap_entries:
                inv = self.capability_registry.invoke(action, dict(action_params))
                return {
                    **inv,
                    "execution_mode": "executed",
                }

            res = self.adapter.send_input(ActionSpec(kind=cast(Any, action), params=action_params))
            return {
                "ok": res.ok,
                "kind": res.kind,
                "detail": dict(res.detail),
                "dry_run": res.dry_run,
                "execution_mode": "executed",
            }

        return self.gateway.dispatch(intent, _exec)

    def verify(
        self,
        conditions: Sequence[Any],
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
        resources: Sequence[str] | None = None,
    ) -> GatewayDecision:
        """5/8: Execute a catalog or adapter skill gated through :class:`ActionGateway`."""
        skill_params = dict(params or {})
        eff_dry: bool | None = True if (self.dry_run or bool(dry_run)) else None
        eff_dry_bool = bool(eff_dry)
        eff_resources = tuple(
            str(r).strip() for r in (resources or ()) if r and str(r).strip()
        )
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
            resources=eff_resources,
        )

        def _exec() -> dict[str, Any]:
            if self.skill_provider is not None and hasattr(self.skill_provider, "run_skill"):
                res = invoke_skill_provider_compat(
                    self.skill_provider,
                    skill_id,
                    skill_params,
                    dry_run=eff_dry_bool,
                    trust_level=trust_level,
                    approval_token=approval_token,
                    context_texts=list(context_texts or []),
                    lease_id=lease_id,
                    lease_epoch=lease_epoch,
                )
            else:
                res = self.adapter.run_skill(skill_id, skill_params)
            return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

        decision = self.gateway.dispatch(intent, _exec)
        if (
            decision.ok
            and decision.dry_run
            and isinstance(self.skill_provider, _RuntimeCatalogSkillProvider)
            and self.skill_provider.registry.get(skill_id) is not None
        ):
            sim = self.skill_provider.run_skill(skill_id, skill_params, dry_run=True)
            merged_detail = dict(decision.detail)
            merged_detail.update(sim)
            decision.detail = merged_detail
        return decision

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

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


__all__ = [
    "PatchworkRuntime",
    "execute_catalog_skill",
    "invoke_skill_provider_compat",
    "serialize_verification_report",
]
