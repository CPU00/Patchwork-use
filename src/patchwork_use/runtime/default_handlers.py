"""Default closed-loop TaskEngine handlers, reconcilers, and verifiers.

Binds standard built-in handlers (``computer_observe``, ``computer_execute``,
``skill_run``, ``cli_run``, ``verify_outcome``, ``write_artifact``, ``wait``,
``noop``), a crash-safe ``StepReconciler`` for ``write_artifact``, and
``OutcomeVerifier``-backed ``StepVerifier`` hooks onto any :class:`TaskEngine`.
"""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
from pathlib import Path
import time
from typing import Any, cast
import uuid

from ..adapters.base import SkillAdapter
from ..capabilities.cli_pack import CliCapabilityAdapter
from ..core.gateway import ActionGateway
from ..core.intent_factory import build_authorized_intent
from ..core.protocol import ActionSpec
from ..kernel.paths import is_unc_or_device_path
from ..skills.schema import ConditionSpec
from ..skills.verifier import OutcomeVerifier
from .task_engine import ReconcileOutcome, StepSpec, TaskEngine

_ALLOWED_EXECUTE_ACTIONS: frozenset[str] = frozenset(
    {"click", "key", "drag", "scroll", "type_text", "key_chord"}
)


def parse_condition_specs(raw_conditions: Any) -> list[ConditionSpec]:
    """Convert a sequence of ``ConditionSpec`` or dict specs into ``list[ConditionSpec]``."""
    if not isinstance(raw_conditions, Sequence) or isinstance(raw_conditions, (str, bytes)):
        return []
    out: list[ConditionSpec] = []
    for item in raw_conditions:
        if isinstance(item, ConditionSpec):
            out.append(item)
        elif isinstance(item, dict):
            if "params" in item and isinstance(item["params"], dict):
                out.append(ConditionSpec.from_dict(item))
            else:
                kind = item.get("kind", "")
                extra_params = {k: v for k, v in item.items() if k != "kind"}
                out.append(ConditionSpec.from_dict({"kind": kind, "params": extra_params}))
    return out


def _parse_context_texts(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw]
    return [str(raw)]


