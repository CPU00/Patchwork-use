"""Centralized ActionGateway, ControlLease / LeaseManager, and WorldStateStore.

Provides a single thread-safe dispatch chokepoint for all GUI / desktop / skill
actions so that:
- Human takeover and emergency stops immediately preempt lower-priority actors.
- Stale leases, expired deadlines, changed active windows, and stale world
  revisions are rejected before reaching OS input backends.
- Cancel tokens abort in-flight ``NON_BLOCKING`` tool calls synchronously.
- ``dry_run`` guarantees zero side-effect callbacks are invoked.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .coords import (
    ERR_COORDINATE_SPACE_MISMATCH,
    CoordinateSpace,
    validate_coordinate_space_match,
)
from .cost_guard import BudgetExceededError, CostGuard
from .distiller import (
    EscapeHatchPromotionTracker,
    is_escape_hatch_capability,
)
from .policy import (
    ActionSideEffect,
    SecurityPolicyEngine,
    TrustLevel,
    is_gui_actuation_capability,
)

if TYPE_CHECKING:
    from ..kernel.types import CommitPointSpec, ExecutionProfile
    from ..runtime.cross_process_lease import CrossProcessLease, CrossProcessLeaseStore
    from ..runtime.middleware import MiddlewarePipeline

_OS_INPUT_CAPABILITY_PREFIXES: tuple[str, ...] = ("computer.", "desktop.", "input.")
_READ_ONLY_OBSERVATION_CAPABILITIES: frozenset[str] = frozenset(
    {
        "computer.observe",
        "computer.inspect",
        "desktop.find_window",
        "desktop.inspect_ui",
    }
)

PRIORITY_EMERGENCY_STOP: int = 1000
PRIORITY_HUMAN: int = 900
PRIORITY_SAFETY: int = 800
PRIORITY_INTERACTIVE: int = 600
PRIORITY_MACRO: int = 500
PRIORITY_LIVE: int = 400
PRIORITY_PLANNER: int = 300


@dataclass(slots=True)
class ControlLease:
    """Scoped, epoch-fenced control lease issued by :class:`LeaseManager`."""

    lease_id: str
    owner: str
    priority: int
    epoch: int
    expires_at_ns: int | None = None
    revoked: bool = False


class LeaseManager:
    """Thread-safe monotonic-epoch control lease manager with human & emergency preemption."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._epoch: int = 0
        self._human_locked: bool = False
        self._emergency_stopped: bool = False
        self._human_reason: str = ""
        self._emergency_reason: str = ""
        self._leases: dict[str, ControlLease] = {}
        self._active_lease_id: str | None = None

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def human_locked(self) -> bool:
        with self._lock:
            return self._human_locked

    @property
    def emergency_stopped(self) -> bool:
        with self._lock:
            return self._emergency_stopped

    def acquire(
        self,
        owner: str,
        priority: int,
        ttl_s: float | None = None,
    ) -> ControlLease:
        """Acquire a new epoch-fenced control lease for ``owner`` at ``priority``."""
        with self._lock:
            now_ns = time.monotonic_ns()
            expires_at_ns = (
                now_ns + int(max(0.0, float(ttl_s)) * 1_000_000_000)
                if ttl_s is not None
                else None
            )
            if self._emergency_stopped and priority < PRIORITY_EMERGENCY_STOP:
                lease = ControlLease(
                    lease_id=f"lease_denied_{uuid.uuid4().hex[:8]}",
                    owner=owner,
                    priority=int(priority),
                    epoch=self._epoch,
                    expires_at_ns=expires_at_ns,
                    revoked=True,
                )
                self._leases[lease.lease_id] = lease
                return lease

            if self._human_locked and priority < PRIORITY_HUMAN:
                lease = ControlLease(
                    lease_id=f"lease_denied_{uuid.uuid4().hex[:8]}",
                    owner=owner,
                    priority=int(priority),
                    epoch=self._epoch,
                    expires_at_ns=expires_at_ns,
                    revoked=True,
                )
                self._leases[lease.lease_id] = lease
                return lease

            self._epoch += 1
            lease_id = f"lease_{self._epoch}_{uuid.uuid4().hex[:8]}"
            lease = ControlLease(
                lease_id=lease_id,
                owner=owner,
                priority=int(priority),
                epoch=self._epoch,
                expires_at_ns=expires_at_ns,
                revoked=False,
            )
            self._leases[lease_id] = lease
            self._active_lease_id = lease_id
            return lease

    def revoke_lease(self, lease_id: str) -> bool:
        """Revoke a specific lease by ``lease_id`` and advance epoch if active."""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None or lease.revoked:
                return False
            lease.revoked = True
            self._epoch += 1
            if self._active_lease_id == lease_id:
                self._active_lease_id = None
            return True

    def revoke_owner(self, owner: str) -> int:
        """Revoke all active leases belonging to ``owner``."""
        with self._lock:
            count = 0
            for lease in self._leases.values():
                if lease.owner == owner and not lease.revoked:
                    lease.revoked = True
                    count += 1
                    if self._active_lease_id == lease.lease_id:
                        self._active_lease_id = None
            if count > 0:
                self._epoch += 1
            return count

    def revoke_all_below(self, priority: int) -> int:
        """Revoke all active leases with ``lease.priority < priority``."""
        with self._lock:
            count = 0
            for lease in self._leases.values():
                if lease.priority < priority and not lease.revoked:
                    lease.revoked = True
                    count += 1
                    if self._active_lease_id == lease.lease_id:
                        self._active_lease_id = None
            if count > 0:
                self._epoch += 1
            return count

    def force_human_takeover(self, reason: str = "") -> ControlLease:
        """Lock control to the human operator, revoking all lower-priority leases."""
        with self._lock:
            self._human_locked = True
            self._human_reason = reason
            for lease in self._leases.values():
                if lease.priority < PRIORITY_HUMAN and not lease.revoked:
                    lease.revoked = True
            self._epoch += 1
            lease = ControlLease(
                lease_id=f"lease_human_{self._epoch}_{uuid.uuid4().hex[:8]}",
                owner="human",
                priority=PRIORITY_HUMAN,
                epoch=self._epoch,
                expires_at_ns=None,
                revoked=False,
            )
            self._leases[lease.lease_id] = lease
            self._active_lease_id = lease.lease_id
            return lease

    def resume_from_human(self) -> int:
        """Release human lock and advance epoch so automation may acquire a fresh lease."""
        with self._lock:
            self._human_locked = False
            self._human_reason = ""
            for lease in self._leases.values():
                if lease.owner == "human" and not lease.revoked:
                    lease.revoked = True
                    if self._active_lease_id == lease.lease_id:
                        self._active_lease_id = None
            self._epoch += 1
            return self._epoch

    def trigger_emergency_stop(self, reason: str = "") -> ControlLease:
        """Engage emergency stop, revoking all non-emergency leases."""
        with self._lock:
            self._emergency_stopped = True
            self._emergency_reason = reason
            for lease in self._leases.values():
                if lease.priority < PRIORITY_EMERGENCY_STOP and not lease.revoked:
                    lease.revoked = True
            self._epoch += 1
            lease = ControlLease(
                lease_id=f"lease_estop_{self._epoch}_{uuid.uuid4().hex[:8]}",
                owner="emergency_stop",
                priority=PRIORITY_EMERGENCY_STOP,
                epoch=self._epoch,
                expires_at_ns=None,
                revoked=False,
            )
            self._leases[lease.lease_id] = lease
            self._active_lease_id = lease.lease_id
            return lease

    def reset_emergency_stop(self) -> int:
        """Clear emergency stop state and advance epoch."""
        with self._lock:
            self._emergency_stopped = False
            self._emergency_reason = ""
            for lease in self._leases.values():
                if lease.owner == "emergency_stop" and not lease.revoked:
                    lease.revoked = True
                    if self._active_lease_id == lease.lease_id:
                        self._active_lease_id = None
            self._epoch += 1
            return self._epoch

    def is_valid(
        self,
        lease_id: str | None,
        expected_epoch: int | None,
        now_ns: int | None = None,
    ) -> tuple[bool, str]:
        """Validate ``lease_id`` and/or ``expected_epoch`` against current manager state."""
        with self._lock:
            t_ns = now_ns if now_ns is not None else time.monotonic_ns()
            if lease_id is not None:
                lease = self._leases.get(lease_id)
                if lease is None or lease.revoked:
                    return False, "LEASE_REVOKED"
                if lease.expires_at_ns is not None and t_ns >= lease.expires_at_ns:
                    lease.revoked = True
                    if self._active_lease_id == lease_id:
                        self._active_lease_id = None
                    return False, "LEASE_REVOKED"
                if expected_epoch is not None and lease.epoch != expected_epoch:
                    return False, "STALE_LEASE_EPOCH"
                if lease.epoch != self._epoch:
                    return False, "STALE_LEASE_EPOCH"
                return True, ""

            if expected_epoch is not None and expected_epoch != self._epoch:
                return False, "STALE_LEASE_EPOCH"
            return True, ""

    def active_owner(self) -> str:
        """Return the current active control owner name, or ``'none'``."""
        with self._lock:
            if self._emergency_stopped:
                return "emergency_stop"
            if self._human_locked:
                return "human"
            if self._active_lease_id is not None:
                lease = self._leases.get(self._active_lease_id)
                if (
                    lease is not None
                    and not lease.revoked
                    and (lease.expires_at_ns is None or time.monotonic_ns() < lease.expires_at_ns)
                ):
                    return lease.owner
            return "none"


