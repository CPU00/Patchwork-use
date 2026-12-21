"""Composable ActionGateway middleware pipeline and execution profiles (fast / default / strict)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..core.cost_guard import BudgetExceededError
from ..core.gateway import (
    PRIORITY_LIVE,
    PRIORITY_MACRO,
    ActionGateway,
    ActionIntent,
    GatewayDecision,
    validate_window_and_coord_freshness,
)
from ..kernel.contracts import SnapshotProviderProtocol
from ..kernel.paths import is_unc_or_device_path, safe_resolve_local_path
from ..kernel.types import CommitPointSpec, ExecutionProfile

if TYPE_CHECKING:
    from .cross_process_lease import CrossProcessLease

_OS_INPUT_CAPABILITY_PREFIXES: tuple[str, ...] = ("computer.", "desktop.", "input.")
_READ_ONLY_OBSERVATION_CAPABILITIES: frozenset[str] = frozenset(
    {
        "computer.observe",
        "computer.inspect",
        "desktop.find_window",
        "desktop.inspect_ui",
    }
)
_WRITE_PATH_ARG_KEYS: frozenset[str] = frozenset(
    {"path", "file_path", "output_path", "target_path", "dest", "destination", "to"}
)


@dataclass(slots=True)
class MiddlewareContext:
    """Per-dispatch context passed through :class:`MiddlewarePipeline`."""

    intent: ActionIntent
    gateway: ActionGateway
    eff_dry_run: bool
    world_revision: int
    lease_epoch: int
    profile: ExecutionProfile = "fast"
    metadata: dict[str, Any] = field(default_factory=dict)
    snapshot_id: str | None = None
    rollback_applied: bool = False
    ephemeral_xleases: list[Any] = field(default_factory=list)
    prev_held_xleases: dict[str, Any] | None = None

    def blocked(
        self,
        reason: str,
        *,
        detail: dict[str, Any] | None = None,
        lease_epoch: int | None = None,
        world_revision: int | None = None,
    ) -> GatewayDecision:
        return GatewayDecision(
            ok=False,
            executed=False,
            dry_run=self.eff_dry_run,
            blocked_reason=reason,
            detail=detail if detail is not None else {"ok": False, "reason": reason},
            action_id=self.intent.action_id,
            lease_epoch=self.lease_epoch if lease_epoch is None else lease_epoch,
            world_revision=self.world_revision if world_revision is None else world_revision,
            execution_mode="blocked",
            trace_id=self.intent.trace_id,
        )


class GatewayMiddleware:
    """Base class for composable gateway middlewares."""

    name: str = "middleware"

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        return None

    def after(self, ctx: MiddlewareContext, decision: GatewayDecision) -> GatewayDecision:
        return decision


class CancelMiddleware(GatewayMiddleware):
    """Blocks dispatch if the intent's cancel token or gateway call_id is cancelled."""

    name = "cancel"

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        if ctx.gateway._is_cancelled(ctx.intent):
            return ctx.blocked("CANCELLED")
        return None


class KillSwitchMiddleware(GatewayMiddleware):
    """Blocks non-human actions when emergency stop, human takeover, or STOP sentinel is active."""

    name = "kill_switch"

    def __init__(self, *, stop_sentinel_path: Path | str | None = None) -> None:
        self._stop_path: str | None = str(stop_sentinel_path) if stop_sentinel_path else None

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        if ctx.intent.source in ("human", "emergency_stop"):
            return None
        lm = ctx.gateway.lease_manager
        if lm.emergency_stopped:
            return ctx.blocked("EMERGENCY_STOPPED")
        if lm.human_locked:
            return ctx.blocked("HUMAN_LOCKED")
        if self._stop_path and os.path.exists(self._stop_path):
            return ctx.blocked("STOP_SENTINEL_ACTIVE")
        return None


class BudgetMiddleware(GatewayMiddleware):
    """Enforces CostGuard budget limits when configured on the gateway."""

    name = "budget"

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        cg = ctx.gateway.cost_guard
        if cg is None or ctx.intent.source in ("human", "emergency_stop"):
            return None
        try:
            cg.check_budget()
        except BudgetExceededError as exc:
            return ctx.blocked(
                "BUDGET_EXCEEDED",
                detail={"ok": False, "reason": "BUDGET_EXCEEDED", "error": str(exc)},
            )
        return None


