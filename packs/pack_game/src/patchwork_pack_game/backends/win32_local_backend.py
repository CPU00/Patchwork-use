"""Local Win32 input/capture backend and deterministic in-memory mock game backend."""

from __future__ import annotations

from collections.abc import Callable
import copy
import time
from typing import Any

from PIL import Image, ImageDraw
from patchwork_use.adapters.input_win32 import Win32SendInputDriver
from patchwork_use.core.coords import CoordTransform, VirtualDesktopBounds

from ..capture import (
    FrameSourceProtocol,
    SyntheticFrameSource,
    TimestampedFrame,
    Win32WindowCaptureSource,
)
from ..profile import BackendConfig
from .protocol import BackendTaskResult


class Win32LocalBackend:
    """Local desktop backend wrapping :class:`Win32SendInputDriver` and a :class:`FrameSourceProtocol`."""

    kind: str = "win32_local"

    def __init__(
        self,
        *,
        name: str = "win32_local",
        config: BackendConfig | None = None,
        frame_source: FrameSourceProtocol | None = None,
        driver: Win32SendInputDriver | None = None,
        resolution: tuple[int, int] = (1920, 1080),
        dry_run: bool = True,
        tasks: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
    ) -> None:
        window_title = ""
        process_name = ""
        hwnd = 0
        if config is not None:
            name = config.name or name
            window_title = config.window_title
            process_name = config.process_name
            hwnd = int(config.extra.get("hwnd", 0))
            if "dry_run" in config.extra:
                dry_run = bool(config.extra["dry_run"])

        self.name: str = name
        self._dry_run: bool = bool(dry_run)
        self._attached: bool = False
        self._resolution: tuple[int, int] = (max(1, int(resolution[0])), max(1, int(resolution[1])))
        self._bounds = VirtualDesktopBounds(
            left=0,
            top=0,
            width=self._resolution[0],
            height=self._resolution[1],
        )
        self._driver: Win32SendInputDriver = (
            driver
            if driver is not None
            else Win32SendInputDriver(dry_run=self._dry_run, virtual_bounds=self._bounds)
        )
        if frame_source is not None:
            self._frame_source: FrameSourceProtocol = frame_source
        elif self._dry_run:
            self._frame_source = SyntheticFrameSource(
                width=self._resolution[0],
                height=self._resolution[1],
                source=f"{self.name}:synthetic",
            )
        else:
            self._frame_source = Win32WindowCaptureSource(
                window_title=window_title,
                process_name=process_name,
                hwnd=hwnd,
                target_size=self._resolution,
            )
        self._tasks: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = dict(tasks or {})

    @property
    def driver(self) -> Win32SendInputDriver:
        return self._driver

    def attach(self, *, dry_run: bool = False) -> dict[str, Any]:
        if dry_run:
            self._dry_run = True
            self._driver.dry_run = True
        self._attached = True
        return {
            "ok": True,
            "backend": self.name,
            "kind": self.kind,
            "dry_run": self._dry_run,
            "resolution": list(self._frame_source.resolution()),
        }

    def detach(self) -> None:
        self._frame_source.close()
        self._attached = False

    def health(self) -> dict[str, Any]:
        return {
            "ok": self._attached or self._dry_run,
            "backend": self.name,
            "kind": self.kind,
            "attached": self._attached,
            "dry_run": self._dry_run,
            "recorded_inputs": len(self._driver.recorded_events),
        }

    def list_tasks(self) -> list[str]:
        return sorted(self._tasks.keys())

    def run_task(
        self,
        task_name: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 60.0,
    ) -> BackendTaskResult:
        del timeout_s
        t0 = time.monotonic()
        opts = dict(params or {})
        fn = self._tasks.get(task_name)
        if fn is not None:
            try:
                out = fn(opts)
                ok = bool(out.get("ok", True))
                return BackendTaskResult(
                    ok=ok,
                    backend=self.name,
                    task_name=task_name,
                    state="succeeded" if ok else "failed",
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    data=out,
                    error="" if ok else str(out.get("error", "TASK_FAILED")),
                )
            except Exception as exc:  # noqa: BLE001
                return BackendTaskResult(
                    ok=False,
                    backend=self.name,
                    task_name=task_name,
                    state="failed",
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    error=str(exc),
                )
        if "steps" in opts and isinstance(opts["steps"], list):
            seq_res = self.send_input("sequence", {"steps": opts["steps"]})
            ok = bool(seq_res.get("ok", False))
            return BackendTaskResult(
                ok=ok,
                backend=self.name,
                task_name=task_name,
                state="succeeded" if ok else "failed",
                duration_ms=(time.monotonic() - t0) * 1000.0,
                data=seq_res,
                error="" if ok else str(seq_res.get("error", "SEQUENCE_FAILED")),
            )
        return BackendTaskResult(
            ok=False,
            backend=self.name,
            task_name=task_name,
            state="failed",
            duration_ms=(time.monotonic() - t0) * 1000.0,
            error=f"UNKNOWN_LOCAL_TASK:{task_name}",
        )

    def stop_task(self) -> dict[str, Any]:
        return {"ok": True, "backend": self.name, "stopped": True}

    def grab_frame(self) -> TimestampedFrame | None:
        return self._frame_source.grab()

    def _norm_to_px(self, x_norm: float, y_norm: float) -> tuple[int, int]:
        w, h = self._frame_source.resolution()
        x = int(round((max(0.0, min(1000.0, float(x_norm))) / 1000.0) * max(1, w - 1)))
        y = int(round((max(0.0, min(1000.0, float(y_norm))) / 1000.0) * max(1, h - 1)))
        return (x, y)

    def send_input(
        self,
        kind: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        p = dict(params or {})
        clean_kind = kind.strip().lower()
        if clean_kind == "click":
            button = str(p.get("button", "left"))
            clicks = int(p.get("clicks", 1))
            if "x_norm" in p and "y_norm" in p:
                w, h = self._frame_source.resolution()
                tx = CoordTransform(virtual_bounds=VirtualDesktopBounds(0, 0, w, h))
                return self._driver.click_norm(
                    float(p["x_norm"]),
                    float(p["y_norm"]),
                    transform=tx,
                    button=button,
                    clicks=clicks,
                )
            return self._driver.click_abs(
                int(p.get("x", 0)),
                int(p.get("y", 0)),
                button=button,
                clicks=clicks,
            )

        if clean_kind == "key":
            hold_ms = int(p.get("hold_ms", 60))
            if "keys" in p and isinstance(p["keys"], (list, tuple)):
                return self._driver.key_chord(list(p["keys"]), hold_ms=hold_ms)
            return self._driver.key_scancode(p.get("key", p.get("keycode", "space")), hold_ms=hold_ms)

        if clean_kind == "drag":
            if "x1_norm" in p and "y1_norm" in p and "x2_norm" in p and "y2_norm" in p:
                x1, y1 = self._norm_to_px(float(p["x1_norm"]), float(p["y1_norm"]))
                x2, y2 = self._norm_to_px(float(p["x2_norm"]), float(p["y2_norm"]))
            else:
                x1 = int(p.get("x1", 0))
                y1 = int(p.get("y1", 0))
                x2 = int(p.get("x2", 0))
                y2 = int(p.get("y2", 0))
            return self._driver.drag_bezier(
                x1,
                y1,
                x2,
                y2,
                duration_ms=int(p.get("duration_ms", 250)),
                steps=int(p.get("steps", 16)),
                button=str(p.get("button", "left")),
            )

        if clean_kind == "scroll":
            return self._driver.scroll(
                int(p.get("delta", -1)),
                x=int(p["x"]) if "x" in p and p["x"] is not None else None,
                y=int(p["y"]) if "y" in p and p["y"] is not None else None,
            )

        if clean_kind == "relative_move":
            return self._driver.relative_move_steps(
                int(p.get("dx", 0)),
                int(p.get("dy", 0)),
                steps=int(p.get("steps", 8)),
                step_delay_ms=int(p.get("step_delay_ms", 8)),
            )

        if clean_kind == "type_text":
            return self._driver.type_unicode(
                str(p.get("text", "")),
                char_delay_ms=int(p.get("char_delay_ms", 5)),
            )

        if clean_kind == "sequence":
            steps = p.get("steps")
            if not isinstance(steps, list):
                return {"ok": False, "kind": "sequence", "error": "MISSING_STEPS"}
            results: list[dict[str, Any]] = []
            for step in steps:
                if not isinstance(step, dict):
                    continue
                skind = str(step.get("kind", "key"))
                sparams = step.get("params")
                res = self.send_input(skind, dict(sparams) if isinstance(sparams, dict) else {})
                results.append(res)
                if not res.get("ok", False):
                    return {"ok": False, "kind": "sequence", "results": results}
            return {"ok": True, "kind": "sequence", "results": results, "dry_run": self._dry_run}

        return {"ok": False, "kind": clean_kind, "error": f"UNSUPPORTED_ACTION_KIND:{clean_kind}"}


# Distinct deterministic RGB palettes per simulated game screen
_SCREEN_PALETTES: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "title": ((22, 30, 58), (220, 190, 90)),
    "lobby": ((30, 62, 54), (110, 215, 185)),
    "popup": ((92, 42, 36), (245, 200, 110)),
    "curtain": ((8, 8, 12), (24, 24, 30)),
    "battle": ((84, 24, 28), (245, 95, 70)),
    "reward": ((62, 48, 18), (250, 215, 75)),
}


