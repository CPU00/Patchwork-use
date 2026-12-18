"""MaaFramework backend wrapping ``patchwork_use.adapters.maa_bridge`` with lazy ``maafw`` binding."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Literal, cast

from patchwork_use.adapters.maa_bridge import (
    MaaBridgeConfig,
    MaaControllerKind,
    MaaFrameworkAdapter,
    PipelineSchemaConverter,
    resolve_screencap_flag,
)
from patchwork_use.core.protocol import ActionSpec

from ..capture import TimestampedFrame
from ..profile import BackendConfig
from .protocol import BackendTaskResult

_VALID_CONTROLLER_KINDS: frozenset[str] = frozenset(
    {"win32", "adb", "browser", "linux", "gamepad", "playcover"}
)
_VALID_ACTION_KINDS: frozenset[str] = frozenset(
    {"click", "key", "drag", "scroll", "relative_move"}
)


class MaaFrameworkBackend:
    """Game backend delegating to :class:`MaaFrameworkAdapter` (zero hard dependency on ``maafw``)."""

    kind: str = "maa"

    def __init__(
        self,
        *,
        name: str = "maa",
        config: BackendConfig | None = None,
        controller_kind: str = "win32",
        resource_dir: str = "",
        overlay_dir: str = "",
        window_title: str = "",
        hwnd: int = 0,
        adb_path: str = "adb",
        adb_address: str = "",
        screencap_mode: str = "background",
        input_mode: str = "post_message_cursor",
        default_size: tuple[int, int] = (1280, 720),
        dry_run: bool = True,
        maa_module: Any = None,
    ) -> None:
        if config is not None:
            name = config.name or name
            controller_kind = config.controller_kind or controller_kind
            resource_dir = config.resource_dir or resource_dir
            overlay_dir = config.overlay_dir or overlay_dir
            window_title = config.window_title or window_title
            screencap_mode = config.screencap_mode or screencap_mode
            input_mode = config.input_mode or input_mode
            hwnd = int(config.extra.get("hwnd", hwnd))
            adb_path = str(config.extra.get("adb_path", adb_path))
            adb_address = str(config.extra.get("adb_address", adb_address))
            if "dry_run" in config.extra:
                dry_run = bool(config.extra["dry_run"])

        ck = controller_kind.strip().lower()
        if ck not in _VALID_CONTROLLER_KINDS:
            ck = "win32"

        resource_dirs: list[Path] = []
        if resource_dir:
            resource_dirs.append(Path(resource_dir))
        if overlay_dir:
            resource_dirs.append(Path(overlay_dir))

        self.name: str = name
        self._dry_run: bool = bool(dry_run)
        self._attached: bool = False
        self._frame_seq: int = 0
        self._screencap_flag: int = resolve_screencap_flag(screencap_mode)
        self._bridge_cfg = MaaBridgeConfig(
            controller_kind=cast(MaaControllerKind, ck),
            hwnd=int(hwnd),
            window_title=window_title,
            adb_path=adb_path,
            adb_address=adb_address,
            screencap_mode=screencap_mode,
            input_mode=input_mode,
            resource_dirs=resource_dirs,
            dry_run=self._dry_run,
            default_size=default_size,
        )
        self._adapter = MaaFrameworkAdapter(self._bridge_cfg, maa_module=maa_module)
        self.schema_converter = PipelineSchemaConverter()

    @property
    def adapter(self) -> MaaFrameworkAdapter:
        return self._adapter

    @property
    def screencap_flag(self) -> int:
        return self._screencap_flag

    def attach(self, *, dry_run: bool = False) -> dict[str, Any]:
        effective_dry_run = bool(dry_run or self._dry_run)
        res = self._adapter.attach(dry_run=effective_dry_run)
        self._attached = bool(res.get("ok", False))
        return res

    def detach(self) -> None:
        if self._attached:
            try:
                self._adapter.stop_skill()
            except Exception:  # noqa: BLE001
                pass
        self._attached = False

    def health(self) -> dict[str, Any]:
        status = self._adapter.get_status()
        return {
            "ok": self._attached or self._dry_run,
            "backend": self.name,
            "kind": self.kind,
            "attached": self._attached,
            "dry_run": self._dry_run,
            "controller_kind": self._bridge_cfg.controller_kind,
            "screencap_flag": self._screencap_flag,
            "state": status.state,
            "active_task": status.active_task,
        }

    def list_tasks(self) -> list[str]:
        return self._adapter.list_skills()

    def run_task(
        self,
        task_name: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 60.0,
    ) -> BackendTaskResult:
        t0 = time.monotonic()
        opts = dict(params or {})
        opts.setdefault("timeout_s", float(timeout_s))
        res = self._adapter.run_skill(task_name, opts)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        ok = bool(res.get("ok", False))
        return BackendTaskResult(
            ok=ok,
            backend=self.name,
            task_name=task_name,
            state="succeeded" if ok else "failed",
            duration_ms=elapsed_ms,
            data=res,
            error="" if ok else str(res.get("reason", "MAA_TASK_FAILED")),
        )

    def stop_task(self) -> dict[str, Any]:
        return self._adapter.stop_skill()

    def grab_frame(self) -> TimestampedFrame | None:
        pkt = self._adapter.grab_frame_som()
        if pkt is None:
            return None
        self._frame_seq += 1
        return TimestampedFrame(
            frame_id=self._frame_seq,
            timestamp_ns=int(pkt.timestamp_ms) * 1_000_000,
            width=pkt.width,
            height=pkt.height,
            image=pkt.image,
            source=pkt.source_label,
            metadata={"som_box_count": len(pkt.som_boxes)},
        )

    def send_input(
        self,
        kind: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_kind = kind.strip().lower()
        if clean_kind not in _VALID_ACTION_KINDS:
            return {
                "ok": False,
                "kind": clean_kind,
                "error": f"UNSUPPORTED_ACTION_KIND:{clean_kind}",
            }
        action = ActionSpec(
            kind=cast(Literal["click", "key", "drag", "scroll", "relative_move"], clean_kind),
            params=dict(params or {}),
        )
        res = self._adapter.send_input(action)
        return {
            "ok": res.ok,
            "kind": res.kind,
            "detail": dict(res.detail),
            "dry_run": res.dry_run,
        }


__all__ = [
    "MaaFrameworkBackend",
    "PipelineSchemaConverter",
    "resolve_screencap_flag",
]
