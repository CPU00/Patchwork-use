"""Three-channel interruption controller and interaction-mode actuation guard."""

from __future__ import annotations

from collections.abc import Callable
import inspect
import threading
from typing import Any, Literal

from ..core.gateway import ActionGateway, ActionIntent, PRIORITY_HUMAN

InteractionMode = Literal["observe", "coach", "copilot", "autopilot", "teach"]

MODE_CAN_ACTUATE: dict[InteractionMode, bool] = {
    "observe": False,
    "coach": False,
    "teach": False,
    "copilot": True,
    "autopilot": True,
}

StopCallback = Callable[..., Any]


def _invoke_stop_callback(cb: StopCallback | None, reason: str) -> bool:
    """Invoke a stop callback with ``reason`` if it accepts an argument, else 0-arg."""
    if cb is None:
        return False
    try:
        sig = inspect.signature(cb)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
        ]
        if params:
            cb(reason)
        else:
            cb()
    except (TypeError, ValueError):
        cb(reason)
    return True


class InterruptionController:
    """Separates speaking, thinking, and acting into 3 independent cancellation channels.

    - :meth:`stop_speaking`: aborts TTS/audio playback WITHOUT killing task or thinking,
      and WITHOUT revoking actuation leases.
    - :meth:`stop_thinking`: cancels in-flight planner/model inference WITHOUT revoking
      actuation leases or interrupting speaking.
    - :meth:`stop_acting`: immediately revokes non-human control leases and cancels all
      in-flight ``ActionGateway`` tokens so 0 queued OS clicks can fire.
    """

    def __init__(
        self,
        gateway: ActionGateway | None = None,
        *,
        mode: InteractionMode = "observe",
        on_stop_speaking: StopCallback | None = None,
        on_stop_thinking: StopCallback | None = None,
    ) -> None:
        if mode not in MODE_CAN_ACTUATE:
            raise ValueError(f"Unsupported interaction mode: {mode!r}")

        self.gateway: ActionGateway | None = gateway
        self._mode: InteractionMode = mode
        self._on_stop_speaking = on_stop_speaking
        self._on_stop_thinking = on_stop_thinking

        self._lock = threading.RLock()
        self._speaking_cancel_event = threading.Event()
        self._thinking_cancel_event = threading.Event()
        self._acting_cancel_event = threading.Event()

        self._speaking_epoch: int = 0
        self._thinking_epoch: int = 0
        self._acting_epoch: int = 0

    @property
    def mode(self) -> InteractionMode:
        with self._lock:
            return self._mode

    @property
    def speaking_cancel_event(self) -> threading.Event:
        return self._speaking_cancel_event

    @property
    def thinking_cancel_event(self) -> threading.Event:
        return self._thinking_cancel_event

    @property
    def acting_cancel_event(self) -> threading.Event:
        return self._acting_cancel_event

    @property
    def speaking_epoch(self) -> int:
        with self._lock:
            return self._speaking_epoch

    @property
    def thinking_epoch(self) -> int:
        with self._lock:
            return self._thinking_epoch

    @property
    def acting_epoch(self) -> int:
        with self._lock:
            return self._acting_epoch

    def reset_channel(self, channel: Literal["speaking", "thinking", "acting"]) -> None:
        """Clear the cancellation event for a specific channel so new work may run."""
        with self._lock:
            if channel == "speaking":
                self._speaking_cancel_event.clear()
            elif channel == "thinking":
                self._thinking_cancel_event.clear()
            elif channel == "acting":
                self._acting_cancel_event.clear()
            else:
                raise ValueError(f"Unknown channel: {channel!r}")

    def stop_speaking(self, reason: str = "") -> dict[str, Any]:
        """Abort TTS/audio playback without killing in-flight thinking or acting leases."""
        with self._lock:
            self._speaking_epoch += 1
            self._speaking_cancel_event.set()
            epoch = self._speaking_epoch
            cb = self._on_stop_speaking
            mode = self._mode

        callback_invoked = _invoke_stop_callback(cb, reason)
        return {
            "ok": True,
            "channel": "speaking",
            "reason": reason,
            "speaking_epoch": epoch,
            "callback_invoked": callback_invoked,
            "revoked_leases": False,
            "cancelled_calls": 0,
            "mode": mode,
        }

    def stop_thinking(self, reason: str = "") -> dict[str, Any]:
        """Cancel in-flight planner/model inference without revoking acting leases."""
        with self._lock:
            self._thinking_epoch += 1
            self._thinking_cancel_event.set()
            epoch = self._thinking_epoch
            cb = self._on_stop_thinking
            mode = self._mode

        callback_invoked = _invoke_stop_callback(cb, reason)
        return {
            "ok": True,
            "channel": "thinking",
            "reason": reason,
            "thinking_epoch": epoch,
            "callback_invoked": callback_invoked,
            "revoked_leases": False,
            "cancelled_calls": 0,
            "mode": mode,
        }

    def stop_acting(self, reason: str = "") -> dict[str, Any]:
        """Immediately revoke non-human leases and cancel all in-flight gateway calls."""
        with self._lock:
            self._acting_epoch += 1
            self._acting_cancel_event.set()
            acting_epoch = self._acting_epoch
            mode = self._mode
            gateway = self.gateway

        cancelled_calls = 0
        lease_epoch = 0
        human_lease_id = ""
        revoked_leases = False

        if gateway is not None:
            cancelled_calls = gateway.cancel_all_calls()
            human_lease = gateway.lease_manager.force_human_takeover(reason or "stop_acting")
            lease_epoch = human_lease.epoch
            human_lease_id = human_lease.lease_id
            revoked_leases = True
            gateway.world_state.update(
                control_owner="human",
                lease_epoch=lease_epoch,
            )
            gateway.world_state.record_event(
                "interruption_stop_acting",
                {
                    "reason": reason or "stop_acting",
                    "cancelled_calls": cancelled_calls,
                    "lease_epoch": lease_epoch,
                    "human_lease_id": human_lease_id,
                },
            )

        return {
            "ok": True,
            "channel": "acting",
            "reason": reason,
            "acting_epoch": acting_epoch,
            "revoked_leases": revoked_leases,
            "cancelled_calls": cancelled_calls,
            "lease_epoch": lease_epoch,
            "human_lease_id": human_lease_id,
            "mode": mode,
        }

    def set_mode(self, mode: InteractionMode) -> dict[str, Any]:
        """Switch interaction mode; non-actuating modes immediately revoke actuation leases."""
        if mode not in MODE_CAN_ACTUATE:
            raise ValueError(f"Unsupported interaction mode: {mode!r}")

        with self._lock:
            previous_mode = self._mode
            self._mode = mode
            can_act = MODE_CAN_ACTUATE[mode]
            gateway = self.gateway

        revoked_count = 0
        cancelled_calls = 0
        reason = "MODE_UPDATED"

        if not can_act:
            reason = "MODE_ACTUATION_DENIED"
            if gateway is not None:
                cancelled_calls = gateway.cancel_all_calls()
                revoked_count = gateway.lease_manager.revoke_all_below(PRIORITY_HUMAN)
                gateway.world_state.update(
                    control_owner=gateway.lease_manager.active_owner(),
                    lease_epoch=gateway.lease_manager.epoch,
                )
                gateway.world_state.record_event(
                    "mode_actuation_denied",
                    {
                        "previous_mode": previous_mode,
                        "mode": mode,
                        "revoked_leases": revoked_count,
                        "cancelled_calls": cancelled_calls,
                        "reason": reason,
                    },
                )

        return {
            "ok": True,
            "previous_mode": previous_mode,
            "mode": mode,
            "can_actuate": can_act,
            "revoked_leases": revoked_count,
            "cancelled_calls": cancelled_calls,
            "reason": reason,
        }

    def can_actuate(self) -> bool:
        """Return True iff the current interaction mode permits actuation."""
        with self._lock:
            return bool(MODE_CAN_ACTUATE[self._mode])

    def guard_intent(self, intent: ActionIntent) -> tuple[bool, str]:
        """Validate whether ``intent`` is permitted under current mode and gateway lease state."""
        if not self.can_actuate():
            return False, "MODE_ACTUATION_DENIED"

        gateway = self.gateway
        if gateway is not None:
            if intent.source not in ("human", "emergency_stop"):
                if gateway.lease_manager.emergency_stopped:
                    return False, "EMERGENCY_STOPPED"
                if gateway.lease_manager.human_locked:
                    return False, "HUMAN_LOCKED"
            if intent.lease_id is not None or intent.lease_epoch is not None:
                valid, lease_reason = gateway.lease_manager.is_valid(
                    intent.lease_id, intent.lease_epoch
                )
                if not valid:
                    return False, lease_reason

        return True, ""

    def status(self) -> dict[str, Any]:
        """Return a snapshot of mode and all 3 interruption channel states."""
        with self._lock:
            return {
                "mode": self._mode,
                "can_actuate": MODE_CAN_ACTUATE[self._mode],
                "speaking_cancelled": self._speaking_cancel_event.is_set(),
                "thinking_cancelled": self._thinking_cancel_event.is_set(),
                "acting_cancelled": self._acting_cancel_event.is_set(),
                "speaking_epoch": self._speaking_epoch,
                "thinking_epoch": self._thinking_epoch,
                "acting_epoch": self._acting_epoch,
            }


__all__ = [
    "InteractionMode",
    "InterruptionController",
    "MODE_CAN_ACTUATE",
    "StopCallback",
]
