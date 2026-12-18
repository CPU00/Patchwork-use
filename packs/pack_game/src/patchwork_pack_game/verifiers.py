"""Domain verifiers for telemetry hygiene, state mutation, cold-restart persistence, visual fusion, and compliance."""

from __future__ import annotations

from typing import Any

from patchwork_use.kernel.world_model import WorldModel
from patchwork_use.runtime.evidence import EvidenceFusion
from patchwork_use.spi.pack import VerifierCallable, verifier

from .pack import GamePackBridge


def build_verifiers(bridge: GamePackBridge) -> list[VerifierCallable]:
    """Build all 5 domain verifiers declared in ``patchwork.plugin.json``."""

    @verifier(
        "game.telemetry_clean",
        description="Verify zero client or server error signatures in telemetry.",
    )
    def verify_telemetry_clean(ctx: dict[str, Any]) -> dict[str, Any]:
        del ctx
        diff = bridge.last_telemetry_diff
        if diff:
            client_errors = list(diff.get("client_errors") or [])
            server_errors = list(diff.get("server_errors") or [])
        else:
            snap = bridge.call("telemetry.snapshot", {"advance_cursors": False, "update_baseline": False})
            client_errors = list(snap.get("client_errors") or [])
            server_errors = list(snap.get("server_errors") or [])
        ok = len(client_errors) == 0 and len(server_errors) == 0
        return {
            "ok": ok,
            "actual": {"client_errors": client_errors, "server_errors": server_errors},
            "expected": {"client_errors": [], "server_errors": []},
            "confidence": 1.0,
            "detail": (
                ""
                if ok
                else f"Telemetry errors detected: client={len(client_errors)}, server={len(server_errors)}"
            ),
        }

    @verifier(
        "game.state_mutated",
        description="Verify that expected database/state tables actually mutated (catches silent server no-ops).",
    )
    def verify_state_mutated(
        ctx: dict[str, Any],
        tables: list[str] | tuple[str, ...] | None = None,
        min_mutated: int = 1,
    ) -> dict[str, Any]:
        del ctx
        diff = bridge.last_telemetry_diff or bridge.call("telemetry.diff", {"advance_cursors": False})
        mutated = list(diff.get("mutated_tables") or [])
        expected = [str(t) for t in (tables or []) if str(t).strip()]
        if expected:
            missing = [t for t in expected if t not in mutated]
            ok = len(missing) == 0
            detail = "" if ok else f"Expected mutated tables did not change: {missing} (actual={mutated})"
        else:
            ok = len(mutated) >= int(min_mutated)
            detail = "" if ok else f"Mutated table count {len(mutated)} < required {int(min_mutated)}"
        return {
            "ok": ok,
            "actual": mutated,
            "expected": expected if expected else f">={int(min_mutated)} mutated tables",
            "confidence": 1.0,
            "detail": detail,
        }

    @verifier(
        "game.cold_restart_persisted",
        description="Verify that state mutations survive a cold client/server restart without rollback.",
    )
    def verify_cold_restart_persisted(
        ctx: dict[str, Any],
        tables: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        del ctx
        check = bridge.call("cold_restart.verify", {"tables": list(tables or [])})
        persisted = bool(check.get("persisted", False))
        reverted = list(check.get("reverted_tables") or [])
        return {
            "ok": persisted,
            "actual": {"persisted": persisted, "reverted_tables": reverted},
            "expected": {"persisted": True, "reverted_tables": []},
            "confidence": 1.0,
            "detail": "" if persisted else f"Cold restart reverted tables: {reverted}",
        }

    @verifier(
        "game.no_visual_telemetry_conflict",
        description="Fuse native semantic game.state with local visual/CV observations via EvidenceFusion.",
    )
    def verify_no_visual_telemetry_conflict(
        ctx: dict[str, Any],
        attr: str = "screen",
        scope: str = "game.state",
    ) -> dict[str, Any]:
        wm = ctx.get("world_model")
        if not isinstance(wm, WorldModel):
            return {
                "ok": False,
                "conflict": False,
                "confidence": 0.0,
                "detail": "WORLD_MODEL_UNAVAILABLE",
            }
        entities = wm.get_entities(scope)
        entity_id = bridge.profile.game_id or "game"
        if entities:
            entity_id = next(iter(entities.values())).entity_id
        fused = EvidenceFusion.fuse_world_attribute(wm, scope, entity_id, attr)
        conflict = bool(fused.get("conflict", False))
        ok = bool(fused.get("ok", False)) and not conflict
        return {
            "ok": ok,
            "conflict": conflict,
            "confidence": float(fused.get("confidence", 0.0)),
            "actual": fused,
            "expected": "no_visual_telemetry_conflict",
            "detail": (
                f"EvidenceFusion conflict on {scope}:{entity_id}.{attr} (sources={fused.get('sources')})"
                if conflict
                else ""
            ),
        }

    @verifier(
        "game.architecture_compliant",
        description="Verify 5-layer architecture compliance, L4 multi-tier grounding ladder, and zero bypasses.",
    )
    def verify_architecture_compliant(
        ctx: dict[str, Any],
        require_skill_distilled: bool = False,
    ) -> dict[str, Any]:
        del ctx
        ladder = bridge.grounding.enforce_multitier_ladder()
        state = dict(bridge.compliance_state)
        state["l4_multitier_bound"] = bool(ladder.get("ok", False))

        violations: list[str] = []
        for req_key in (
            "l1_decision_audited",
            "l2_live_connected",
            "l3_vector_indexed",
            "l4_multitier_bound",
            "l5_adapter_bound",
        ):
            if not state.get(req_key, False):
                violations.append(f"missing:{req_key}")
        if require_skill_distilled and not state.get("skill_distilled", False):
            violations.append("missing:skill_distilled")
        if state.get("used_manual_screenshot_loop", False):
            violations.append("ARCHITECTURE_BYPASS:used_manual_screenshot_loop")
        if state.get("used_bypass_click_script", False):
            violations.append("ARCHITECTURE_BYPASS:used_bypass_click_script")

        ok = len(violations) == 0
        return {
            "ok": ok,
            "actual": {"compliance_state": state, "ladder": ladder, "violations": violations},
            "expected": "zero_architecture_violations",
            "confidence": 1.0,
            "detail": "" if ok else f"Architecture violations: {', '.join(violations)}",
        }

    return [
        verify_telemetry_clean,
        verify_state_mutated,
        verify_cold_restart_persisted,
        verify_no_visual_telemetry_conflict,
        verify_architecture_compliant,
    ]


__all__ = [
    "build_verifiers",
]