def _parse_norm_box(raw: Any) -> tuple[int, int, int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
    return None


def bind_default_task_handlers(
    engine: TaskEngine,
    gateway: ActionGateway,
    *,
    adapter: SkillAdapter | None = None,
    skill_provider: Any = None,
    outcome_verifier: OutcomeVerifier | None = None,
    dry_run: bool = True,
    cli_adapter: CliCapabilityAdapter | None = None,
    dry_run_artifacts_root: Path | None = None,
    overwrite: bool = False,
) -> list[str]:
    """Register standard closed-loop handlers, reconcilers, and verifiers on ``engine``.

    Existing handlers/reconcilers/verifiers are never overwritten unless ``overwrite=True``.
    Returns the list of handler action names registered by this call.
    """
    verifier = outcome_verifier if outcome_verifier is not None else OutcomeVerifier()
    eff_cli_adapter = (
        cli_adapter
        if cli_adapter is not None
        else CliCapabilityAdapter(dry_run=dry_run, policy_engine=gateway.policy_engine)
    )
    registered: list[str] = []

    def _has_registered(public_method: str, private_attr: str, name: str) -> bool:
        fn = getattr(engine, public_method, None)
        if callable(fn):
            return bool(fn(name))
        mapping = getattr(engine, private_attr, None)
        return isinstance(mapping, dict) and name in mapping

    def _register_handler(name: str, fn: Any) -> None:
        if overwrite or not _has_registered("has_handler", "_handlers", name):
            engine.register_handler(name, fn)
            registered.append(name)

    def _register_reconciler(name: str, fn: Any) -> None:
        if overwrite or not _has_registered("has_reconciler", "_reconcilers", name):
            engine.register_reconciler(name, fn)

    def _register_verifier(name: str, fn: Any) -> None:
        if overwrite or not _has_registered("has_verifier", "_verifiers", name):
            engine.register_verifier(name, fn)

    def _handle_computer_observe(_step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "world_state": gateway.world_state.to_dict(),
            "lease_epoch": gateway.lease_manager.epoch,
            "control_owner": gateway.lease_manager.active_owner(),
            "dry_run": bool(dry_run or gateway.dry_run),
        }

    def _handle_computer_execute(step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        params = dict(step.params)
        action = str(params.get("action", "click")).strip()
        if action not in _ALLOWED_EXECUTE_ACTIONS:
            raise RuntimeError(f"UNSUPPORTED_ACTION:{action}")

        raw_action_params = params.get("params")
        action_params: dict[str, Any] = (
            dict(raw_action_params) if isinstance(raw_action_params, dict) else {}
        )
        raw_trust = params.get("trust_level")
        raw_se = (
            params.get("side_effect")
            if params.get("side_effect") is not None
            else (step.side_effect if step.side_effect != "read_only" else None)
        )
        approval_token_val = params.get("approval_token")
        approval_token = str(approval_token_val) if approval_token_val is not None else None
        context_texts = _parse_context_texts(params.get("context_texts"))
        step_dry_run = params.get("dry_run")
        intent_dry_run: bool | None = True if (dry_run or bool(step_dry_run)) else None

        intent = build_authorized_intent(
            action_id=str(params.get("action_id") or f"step_{step.step_id}_{uuid.uuid4().hex[:8]}"),
            source="task_engine",
            capability=f"computer.{action}",
            target=str(params.get("target", "")),
            arguments=action_params,
            raw_trust_level=str(raw_trust) if raw_trust is not None else None,
            raw_side_effect=str(raw_se) if raw_se is not None else None,
            approval_token=approval_token,
            context_texts=context_texts,
            dry_run=intent_dry_run,
            lease_id=str(params["lease_id"]) if params.get("lease_id") is not None else None,
            lease_epoch=(
                int(params["lease_epoch"]) if params.get("lease_epoch") is not None else None
            ),
            observed_revision=(
                int(params["observed_revision"]) if params.get("observed_revision") is not None else None
            ),
            max_revision_skew=(
                int(params["max_revision_skew"]) if params.get("max_revision_skew") is not None else None
            ),
            expected_hwnd=(
                int(params["expected_hwnd"]) if params.get("expected_hwnd") is not None else None
            ),
            structured_box_norm=_parse_norm_box(params.get("structured_box_norm")),
            visual_box_norm=_parse_norm_box(params.get("visual_box_norm")),
        )

        def _exec() -> dict[str, Any]:
            if adapter is None:
                return {"ok": True, "simulated": True, "kind": action, "detail": dict(action_params)}
            res = adapter.send_input(ActionSpec(kind=cast(Any, action), params=action_params))
            return {
                "ok": res.ok,
                "kind": res.kind,
                "detail": dict(res.detail),
                "dry_run": res.dry_run,
            }

        decision = gateway.dispatch(intent, _exec)
        if not decision.ok:
            raise RuntimeError(f"ACTION_BLOCKED:{decision.blocked_reason}")
        return {
            "ok": True,
            "action": action,
            "executed": decision.executed,
            "dry_run": decision.dry_run,
            "action_id": decision.action_id,
            "lease_epoch": decision.lease_epoch,
            "world_revision": decision.world_revision,
            "detail": dict(decision.detail),
        }

    def _handle_skill_run(step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        params = dict(step.params)
        skill_id = str(params.get("skill_id") or params.get("skill_name") or "").strip()
        if not skill_id:
            raise RuntimeError("MISSING_SKILL_ID")

        raw_skill_params = params.get("params")
        skill_params: dict[str, Any] = (
            dict(raw_skill_params) if isinstance(raw_skill_params, dict) else {}
        )
        raw_trust = params.get("trust_level")
        raw_se = (
            params.get("side_effect")
            if params.get("side_effect") is not None
            else (step.side_effect if step.side_effect != "read_only" else None)
        )
        approval_token_val = params.get("approval_token")
        approval_token = str(approval_token_val) if approval_token_val is not None else None
        context_texts = _parse_context_texts(params.get("context_texts"))
        step_dry_run = params.get("dry_run")
        intent_dry_run: bool | None = True if (dry_run or bool(step_dry_run)) else None

        intent = build_authorized_intent(
            action_id=str(params.get("action_id") or f"skill_{step.step_id}_{uuid.uuid4().hex[:8]}"),
            source="task_engine",
            capability="skill.run",
            target=skill_id,
            arguments=skill_params,
            raw_trust_level=str(raw_trust) if raw_trust is not None else None,
            raw_side_effect=str(raw_se) if raw_se is not None else None,
            approval_token=approval_token,
            context_texts=context_texts,
            dry_run=intent_dry_run,
            lease_id=str(params["lease_id"]) if params.get("lease_id") is not None else None,
            lease_epoch=(
                int(params["lease_epoch"]) if params.get("lease_epoch") is not None else None
            ),
            expected_hwnd=(
                int(params["expected_hwnd"]) if params.get("expected_hwnd") is not None else None
            ),
        )

        def _exec() -> dict[str, Any]:
            if skill_provider is not None and hasattr(skill_provider, "run_skill"):
                res = skill_provider.run_skill(skill_id, skill_params)
            elif adapter is not None:
                res = adapter.run_skill(skill_id, skill_params)
            else:
                raise RuntimeError("NO_SKILL_PROVIDER_OR_ADAPTER")
            return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}

        decision = gateway.dispatch(intent, _exec)
        if not decision.ok:
            raise RuntimeError(f"ACTION_BLOCKED:{decision.blocked_reason}")
        return {
            "ok": True,
            "skill_id": skill_id,
            "executed": decision.executed,
            "dry_run": decision.dry_run,
            "action_id": decision.action_id,
            "lease_epoch": decision.lease_epoch,
            "world_revision": decision.world_revision,
            "detail": dict(decision.detail),
        }

    def _handle_cli_run(step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        params = dict(step.params)
        cmd = params.get("command")
        extra_args = params.get("args")
        eff_dry_run = bool(dry_run or gateway.dry_run or params.get("dry_run", False))

        raw_trust = params.get("trust_level")
        raw_se = params.get("side_effect")
        approval_token_val = params.get("approval_token")
        approval_token = str(approval_token_val) if approval_token_val is not None else None
        context_texts = _parse_context_texts(params.get("context_texts"))

        cli_opts: dict[str, Any] = {"command": cmd, "dry_run": eff_dry_run}
        if extra_args is not None:
            cli_opts["args"] = extra_args
        if params.get("cwd") is not None:
            cli_opts["cwd"] = params["cwd"]
        if params.get("timeout_s") is not None:
            cli_opts["timeout_s"] = params["timeout_s"]

        intent = build_authorized_intent(
            action_id=str(params.get("action_id") or f"cli_{step.step_id}_{uuid.uuid4().hex[:8]}"),
            source="task_engine",
            capability="terminal.run",
            target=str(cmd or ""),
            arguments=cli_opts,
            raw_trust_level=str(raw_trust) if raw_trust is not None else None,
            raw_side_effect=str(raw_se) if raw_se is not None else "system_exec",
            approval_token=approval_token,
            context_texts=context_texts,
            dry_run=True if eff_dry_run else None,
            lease_id=str(params["lease_id"]) if params.get("lease_id") is not None else None,
            lease_epoch=(
                int(params["lease_epoch"]) if params.get("lease_epoch") is not None else None
            ),
        )

        def _exec() -> dict[str, Any]:
            return eff_cli_adapter.run_skill("terminal.run", cli_opts)

        decision = gateway.dispatch(intent, _exec)
        if not decision.ok:
            raise RuntimeError(f"ACTION_BLOCKED:{decision.blocked_reason}")
        return {
            "ok": True,
            "executed": decision.executed,
            "dry_run": decision.dry_run,
            "action_id": decision.action_id,
            "detail": dict(decision.detail),
        }

    def _handle_verify_outcome(step: StepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        params = dict(step.params)
        conditions = parse_condition_specs(params.get("conditions", []))
        raw_verify_params = params.get("params")
        verify_params: dict[str, Any] = (
            dict(raw_verify_params) if isinstance(raw_verify_params, dict) else dict(params)
        )
        raw_verify_ctx = params.get("context")
        verify_ctx: dict[str, Any] = dict(ctx)
        verify_ctx.setdefault("window_title", gateway.world_state.snapshot().active_window_title)
        if isinstance(raw_verify_ctx, dict):
            verify_ctx.update(raw_verify_ctx)

        report = verifier.verify_all(conditions, params=verify_params, context=verify_ctx)
        if not report.ok:
            raise RuntimeError(f"OUTCOME_VERIFICATION_FAILED:{report.summary}")
        return {
            "ok": True,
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

    def _handle_write_artifact(step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        params = dict(step.params)
        raw_path = str(params.get("path", "")).strip()
        if not raw_path:
            raise RuntimeError("MISSING_ARTIFACT_PATH")
        content = str(params.get("content", ""))
        encoding = str(params.get("encoding", "utf-8"))

        raw_trust = params.get("trust_level")
        raw_se = (
            params.get("side_effect")
            if params.get("side_effect") is not None
            else (step.side_effect if step.side_effect in ("local_write", "external_write") else None)
        )
        approval_token_val = params.get("approval_token")
        approval_token = str(approval_token_val) if approval_token_val is not None else None
        context_texts = _parse_context_texts(params.get("context_texts"))
        step_dry_run = params.get("dry_run")
        intent_dry_run: bool | None = True if (dry_run or bool(step_dry_run)) else None

        target_path = Path(raw_path)

        def _write_now() -> dict[str, Any]:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode(encoding)
            target_path.write_bytes(data)
            return {
                "ok": True,
                "path": str(target_path),
                "written": True,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }

        intent = build_authorized_intent(
            action_id=str(params.get("action_id") or f"art_{step.step_id}_{uuid.uuid4().hex[:8]}"),
            source="task_engine",
            capability="artifact.write",
            target=raw_path,
            arguments={"path": raw_path, "bytes": len(content.encode(encoding))},
            raw_trust_level=str(raw_trust) if raw_trust is not None else None,
            raw_side_effect=str(raw_se) if raw_se is not None else None,
            approval_token=approval_token,
            context_texts=context_texts,
            dry_run=intent_dry_run,
            lease_id=str(params["lease_id"]) if params.get("lease_id") is not None else None,
            lease_epoch=(
                int(params["lease_epoch"]) if params.get("lease_epoch") is not None else None
            ),
        )

        decision = gateway.dispatch(intent, _write_now)
        if not decision.ok:
            raise RuntimeError(f"ACTION_BLOCKED:{decision.blocked_reason}")

        if decision.executed:
            out = dict(decision.detail)
            out["dry_run"] = False
            out["action_id"] = decision.action_id
            return out

        if (
            dry_run_artifacts_root is not None
            and ".." not in target_path.parts
            and not is_unc_or_device_path(target_path)
            and not is_unc_or_device_path(dry_run_artifacts_root)
        ):
            try:
                resolved_root = Path(dry_run_artifacts_root).resolve()
                resolved_target = target_path.resolve()
            except OSError:
                resolved_root = None
                resolved_target = None
            if (
                resolved_root is not None
                and resolved_target is not None
                and resolved_target.is_relative_to(resolved_root)
            ):
                out = _write_now()
                out["dry_run"] = True
                out["dry_run_artifacts_root"] = str(resolved_root)
                out["action_id"] = decision.action_id
                return out

        return {
            "ok": True,
            "path": str(target_path),
            "written": False,
            "dry_run": True,
            "simulated": True,
            "action_id": decision.action_id,
        }

    def _reconcile_write_artifact(step: StepSpec, ctx: dict[str, Any]) -> ReconcileOutcome:
        params = dict(step.params)
        raw_path = str(params.get("path", "")).strip()
        if not raw_path:
            return "AMBIGUOUS"
        target_path = Path(raw_path)
        if not target_path.is_file():
            return "NOT_EXECUTED"

        try:
            raw_bytes = target_path.read_bytes()
        except OSError:
            return "AMBIGUOUS"

        min_bytes = params.get("min_bytes")
        if min_bytes is not None and len(raw_bytes) < int(min_bytes):
            return "AMBIGUOUS"

        expected_sha256 = str(params.get("expected_sha256", "")).strip().lower()
        if expected_sha256:
            actual_sha = hashlib.sha256(raw_bytes).hexdigest().lower()
            if actual_sha != expected_sha256:
                return "AMBIGUOUS"

        encoding = str(params.get("encoding", "utf-8"))
        expected_contains = params.get("expected_contains")
        if expected_contains is not None:
            try:
                text = raw_bytes.decode(encoding)
            except UnicodeDecodeError:
                return "AMBIGUOUS"
            if str(expected_contains) not in text:
                return "AMBIGUOUS"

        raw_conds = params.get("verify_conditions")
        if raw_conds:
            conds = parse_condition_specs(raw_conds)
            report = verifier.verify_all(conds, params=params, context=ctx)
            if not report.ok:
                return "AMBIGUOUS"

        if (
            not expected_sha256
            and expected_contains is None
            and min_bytes is None
            and not raw_conds
            and "content" in params
        ):
            expected_bytes = str(params["content"]).encode(encoding)
            if raw_bytes != expected_bytes:
                return "AMBIGUOUS"

        return "ALREADY_DONE"

    def _handle_wait(step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        duration_ms = float(step.params.get("duration_ms", 0.0))
        sleep_s = min(30.0, max(0.0, duration_ms / 1000.0))
        if sleep_s > 0.0:
            time.sleep(sleep_s)
        return {"ok": True, "slept_ms": round(sleep_s * 1000.0, 3)}

    def _handle_noop(step: StepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "step_id": step.step_id, "params": dict(step.params)}

    def _verify_step_conditions(step: StepSpec, verify_ctx: dict[str, Any]) -> tuple[bool, str]:
        raw_conds = step.params.get("verify_conditions")
        if not raw_conds:
            return True, ""
        conds = parse_condition_specs(raw_conds)
        if not conds:
            return True, ""
        ctx = dict(verify_ctx)
        ctx.setdefault("window_title", gateway.world_state.snapshot().active_window_title)
        report = verifier.verify_all(conds, params=step.params, context=ctx)
        return report.ok, "" if report.ok else report.summary

    _register_handler("computer_observe", _handle_computer_observe)
    _register_handler("computer_execute", _handle_computer_execute)
    _register_handler("skill_run", _handle_skill_run)
    _register_handler("cli_run", _handle_cli_run)
    _register_handler("verify_outcome", _handle_verify_outcome)
    _register_handler("write_artifact", _handle_write_artifact)
    _register_handler("wait", _handle_wait)
    _register_handler("noop", _handle_noop)

    _register_reconciler("write_artifact", _reconcile_write_artifact)

    for verified_action in ("computer_execute", "skill_run", "cli_run", "write_artifact"):
        _register_verifier(verified_action, _verify_step_conditions)

    return registered


__all__ = [
    "bind_default_task_handlers",
    "parse_condition_specs",
]