class CommitPointMiddleware(GatewayMiddleware):
    """Blocks declared domain commit points unless explicitly confirmed (enforced in all profiles)."""

    name = "commit_point"

    def __init__(self, commit_points: dict[str, CommitPointSpec] | None = None) -> None:
        self.commit_points: dict[str, CommitPointSpec] = dict(commit_points or {})

    def register(self, capability: str, spec: CommitPointSpec | None = None) -> None:
        key = capability.strip().lower()
        if not key:
            return
        self.commit_points[key] = spec or CommitPointSpec(capability=capability)

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        cap_key = ctx.intent.capability.strip().lower()
        spec = self.commit_points.get(cap_key)
        if spec is None:
            return None
        confirmed = bool(
            ctx.metadata.get("confirm_commit")
            or ctx.intent.arguments.get("_confirm_commit")
            or ctx.intent.arguments.get("confirm_commit")
        )
        if confirmed:
            return None
        return ctx.blocked(
            "COMMIT_POINT_CONFIRMATION_REQUIRED",
            detail={
                "ok": False,
                "reason": "COMMIT_POINT_CONFIRMATION_REQUIRED",
                "needs_confirmation": True,
                "commit_point": spec.to_dict(),
            },
        )


class DryRunMiddleware(GatewayMiddleware):
    """Short-circuits execution in dry-run mode without invoking side-effect callbacks."""

    name = "dry_run"

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        if not ctx.eff_dry_run:
            return None
        if ctx.profile == "fast":
            rev = ctx.world_revision
        else:
            rev = ctx.gateway.world_state.record_event(
                "action_dry_run",
                {
                    "action_id": ctx.intent.action_id,
                    "source": ctx.intent.source,
                    "capability": ctx.intent.capability,
                    "target": ctx.intent.target,
                },
            )
        return GatewayDecision(
            ok=True,
            executed=False,
            dry_run=True,
            blocked_reason="",
            detail={
                "ok": True,
                "simulated": True,
                "dry_run": True,
                "execution_mode": "simulated",
                "capability": ctx.intent.capability,
                "target": ctx.intent.target,
                "arguments": dict(ctx.intent.arguments),
            },
            action_id=ctx.intent.action_id,
            lease_epoch=ctx.lease_epoch,
            world_revision=rev,
            execution_mode="simulated",
            trace_id=ctx.intent.trace_id,
        )


class SnapshotMiddleware(GatewayMiddleware):
    """Takes a pre-action snapshot and automatically rolls back when live execution fails."""

    name = "snapshot"

    def __init__(self, snapshot_provider: SnapshotProviderProtocol | None = None) -> None:
        self.snapshot_provider: SnapshotProviderProtocol | None = snapshot_provider

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        provider = self.snapshot_provider
        if provider is None or ctx.eff_dry_run or ctx.intent.side_effect == "read_only":
            return None
        try:
            ctx.snapshot_id = provider.take_snapshot()
        except Exception:  # noqa: BLE001
            ctx.snapshot_id = None
        return None

    def after(self, ctx: MiddlewareContext, decision: GatewayDecision) -> GatewayDecision:
        provider = self.snapshot_provider
        if provider is None or ctx.snapshot_id is None:
            return decision
        if not decision.ok and decision.executed:
            try:
                restored = bool(provider.restore_snapshot(ctx.snapshot_id))
            except Exception:  # noqa: BLE001
                restored = False
            if restored:
                ctx.rollback_applied = True
                decision.detail["rollback_applied"] = True
                decision.detail["restored_snapshot_id"] = ctx.snapshot_id
        return decision


class LeaseAndFreshnessMiddleware(GatewayMiddleware):
    """Validates in-process ControlLease, deadline, active window, and revision skew."""

    name = "lease_freshness"

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        intent = ctx.intent
        is_xlease = bool(intent.lease_id is not None and intent.lease_id.startswith("xlease_"))
        if not is_xlease and (intent.lease_id is not None or intent.lease_epoch is not None):
            valid, lease_reason = ctx.gateway.lease_manager.is_valid(intent.lease_id, intent.lease_epoch)
            if not valid:
                return ctx.blocked(lease_reason, lease_epoch=ctx.gateway.lease_manager.epoch)

        if intent.deadline_ns is not None and time.monotonic_ns() > intent.deadline_ns:
            return ctx.blocked("DEADLINE_EXCEEDED")

        snap = ctx.gateway.world_state.snapshot()
        win_err = validate_window_and_coord_freshness(intent, snap)
        if win_err is not None:
            win_reason, win_detail = win_err
            return ctx.blocked(win_reason, detail=win_detail)

        if (
            intent.observed_revision is not None
            and intent.max_revision_skew is not None
            and (ctx.world_revision - intent.observed_revision) > intent.max_revision_skew
        ):
            return ctx.blocked(
                "STALE_WORLD_REVISION",
                detail={
                    "ok": False,
                    "reason": "STALE_WORLD_REVISION",
                    "observed_revision": intent.observed_revision,
                    "current_revision": ctx.world_revision,
                    "max_revision_skew": intent.max_revision_skew,
                },
            )
        return None