@dataclass(slots=True)
class WorldState:
    """Point-in-time snapshot of observed desktop and orchestrator world state."""

    revision: int = 0
    timestamp_ns: int = 0
    active_hwnd: int = 0
    active_pid: int = 0
    active_app_name: str = ""
    active_window_title: str = ""
    observation_epoch: int = 0
    metadata_complete: bool = True
    coordinate_space: CoordinateSpace | None = None
    control_owner: str = "none"
    lease_epoch: int = 0
    user_speaking: bool = False
    dry_run: bool = True
    last_action_ok: bool | None = None
    pending_intent_ids: list[str] = field(default_factory=list)
    recent_events: list[dict[str, Any]] = field(default_factory=list)


_WORLD_STATE_FIELDS: frozenset[str] = frozenset(
    {
        "active_app_name",
        "active_hwnd",
        "active_pid",
        "active_window_title",
        "control_owner",
        "coordinate_space",
        "dry_run",
        "last_action_ok",
        "lease_epoch",
        "metadata_complete",
        "observation_epoch",
        "pending_intent_ids",
        "recent_events",
        "user_speaking",
    }
)


class WorldStateStore:
    """Thread-safe monotonic-revision store for :class:`WorldState`."""

    def __init__(self, *, dry_run: bool = True, max_recent_events: int = 100) -> None:
        self._lock = threading.RLock()
        self._max_recent_events = max(1, int(max_recent_events))
        self._state = WorldState(
            revision=0,
            timestamp_ns=time.monotonic_ns(),
            dry_run=dry_run,
        )

    @property
    def revision(self) -> int:
        with self._lock:
            return self._state.revision

    @property
    def active_hwnd(self) -> int:
        with self._lock:
            return self._state.active_hwnd

    @property
    def active_pid(self) -> int:
        with self._lock:
            return self._state.active_pid

    @property
    def observation_epoch(self) -> int:
        with self._lock:
            return self._state.observation_epoch

    @property
    def metadata_complete(self) -> bool:
        with self._lock:
            return self._state.metadata_complete

    def _copy_state(self) -> WorldState:
        return WorldState(
            revision=self._state.revision,
            timestamp_ns=self._state.timestamp_ns,
            active_hwnd=self._state.active_hwnd,
            active_pid=self._state.active_pid,
            active_app_name=self._state.active_app_name,
            active_window_title=self._state.active_window_title,
            observation_epoch=self._state.observation_epoch,
            metadata_complete=self._state.metadata_complete,
            coordinate_space=self._state.coordinate_space,
            control_owner=self._state.control_owner,
            lease_epoch=self._state.lease_epoch,
            user_speaking=self._state.user_speaking,
            dry_run=self._state.dry_run,
            last_action_ok=self._state.last_action_ok,
            pending_intent_ids=list(self._state.pending_intent_ids),
            recent_events=[dict(ev) for ev in self._state.recent_events],
        )

    def advance_observation_epoch(self) -> int:
        """Monotonically advance ``observation_epoch`` and ``revision``, returning the new epoch."""
        with self._lock:
            self._state.observation_epoch += 1
            self._state.revision += 1
            self._state.timestamp_ns = time.monotonic_ns()
            return self._state.observation_epoch

    def update(self, **kwargs: Any) -> WorldState:
        """Apply field updates, increment ``revision``, and return a snapshot."""
        with self._lock:
            prev_hwnd = self._state.active_hwnd
            prev_pid = self._state.active_pid
            prev_app = self._state.active_app_name
            prev_meta = self._state.metadata_complete
            explicit_epoch = "observation_epoch" in kwargs

            if explicit_epoch:
                raw_ep = kwargs["observation_epoch"]
                if isinstance(raw_ep, bool) or not isinstance(raw_ep, int):
                    raise ValueError("observation_epoch must be an integer")
                if raw_ep < self._state.observation_epoch:
                    raise ValueError(
                        f"observation_epoch must be monotonic (>= {self._state.observation_epoch}), "
                        f"got {raw_ep}"
                    )

            for key, val in kwargs.items():
                if key not in _WORLD_STATE_FIELDS:
                    raise KeyError(f"Unknown WorldState field: {key!r}")
                if key == "pending_intent_ids":
                    setattr(self._state, key, list(val))
                elif key == "recent_events":
                    setattr(self._state, key, [dict(e) for e in val][-self._max_recent_events :])
                else:
                    setattr(self._state, key, val)

            if not explicit_epoch and (
                self._state.active_hwnd != prev_hwnd
                or self._state.active_pid != prev_pid
                or self._state.active_app_name != prev_app
                or (prev_meta and not self._state.metadata_complete)
            ):
                self._state.observation_epoch += 1

            self._state.revision += 1
            self._state.timestamp_ns = time.monotonic_ns()
            return self._copy_state()

    def record_event(self, kind: str, payload: dict[str, Any] | None = None) -> int:
        """Append an event, increment ``revision``, and return the new revision."""
        with self._lock:
            now_ns = time.monotonic_ns()
            self._state.recent_events.append(
                {
                    "ts_ns": now_ns,
                    "kind": str(kind),
                    "payload": dict(payload or {}),
                }
            )
            if len(self._state.recent_events) > self._max_recent_events:
                self._state.recent_events = self._state.recent_events[-self._max_recent_events :]
            self._state.revision += 1
            self._state.timestamp_ns = now_ns
            return self._state.revision

    def snapshot(self) -> WorldState:
        """Return a thread-safe snapshot of the current :class:`WorldState`."""
        with self._lock:
            return self._copy_state()

    def to_dict(self) -> dict[str, Any]:
        """Serialize the current :class:`WorldState` snapshot to a plain dict."""
        snap = self.snapshot()
        return {
            "revision": snap.revision,
            "timestamp_ns": snap.timestamp_ns,
            "active_hwnd": snap.active_hwnd,
            "active_pid": snap.active_pid,
            "active_app_name": snap.active_app_name,
            "active_window_title": snap.active_window_title,
            "observation_epoch": snap.observation_epoch,
            "metadata_complete": snap.metadata_complete,
            "coordinate_space": (
                snap.coordinate_space.to_dict() if snap.coordinate_space is not None else None
            ),
            "control_owner": snap.control_owner,
            "lease_epoch": snap.lease_epoch,
            "user_speaking": snap.user_speaking,
            "dry_run": snap.dry_run,
            "last_action_ok": snap.last_action_ok,
            "pending_intent_ids": list(snap.pending_intent_ids),
            "recent_events": [dict(e) for e in snap.recent_events],
        }


