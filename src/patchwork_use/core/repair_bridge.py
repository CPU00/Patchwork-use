"""v2 Incident bundler, pre-incident SQLite snapshot, and ``repair_verdict.json`` bridge."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any, Literal
from urllib.parse import quote

from PIL import Image

from ..telemetry.base import TelemetryProvider, TelemetrySources, stream_tail_lines
from .protocol import INCIDENT_SCHEMA_V2, RepairVerdict

INCIDENT_SCHEMA_VERSION = INCIDENT_SCHEMA_V2


def _ro_sqlite_uri(db_path: Path) -> str:
    """Build a URL-encoded read-only SQLite URI safe for spaces and Windows paths."""
    resolved = db_path.resolve().as_posix()
    encoded = quote(resolved, safe="/:")
    return f"file:{encoded}?mode=ro"


def _snapshot_sqlite_db(src_db: Path, dst_db: Path) -> bool:
    """Safely snapshot a live SQLite DB using the online backup API (including WAL pages)."""
    if not src_db.is_file():
        return False
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(_ro_sqlite_uri(src_db), uri=True, timeout=2.0)) as src_conn:
            with closing(sqlite3.connect(str(dst_db), timeout=2.0)) as dst_conn:
                src_conn.backup(dst_conn)
        return True
    except sqlite3.Error:
        try:
            shutil.copy2(src_db, dst_db)
            return True
        except OSError:
            return False


@dataclass(slots=True)
class IncidentBundler:
    """Writes structured v2 incident bundles with correlated logs, keyframes, and DB snapshots."""

    incident_root: Path
    session_id: str
    zone: str = "default"
    profile: str = "default"
    schema_version: str = INCIDENT_SCHEMA_V2
    sources: TelemetrySources = field(default_factory=TelemetrySources)
    providers: list[TelemetryProvider] = field(default_factory=list)
    _counter: int = field(default=0, init=False)

    def query_tail_summary(self, window_lines: int = 25) -> dict[str, Any]:
        obs_lines = stream_tail_lines(self.sources.obs_log_path, max_lines=window_lines)
        srv_lines = stream_tail_lines(self.sources.server_log_path, max_lines=window_lines)
        maa_lines = stream_tail_lines(self.sources.maa_log_path, max_lines=window_lines)
        obs_excp = [ln for ln in obs_lines if "Exception" in ln or "excp" in ln.lower()]
        srv_err = [ln for ln in srv_lines if "ERROR" in ln or "Traceback" in ln or "500" in ln]

        provider_slices: dict[str, Any] = {}
        for prov in self.providers:
            try:
                sl = prov.query_tail(window_lines=window_lines)
                provider_slices[prov.name] = {
                    "lines_count": len(sl.lines),
                    "exceptions": sl.exceptions[-5:],
                    "net_events_count": len(sl.net_events),
                    "ui_events_count": len(sl.ui_events),
                    "summary": sl.summary,
                }
                if not obs_excp and sl.exceptions:
                    obs_excp = sl.exceptions[-5:]
            except Exception as exc:  # noqa: BLE001
                provider_slices[prov.name] = {"error": f"{type(exc).__name__}: {exc}"}

        return {
            "obs_tail_count": len(obs_lines),
            "obs_exception_lines": obs_excp[-5:],
            "server_tail_count": len(srv_lines),
            "server_error_lines": srv_err[-5:],
            "maa_tail_count": len(maa_lines),
            "maa_tail_preview": maa_lines[-5:],
            "providers": provider_slices,
        }

    def emit_bundle(
        self,
        *,
        trigger_source: str,
        mode_before_incident: str,
        symptom: str,
        expected: str = "",
        maa_context: dict[str, Any] | None = None,
        recent_actions: list[dict[str, Any]] | None = None,
        keyframe: Image.Image | None = None,
        cost_summary: dict[str, Any] | None = None,
        som_boxes: list[dict[str, Any]] | None = None,
        db_path: Path | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        self._counter += 1
        now_ms = int(time.time() * 1000)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        incident_id = f"inc_{stamp}_{self._counter:03d}"

        out_dir = self.incident_root / self.session_id / incident_id
        art_dir = out_dir / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)

        keyframe_rel = ""
        if keyframe is not None:
            kf_path = art_dir / "live_keyframe.png"
            keyframe.save(kf_path, format="PNG")
            keyframe_rel = "artifacts/live_keyframe.png"

        obs_lines = stream_tail_lines(self.sources.obs_log_path, max_lines=150)
        (art_dir / "obs_slice.log").write_text("\n".join(obs_lines), encoding="utf-8")

        srv_lines = stream_tail_lines(self.sources.server_log_path, max_lines=150)
        (art_dir / "server_slice.log").write_text("\n".join(srv_lines), encoding="utf-8")

        maa_lines = stream_tail_lines(self.sources.maa_log_path, max_lines=150)
        (art_dir / "runner_tail.log").write_text("\n".join(maa_lines), encoding="utf-8")

        provider_artifacts: dict[str, Any] = {}
        center_ts_us = now_ms * 1000
        for prov in self.providers:
            try:
                provider_artifacts[prov.name] = prov.slice_incident(
                    art_dir, center_ts_us=center_ts_us, window_s=5.0
                )
            except Exception as exc:  # noqa: BLE001
                provider_artifacts[prov.name] = {"error": f"{type(exc).__name__}: {exc}"}

        target_db = db_path if db_path is not None else self.sources.db_path
        db_snapshot_rel = ""
        if target_db is not None and _snapshot_sqlite_db(target_db, art_dir / "pre_incident.db"):
            db_snapshot_rel = "artifacts/pre_incident.db"

        bundle: dict[str, Any] = {
            "schema": self.schema_version,
            "incident_id": incident_id,
            "session_id": self.session_id,
            "zone": self.zone,
            "profile": self.profile,
            "timestamp_utc_ms": now_ms,
            "trigger_source": trigger_source,
            "mode_before_incident": mode_before_incident,
            "maa_context": {
                **(maa_context or {}),
                "runner_log_tail_path": "artifacts/runner_tail.log",
            },
            "visual_context": {
                "gemini_symptom": symptom,
                "gemini_expected": expected,
                "keyframe_png": keyframe_rel,
                "som_boxes": list(som_boxes or []),
                "recent_actions": list(recent_actions or []),
            },
            "obs_client_context": {
                "obs_log_slice_path": "artifacts/obs_slice.log",
                "obs_lines_captured": len(obs_lines),
                "obs_exception_lines": [
                    ln for ln in obs_lines if "Exception" in ln or "excp" in ln.lower()
                ][-10:],
            },
            "server_context": {
                "server_log_slice_path": "artifacts/server_slice.log",
                "server_lines_captured": len(srv_lines),
                "server_error_lines": [
                    ln for ln in srv_lines if "ERROR" in ln or "Traceback" in ln or "500" in ln
                ][-10:],
                "pre_incident_db_path": db_snapshot_rel,
            },
            "telemetry_providers": provider_artifacts,
            "cost_summary": cost_summary or {},
            "verdict_expected_path": "repair_verdict.json",
        }

        bundle_path = out_dir / "incident_bundle.v2.json"
        bundle_path.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")
        return bundle_path, bundle

    @staticmethod
    def read_verdict(incident_dir: Path) -> RepairVerdict | None:
        """Read ``repair_verdict.json`` if present and valid; otherwise return ``None``."""
        vpath = incident_dir / "repair_verdict.json"
        if not vpath.is_file():
            return None
        try:
            raw = json.loads(vpath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        decision_raw = str(raw.get("decision", "")).upper()
        if decision_raw not in ("REPAIRED_RETEST", "CLIENT_ONLY_IGNORE", "NEEDS_HUMAN"):
            return None
        decision: Literal["REPAIRED_RETEST", "CLIENT_ONLY_IGNORE", "NEEDS_HUMAN"] = decision_raw  # type: ignore[assignment]
        return RepairVerdict(
            incident_id=str(raw.get("incident_id", incident_dir.name)),
            decision=decision,
            note=str(raw.get("note", "")),
            patch_files=[str(p) for p in (raw.get("patch_files") or [])],
        )

    @staticmethod
    def write_verdict(incident_dir: Path, verdict: RepairVerdict) -> Path:
        incident_dir.mkdir(parents=True, exist_ok=True)
        vpath = incident_dir / "repair_verdict.json"
        payload = {
            "incident_id": verdict.incident_id,
            "decision": verdict.decision,
            "note": verdict.note,
            "patch_files": list(verdict.patch_files),
        }
        vpath.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return vpath

    def poll_verdict(
        self,
        incident_dir: Path,
        *,
        timeout_s: float = 0.0,
        poll_interval_s: float = 0.5,
    ) -> RepairVerdict | None:
        """Synchronously poll for ``repair_verdict.json`` up to ``timeout_s``."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            verdict = self.read_verdict(incident_dir)
            if verdict is not None:
                return verdict
            if time.monotonic() >= deadline:
                return None
            time.sleep(max(0.05, poll_interval_s))

    async def await_verdict(
        self,
        incident_dir: Path,
        *,
        timeout_s: float = 300.0,
        poll_interval_s: float = 1.0,
    ) -> RepairVerdict | None:
        """Asynchronously wait for ``repair_verdict.json`` without blocking the event loop."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            verdict = self.read_verdict(incident_dir)
            if verdict is not None:
                return verdict
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(max(0.05, poll_interval_s))


RepairBridge = IncidentBundler

__all__ = [
    "INCIDENT_SCHEMA_V2",
    "INCIDENT_SCHEMA_VERSION",
    "IncidentBundler",
    "RepairBridge",
    "RepairVerdict",
    "TelemetrySources",
]