class CrossProcessLeaseMiddleware(GatewayMiddleware):
    """Acquires and releases SQLite cross-process multi-resource leases when configured."""

    name = "cross_process_lease"

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        xstore = ctx.gateway.cross_process_lease
        intent = ctx.intent
        if xstore is None or intent.source in ("human", "emergency_stop"):
            return None

        cap_name = str(intent.capability or "").strip()
        is_os_input = (
            cap_name.startswith(_OS_INPUT_CAPABILITY_PREFIXES)
            and cap_name not in _READ_ONLY_OBSERVATION_CAPABILITIES
        )
        raw_resources = {str(r).strip() for r in intent.resources if r and str(r).strip()}
        if is_os_input:
            raw_resources.add("desktop_input")
        req_resources = tuple(sorted(raw_resources)) or (ctx.gateway.lease_resource_key,)
        requires_lease_acquire = (intent.side_effect != "read_only") or is_os_input
        is_xlease = bool(intent.lease_id is not None and intent.lease_id.startswith("xlease_"))
        held_map: dict[str, CrossProcessLease] = getattr(ctx.gateway._thread_xleases, "held", {})

        if is_xlease:
            for rk in req_resources:
                x_valid, x_reason = xstore.validate(
                    intent.lease_id,
                    expected_epoch=intent.lease_epoch,
                    resource_key=rk,
                )
                if not x_valid:
                    return ctx.blocked(
                        x_reason,
                        detail={"ok": False, "reason": x_reason, "resource_key": rk},
                    )
        elif not requires_lease_acquire:
            for rk in req_resources:
                x_valid, x_reason = xstore.validate(None, resource_key=rk)
                if not x_valid:
                    return ctx.blocked(
                        x_reason,
                        detail={"ok": False, "reason": x_reason, "resource_key": rk},
                    )
        else:
            for rk in req_resources:
                held_lease = held_map.get(rk)
                if held_lease is not None:
                    x_valid, x_reason = xstore.validate(
                        held_lease.lease_id,
                        expected_epoch=held_lease.epoch,
                        resource_key=rk,
                    )
                    if not x_valid:
                        return ctx.blocked(
                            x_reason,
                            detail={"ok": False, "reason": x_reason, "resource_key": rk},
                        )
            to_acquire = [rk for rk in req_resources if rk not in held_map]
            if to_acquire:
                acq_owner = f"{intent.source}:pid{os.getpid()}"
                acq_prio = PRIORITY_LIVE if intent.source == "live" else PRIORITY_MACRO
                acquired, acq_reason, ephemeral_leases = xstore.acquire_many(
                    owner=acq_owner,
                    resources=to_acquire,
                    priority=acq_prio,
                    ttl_s=15.0,
                )
                if not acquired:
                    return ctx.blocked(
                        acq_reason,
                        detail={"ok": False, "reason": acq_reason, "resources": list(req_resources)},
                    )
                ctx.prev_held_xleases = dict(held_map)
                ctx.ephemeral_xleases = list(ephemeral_leases)
                new_held = dict(held_map)
                for lease in ephemeral_leases:
                    new_held[lease.resource_key] = lease
                ctx.gateway._thread_xleases.held = new_held
        return None

    def after(self, ctx: MiddlewareContext, decision: GatewayDecision) -> GatewayDecision:
        if ctx.prev_held_xleases is not None:
            ctx.gateway._thread_xleases.held = ctx.prev_held_xleases
        if ctx.ephemeral_xleases and ctx.gateway.cross_process_lease is not None:
            ctx.gateway.cross_process_lease.release_many(ctx.ephemeral_xleases)
        return decision


