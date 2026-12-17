"""Zero-touch read-only SQLite + trace-NDJSON observer.

Strictly opens the target SQLite database in read-only URI mode (``?mode=ro``),
computes table row-count and schema diffs, takes consistent ``sqlite3.backup``
snapshots (``pre_incident.db``) without modifying a single byte in the target
directory, and optionally tails NDJSON trace logs.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote

from ..core.protocol import TelemetrySlice
from .base import TelemetryProvider, stream_tail_lines


def _ro_sqlite_uri(db_path: Path) -> str:
    resolved = db_path.resolve().as_posix()
    encoded = quote(resolved, safe="/:")
    return f"file:{encoded}?mode=ro"


class ReadOnlySqliteObserver(TelemetryProvider):
    """Zero-touch read-only SQLite + trace NDJSON telemetry observer."""

    name = "sqlite_observer"

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        trace_ndjson_path: Path | str | None = None,
        server_log_path: Path | str | None = None,
        max_tail_bytes: int = 512_000,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else None
        self.trace_ndjson_path = Path(trace_ndjson_path) if trace_ndjson_path is not None else None
        self.server_log_path = Path(server_log_path) if server_log_path is not None else None
        self.max_tail_bytes = max_tail_bytes
        self._baseline_state: dict[str, Any] | None = None

    def _connect_ro(self) -> sqlite3.Connection:
        if self.db_path is None or not self.db_path.is_file():
            raise FileNotFoundError(f"SQLite DB not found: {self.db_path}")
        return sqlite3.connect(_ro_sqlite_uri(self.db_path), uri=True, timeout=2.0)

    def inspect_db_state(self) -> dict[str, Any]:
        """Read table row counts and schema digests in strictly read-only mode."""
        if self.db_path is None or not self.db_path.is_file():
            return {"ok": False, "db_path": str(self.db_path), "tables": {}, "schema_hashes": {}}
        conn = self._connect_ro()
        try:
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            tables: dict[str, int] = {}
            schema_hashes: dict[str, str] = {}
            for name, sql_text in rows:
                quoted = '"' + str(name).replace('"', '""') + '"'
                count = int(cur.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
                tables[str(name)] = count
                schema_hashes[str(name)] = hashlib.sha256((sql_text or "").encode("utf-8")).hexdigest()[:16]
            return {
                "ok": True,
                "db_path": str(self.db_path),
                "table_count": len(tables),
                "tables": tables,
                "schema_hashes": schema_hashes,
            }
        finally:
            conn.close()

    def record_baseline(self) -> dict[str, Any]:
        self._baseline_state = self.inspect_db_state()
        return self._baseline_state

    def diff_db_state(
        self,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute table row-count deltas and schema changes between two DB inspections."""
        base = before if before is not None else (self._baseline_state or {})
        curr = after if after is not None else self.inspect_db_state()
        t0 = dict(base.get("tables") or {})
        t1 = dict(curr.get("tables") or {})
        s0 = dict(base.get("schema_hashes") or {})
        s1 = dict(curr.get("schema_hashes") or {})

        row_deltas: dict[str, int] = {}
        for name in sorted(set(t0) | set(t1)):
            delta = t1.get(name, 0) - t0.get(name, 0)
            if delta != 0:
                row_deltas[name] = delta

        schema_changes: dict[str, dict[str, str | None]] = {}
        for name in sorted(set(s0) | set(s1)):
            if s0.get(name) != s1.get(name):
                schema_changes[name] = {"before": s0.get(name), "after": s1.get(name)}

        return {
            "changed": bool(row_deltas or schema_changes),
            "row_deltas": row_deltas,
            "schema_changes": schema_changes,
            "table_count_before": len(t0),
            "table_count_after": len(t1),
        }

    def snapshot_db(self, out_path: Path) -> dict[str, Any]:
        """Create a consistent ``sqlite3.backup`` copy (e.g. ``pre_incident.db``) without writing to source."""
        if self.db_path is None or not self.db_path.is_file():
            return {"ok": False, "reason": "db_not_found", "db_path": str(self.db_path)}
        out_path.parent.mkdir(parents=True, exist_ok=True)
        src = self._connect_ro()
        dst = sqlite3.connect(str(out_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return {
            "ok": True,
            "source_db": str(self.db_path),
            "snapshot_path": str(out_path),
            "size_bytes": out_path.stat().st_size,
        }

    def query_tail(self, *, window_lines: int = 25, window_s: float = 5.0) -> TelemetrySlice:
        lines: list[str] = []
        exceptions: list[str] = []
        net_events: list[dict[str, Any]] = []

        if self.trace_ndjson_path is not None and self.trace_ndjson_path.is_file():
            for ln in stream_tail_lines(self.trace_ndjson_path, max_lines=window_lines, max_bytes=self.max_tail_bytes):
                lines.append(ln)
                try:
                    rec = json.loads(ln)
                    if isinstance(rec, dict):
                        net_events.append(rec)
                        if rec.get("error") or rec.get("exception") or rec.get("status") == "error":
                            exceptions.append(ln)
                except json.JSONDecodeError:
                    pass

        if self.server_log_path is not None and self.server_log_path.is_file():
            for ln in stream_tail_lines(self.server_log_path, max_lines=window_lines, max_bytes=self.max_tail_bytes):
                lines.append(ln)
                low = ln.lower()
                if "traceback" in low or "error" in low or "exception" in low:
                    exceptions.append(ln)

        db_state = self.inspect_db_state() if (self.db_path and self.db_path.is_file()) else {"ok": False}
        diff = self.diff_db_state(after=db_state) if (self._baseline_state and db_state.get("ok")) else {}

        return TelemetrySlice(
            source=self.name,
            window_s=window_s,
            lines=lines[-window_lines:],
            exceptions=exceptions[-window_lines:],
            net_events=net_events[-window_lines:],
            summary={"db_state": db_state, "db_diff": diff},
        )

    def slice_incident(
        self,
        out_dir: Path,
        *,
        center_ts_us: int | None = None,
        window_s: float = 5.0,
    ) -> dict[str, Any]:
        del center_ts_us
        out_dir.mkdir(parents=True, exist_ok=True)
        result: dict[str, Any] = {"ok": True, "source": self.name}

        if self.db_path is not None and self.db_path.is_file():
            result["snapshot"] = self.snapshot_db(out_dir / "pre_incident.db")
            state = self.inspect_db_state()
            result["db_state"] = state
            if self._baseline_state is not None:
                result["db_diff"] = self.diff_db_state(self._baseline_state, state)

        if self.trace_ndjson_path is not None and self.trace_ndjson_path.is_file():
            tail = stream_tail_lines(self.trace_ndjson_path, max_lines=200, max_bytes=self.max_tail_bytes)
            dest = out_dir / "server_trace.slice.ndjson"
            dest.write_text("\n".join(tail) + ("\n" if tail else ""), encoding="utf-8")
            result["trace_lines"] = len(tail)

        if self.server_log_path is not None and self.server_log_path.is_file():
            tail = stream_tail_lines(self.server_log_path, max_lines=200, max_bytes=self.max_tail_bytes)
            dest = out_dir / "server_stdout.slice.log"
            dest.write_text("\n".join(tail) + ("\n" if tail else ""), encoding="utf-8")
            result["log_lines"] = len(tail)

        (out_dir / "server_summary.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return result

    def check_action_hit(self, since_ms: int) -> dict[str, Any]:
        diff = self.diff_db_state() if (self._baseline_state and self.db_path and self.db_path.is_file()) else {}
        trace_hits = 0
        if self.trace_ndjson_path is not None and self.trace_ndjson_path.is_file():
            for ln in stream_tail_lines(self.trace_ndjson_path, max_lines=80, max_bytes=self.max_tail_bytes):
                try:
                    rec = json.loads(ln)
                    ts_ms = rec.get("ts_ms") or rec.get("timestamp_ms")
                    if ts_ms is None or int(ts_ms) >= since_ms:
                        trace_hits += 1
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
        return {
            "hit": bool(diff.get("changed") or trace_hits > 0),
            "since_ms": since_ms,
            "db_changed": bool(diff.get("changed")),
            "row_deltas": diff.get("row_deltas") or {},
            "trace_hits": trace_hits,
        }


ServerObserver = ReadOnlySqliteObserver

__all__ = [
    "ReadOnlySqliteObserver",
    "ServerObserver",
]