class InMemoryMockBackend:
    """Deterministic stateful game simulator implementing :class:`GameBackendProtocol` and
    :class:`SnapshotProviderProtocol`.
    """

    kind: str = "mock"

    def __init__(
        self,
        *,
        name: str = "mock",
        width: int = 320,
        height: int = 180,
        initial_screen: str = "title",
        silent_noop_mode: bool = False,
        visual_conflict_mode: bool = False,
        cold_restart_rollback_mode: bool = False,
        curtain_ticks: int = 0,
    ) -> None:
        self.name: str = name
        self._width: int = max(32, int(width))
        self._height: int = max(32, int(height))
        self._attached: bool = False
        self._frame_seq: int = 0
        self._snapshot_seq: int = 0

        # Injectable failure modes for deterministic QA verifier tests
        self.silent_noop_mode: bool = bool(silent_noop_mode)
        self.visual_conflict_mode: bool = bool(visual_conflict_mode)
        self.cold_restart_rollback_mode: bool = bool(cold_restart_rollback_mode)
        self.curtain_ticks: int = max(0, int(curtain_ticks))

        self._screen: str = initial_screen if initial_screen in _SCREEN_PALETTES else "title"
        self._pending_screen: str | None = None
        self._curtain_remaining: int = 0
        self._active_task: str = ""
        self._input_log: list[dict[str, Any]] = []
        self._task_log: list[dict[str, Any]] = []

        initial_tables = self._default_tables()
        self._tables: dict[str, dict[str, Any]] = copy.deepcopy(initial_tables)
        self._persisted_tables: dict[str, dict[str, Any]] = copy.deepcopy(initial_tables)
        self._snapshots: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _default_tables() -> dict[str, dict[str, Any]]:
        return {
            "wallet": {"gold": 1000, "stamina": 120},
            "quests": {"completed": []},
            "inventory": {"items": {"potion": 3}},
            "stage_clears": {"count": 0, "stages": []},
        }

    @property
    def screen(self) -> str:
        return self._screen

    @property
    def tables(self) -> dict[str, dict[str, Any]]:
        return self._tables

    @property
    def input_log(self) -> list[dict[str, Any]]:
        return self._input_log

    @property
    def task_log(self) -> list[dict[str, Any]]:
        return self._task_log

    def get_state(self) -> dict[str, Any]:
        return {
            "screen": self._screen,
            "curtain_remaining": self._curtain_remaining,
            "tables": copy.deepcopy(self._tables),
            "persisted_tables": copy.deepcopy(self._persisted_tables),
            "silent_noop_mode": self.silent_noop_mode,
            "visual_conflict_mode": self.visual_conflict_mode,
            "cold_restart_rollback_mode": self.cold_restart_rollback_mode,
        }

    def _transition_to(self, target_screen: str) -> None:
        if target_screen not in _SCREEN_PALETTES:
            return
        if self.curtain_ticks > 0 and target_screen != "curtain":
            self._screen = "curtain"
            self._pending_screen = target_screen
            self._curtain_remaining = self.curtain_ticks
        else:
            self._screen = target_screen
            self._pending_screen = None
            self._curtain_remaining = 0

    def _advance_curtain(self) -> None:
        if self._curtain_remaining > 0:
            self._curtain_remaining -= 1
            if self._curtain_remaining == 0 and self._pending_screen is not None:
                self._screen = self._pending_screen
                self._pending_screen = None

    def _commit_tables(self) -> None:
        if not self.cold_restart_rollback_mode:
            self._persisted_tables = copy.deepcopy(self._tables)

    def cold_restart(self) -> dict[str, Any]:
        """Simulate a cold client/server restart by reloading persisted tables and returning to title."""
        self._tables = copy.deepcopy(self._persisted_tables)
        self._screen = "title"
        self._pending_screen = None
        self._curtain_remaining = 0
        return self.get_state()

    def take_snapshot(self) -> str:
        """Capture an in-memory snapshot for :class:`SnapshotProviderProtocol` rollback."""
        self._snapshot_seq += 1
        snap_id = f"snap_{self._snapshot_seq:04d}"
        self._snapshots[snap_id] = {
            "screen": self._screen,
            "pending_screen": self._pending_screen,
            "curtain_remaining": self._curtain_remaining,
            "tables": copy.deepcopy(self._tables),
            "persisted_tables": copy.deepcopy(self._persisted_tables),
        }
        return snap_id

    def restore_snapshot(self, snapshot_id: str) -> bool:
        """Restore a previously captured snapshot (returns False if unknown)."""
        snap = self._snapshots.get(snapshot_id)
        if snap is None:
            return False
        self._screen = str(snap["screen"])
        self._pending_screen = snap["pending_screen"]
        self._curtain_remaining = int(snap["curtain_remaining"])
        self._tables = copy.deepcopy(snap["tables"])
        self._persisted_tables = copy.deepcopy(snap["persisted_tables"])
        return True

    def attach(self, *, dry_run: bool = False) -> dict[str, Any]:
        self._attached = True
        return {
            "ok": True,
            "backend": self.name,
            "kind": self.kind,
            "dry_run": bool(dry_run),
            "screen": self._screen,
        }

    def detach(self) -> None:
        self._attached = False

    def health(self) -> dict[str, Any]:
        return {
            "ok": self._attached,
            "backend": self.name,
            "kind": self.kind,
            "attached": self._attached,
            "screen": self._screen,
            "active_task": self._active_task,
        }

    def list_tasks(self) -> list[str]:
        return [
            "enter_lobby",
            "dismiss_popup",
            "clear_stage",
            "claim_reward",
            "complete_quest",
            "buy_item",
            "open_popup",
            "cold_restart",
        ]

    def run_task(
        self,
        task_name: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 60.0,
    ) -> BackendTaskResult:
        del timeout_s
        t0 = time.monotonic()
        opts = dict(params or {})
        self._active_task = task_name
        mutated_tables: list[str] = []

        if task_name == "enter_lobby":
            self._transition_to("lobby")
        elif task_name == "open_popup":
            self._transition_to("popup")
        elif task_name == "dismiss_popup":
            if self._screen == "popup":
                self._transition_to("lobby")
        elif task_name == "clear_stage":
            stage_id = str(opts.get("stage_id", "stage_1"))
            self._transition_to("battle")
            if not self.silent_noop_mode:
                self._tables["wallet"]["stamina"] = max(0, int(self._tables["wallet"]["stamina"]) - 10)
                self._tables["wallet"]["gold"] = int(self._tables["wallet"]["gold"]) + 150
                self._tables["stage_clears"]["count"] = int(self._tables["stage_clears"]["count"]) + 1
                self._tables["stage_clears"]["stages"].append(stage_id)
                mutated_tables.extend(["wallet", "stage_clears"])
                self._commit_tables()
            self._transition_to("reward")
        elif task_name == "claim_reward":
            reward_gold = int(opts.get("gold", 200))
            item_name = str(opts.get("item", "ticket"))
            if not self.silent_noop_mode:
                self._tables["wallet"]["gold"] = int(self._tables["wallet"]["gold"]) + reward_gold
                items = self._tables["inventory"]["items"]
                items[item_name] = int(items.get(item_name, 0)) + 1
                mutated_tables.extend(["wallet", "inventory"])
                self._commit_tables()
            self._transition_to("lobby")
        elif task_name == "complete_quest":
            quest_id = str(opts.get("quest_id", "daily_01"))
            if not self.silent_noop_mode:
                completed = self._tables["quests"]["completed"]
                if quest_id not in completed:
                    completed.append(quest_id)
                self._tables["wallet"]["gold"] = int(self._tables["wallet"]["gold"]) + 100
                mutated_tables.extend(["quests", "wallet"])
                self._commit_tables()
            self._transition_to("reward")
        elif task_name == "buy_item":
            item_name = str(opts.get("item", "potion"))
            cost = int(opts.get("cost", 50))
            if not self.silent_noop_mode:
                self._tables["wallet"]["gold"] = max(0, int(self._tables["wallet"]["gold"]) - cost)
                items = self._tables["inventory"]["items"]
                items[item_name] = int(items.get(item_name, 0)) + 1
                mutated_tables.extend(["wallet", "inventory"])
                self._commit_tables()
        elif task_name == "cold_restart":
            self.cold_restart()
        else:
            self._active_task = ""
            return BackendTaskResult(
                ok=False,
                backend=self.name,
                task_name=task_name,
                state="failed",
                duration_ms=(time.monotonic() - t0) * 1000.0,
                error=f"UNKNOWN_MOCK_TASK:{task_name}",
            )

        self._active_task = ""
        record = {
            "task_name": task_name,
            "params": opts,
            "screen": self._screen,
            "mutated_tables": mutated_tables,
        }
        self._task_log.append(record)
        return BackendTaskResult(
            ok=True,
            backend=self.name,
            task_name=task_name,
            state="succeeded",
            duration_ms=(time.monotonic() - t0) * 1000.0,
            data=record,
        )

    def stop_task(self) -> dict[str, Any]:
        prev = self._active_task
        self._active_task = ""
        return {"ok": True, "backend": self.name, "stopped_task": prev}

    def _render_screen(self, screen_name: str) -> Image.Image:
        bg, accent = _SCREEN_PALETTES.get(screen_name, ((40, 40, 40), (200, 200, 200)))
        if self.visual_conflict_mode and screen_name != "curtain":
            # Render an error-red overlay stripe to trigger visual-vs-telemetry conflict detectors
            bg = (180, 20, 20)
            accent = (255, 255, 0)

        img = Image.new("RGB", (self._width, self._height), color=bg)
        draw = ImageDraw.Draw(img)
        w, h = self._width, self._height

        if screen_name == "title":
            draw.rectangle([w // 4, h // 3, (3 * w) // 4, (2 * h) // 3], outline=accent, width=3)
        elif screen_name == "lobby":
            draw.rectangle([10, 10, w - 10, 34], fill=accent)
            draw.rectangle([16, h - 42, 96, h - 14], outline=accent, width=2)
            draw.rectangle([w - 96, h - 42, w - 16, h - 14], outline=accent, width=2)
        elif screen_name == "popup":
            draw.rectangle([w // 5, h // 5, (4 * w) // 5, (4 * h) // 5], fill=(50, 22, 22), outline=accent, width=3)
            draw.line([(4 * w) // 5 - 18, h // 5 + 6, (4 * w) // 5 - 6, h // 5 + 18], fill=accent, width=2)
            draw.line([(4 * w) // 5 - 6, h // 5 + 6, (4 * w) // 5 - 18, h // 5 + 18], fill=accent, width=2)
        elif screen_name == "curtain":
            # Near-black transition curtain
            pass
        elif screen_name == "battle":
            draw.rectangle([12, 12, w // 2, 24], fill=(60, 210, 90))
            draw.rectangle([w // 2 + 12, 12, w - 12, 24], fill=accent)
            draw.ellipse([w // 2 - 20, h // 2 - 20, w // 2 + 20, h // 2 + 20], outline=accent, width=3)
        elif screen_name == "reward":
            draw.rectangle([w // 6, h // 4, (5 * w) // 6, (3 * h) // 4], outline=accent, width=4)
            draw.ellipse([w // 2 - 16, h // 2 - 16, w // 2 + 16, h // 2 + 16], fill=accent)

        return img

    def grab_frame(self) -> TimestampedFrame | None:
        self._frame_seq += 1
        current_screen = self._screen
        img = self._render_screen(current_screen)
        self._advance_curtain()
        return TimestampedFrame(
            frame_id=self._frame_seq,
            timestamp_ns=time.time_ns(),
            width=img.width,
            height=img.height,
            image=img,
            source=f"{self.name}:{current_screen}",
            metadata={
                "screen": current_screen,
                "visual_conflict": self.visual_conflict_mode,
            },
        )

    def send_input(
        self,
        kind: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        p = dict(params or {})
        self._input_log.append({"kind": kind, "params": p, "screen_before": self._screen})
        clean_kind = kind.strip().lower()

        if clean_kind == "key":
            key = str(p.get("key", "")).strip().lower()
            if key in ("escape", "esc") and self._screen in ("popup", "reward"):
                self._transition_to("lobby")
            elif key in ("enter", "space") and self._screen == "title":
                self._transition_to("lobby")
        elif clean_kind == "click":
            if self._screen == "title":
                self._transition_to("lobby")
            elif self._screen == "popup":
                self._transition_to("lobby")
            elif self._screen == "reward":
                self._transition_to("lobby")
        elif clean_kind == "sequence":
            for step in p.get("steps") or []:
                if isinstance(step, dict):
                    self.send_input(str(step.get("kind", "key")), step.get("params"))

        return {
            "ok": True,
            "kind": clean_kind,
            "params": p,
            "screen": self._screen,
        }


__all__ = [
    "InMemoryMockBackend",
    "Win32LocalBackend",
]