class WriteRootMiddleware(GatewayMiddleware):
    """Lightweight workspace write-root check without regex scanning (used in ``default`` profile)."""

    name = "write_root"

    def __init__(self, write_roots: Sequence[Path | str] | None = None) -> None:
        self._roots: list[Path] = []
        for raw in write_roots or ():
            resolved = safe_resolve_local_path(raw)
            if resolved is not None:
                self._roots.append(resolved)

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        if not self._roots or ctx.intent.side_effect == "read_only":
            return None
        for key, val in ctx.intent.arguments.items():
            if str(key).lower() not in _WRITE_PATH_ARG_KEYS:
                continue
            if not isinstance(val, (str, Path)):
                continue
            raw_str = str(val).strip()
            if not raw_str:
                continue
            if is_unc_or_device_path(raw_str):
                return ctx.blocked(
                    "ERR_POLICY_OUTSIDE_WORKSPACE",
                    detail={"ok": False, "reason": "ERR_POLICY_OUTSIDE_WORKSPACE", "path": raw_str},
                )
            resolved = safe_resolve_local_path(raw_str)
            if resolved is None or not any(resolved.is_relative_to(r) for r in self._roots):
                return ctx.blocked(
                    "ERR_POLICY_OUTSIDE_WORKSPACE",
                    detail={"ok": False, "reason": "ERR_POLICY_OUTSIDE_WORKSPACE", "path": raw_str},
                )
        return None


class PolicyMiddleware(GatewayMiddleware):
    """Full code-enforced SecurityPolicyEngine middleware (used in ``strict`` profile)."""

    name = "security_policy"

    def before(self, ctx: MiddlewareContext) -> GatewayDecision | None:
        snap = ctx.gateway.world_state.snapshot()
        policy_decision = ctx.gateway.policy_engine.evaluate_intent(ctx.intent, world_state=snap)
        if not policy_decision.allowed:
            rev = ctx.gateway.world_state.record_event(
                "action_policy_blocked",
                {
                    "action_id": ctx.intent.action_id,
                    "trace_id": ctx.intent.trace_id,
                    "source": ctx.intent.source,
                    "capability": ctx.intent.capability,
                    "reason": policy_decision.reason,
                },
            )
            return ctx.blocked(
                policy_decision.reason,
                detail={
                    "ok": False,
                    "reason": policy_decision.reason,
                    "policy": policy_decision.to_dict(),
                },
                world_revision=rev,
            )
        return None


class MiddlewarePipeline:
    """Executes an ordered chain of :class:`GatewayMiddleware` around an action callback."""

    def __init__(
        self,
        middlewares: Sequence[GatewayMiddleware],
        *,
        profile: ExecutionProfile = "fast",
    ) -> None:
        self._middlewares: list[GatewayMiddleware] = list(middlewares)
        self.profile: ExecutionProfile = profile

    @property
    def middlewares(self) -> tuple[GatewayMiddleware, ...]:
        return tuple(self._middlewares)

    def get_middleware(self, cls: type[GatewayMiddleware]) -> Any:
        for mw in self._middlewares:
            if isinstance(mw, cls):
                return mw
        return None

    def execute(
        self,
        ctx: MiddlewareContext,
        executor: Callable[[], dict[str, Any]],
    ) -> GatewayDecision:
        entered: list[GatewayMiddleware] = []
        decision: GatewayDecision | None = None

        for mw in self._middlewares:
            short_circuit = mw.before(ctx)
            if short_circuit is not None:
                decision = short_circuit
                break
            entered.append(mw)

        if decision is None:
            try:
                res = dict(executor())
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {exc}"
                if ctx.profile == "fast":
                    rev = ctx.world_revision
                else:
                    ws_err = ctx.gateway.world_state.update(
                        control_owner=ctx.gateway.lease_manager.active_owner(),
                        lease_epoch=ctx.lease_epoch,
                        last_action_ok=False,
                    )
                    ctx.gateway.world_state.record_event(
                        "action_error",
                        {
                            "action_id": ctx.intent.action_id,
                            "capability": ctx.intent.capability,
                            "error": err_msg,
                        },
                    )
                    rev = ws_err.revision
                decision = GatewayDecision(
                    ok=False,
                    executed=True,
                    dry_run=False,
                    blocked_reason=f"EXECUTOR_ERROR:{type(exc).__name__}",
                    detail={"ok": False, "error": err_msg},
                    action_id=ctx.intent.action_id,
                    lease_epoch=ctx.lease_epoch,
                    world_revision=rev,
                    execution_mode="executed",
                    trace_id=ctx.intent.trace_id,
                )
            else:
                ok = bool(res.get("ok", True))
                raw_mode = res.get("execution_mode")
                if raw_mode == "verified" and ok:
                    exec_mode: Literal["simulated", "executed", "verified", "blocked"] = "verified"
                elif raw_mode in ("executed", "blocked"):
                    exec_mode = raw_mode
                else:
                    exec_mode = "executed"
                executed_flag = bool(res.get("steps_executed", 0) > 0) if exec_mode == "blocked" else True
                if ctx.profile == "fast":
                    rev = ctx.world_revision
                else:
                    ws_after = ctx.gateway.world_state.update(
                        control_owner=ctx.gateway.lease_manager.active_owner(),
                        lease_epoch=ctx.lease_epoch,
                        last_action_ok=ok,
                    )
                    ctx.gateway.world_state.record_event(
                        "action_executed",
                        {
                            "action_id": ctx.intent.action_id,
                            "source": ctx.intent.source,
                            "capability": ctx.intent.capability,
                            "ok": ok,
                        },
                    )
                    rev = ws_after.revision
                decision = GatewayDecision(
                    ok=ok,
                    executed=executed_flag,
                    dry_run=False,
                    blocked_reason="" if ok else str(res.get("reason", "ACTION_FAILED")),
                    detail=res,
                    action_id=ctx.intent.action_id,
                    lease_epoch=ctx.lease_epoch,
                    world_revision=rev,
                    execution_mode=exec_mode,
                    trace_id=ctx.intent.trace_id,
                )

        for mw in reversed(entered):
            decision = mw.after(ctx, decision)
        return decision


