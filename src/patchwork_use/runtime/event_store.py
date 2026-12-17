"""Append-only SQLite WAL event store for durable runtime audit and replay."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any


@dataclass(frozen=True, slots=True)
class EventRecord:
    """Single immutable event persisted in the append-only event log."""

    seq: int
    timestamp_ns: int
    stream_id: str
    kind: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp_ns": self.timestamp_ns,
            "stream_id": self.stream_id,
            "kind": self.kind,
            "payload": dict(self.payload),
        }


class EventStore:
    """Append-only SQLite WAL event log with indexed query and deterministic replay."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._closed = False
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_ns INTEGER NOT NULL,
                    stream_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_stream_seq ON events(stream_id, seq)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_kind_seq ON events(kind, seq)"
            )
            self._conn.commit()

    def append(
        self,
        stream_id: str,
        kind: str,
        payload: dict[str, Any] | None = None,
    ) -> EventRecord:
        """Append one event to the WAL-backed log and return the persisted record."""
        ts_ns = time.time_ns()
        data = dict(payload) if payload is not None else {}
        payload_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO events (timestamp_ns, stream_id, kind, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (ts_ns, stream_id, kind, payload_json),
            )
            self._conn.commit()
            seq = int(cur.lastrowid or 0)
        return EventRecord(
            seq=seq,
            timestamp_ns=ts_ns,
            stream_id=stream_id,
            kind=kind,
            payload=data,
        )

    def query(
        self,
        *,
        stream_id: str | None = None,
        kind: str | None = None,
        after_seq: int = 0,
        limit: int = 500,
    ) -> list[EventRecord]:
        """Query persisted events ordered by ascending sequence number."""
        clauses: list[str] = ["seq > ?"]
        params: list[Any] = [int(after_seq)]
        if stream_id is not None:
            clauses.append("stream_id = ?")
            params.append(stream_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        safe_limit = max(1, int(limit))
        params.append(safe_limit)
        sql = (
            "SELECT seq, timestamp_ns, stream_id, kind, payload_json "
            f"FROM events WHERE {' AND '.join(clauses)} "
            "ORDER BY seq ASC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        records: list[EventRecord] = []
        for seq, ts_ns, s_id, ev_kind, raw_json in rows:
            try:
                parsed = json.loads(raw_json)
                payload_dict: dict[str, Any] = parsed if isinstance(parsed, dict) else {"value": parsed}
            except json.JSONDecodeError:
                payload_dict = {}
            records.append(
                EventRecord(
                    seq=int(seq),
                    timestamp_ns=int(ts_ns),
                    stream_id=str(s_id),
                    kind=str(ev_kind),
                    payload=payload_dict,
                )
            )
        return records

    def replay(
        self,
        stream_id: str,
        reducer: Callable[[dict[str, Any], EventRecord], dict[str, Any]],
        initial: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fold all events in ``stream_id`` through ``reducer`` from ``initial`` state."""
        state: dict[str, Any] = dict(initial) if initial is not None else {}
        after_seq = 0
        batch_size = 500
        while True:
            batch = self.query(stream_id=stream_id, after_seq=after_seq, limit=batch_size)
            if not batch:
                break
            for rec in batch:
                state = reducer(state, rec)
                after_seq = rec.seq
            if len(batch) < batch_size:
                break
        return state

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> EventStore:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


__all__ = [
    "EventRecord",
    "EventStore",
]