@dataclass(slots=True)
class ActionIntent:
    """Typed action request evaluated by :class:`ActionGateway` before execution."""

    action_id: str
    source: str
    capability: str
    target: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    observed_revision: int | None = None
    lease_id: str | None = None
    lease_epoch: int | None = None
    deadline_ns: int | None = None
    expected_hwnd: int | None = None
    expected_pid: int | None = None
    observation_epoch: int | None = None
    metadata_complete: bool | None = None
    target_app: str = ""
    target_window_title: str = ""
    allow_restricted_targets: bool = False
    dry_run: bool | None = None
    cancel_event: threading.Event | None = None
    max_revision_skew: int | None = None
    trust_level: TrustLevel = "model_inferred"
    side_effect: ActionSideEffect = "local_write"
    approval_token: str | None = None
    context_texts: list[str] = field(default_factory=list)
    structured_box_norm: tuple[int, int, int, int] | None = None
    visual_box_norm: tuple[int, int, int, int] | None = None
    resources: tuple[str, ...] = ()
    trace_id: str = ""
    coordinate_space: CoordinateSpace | None = None

    def __post_init__(self) -> None:
        tid = str(self.trace_id or "").strip()
        self.trace_id = tid if tid else f"tr_{uuid.uuid4().hex[:16]}"


