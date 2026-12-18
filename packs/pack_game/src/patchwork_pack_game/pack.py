"""DomainPack factory and stateful bridge for ``patchwork-pack-game``."""

from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import time
from typing import Any

from patchwork_use.kernel.contracts import BridgeTransportProtocol, SnapshotProviderProtocol
from patchwork_use.skills.compiler import SkillCompiler, SkillRegistry, TrajectoryRecorder
from patchwork_use.skills.verifier import OutcomeVerifier
from patchwork_use.spi.decorators import CapabilityCallable, CapabilitySpec
from patchwork_use.spi.manifest import load_plugin_manifest
from patchwork_use.spi.pack import (
    DomainPack,
    ObserverCallable,
    ObserverSpec,
    RecipeCallable,
    RecipeSpec,
    VerifierCallable,
    VerifierSpec,
)
from patchwork_use.telemetry.sqlite_observer import ReadOnlySqliteObserver

from .backends import GameBackendProtocol, InMemoryMockBackend, build_backend_from_config
from .capture import FrameRingBuffer, TimestampedFrame
from .grounding import GameGroundingBridge, GameGroundingConfig
from .profile import BackendConfig, GameProfile
from .reflex import ReflexLoopEngine, roi_mean_rgb

_PACK_ROOT = Path(__file__).resolve().parents[2]


def _default_game_profile() -> GameProfile:
    return GameProfile(
        game_id="sample_rpg",
        display_name="Sample RPG Sandbox",
        target_resolution=(1280, 720),
        primary_backend=BackendConfig(kind="mock", name="mock_primary"),
        hotkeys={"dismiss": "escape", "confirm": "enter", "attack": "space"},
        overlay_dismiss_targets=("popup_close", "reward_confirm"),
    )


def _filter_tables(
    tables: dict[str, Any],
    ignored: tuple[str, ...],
) -> dict[str, Any]:
    if not ignored:
        return copy.deepcopy(tables)
    ignored_set = set(ignored)
    return {k: copy.deepcopy(v) for k, v in tables.items() if k not in ignored_set}


def _scan_log_incremental(
    log_path: str,
    patterns: tuple[str, ...],
    cursor: int,
) -> tuple[list[str], int]:
    if not log_path.strip():
        return ([], cursor)
    p = Path(log_path)
    if not p.is_file():
        return ([], cursor)
    try:
        size = p.stat().st_size
        start = cursor if 0 <= cursor <= size else 0
        with p.open("rb") as fh:
            fh.seek(start)
            chunk = fh.read()
            new_cursor = fh.tell()
    except OSError:
        return ([], cursor)

    if not chunk:
        return ([], new_cursor)

    text = chunk.decode("utf-8", errors="replace")
    hits: list[str] = []
    for line in text.splitlines():
        if any(pat in line for pat in patterns):
            hits.append(line.strip())
    return (hits, new_cursor)