def _normalize_commit_points(
    commit_points: dict[str, CommitPointSpec] | Sequence[str] | None,
) -> dict[str, CommitPointSpec]:
    if commit_points is None:
        return {}
    if isinstance(commit_points, dict):
        return {k.strip().lower(): v for k, v in commit_points.items() if k and k.strip()}
    return {
        str(name).strip().lower(): CommitPointSpec(capability=str(name).strip())
        for name in commit_points
        if str(name).strip()
    }


def build_middleware_pipeline(
    profile: ExecutionProfile = "fast",
    *,
    commit_points: dict[str, CommitPointSpec] | Sequence[str] | None = None,
    snapshot_provider: SnapshotProviderProtocol | None = None,
    write_roots: Sequence[Path | str] | None = None,
    stop_sentinel_path: Path | str | None = None,
) -> MiddlewarePipeline:
    """Build a standard :class:`MiddlewarePipeline` for ``fast``, ``default``, or ``strict``."""
    cp_map = _normalize_commit_points(commit_points)
    cancel_mw = CancelMiddleware()
    kill_mw = KillSwitchMiddleware(stop_sentinel_path=stop_sentinel_path)
    budget_mw = BudgetMiddleware()
    commit_mw = CommitPointMiddleware(cp_map)
    dry_mw = DryRunMiddleware()
    snap_mw = SnapshotMiddleware(snapshot_provider)

    if profile == "fast":
        chain: list[GatewayMiddleware] = [
            cancel_mw,
            kill_mw,
            budget_mw,
            commit_mw,
            dry_mw,
            snap_mw,
        ]
    elif profile == "default":
        chain = [
            cancel_mw,
            kill_mw,
            budget_mw,
            commit_mw,
            CrossProcessLeaseMiddleware(),
            LeaseAndFreshnessMiddleware(),
            WriteRootMiddleware(write_roots),
            dry_mw,
            snap_mw,
        ]
    elif profile == "strict":
        chain = [
            cancel_mw,
            PolicyMiddleware(),
            kill_mw,
            budget_mw,
            commit_mw,
            CrossProcessLeaseMiddleware(),
            LeaseAndFreshnessMiddleware(),
            dry_mw,
            snap_mw,
        ]
    else:
        raise ValueError(f"Unknown execution profile: {profile!r}")

    return MiddlewarePipeline(chain, profile=profile)


__all__ = [
    "BudgetMiddleware",
    "CancelMiddleware",
    "CommitPointMiddleware",
    "CrossProcessLeaseMiddleware",
    "DryRunMiddleware",
    "GatewayMiddleware",
    "KillSwitchMiddleware",
    "LeaseAndFreshnessMiddleware",
    "MiddlewareContext",
    "MiddlewarePipeline",
    "PolicyMiddleware",
    "SnapshotMiddleware",
    "WriteRootMiddleware",
    "build_middleware_pipeline",
]