@dataclass(slots=True)
class GatewayDecision:
    """Outcome returned by :meth:`ActionGateway.dispatch`."""

    ok: bool
    executed: bool
    dry_run: bool
    blocked_reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    action_id: str = ""
    lease_epoch: int = 0
    world_revision: int = 0
    execution_mode: Literal["simulated", "executed", "verified", "blocked"] = "simulated"
    trace_id: str = ""
    skill_promotion_hint: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        tid = str(self.trace_id or "").strip()
        self.trace_id = tid if tid else f"tr_{uuid.uuid4().hex[:16]}"


def validate_window_and_coord_freshness(
    intent: ActionIntent,
    snap: WorldState,
) -> tuple[str, dict[str, Any]] | None:
    """Validate Step 5 target-window identity, monotonic observation epoch, metadata completeness, and DPI coords."""
    meta_ok = (snap.metadata_complete is not False) and (intent.metadata_complete is not False)
    needs_complete_meta = (
        (intent.metadata_complete is False)
        or (intent.side_effect != "read_only")
        or is_gui_actuation_capability(intent.capability)
        or (intent.expected_hwnd is not None)
        or (intent.expected_pid is not None)
        or (intent.observation_epoch is not None)
    )
    if not meta_ok and needs_complete_meta:
        return (
            "STALE_WINDOW",
            {
                "ok": False,
                "reason": "STALE_WINDOW",
                "metadata_complete": False,
                "expected_hwnd": intent.expected_hwnd,
                "active_hwnd": snap.active_hwnd,
                "expected_pid": intent.expected_pid,
                "active_pid": snap.active_pid,
            },
        )

    if (
        intent.expected_hwnd is not None
        and intent.expected_hwnd != 0
        and snap.active_hwnd != 0
        and intent.expected_hwnd != snap.active_hwnd
    ):
        return (
            "STALE_WINDOW",
            {
                "ok": False,
                "reason": "STALE_WINDOW",
                "expected_hwnd": intent.expected_hwnd,
                "active_hwnd": snap.active_hwnd,
            },
        )

    if intent.expected_pid is not None and (
        intent.expected_pid <= 0 or snap.active_pid <= 0 or intent.expected_pid != snap.active_pid
    ):
        return (
            "STALE_WINDOW",
            {
                "ok": False,
                "reason": "STALE_WINDOW",
                "expected_pid": intent.expected_pid,
                "active_pid": snap.active_pid,
            },
        )

    if intent.observation_epoch is not None and (
        intent.observation_epoch < 0 or intent.observation_epoch != snap.observation_epoch
    ):
        return (
            "STALE_WINDOW",
            {
                "ok": False,
                "reason": "STALE_WINDOW",
                "expected_observation_epoch": intent.observation_epoch,
                "current_observation_epoch": snap.observation_epoch,
            },
        )

    if intent.coordinate_space is not None and snap.coordinate_space is not None:
        ok_cs, msg_cs = validate_coordinate_space_match(
            intent.coordinate_space,
            snap.coordinate_space,
            raise_on_mismatch=False,
        )
        if not ok_cs:
            return (
                ERR_COORDINATE_SPACE_MISMATCH,
                {
                    "ok": False,
                    "reason": ERR_COORDINATE_SPACE_MISMATCH,
                    "mismatch": msg_cs,
                },
            )

    return None