class GamePackBridge:
    """In-proc bridge implementing ``BridgeTransportProtocol`` and ``SnapshotProviderProtocol``."""

    def __init__(
        self,
        profile: GameProfile,
        primary_backend: GameBackendProtocol,
        *,
        fallback_backends: list[GameBackendProtocol] | None = None,
        workdir: Path | str | None = None,
        grounding: GameGroundingBridge | None = None,
        v2_session: Any | None = None,
        frame_buffer_capacity: int = 30,
    ) -> None:
        self.profile: GameProfile = profile
        self.primary_backend: GameBackendProtocol = primary_backend
        self.fallback_backends: list[GameBackendProtocol] = list(fallback_backends or [])
        self._owns_temp_workdir: bool = workdir is None
        if workdir is not None:
            self.workdir: Path = Path(workdir)
        else:
            self.workdir = Path(tempfile.mkdtemp(prefix="patchwork_pack_game_"))
        self.workdir.mkdir(parents=True, exist_ok=True)

        self.frame_buffer: FrameRingBuffer = FrameRingBuffer(capacity=frame_buffer_capacity)
        self.reflex_engine: ReflexLoopEngine = ReflexLoopEngine()
        if grounding is not None:
            self.grounding: GameGroundingBridge = grounding
        else:
            self.grounding = GameGroundingBridge(
                GameGroundingConfig(anchor_dir=self.workdir / "anchors")
            )

        self.recorder: TrajectoryRecorder = TrajectoryRecorder()
        self.compiler: SkillCompiler = SkillCompiler()
        self.verifier: OutcomeVerifier = OutcomeVerifier()
        self.skill_registry: SkillRegistry = SkillRegistry(self.workdir / "skills")

        self.sqlite_observer: ReadOnlySqliteObserver | None = (
            ReadOnlySqliteObserver(
                db_path=profile.telemetry.sqlite_path,
                server_log_path=profile.telemetry.server_log_path or None,
            )
            if profile.telemetry.sqlite_path.strip()
            else None
        )
        self.v2_session: Any | None = v2_session

        self._client_log_cursor: int = 0
        self._server_log_cursor: int = 0
        self.injected_client_errors: list[str] = []
        self.injected_server_errors: list[str] = []
        self.destructive_log: list[dict[str, Any]] = []

        self.last_telemetry_snapshot: dict[str, Any] = {}
        self.last_telemetry_diff: dict[str, Any] = {}
        self.cold_restart_before: dict[str, Any] = {}
        self.cold_restart_after: dict[str, Any] = {}

        ladder_status = self.grounding.enforce_multitier_ladder()
        self.compliance_state: dict[str, bool] = {
            "l1_decision_audited": True,
            "l2_live_connected": bool(v2_session is not None or self.primary_backend.health().get("ok", False)),
            "l3_vector_indexed": True,
            "l4_multitier_bound": bool(ladder_status.get("ok", False)),
            "l5_adapter_bound": True,
            "skill_distilled": False,
            "used_manual_screenshot_loop": False,
            "used_bypass_click_script": False,
        }

        self._snapshot_seq: int = 0
        self._bridge_snapshots: dict[str, dict[str, Any]] = {}
        self._closed: bool = False

        # Capture an initial telemetry baseline so immediate diffs work deterministically
        self.last_telemetry_snapshot = self._capture_telemetry_snapshot(advance_cursors=False)

    def grab_and_buffer_frame(self) -> TimestampedFrame | None:
        """Grab a frame from the primary backend and push it into ``frame_buffer``."""
        frame = self.primary_backend.grab_frame()
        if frame is not None:
            self.frame_buffer.push(frame)
        return frame

    def _read_backend_state(self) -> dict[str, Any]:
        get_state_fn = getattr(self.primary_backend, "get_state", None)
        if callable(get_state_fn):
            raw = get_state_fn()
            if isinstance(raw, dict):
                return raw
        return {
            "screen": "unknown",
            "tables": {},
            "visual_conflict_mode": False,
        }

    def _capture_telemetry_snapshot(self, *, advance_cursors: bool = True) -> dict[str, Any]:
        backend_state = self._read_backend_state()
        tables: dict[str, Any] = {}
        sqlite_ok = False
        if self.sqlite_observer is not None:
            db_info = self.sqlite_observer.inspect_db_state()
            if db_info.get("ok"):
                sqlite_ok = True
                raw_tables = db_info.get("tables")
                if isinstance(raw_tables, dict):
                    tables = _filter_tables(raw_tables, self.profile.telemetry.ignored_tables)
        if not sqlite_ok:
            raw_backend_tables = backend_state.get("tables")
            if isinstance(raw_backend_tables, dict):
                tables = _filter_tables(raw_backend_tables, self.profile.telemetry.ignored_tables)

        client_hits, next_client_cur = _scan_log_incremental(
            self.profile.telemetry.client_log_path,
            self.profile.telemetry.client_error_patterns,
            self._client_log_cursor,
        )
        server_hits, next_server_cur = _scan_log_incremental(
            self.profile.telemetry.server_log_path,
            self.profile.telemetry.server_error_patterns,
            self._server_log_cursor,
        )
        if advance_cursors:
            self._client_log_cursor = next_client_cur
            self._server_log_cursor = next_server_cur

        all_client_errors = [*client_hits, *self.injected_client_errors]
        all_server_errors = [*server_hits, *self.injected_server_errors]

        return {
            "ok": True,
            "timestamp_ns": time.time_ns(),
            "game_id": self.profile.game_id,
            "screen": str(backend_state.get("screen", "unknown")),
            "tables": tables,
            "sqlite_mode": "readonly_uri" if sqlite_ok else "backend_state",
            "client_errors": all_client_errors,
            "server_errors": all_server_errors,
            "clean": len(all_client_errors) == 0 and len(all_server_errors) == 0,
            "backend_health": self.primary_backend.health(),
        }

    def _compute_telemetry_diff(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
    ) -> dict[str, Any]:
        raw_before_tables = before.get("tables")
        raw_after_tables = after.get("tables")
        before_tables: dict[str, Any] = raw_before_tables if isinstance(raw_before_tables, dict) else {}
        after_tables: dict[str, Any] = raw_after_tables if isinstance(raw_after_tables, dict) else {}
        mutated_tables: list[str] = []
        for tbl in sorted(set(before_tables.keys()) | set(after_tables.keys())):
            if before_tables.get(tbl) != after_tables.get(tbl):
                mutated_tables.append(tbl)

        client_errors = list(after.get("client_errors") or [])
        server_errors = list(after.get("server_errors") or [])
        clean = len(client_errors) == 0 and len(server_errors) == 0

        return {
            "ok": True,
            "clean": clean,
            "mutated_tables": mutated_tables,
            "mutated": len(mutated_tables) > 0,
            "client_errors": client_errors,
            "server_errors": server_errors,
            "before_screen": str(before.get("screen", "unknown")),
            "after_screen": str(after.get("screen", "unknown")),
            "before_tables": copy.deepcopy(before_tables),
            "after_tables": copy.deepcopy(after_tables),
        }

    def _extract_semantic_scalars(self, tables: dict[str, Any]) -> tuple[int, int, int]:
        raw_wallet = tables.get("wallet")
        raw_clears = tables.get("stage_clears")
        wallet: dict[str, Any] = raw_wallet if isinstance(raw_wallet, dict) else {}
        stage_clears: dict[str, Any] = raw_clears if isinstance(raw_clears, dict) else {}
        raw_gold = wallet.get("gold", 0)
        raw_stamina = wallet.get("stamina", 0)
        raw_count = stage_clears.get("count", 0)
        gold = int(raw_gold) if isinstance(raw_gold, (int, float)) else 0
        stamina = int(raw_stamina) if isinstance(raw_stamina, (int, float)) else 0
        clears = int(raw_count) if isinstance(raw_count, (int, float)) else 0
        return (gold, stamina, clears)

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Dispatch a structured bridge method call."""
        args = dict(params or {})

        if method == "backend.run_task":
            task_name = str(args.get("task_name", "")).strip()
            task_params = args.get("params")
            timeout_s = float(args.get("timeout_s", 60.0))
            backend_idx = args.get("fallback_index")
            target_backend: GameBackendProtocol = self.primary_backend
            if isinstance(backend_idx, int) and 0 <= backend_idx < len(self.fallback_backends):
                target_backend = self.fallback_backends[backend_idx]
            res = target_backend.run_task(
                task_name,
                dict(task_params) if isinstance(task_params, dict) else {},
                timeout_s=timeout_s,
            )
            if res.ok:
                self.recorder.record(
                    action="run_task",
                    target_id=task_name,
                    target_desc=f"task:{task_name}",
                    params={"task_name": task_name, "params": dict(task_params) if isinstance(task_params, dict) else {}},
                )
            return res.to_dict()

        if method == "backend.stop_task":
            return self.primary_backend.stop_task()

        if method == "state.get":
            backend_state = self._read_backend_state()
            raw_tables = backend_state.get("tables")
            tables = copy.deepcopy(raw_tables) if isinstance(raw_tables, dict) else {}
            gold, stamina, clears = self._extract_semantic_scalars(tables)
            return {
                "ok": True,
                "game_id": self.profile.game_id,
                "display_name": self.profile.display_name,
                "screen": str(backend_state.get("screen", "unknown")),
                "gold": gold,
                "stamina": stamina,
                "stage_clears": clears,
                "tables": tables,
                "health": self.primary_backend.health(),
                "backend": self.primary_backend.name,
                "backend_kind": self.primary_backend.kind,
                "frame_stats": self.frame_buffer.stats(),
            }

        if method == "visual.get":
            frame = self.grab_and_buffer_frame()
            backend_state = self._read_backend_state()
            raw_tables = backend_state.get("tables")
            tables = copy.deepcopy(raw_tables) if isinstance(raw_tables, dict) else {}
            gold, _stamina, clears = self._extract_semantic_scalars(tables)
            screen = str(backend_state.get("screen", "unknown"))
            visual_conflict = bool(backend_state.get("visual_conflict_mode", False))
            mean_rgb = (0.0, 0.0, 0.0)
            frame_id: int | None = None
            width = self.profile.target_resolution[0]
            height = self.profile.target_resolution[1]
            source = "local_ocr_cv"
            if frame is not None:
                mean_rgb = roi_mean_rgb(frame.image, (0, 0, 1000, 1000))
                frame_id = frame.frame_id
                width = frame.width
                height = frame.height
                source = frame.source
                if frame.metadata.get("visual_conflict"):
                    visual_conflict = True
            est_screen = "error_overlay" if visual_conflict else screen
            est_gold = -1 if visual_conflict else gold
            est_clears = -1 if visual_conflict else clears
            return {
                "ok": True,
                "game_id": self.profile.game_id,
                "screen": est_screen,
                "gold": est_gold,
                "stage_clears": est_clears,
                "frame_id": frame_id,
                "width": width,
                "height": height,
                "mean_rgb": [round(c, 2) for c in mean_rgb],
                "visual_conflict": visual_conflict,
                "source": source,
            }

        if method == "telemetry.snapshot":
            snap = self._capture_telemetry_snapshot(advance_cursors=bool(args.get("advance_cursors", True)))
            if bool(args.get("update_baseline", True)):
                self.last_telemetry_snapshot = snap
            return snap

        if method == "telemetry.diff":
            before = args.get("before")
            base = before if isinstance(before, dict) else self.last_telemetry_snapshot
            if not base:
                base = self._capture_telemetry_snapshot(advance_cursors=False)
            after = self._capture_telemetry_snapshot(advance_cursors=bool(args.get("advance_cursors", True)))
            diff = self._compute_telemetry_diff(base, after)
            self.last_telemetry_diff = diff
            return diff

        if method == "cold_restart.capture":
            self.cold_restart_before = self._capture_telemetry_snapshot(advance_cursors=False)
            return {"ok": True, "before": copy.deepcopy(self.cold_restart_before)}

        if method == "cold_restart.trigger":
            if not self.cold_restart_before:
                self.cold_restart_before = self._capture_telemetry_snapshot(advance_cursors=False)
            restart_fn = getattr(self.primary_backend, "cold_restart", None)
            if callable(restart_fn):
                restart_fn()
            else:
                self.primary_backend.run_task("cold_restart", {})
            self.cold_restart_after = self._capture_telemetry_snapshot(advance_cursors=False)
            return {
                "ok": True,
                "before": copy.deepcopy(self.cold_restart_before),
                "after": copy.deepcopy(self.cold_restart_after),
            }

        if method == "cold_restart.verify":
            before = self.cold_restart_before or self.last_telemetry_snapshot
            after = self.cold_restart_after or self._capture_telemetry_snapshot(advance_cursors=False)
            raw_b_tables = before.get("tables")
            raw_a_tables = after.get("tables")
            b_tables: dict[str, Any] = raw_b_tables if isinstance(raw_b_tables, dict) else {}
            a_tables: dict[str, Any] = raw_a_tables if isinstance(raw_a_tables, dict) else {}
            expected = args.get("tables")
            check_keys = (
                [str(t) for t in expected]
                if isinstance(expected, (list, tuple)) and expected
                else sorted(set(b_tables.keys()) | set(a_tables.keys()))
            )
            reverted = [t for t in check_keys if b_tables.get(t) != a_tables.get(t)]
            persisted = len(reverted) == 0
            return {
                "ok": persisted,
                "persisted": persisted,
                "checked_tables": check_keys,
                "reverted_tables": reverted,
                "before_tables": copy.deepcopy(b_tables),
                "after_tables": copy.deepcopy(a_tables),
            }

        if method == "destructive.reset":
            action = str(args.get("action", "reset_save"))
            reason = str(args.get("reason", ""))
            record = {
                "action": action,
                "reason": reason,
                "timestamp_ns": time.time_ns(),
            }
            if isinstance(self.primary_backend, InMemoryMockBackend) and action == "reset_save":
                defaults = InMemoryMockBackend._default_tables()
                self.primary_backend._tables = copy.deepcopy(defaults)
                self.primary_backend._persisted_tables = copy.deepcopy(defaults)
                self.primary_backend._screen = "title"
            self.destructive_log.append(record)
            return {
                "ok": True,
                "action": action,
                "reason": reason,
                "destructive_count": len(self.destructive_log),
            }

        return {"ok": False, "error": f"UNKNOWN_BRIDGE_METHOD:{method}"}

    def take_snapshot(self) -> str:
        """Capture a reversible snapshot across the backend and bridge state."""
        if isinstance(self.primary_backend, SnapshotProviderProtocol):
            snap_id = self.primary_backend.take_snapshot()
        else:
            self._snapshot_seq += 1
            snap_id = f"bridge_snap_{self._snapshot_seq:04d}"

        self._bridge_snapshots[snap_id] = {
            "last_telemetry_snapshot": copy.deepcopy(self.last_telemetry_snapshot),
            "last_telemetry_diff": copy.deepcopy(self.last_telemetry_diff),
            "cold_restart_before": copy.deepcopy(self.cold_restart_before),
            "cold_restart_after": copy.deepcopy(self.cold_restart_after),
            "compliance_state": dict(self.compliance_state),
            "client_log_cursor": self._client_log_cursor,
            "server_log_cursor": self._server_log_cursor,
        }
        return snap_id

    def restore_snapshot(self, snapshot_id: str) -> bool:
        """Restore a previously captured snapshot."""
        meta = self._bridge_snapshots.get(snapshot_id)
        if meta is None:
            return False
        if isinstance(self.primary_backend, SnapshotProviderProtocol):
            if not self.primary_backend.restore_snapshot(snapshot_id):
                return False
        self.last_telemetry_snapshot = copy.deepcopy(meta["last_telemetry_snapshot"])
        self.last_telemetry_diff = copy.deepcopy(meta["last_telemetry_diff"])
        self.cold_restart_before = copy.deepcopy(meta["cold_restart_before"])
        self.cold_restart_after = copy.deepcopy(meta["cold_restart_after"])
        self.compliance_state = dict(meta["compliance_state"])
        self._client_log_cursor = int(meta["client_log_cursor"])
        self._server_log_cursor = int(meta["server_log_cursor"])
        return True

    def close(self) -> None:
        """Detach all backends and clear transient buffers."""
        if self._closed:
            return
        self._closed = True
        try:
            self.primary_backend.detach()
        except Exception:  # noqa: BLE001
            pass
        for fb in self.fallback_backends:
            try:
                fb.detach()
            except Exception:  # noqa: BLE001
                pass
        self.frame_buffer.clear()


# Verify structural protocol conformance at type-check time
_BRIDGE_PROTOCOL_CHECK: type[BridgeTransportProtocol] = GamePackBridge  # type: ignore[assignment]
_SNAPSHOT_PROTOCOL_CHECK: type[SnapshotProviderProtocol] = GamePackBridge  # type: ignore[assignment]


def create_game_bundle(
    profile: GameProfile | None = None,
    *,
    backend: GameBackendProtocol | None = None,
    fallback_backends: list[GameBackendProtocol] | tuple[GameBackendProtocol, ...] = (),
    workdir: Path | str | None = None,
    grounding: GameGroundingBridge | None = None,
    v2_session: Any | None = None,
) -> tuple[DomainPack, GamePackBridge, Path]:
    """Assemble ``(DomainPack, GamePackBridge, workdir)`` ready for ``Session`` or MCP v2."""
    eff_profile = profile if profile is not None else _default_game_profile()
    if backend is not None:
        primary = backend
    else:
        primary = build_backend_from_config(eff_profile.primary_backend)
    primary.attach(dry_run=False)

    fallbacks: list[GameBackendProtocol] = list(fallback_backends)
    if not fallbacks and eff_profile.fallback_backends:
        for fb_cfg in eff_profile.fallback_backends:
            fb = build_backend_from_config(fb_cfg)
            fb.attach(dry_run=False)
            fallbacks.append(fb)
    else:
        for fb in fallbacks:
            fb.attach(dry_run=False)

    bridge = GamePackBridge(
        profile=eff_profile,
        primary_backend=primary,
        fallback_backends=fallbacks,
        workdir=workdir,
        grounding=grounding,
        v2_session=v2_session,
    )

    from .capabilities import build_capabilities
    from .observers import build_observers
    from .recipes import build_recipes
    from .verifiers import build_verifiers

    manifest = load_plugin_manifest(_PACK_ROOT / "patchwork.plugin.json")
    capabilities: list[CapabilityCallable | CapabilitySpec] = list(build_capabilities(bridge))
    observers: list[ObserverCallable | ObserverSpec] = list(build_observers(bridge))
    verifiers: list[VerifierCallable | VerifierSpec] = list(build_verifiers(bridge))
    recipes: list[RecipeCallable | RecipeSpec] = list(build_recipes())

    pack = DomainPack(
        manifest=manifest,
        capabilities=capabilities,
        observers=observers,
        verifiers=verifiers,
        recipes=recipes,
        snapshot_provider=bridge,
        fixtures_path=_PACK_ROOT / "fixtures" / "golden_cases.json",
        on_close=bridge.close,
    )
    return pack, bridge, bridge.workdir


def create_game_pack(
    profile: GameProfile | None = None,
    *,
    backend: GameBackendProtocol | None = None,
    fallback_backends: list[GameBackendProtocol] | tuple[GameBackendProtocol, ...] = (),
    workdir: Path | str | None = None,
    grounding: GameGroundingBridge | None = None,
    v2_session: Any | None = None,
) -> DomainPack:
    """Entry-point factory referenced by ``patchwork.plugin.json``."""
    pack, _bridge, _ws = create_game_bundle(
        profile=profile,
        backend=backend,
        fallback_backends=fallback_backends,
        workdir=workdir,
        grounding=grounding,
        v2_session=v2_session,
    )
    return pack


__all__ = [
    "GamePackBridge",
    "create_game_bundle",
    "create_game_pack",
]
