"""Virtual Display Driver (VDD) stage bridge for unattended headless execution.

Bridges to an optional local ``vdd`` controller root configured via ``PATCHWORK_VDD_ROOT``
(or passed explicitly via ``vdd_root``). Strictly read-only / dry-run unless ``apply=True``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from .config import StageMode

STAGE_TOPOLOGY_SPECS: dict[StageMode, dict[str, Any]] = {
    "single_vdd_windowed_16x9": {
        "description": "16:9 application window (1600x900) inside primary virtual display desktop",
        "recommended_vdd_target": (1920, 1080, 60),
        "recommended_app_window": (1600, 900),
        "requires_primary_vdd": False,
        "supports_multi_target": False,
    },
    "single_vdd_1080p_exclusive": {
        "description": "Dedicated 1920x1080@60 virtual display for fullscreen/borderless app",
        "recommended_vdd_target": (1920, 1080, 60),
        "recommended_app_window": (1920, 1080),
        "requires_primary_vdd": True,
        "supports_multi_target": False,
    },
    "multi_vdd_headless": {
        "description": "Headless virtual display stage for multi-window or unattended overnight runs",
        "recommended_vdd_target": (3440, 1440, 60),
        "recommended_app_window": (1600, 900),
        "requires_primary_vdd": True,
        "supports_multi_target": True,
    },
}


def compute_stage_window_rect(
    monitor_rect: tuple[int, int, int, int],
    target_w: int,
    target_h: int,
) -> tuple[int, int, int, int]:
    """Compute a centered ``(left, top, width, height)`` window rect clamped inside ``monitor_rect``.

    ``monitor_rect`` is ``(mon_left, mon_top, mon_right, mon_bottom)``.
    """
    mon_l, mon_t, mon_r, mon_b = (int(v) for v in monitor_rect)
    mon_w = max(1, mon_r - mon_l)
    mon_h = max(1, mon_b - mon_t)
    w = max(1, min(int(target_w), mon_w))
    h = max(1, min(int(target_h), mon_h))
    left = mon_l + max(0, (mon_w - w) // 2)
    top = mon_t + max(0, (mon_h - h) // 2)
    return (left, top, w, h)


def _resolve_env_vdd_root() -> Path | None:
    raw = os.environ.get("PATCHWORK_VDD_ROOT", "").strip()
    return Path(raw) if raw else None


@dataclass(slots=True)
class VddStageManager:
    """Safe controller wrapper around an optional local ``vdd`` virtual display stack."""

    vdd_root: Path | None = field(default_factory=_resolve_env_vdd_root)
    stage_mode: StageMode = "single_vdd_windowed_16x9"
    timeout_s: float = 15.0

    def _resolve_python(self) -> str:
        return sys.executable

    def is_available(self) -> bool:
        if self.vdd_root is None:
            return False
        return (self.vdd_root / "vdd" / "__main__.py").is_file()

    def _run_vdd(self, args: list[str], *, apply: bool = False, mutating: bool = False) -> dict[str, Any]:
        cmd = [self._resolve_python(), "-B", "-X", "utf8", "-m", "vdd", *args]
        if mutating and not apply:
            return {
                "ok": True,
                "dry_run": True,
                "mutating": True,
                "command": cmd,
                "cwd": str(self.vdd_root) if self.vdd_root is not None else "",
                "note": "Pass apply=True to execute mutating VDD command.",
            }
        if self.vdd_root is None or not self.is_available():
            return {
                "ok": False,
                "dry_run": not apply,
                "error": f"VDD controller not found at {self.vdd_root!r}. Set PATCHWORK_VDD_ROOT.",
                "command": cmd,
            }
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.vdd_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_s,
                check=False,
            )
            return {
                "ok": proc.returncode == 0,
                "dry_run": False,
                "returncode": proc.returncode,
                "command": cmd,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "ok": False,
                "dry_run": False,
                "error": f"{type(exc).__name__}: {exc}",
                "command": cmd,
            }

    def read_config_and_state(self) -> dict[str, Any]:
        """Read ``config.json`` and ``vdd.state.json`` without invoking subprocesses."""
        out: dict[str, Any] = {
            "vdd_root": str(self.vdd_root) if self.vdd_root is not None else None,
            "available": self.is_available(),
            "stage_mode": self.stage_mode,
            "topology": STAGE_TOPOLOGY_SPECS[self.stage_mode],
        }
        for name in ("config.json", "vdd.state.json"):
            if self.vdd_root is not None:
                p = self.vdd_root / name
                if p.is_file():
                    try:
                        out[name] = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                    except (OSError, ValueError):
                        out[name] = None
                else:
                    out[name] = None
            else:
                out[name] = None
        raw_cfg = out.get("config.json")
        raw_state = out.get("vdd.state.json")
        cfg_obj: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
        state_obj: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
        out["has_physical"] = bool(
            state_obj.get("has_physical", cfg_obj.get("has_physical", False))
        )
        out["allow_extra_with_physical"] = bool(
            cfg_obj.get("allow_extra_with_physical", False)
        )
        return out

    def status(self) -> dict[str, Any]:
        """Query live VDD status (`python -m vdd status`, read-only)."""
        res = self._run_vdd(["status"], apply=True, mutating=False)
        files = self.read_config_and_state()
        res["files"] = files
        res["has_physical"] = files["has_physical"]
        res["allow_extra_with_physical"] = files["allow_extra_with_physical"]
        return res

    def screens(self) -> dict[str, Any]:
        """Query display stack verification (`python -m vdd verify --json`, read-only)."""
        res = self._run_vdd(["verify", "--json"], apply=True, mutating=False)
        parsed: dict[str, Any] | None = None
        if res.get("stdout"):
            try:
                parsed = json.loads(res["stdout"])
            except ValueError:
                parsed = None
        res["parsed"] = parsed
        files = self.read_config_and_state()
        res["has_physical"] = bool(
            parsed.get("has_physical")
            if isinstance(parsed, dict) and "has_physical" in parsed
            else files["has_physical"]
        )
        res["allow_extra_with_physical"] = files["allow_extra_with_physical"]
        return res

    def screens_set(self, specs: list[str] | str, *, apply: bool = False) -> dict[str, Any]:
        """Configure virtual screen list (`python -m vdd screens set ...`)."""
        spec_list = [specs] if isinstance(specs, str) else [str(s) for s in specs]
        return self._run_vdd(["screens", "set", *spec_list], apply=apply, mutating=True)

    def screens_add(self, spec: str, *, apply: bool = False) -> dict[str, Any]:
        """Append a virtual screen (`python -m vdd screens add <spec>`)."""
        return self._run_vdd(["screens", "add", str(spec)], apply=apply, mutating=True)

    def screens_clear(self, *, apply: bool = False) -> dict[str, Any]:
        """Clear configured extra virtual screens (`python -m vdd screens clear`)."""
        return self._run_vdd(["screens", "clear"], apply=apply, mutating=True)

    def set_target(self, width: int, height: int, hz: int = 60, *, apply: bool = False) -> dict[str, Any]:
        return self._run_vdd(["target", str(int(width)), str(int(height)), str(int(hz))], apply=apply, mutating=True)

    def vdd_on(self, *, primary: bool = False, apply: bool = False) -> dict[str, Any]:
        args = ["on", "--primary"] if primary else ["on"]
        return self._run_vdd(args, apply=apply, mutating=True)

    def vdd_off(self, *, apply: bool = False) -> dict[str, Any]:
        return self._run_vdd(["off"], apply=apply, mutating=True)

    def plan_stage(self, mode: StageMode | None = None) -> dict[str, Any]:
        selected = mode if mode is not None else self.stage_mode
        spec = STAGE_TOPOLOGY_SPECS[selected]
        w, h, hz = spec["recommended_vdd_target"]
        files = self.read_config_and_state()
        return {
            "stage_mode": selected,
            "topology": spec,
            "has_physical": files["has_physical"],
            "allow_extra_with_physical": files["allow_extra_with_physical"],
            "steps": [
                self.set_target(w, h, hz, apply=False),
                self.vdd_on(primary=bool(spec["requires_primary_vdd"]), apply=False),
            ],
        }

    def apply_stage(self, mode: StageMode | None = None, *, apply: bool = False) -> dict[str, Any]:
        selected = mode if mode is not None else self.stage_mode
        spec = STAGE_TOPOLOGY_SPECS[selected]
        w, h, hz = spec["recommended_vdd_target"]
        r_tgt = self.set_target(w, h, hz, apply=apply)
        r_on = self.vdd_on(primary=bool(spec["requires_primary_vdd"]), apply=apply)
        return {
            "ok": bool(r_tgt.get("ok") and r_on.get("ok")),
            "dry_run": not apply,
            "stage_mode": selected,
            "target_result": r_tgt,
            "on_result": r_on,
        }

    @contextmanager
    def stage_session(
        self,
        mode: StageMode | None = None,
        *,
        apply: bool = False,
        restore_on_exit: bool = True,
    ) -> Iterator[dict[str, Any]]:
        """Crash-safe context manager backing up & restoring ``config.json``."""
        cfg_path = (self.vdd_root / "config.json") if self.vdd_root is not None else None
        backup_bytes: bytes | None = None
        if cfg_path is not None and cfg_path.is_file():
            try:
                backup_bytes = cfg_path.read_bytes()
            except OSError:
                backup_bytes = None
        applied = self.apply_stage(mode=mode, apply=apply)
        try:
            yield applied
        finally:
            if restore_on_exit and cfg_path is not None and backup_bytes is not None:
                try:
                    cfg_path.write_bytes(backup_bytes)
                except OSError:
                    pass
            if apply and restore_on_exit:
                self.vdd_off(apply=True)


__all__ = [
    "STAGE_TOPOLOGY_SPECS",
    "VddStageManager",
    "compute_stage_window_rect",
]