class ActionGateway:
    """Centralized safety, lease, freshness, cancellation, and dry-run gate."""

    def __init__(
        self,
        lease_manager: LeaseManager | None = None,
        world_state: WorldStateStore | None = None,
        cost_guard: CostGuard | None = None,
        dry_run: bool = True,
        policy_engine: SecurityPolicyEngine | None = None,
        cross_process_lease: CrossProcessLeaseStore | None = None,
        lease_resource_key: str = "desktop_input",
        *,
        profile: ExecutionProfile | None = None,
        middlewares: Sequence[Any] | None = None,
        commit_points: dict[str, CommitPointSpec] | Sequence[str] | None = None,
        snapshot_provider: Any | None = None,
        write_roots: Sequence[Path | str] | None = None,
        stop_sentinel_path: Path | str | None = None,
        promotion_tracker: EscapeHatchPromotionTracker | None = None,
    ) -> None:
        self.lease_manager: LeaseManager = lease_manager if lease_manager is not None else LeaseManager()
        self.world_state: WorldStateStore = (
            world_state if world_state is not None else WorldStateStore(dry_run=dry_run)
        )
        self.cost_guard: CostGuard | None = cost_guard
        self.policy_engine: SecurityPolicyEngine = (
            policy_engine if policy_engine is not None else SecurityPolicyEngine()
        )
        self.cross_process_lease: CrossProcessLeaseStore | None = cross_process_lease
        self.lease_resource_key: str = str(lease_resource_key)
        self.dry_run: bool = bool(dry_run)
        self.profile: ExecutionProfile | None = profile
        self.promotion_tracker: EscapeHatchPromotionTracker = (
            promotion_tracker
            if promotion_tracker is not None
            else EscapeHatchPromotionTracker()
        )
        self._cancel_lock = threading.RLock()
        self._cancel_tokens: dict[str, threading.Event] = {}
        self._thread_xleases = threading.local()
        self._pipeline: MiddlewarePipeline | None = None
        self._mw_ctx_cls: Any = None
        if middlewares is not None:
            from ..runtime.middleware import MiddlewareContext, MiddlewarePipeline

            self._mw_ctx_cls = MiddlewareContext
            self._pipeline = MiddlewarePipeline(list(middlewares), profile=profile or "fast")
        elif profile is not None:
            from ..runtime.middleware import MiddlewareContext, build_middleware_pipeline

            self._mw_ctx_cls = MiddlewareContext
            eff_roots = (
                write_roots
                if write_roots is not None
                else self.policy_engine.config.allowed_write_roots
            )
            self._pipeline = build_middleware_pipeline(
                profile,
                commit_points=commit_points,
                snapshot_provider=snapshot_provider,
                write_roots=eff_roots,
                stop_sentinel_path=stop_sentinel_path,
            )

    def _record_promotion_telemetry(
        self,
        intent: ActionIntent,
        decision: GatewayDecision,
    ) -> GatewayDecision:
        is_cap_unavailable = (
            decision.blocked_reason == "CAPABILITY_UNAVAILABLE"
            or str(decision.detail.get("reason", "")).strip().upper() == "CAPABILITY_UNAVAILABLE"
        )
        if not is_cap_unavailable and not (
            decision.ok and is_escape_hatch_capability(intent.capability)
        ):
            return decision
        hint = self.promotion_tracker.record_intent(
            capability=intent.capability,
            target=intent.target,
            arguments=intent.arguments,
            blocked_reason=decision.blocked_reason,
            detail=decision.detail,
        )
        if hint is not None:
            hint_dict = hint.to_dict()
            decision.skill_promotion_hint = hint_dict
            decision.detail["skill_promotion_hint"] = hint_dict
        return decision

    def register_commit_point(self, capability: str, spec: CommitPointSpec | None = None) -> None:
        """Register a domain commit point on the active middleware pipeline (if configured)."""
        if self._pipeline is None:
            return
        from ..runtime.middleware import CommitPointMiddleware

        mw = self._pipeline.get_middleware(CommitPointMiddleware)
        if mw is not None:
            mw.register(capability, spec)

    def set_snapshot_provider(self, provider: Any | None) -> None:
        """Attach or replace the snapshot/rollback provider on the active middleware pipeline."""
        if self._pipeline is None:
            return
        from ..runtime.middleware import SnapshotMiddleware

        mw = self._pipeline.get_middleware(SnapshotMiddleware)
        if mw is not None:
            mw.snapshot_provider = provider

    def register_cancel_token(self, call_id: str) -> threading.Event:
        """Create (or return existing) cancellation event registered under ``call_id``."""
        with self._cancel_lock:
            evt = self._cancel_tokens.get(call_id)
            if evt is None:
                evt = threading.Event()
                self._cancel_tokens[call_id] = evt
            return evt

    def cancel_call(self, call_id: str) -> bool:
        """Signal cancellation for ``call_id``. Returns True if a token was registered."""
        with self._cancel_lock:
            evt = self._cancel_tokens.get(call_id)
            if evt is None:
                evt = threading.Event()
                evt.set()
                self._cancel_tokens[call_id] = evt
                return False
            evt.set()
            return True

    def cancel_all_calls(self) -> int:
        """Signal cancellation on all registered call tokens."""
        with self._cancel_lock:
            count = 0
            for evt in self._cancel_tokens.values():
                if not evt.is_set():
                    evt.set()
                    count += 1
            return count

    def _is_cancelled(self, intent: ActionIntent) -> bool:
        if intent.cancel_event is not None and intent.cancel_event.is_set():
            return True
        with self._cancel_lock:
            tok = self._cancel_tokens.get(intent.action_id)
            if tok is not None and tok.is_set():
                return True
        return False

    def dispatch(
        self,
        intent: ActionIntent,
        executor: Callable[[], dict[str, Any]],
        *,
        confirm_commit: bool = False,
    ) -> GatewayDecision:
        """Validate ``intent`` through all safety gates and execute ``executor`` if permitted."""
        trace_id = intent.trace_id
        if self._pipeline is not None:
            eff_dry_run = bool(self.dry_run or intent.dry_run)
            ctx = self._mw_ctx_cls(
                intent=intent,
                gateway=self,
                eff_dry_run=eff_dry_run,
                world_revision=self.world_state.revision,
                lease_epoch=self.lease_manager.epoch,
                profile=self._pipeline.profile,
                metadata={"confirm_commit": bool(confirm_commit), "trace_id": trace_id},
            )
            return self._record_promotion_telemetry(intent, self._pipeline.execute(ctx, executor))

        snap = self.world_state.snapshot()
        epoch = self.lease_manager.epoch
        eff_dry_run = bool(self.dry_run or intent.dry_run)

        def _blocked(
            reason: str,
            *,
            detail: dict[str, Any] | None = None,
            lease_epoch: int | None = None,
            world_revision: int | None = None,
        ) -> GatewayDecision:
            dec = GatewayDecision(
                ok=False,
                executed=False,
                dry_run=eff_dry_run,
                blocked_reason=reason,
                detail=detail if detail is not None else {"ok": False, "reason": reason},
                action_id=intent.action_id,
                lease_epoch=epoch if lease_epoch is None else lease_epoch,
                world_revision=snap.revision if world_revision is None else world_revision,
                execution_mode="blocked",
                trace_id=trace_id,
            )
            return self._record_promotion_telemetry(intent, dec)

        # 1. CancelToken check
        if self._is_cancelled(intent):
            return _blocked("CANCELLED")

        # Gate 0: Code-enforced SecurityPolicyEngine check (always enforced, even under dry_run)
        policy_decision = self.policy_engine.evaluate_intent(intent, world_state=snap)
        if not policy_decision.allowed:
            self.world_state.record_event(
                "action_policy_blocked",
                {
                    "action_id": intent.action_id,
                    "trace_id": trace_id,
                    "source": intent.source,
                    "capability": intent.capability,
                    "reason": policy_decision.reason,
                },
            )
            return _blocked(
                policy_decision.reason,
                detail={
                    "ok": False,
                    "reason": policy_decision.reason,
                    "policy": policy_decision.to_dict(),
                },
                world_revision=self.world_state.snapshot().revision,
            )

        # 2. Emergency stop / Human lock check
        if intent.source not in ("human", "emergency_stop"):
            if self.lease_manager.emergency_stopped:
                return _blocked("EMERGENCY_STOPPED")
            if self.lease_manager.human_locked:
                return _blocked("HUMAN_LOCKED")

        # 2.2 Budget guard check
        if self.cost_guard is not None and intent.source not in ("human", "emergency_stop"):
            try:
                self.cost_guard.check_budget()
            except BudgetExceededError as exc:
                return _blocked(
                    "BUDGET_EXCEEDED",
                    detail={"ok": False, "reason": "BUDGET_EXCEEDED", "error": str(exc)},
                )

        # 2.5 Cross-process lease / strict multi-resource mutual exclusion
        cap_name = str(intent.capability or "").strip()
        is_os_input = (
            cap_name.startswith(_OS_INPUT_CAPABILITY_PREFIXES)
            and cap_name not in _READ_ONLY_OBSERVATION_CAPABILITIES
        )
        raw_resources = {str(r).strip() for r in intent.resources if r and str(r).strip()}
        if is_os_input:
            raw_resources.add("desktop_input")
        req_resources = tuple(sorted(raw_resources)) or (self.lease_resource_key,)
        requires_lease_acquire = (intent.side_effect != "read_only") or is_os_input
        is_xlease = bool(intent.lease_id is not None and intent.lease_id.startswith("xlease_"))
        ephemeral_leases: list[CrossProcessLease] = []
        prev_held_snapshot: dict[str, CrossProcessLease] | None = None

        if self.cross_process_lease is not None and intent.source not in ("human", "emergency_stop"):
            held_map: dict[str, CrossProcessLease] = getattr(self._thread_xleases, "held", {})
            if is_xlease:
                for rk in req_resources:
                    x_valid, x_reason = self.cross_process_lease.validate(
                        intent.lease_id,
                        expected_epoch=intent.lease_epoch,
                        resource_key=rk,
                    )
                    if not x_valid:
                        return _blocked(
                            x_reason,
                            detail={"ok": False, "reason": x_reason, "resource_key": rk},
                        )
            elif not requires_lease_acquire:
                for rk in req_resources:
                    x_valid, x_reason = self.cross_process_lease.validate(
                        None,
                        resource_key=rk,
                    )
                    if not x_valid:
                        return _blocked(
                            x_reason,
                            detail={"ok": False, "reason": x_reason, "resource_key": rk},
                        )
            else:
                for rk in req_resources:
                    held_lease = held_map.get(rk)
                    if held_lease is not None:
                        x_valid, x_reason = self.cross_process_lease.validate(
                            held_lease.lease_id,
                            expected_epoch=held_lease.epoch,
                            resource_key=rk,
                        )
                        if not x_valid:
                            return _blocked(
                                x_reason,
                                detail={"ok": False, "reason": x_reason, "resource_key": rk},
                            )
                to_acquire = [rk for rk in req_resources if rk not in held_map]
                if to_acquire:
                    acq_owner = f"{intent.source}:pid{os.getpid()}"
                    acq_prio = PRIORITY_LIVE if intent.source == "live" else PRIORITY_MACRO
                    acquired, acq_reason, ephemeral_leases = self.cross_process_lease.acquire_many(
                        owner=acq_owner,
                        resources=to_acquire,
                        priority=acq_prio,
                        ttl_s=15.0,
                    )
                    if not acquired:
                        return _blocked(
                            acq_reason,
                            detail={"ok": False, "reason": acq_reason, "resources": list(req_resources)},
                        )
                    prev_held_snapshot = dict(held_map)
                    new_held = dict(held_map)
                    for lease in ephemeral_leases:
                        new_held[lease.resource_key] = lease
                    self._thread_xleases.held = new_held

        try:
            # 3. ControlLease check
            if not is_xlease and (intent.lease_id is not None or intent.lease_epoch is not None):
                valid, lease_reason = self.lease_manager.is_valid(intent.lease_id, intent.lease_epoch)
                if not valid:
                    return _blocked(lease_reason, lease_epoch=self.lease_manager.epoch)

            # 4. Deadline freshness check
            if intent.deadline_ns is not None and time.monotonic_ns() > intent.deadline_ns:
                return _blocked("DEADLINE_EXCEEDED")

            # 5. Active window staleness, identity, monotonic epoch & coordinate space check
            win_err = validate_window_and_coord_freshness(intent, snap)
            if win_err is not None:
                win_reason, win_detail = win_err
                return _blocked(win_reason, detail=win_detail)

            # 6. Revision staleness check
            if (
                intent.observed_revision is not None
                and intent.max_revision_skew is not None
                and (snap.revision - intent.observed_revision) > intent.max_revision_skew
            ):
                return _blocked(
                    "STALE_WORLD_REVISION",
                    detail={
                        "ok": False,
                        "reason": "STALE_WORLD_REVISION",
                        "observed_revision": intent.observed_revision,
                        "current_revision": snap.revision,
                        "max_revision_skew": intent.max_revision_skew,
                    },
                )

            # 7. Effective dry_run check (NEVER invoke executor)
            if eff_dry_run:
                rev = self.world_state.record_event(
                    "action_dry_run",
                    {
                        "action_id": intent.action_id,
                        "trace_id": trace_id,
                        "source": intent.source,
                        "capability": intent.capability,
                        "target": intent.target,
                    },
                )
                return self._record_promotion_telemetry(
                    intent,
                    GatewayDecision(
                        ok=True,
                        executed=False,
                        dry_run=True,
                        blocked_reason="",
                        detail={
                            "ok": True,
                            "simulated": True,
                            "dry_run": True,
                            "execution_mode": "simulated",
                            "capability": intent.capability,
                            "target": intent.target,
                            "arguments": dict(intent.arguments),
                        },
                        action_id=intent.action_id,
                        lease_epoch=self.lease_manager.epoch,
                        world_revision=rev,
                        execution_mode="simulated",
                        trace_id=trace_id,
                    ),
                )

            # 8. Execute side-effect callback and record outcome
            try:
                res = dict(executor())
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {exc}"
                ws_err = self.world_state.update(
                    control_owner=self.lease_manager.active_owner(),
                    lease_epoch=self.lease_manager.epoch,
                    last_action_ok=False,
                )
                self.world_state.record_event(
                    "action_error",
                    {
                        "action_id": intent.action_id,
                        "trace_id": trace_id,
                        "capability": intent.capability,
                        "error": err_msg,
                    },
                )
                return GatewayDecision(
                    ok=False,
                    executed=True,
                    dry_run=False,
                    blocked_reason=f"EXECUTOR_ERROR:{type(exc).__name__}",
                    detail={"ok": False, "error": err_msg},
                    action_id=intent.action_id,
                    lease_epoch=self.lease_manager.epoch,
                    world_revision=ws_err.revision,
                    execution_mode="executed",
                    trace_id=trace_id,
                )

            ok = bool(res.get("ok", True))
            raw_mode = res.get("execution_mode")
            if eff_dry_run:
                exec_mode: Literal["simulated", "executed", "verified", "blocked"] = "simulated"
            elif raw_mode == "verified" and ok:
                exec_mode = "verified"
            elif raw_mode in ("executed", "blocked"):
                exec_mode = raw_mode
            else:
                exec_mode = "executed"
            executed_flag = bool(res.get("steps_executed", 0) > 0) if exec_mode == "blocked" else True
            ws_after = self.world_state.update(
                control_owner=self.lease_manager.active_owner(),
                lease_epoch=self.lease_manager.epoch,
                last_action_ok=ok,
            )
            self.world_state.record_event(
                "action_executed",
                {
                    "action_id": intent.action_id,
                    "trace_id": trace_id,
                    "source": intent.source,
                    "capability": intent.capability,
                    "ok": ok,
                },
            )
            return self._record_promotion_telemetry(
                intent,
                GatewayDecision(
                    ok=ok,
                    executed=executed_flag,
                    dry_run=False,
                    blocked_reason="" if ok else str(res.get("reason", "ACTION_FAILED")),
                    detail=res,
                    action_id=intent.action_id,
                    lease_epoch=self.lease_manager.epoch,
                    world_revision=ws_after.revision,
                    execution_mode=exec_mode,
                    trace_id=trace_id,
                ),
            )
        finally:
            if prev_held_snapshot is not None:
                self._thread_xleases.held = prev_held_snapshot
            if ephemeral_leases and self.cross_process_lease is not None:
                self.cross_process_lease.release_many(ephemeral_leases)


__all__ = [
    "PRIORITY_EMERGENCY_STOP",
    "PRIORITY_HUMAN",
    "PRIORITY_INTERACTIVE",
    "PRIORITY_LIVE",
    "PRIORITY_MACRO",
    "PRIORITY_PLANNER",
    "PRIORITY_SAFETY",
    "ActionGateway",
    "ActionIntent",
    "ControlLease",
    "GatewayDecision",
    "LeaseManager",
    "WorldState",
    "WorldStateStore",
    "validate_window_and_coord_freshness",
]
