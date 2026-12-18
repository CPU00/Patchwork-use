"""Typed domain observers feeding Patchwork-Use WorldModel (window, state, telemetry, visual)."""

from __future__ import annotations

from patchwork_use.kernel.types import StateEntity
from patchwork_use.spi.pack import ObserverCallable, observer

from .pack import GamePackBridge


def build_observers(bridge: GamePackBridge) -> list[ObserverCallable]:
    """Build primary semantic/telemetry observers and secondary visual CV observer."""

    @observer(
        "game.window",
        detail="semantic",
        source="native_api",
        reliability=1.0,
        primary=True,
        description="Game window attachment, backend health, and frame capture status.",
    )
    def observe_game_window() -> list[StateEntity]:
        state = bridge.call("state.get")
        raw_health = state.get("health")
        health: dict[str, object] = raw_health if isinstance(raw_health, dict) else {}
        game_id = str(state.get("game_id", bridge.profile.game_id or "game"))
        res_w, res_h = bridge.profile.target_resolution
        return [
            StateEntity(
                scope="game.window",
                entity_id=game_id,
                kind="window",
                attributes={
                    "game_id": game_id,
                    "display_name": str(state.get("display_name", bridge.profile.display_name)),
                    "backend": str(state.get("backend", bridge.primary_backend.name)),
                    "backend_kind": str(state.get("backend_kind", bridge.primary_backend.kind)),
                    "attached": bool(health.get("attached", health.get("ok", False))),
                    "healthy": bool(health.get("ok", False)),
                    "width": int(res_w),
                    "height": int(res_h),
                    "frame_stats": dict(state.get("frame_stats") or {}),
                },
                source="native_api",
                confidence=1.0,
            )
        ]

    @observer(
        "game.state",
        detail="semantic",
        source="native_api",
        reliability=0.95,
        primary=True,
        description="Primary semantic game state (active screen, currency, stage clears, tables).",
    )
    def observe_game_state() -> list[StateEntity]:
        state = bridge.call("state.get")
        game_id = str(state.get("game_id", bridge.profile.game_id or "game"))
        return [
            StateEntity(
                scope="game.state",
                entity_id=game_id,
                kind="game_state",
                attributes={
                    "game_id": game_id,
                    "screen": str(state.get("screen", "unknown")),
                    "gold": int(state.get("gold", 0)),
                    "stamina": int(state.get("stamina", 0)),
                    "stage_clears": int(state.get("stage_clears", 0)),
                    "tables": dict(state.get("tables") or {}),
                },
                source="native_api",
                confidence=0.95,
            )
        ]

    @observer(
        "game.state",
        name="game_visual_cv",
        detail="visual",
        source="local_ocr_cv",
        reliability=0.65,
        primary=False,
        description="Secondary local visual/CV estimate of screen, gold, and stage_clears for EvidenceFusion.",
    )
    def observe_game_visual_cv() -> list[StateEntity]:
        vis = bridge.call("visual.get")
        game_id = str(vis.get("game_id", bridge.profile.game_id or "game"))
        return [
            StateEntity(
                scope="game.state",
                entity_id=game_id,
                kind="game_state",
                attributes={
                    "game_id": game_id,
                    "screen": str(vis.get("screen", "unknown")),
                    "gold": int(vis.get("gold", 0)),
                    "stage_clears": int(vis.get("stage_clears", 0)),
                },
                source="local_ocr_cv",
                confidence=0.65,
            )
        ]

    @observer(
        "game.telemetry",
        detail="semantic",
        source="telemetry_oracle",
        reliability=1.0,
        primary=True,
        description="Four-signal telemetry oracle (read-only SQLite/state, client/server logs, health).",
    )
    def observe_game_telemetry() -> list[StateEntity]:
        snap = bridge.call("telemetry.snapshot", {"advance_cursors": False, "update_baseline": False})
        game_id = str(snap.get("game_id", bridge.profile.game_id or "game"))
        return [
            StateEntity(
                scope="game.telemetry",
                entity_id=game_id,
                kind="telemetry",
                attributes={
                    "game_id": game_id,
                    "clean": bool(snap.get("clean", True)),
                    "sqlite_mode": str(snap.get("sqlite_mode", "backend_state")),
                    "client_error_count": len(snap.get("client_errors") or []),
                    "server_error_count": len(snap.get("server_errors") or []),
                    "table_count": len(snap.get("tables") or {}),
                    "mutated_tables": list(bridge.last_telemetry_diff.get("mutated_tables") or []),
                },
                source="telemetry_oracle",
                confidence=1.0,
            )
        ]

    @observer(
        "game.visual",
        name="game_visual_frame",
        detail="visual",
        source="local_ocr_cv",
        reliability=0.65,
        primary=True,
        description="Latest captured frame dimensions, RGB statistics, and visual conflict flag.",
    )
    def observe_game_visual() -> list[StateEntity]:
        vis = bridge.call("visual.get")
        game_id = str(vis.get("game_id", bridge.profile.game_id or "game"))
        return [
            StateEntity(
                scope="game.visual",
                entity_id=game_id,
                kind="visual_frame",
                attributes={
                    "game_id": game_id,
                    "screen": str(vis.get("screen", "unknown")),
                    "frame_id": vis.get("frame_id"),
                    "width": int(vis.get("width", 0)),
                    "height": int(vis.get("height", 0)),
                    "mean_rgb": list(vis.get("mean_rgb") or [0.0, 0.0, 0.0]),
                    "visual_conflict": bool(vis.get("visual_conflict", False)),
                    "source": str(vis.get("source", "local_ocr_cv")),
                },
                source="local_ocr_cv",
                confidence=0.65,
            )
        ]

    return [
        observe_game_window,
        observe_game_state,
        observe_game_visual_cv,
        observe_game_telemetry,
        observe_game_visual,
    ]


__all__ = [
    "build_observers",
]
