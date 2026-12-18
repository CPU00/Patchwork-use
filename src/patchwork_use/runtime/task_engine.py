"""Durable Mission -> Task -> Step -> Attempt SQLite WAL execution engine.

State is persisted independently of any model WebSocket session. Interrupted
``external_write`` steps (or steps with ``reconcile_before_retry=True`` and a
registered reconciler) ALWAYS reconcile before retry to guarantee zero
duplicate external commits.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Literal, cast
import uuid

from .event_store import EventStore

TaskStatus = Literal[
    "PENDING",
    "RUNNING",
    "WAITING",
    "VERIFYING",
    "RETRYING",
    "BLOCKED",
    "RECOVERING",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
]
SideEffectKind = Literal["read_only", "local_write", "external_write"]
ReconcileOutcome = Literal["ALREADY_DONE", "NOT_EXECUTED", "AMBIGUOUS"]

_TERMINAL_STATUSES: frozenset[str] = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "BLOCKED"})
_CRASH_RECOVERY_STATUSES: frozenset[str] = frozenset({"RUNNING", "VERIFYING", "RECOVERING"})

StepHandler = Callable[["StepSpec", dict[str, Any]], dict[str, Any]]
StepReconciler = Callable[["StepSpec", dict[str, Any]], ReconcileOutcome]
StepVerifier = Callable[["StepSpec", dict[str, Any]], tuple[bool, str]]


@dataclass(slots=True)
class StepSpec:
    """Declarative specification for a single durable step inside a task."""

    step_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    operation_id: str = ""
    side_effect: SideEffectKind = "read_only"
    preconditions: list[str] = field(default_factory=list)
    postconditions: list[str] = field(default_factory=list)
    max_attempts: int = 2
    reconcile_before_retry: bool = True

    def __post_init__(self) -> None:
        if not self.operation_id:
            self.operation_id = f"{self.step_id}:{self.action}"
        if self.max_attempts < 1:
            self.max_attempts = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action": self.action,
            "params": dict(self.params),
            "operation_id": self.operation_id,
            "side_effect": self.side_effect,
            "preconditions": list(self.preconditions),
            "postconditions": list(self.postconditions),
            "max_attempts": self.max_attempts,
            "reconcile_before_retry": self.reconcile_before_retry,
        }


@dataclass(slots=True)
class TaskSpec:
    """Declarative specification for a durable multi-step task."""

    task_id: str
    goal: str
    steps: list[StepSpec]
    mission_id: str = "default"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "mission_id": self.mission_id,
            "goal": self.goal,
            "steps": [s.to_dict() for s in self.steps],
            "metadata": dict(self.metadata),
        }


@dataclass(slots=True)
class StepCheckpoint:
    """Persisted checkpoint snapshot of a single step."""

    step_id: str
    step_index: int
    action: str
    operation_id: str
    side_effect: SideEffectKind
    status: TaskStatus
    attempts: int
    max_attempts: int
    reconcile_before_retry: bool
    params: dict[str, Any] = field(default_factory=dict)
    preconditions: list[str] = field(default_factory=list)
    postconditions: list[str] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    last_error: str = ""
    reconcile_outcome: str = ""
    updated_ns: int = 0

    def to_spec(self) -> StepSpec:
        return StepSpec(
            step_id=self.step_id,
            action=self.action,
            params=dict(self.params),
            operation_id=self.operation_id,
            side_effect=self.side_effect,
            preconditions=list(self.preconditions),
            postconditions=list(self.postconditions),
            max_attempts=self.max_attempts,
            reconcile_before_retry=self.reconcile_before_retry,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "step_index": self.step_index,
            "action": self.action,
            "operation_id": self.operation_id,
            "side_effect": self.side_effect,
            "status": self.status,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "reconcile_before_retry": self.reconcile_before_retry,
            "params": dict(self.params),
            "preconditions": list(self.preconditions),
            "postconditions": list(self.postconditions),
            "result": dict(self.result),
            "last_error": self.last_error,
            "reconcile_outcome": self.reconcile_outcome,
            "updated_ns": self.updated_ns,
        }


@dataclass(slots=True)
class TaskSnapshot:
    """Persisted snapshot of a task and all its ordered step checkpoints."""

    task_id: str
    mission_id: str
    goal: str
    status: TaskStatus
    steps: list[StepCheckpoint]
    metadata: dict[str, Any] = field(default_factory=dict)
    last_error: str = ""
    created_ns: int = 0
    updated_ns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "mission_id": self.mission_id,
            "goal": self.goal,
            "status": self.status,
            "steps": [s.to_dict() for s in self.steps],
            "metadata": dict(self.metadata),
            "last_error": self.last_error,
            "created_ns": self.created_ns,
            "updated_ns": self.updated_ns,
        }


def _loads_dict(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {}


def _loads_str_list(raw: str) -> list[str]:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
    except json.JSONDecodeError:
        pass
    return []


class TaskEngine:
    """Durable SQLite WAL task engine supporting crash recovery and reconciliation."""

    def __init__(
        self,
        db_path: Path | str,
        event_store: EventStore | None = None,
        *,
        step_lease_ttl_s: float = 60.0,
    ) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.step_lease_ttl_s: float = max(1.0, float(step_lease_ttl_s))
        self._worker_id: str = f"te_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._closed = False
        self._owns_event_store = event_store is None
        self.event_store: EventStore = (
            event_store if event_store is not None else EventStore(self.db_path)
        )
        self._same_events_db = False
        if str(self.db_path) != ":memory:" and str(self.event_store.db_path) != ":memory:":
            try:
                self._same_events_db = self.event_store.db_path.resolve() == self.db_path.resolve()
            except OSError:
                self._same_events_db = False
        self._handlers: dict[str, StepHandler] = {}
        self._reconcilers: dict[str, StepReconciler] = {}
        self._verifiers: dict[str, StepVerifier] = {}
        self._init_schema()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
            else:
                self._conn.execute("COMMIT;")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS missions (
                    mission_id TEXT PRIMARY KEY,
                    created_ns INTEGER NOT NULL,
                    updated_ns INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id),
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    last_error TEXT NOT NULL,
                    created_ns INTEGER NOT NULL,
                    updated_ns INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS steps (
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    step_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    side_effect TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    max_attempts INTEGER NOT NULL,
                    reconcile_before_retry INTEGER NOT NULL,
                    params_json TEXT NOT NULL,
                    preconditions_json TEXT NOT NULL,
                    postconditions_json TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    last_error TEXT NOT NULL,
                    reconcile_outcome TEXT NOT NULL,
                    updated_ns INTEGER NOT NULL,
                    claim_owner TEXT NOT NULL DEFAULT '',
                    lease_expires_ns INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (task_id, step_id)
                )
                """
            )
            step_cols = {
                str(r[1])
                for r in self._conn.execute("PRAGMA table_info(steps)").fetchall()
            }
            if "claim_owner" not in step_cols:
                self._conn.execute(
                    "ALTER TABLE steps ADD COLUMN claim_owner TEXT NOT NULL DEFAULT ''"
                )
            if "lease_expires_ns" not in step_cols:
                self._conn.execute(
                    "ALTER TABLE steps ADD COLUMN lease_expires_ns INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    started_ns INTEGER NOT NULL,
                    finished_ns INTEGER,
                    result_json TEXT NOT NULL,
                    error TEXT NOT NULL,
                    FOREIGN KEY (task_id, step_id) REFERENCES steps(task_id, step_id)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_mission_status ON tasks(mission_id, status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_steps_task_index ON steps(task_id, step_index)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_steps_task_status_index ON steps(task_id, status, step_index)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_attempts_task_step ON attempts(task_id, step_id, attempt_no)"
            )

    def _emit(self, task_id: str, kind: str, payload: dict[str, Any]) -> None:
        self.event_store.append(stream_id=f"task:{task_id}", kind=kind, payload=payload)

    def _emit_events_in_tx(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        events: list[tuple[str, dict[str, Any]]],
        *,
        ts_ns: int | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        if not events:
            return []
        if not self._same_events_db:
            return events
        now_ns = time.time_ns() if ts_ns is None else ts_ns
        stream_id = f"task:{task_id}"
        conn.executemany(
            "INSERT INTO events (timestamp_ns, stream_id, kind, payload_json) VALUES (?, ?, ?, ?)",
            [
                (
                    now_ns,
                    stream_id,
                    kind,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                )
                for kind, payload in events
            ],
        )
        return []

    def _flush_pending_events(self, task_id: str, pending: list[tuple[str, dict[str, Any]]]) -> None:
        for kind, payload in pending:
            self._emit(task_id, kind, payload)

    def has_handler(self, action: str) -> bool:
        """Return True if a step handler is registered for ``action``."""
        return action in self._handlers

    def register_handler(self, action: str, fn: StepHandler) -> None:
        self._handlers[action] = fn

    def register_reconciler(self, action: str, fn: StepReconciler) -> None:
        self._reconcilers[action] = fn

    def register_verifier(self, action: str, fn: StepVerifier) -> None:
        self._verifiers[action] = fn

    def submit(self, spec: TaskSpec) -> TaskSnapshot:
        """Persist a new Mission/Task/Steps tree in SQLite WAL."""
        now = time.time_ns()
        initial_status: TaskStatus = "PENDING" if spec.steps else "SUCCEEDED"
        meta_json = json.dumps(spec.metadata, ensure_ascii=False, separators=(",", ":"))
        submitted_ev = (
            "task.submitted",
            {
                "task_id": spec.task_id,
                "mission_id": spec.mission_id,
                "goal": spec.goal,
                "step_count": len(spec.steps),
            },
        )
        with self._immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO missions (mission_id, created_ns, updated_ns)
                VALUES (?, ?, ?)
                ON CONFLICT(mission_id) DO UPDATE SET updated_ns = excluded.updated_ns
                """,
                (spec.mission_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, mission_id, goal, status, metadata_json, last_error, created_ns, updated_ns
                )
                VALUES (?, ?, ?, ?, ?, '', ?, ?)
                """,
                (spec.task_id, spec.mission_id, spec.goal, initial_status, meta_json, now, now),
            )
            if spec.steps:
                conn.executemany(
                    """
                    INSERT INTO steps (
                        task_id, step_id, step_index, action, operation_id, side_effect,
                        status, attempts, max_attempts, reconcile_before_retry,
                        params_json, preconditions_json, postconditions_json,
                        result_json, last_error, reconcile_outcome, updated_ns,
                        claim_owner, lease_expires_ns
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, ?, ?, '{}', '', '', ?, '', 0)
                    """,
                    [
                        (
                            spec.task_id,
                            step.step_id,
                            idx,
                            step.action,
                            step.operation_id,
                            step.side_effect,
                            step.max_attempts,
                            1 if step.reconcile_before_retry else 0,
                            json.dumps(step.params, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(step.preconditions, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(step.postconditions, ensure_ascii=False, separators=(",", ":")),
                            now,
                        )
                        for idx, step in enumerate(spec.steps)
                    ],
                )
            pending = self._emit_events_in_tx(conn, spec.task_id, [submitted_ev], ts_ns=now)

        self._flush_pending_events(spec.task_id, pending)
        return self.status(spec.task_id)

    def status(self, task_id: str) -> TaskSnapshot:
        """Load the latest persisted ``TaskSnapshot`` from SQLite."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT task_id, mission_id, goal, status, metadata_json, last_error, created_ns, updated_ns
                FROM tasks WHERE task_id = ?
                """,
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            step_rows = self._conn.execute(
                """
                SELECT step_id, step_index, action, operation_id, side_effect, status,
                       attempts, max_attempts, reconcile_before_retry,
                       params_json, preconditions_json, postconditions_json,
                       result_json, last_error, reconcile_outcome, updated_ns
                FROM steps WHERE task_id = ? ORDER BY step_index ASC
                """,
                (task_id,),
            ).fetchall()

        steps: list[StepCheckpoint] = []
        for srow in step_rows:
            steps.append(
                StepCheckpoint(
                    step_id=str(srow[0]),
                    step_index=int(srow[1]),
                    action=str(srow[2]),
                    operation_id=str(srow[3]),
                    side_effect=cast(SideEffectKind, str(srow[4])),
                    status=cast(TaskStatus, str(srow[5])),
                    attempts=int(srow[6]),
                    max_attempts=int(srow[7]),
                    reconcile_before_retry=bool(srow[8]),
                    params=_loads_dict(str(srow[9])),
                    preconditions=_loads_str_list(str(srow[10])),
                    postconditions=_loads_str_list(str(srow[11])),
                    result=_loads_dict(str(srow[12])),
                    last_error=str(srow[13]),
                    reconcile_outcome=str(srow[14]),
                    updated_ns=int(srow[15]),
                )
            )
        return TaskSnapshot(
            task_id=str(row[0]),
            mission_id=str(row[1]),
            goal=str(row[2]),
            status=cast(TaskStatus, str(row[3])),
            steps=steps,
            metadata=_loads_dict(str(row[4])),
            last_error=str(row[5]),
            created_ns=int(row[6]),
            updated_ns=int(row[7]),
        )

    def list_tasks(
        self,
        *,
        status: TaskStatus | None = None,
        mission_id: str | None = None,
    ) -> list[TaskSnapshot]:
        """List persisted tasks filtered optionally by ``status`` and/or ``mission_id``."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if mission_id is not None:
            clauses.append("mission_id = ?")
            params.append(mission_id)
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT task_id FROM tasks{where_sql} ORDER BY created_ns ASC, task_id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self.status(str(r[0])) for r in rows]

    @staticmethod
    def _row_to_step_checkpoint(srow: tuple[Any, ...]) -> StepCheckpoint:
        return StepCheckpoint(
            step_id=str(srow[0]),
            step_index=int(srow[1]),
            action=str(srow[2]),
            operation_id=str(srow[3]),
            side_effect=cast(SideEffectKind, str(srow[4])),
            status=cast(TaskStatus, str(srow[5])),
            attempts=int(srow[6]),
            max_attempts=int(srow[7]),
            reconcile_before_retry=bool(srow[8]),
            params={} if str(srow[9]) == "{}" else _loads_dict(str(srow[9])),
            preconditions=[] if str(srow[10]) == "[]" else _loads_str_list(str(srow[10])),
            postconditions=[] if str(srow[11]) == "[]" else _loads_str_list(str(srow[11])),
            result={} if str(srow[12]) == "{}" else _loads_dict(str(srow[12])),
            last_error=str(srow[13]),
            reconcile_outcome=str(srow[14]),
            updated_ns=int(srow[15]),
        )

    def _close_open_attempts_on_conn(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        step_id: str,
        final_status: TaskStatus,
        *,
        now_ns: int,
        error: str = "",
        result_json: str | None = None,
    ) -> None:
        if result_json is not None:
            conn.execute(
                """
                UPDATE attempts
                SET status = ?, finished_ns = ?, result_json = ?, error = ?
                WHERE task_id = ? AND step_id = ? AND finished_ns IS NULL
                """,
                (final_status, now_ns, result_json, error, task_id, step_id),
            )
        else:
            conn.execute(
                """
                UPDATE attempts
                SET status = ?, finished_ns = ?, error = ?
                WHERE task_id = ? AND step_id = ? AND finished_ns IS NULL
                """,
                (final_status, now_ns, error, task_id, step_id),
            )

    def _close_open_attempts(
        self,
        task_id: str,
        step_id: str,
        final_status: TaskStatus,
        *,
        error: str = "",
        result_json: str | None = None,
    ) -> None:
        now = time.time_ns()
        with self._immediate_tx() as conn:
            self._close_open_attempts_on_conn(
                conn,
                task_id,
                step_id,
                final_status,
                now_ns=now,
                error=error,
                result_json=result_json,
            )

    def _all_steps_succeeded(self, task_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM steps WHERE task_id = ? AND status != 'SUCCEEDED' LIMIT 1",
                (task_id,),
            ).fetchone()
        return row is None

    @staticmethod
    def _all_steps_succeeded_on_conn(conn: sqlite3.Connection, task_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM steps WHERE task_id = ? AND status != 'SUCCEEDED' LIMIT 1",
            (task_id,),
        ).fetchone()
        return row is None

    def _load_target_step(
        self,
        task_id: str,
        *,
        min_step_index: int = 0,
    ) -> tuple[StepCheckpoint, str, int] | None:
        query = """
            SELECT step_id, step_index, action, operation_id, side_effect, status,
                   attempts, max_attempts, reconcile_before_retry,
                   params_json, preconditions_json, postconditions_json,
                   result_json, last_error, reconcile_outcome, updated_ns,
                   claim_owner, lease_expires_ns
            FROM steps
            WHERE task_id = ? AND step_index >= ? AND status != 'SUCCEEDED'
            ORDER BY step_index ASC
            LIMIT 1
        """
        with self._lock:
            row = self._conn.execute(query, (task_id, min_step_index)).fetchone()
            if row is None and min_step_index > 0:
                row = self._conn.execute(query, (task_id, 0)).fetchone()
        if row is None:
            return None
        return (
            self._row_to_step_checkpoint(row),
            str(row[16] or ""),
            int(row[17] or 0),
        )

    def _build_context(self, snap: TaskSnapshot) -> dict[str, Any]:
        return {
            "task_id": snap.task_id,
            "mission_id": snap.mission_id,
            "goal": snap.goal,
            "metadata": dict(snap.metadata),
            "step_results": {
                s.step_id: dict(s.result) for s in snap.steps if s.status == "SUCCEEDED"
            },
        }

    def _run_step_internal(
        self,
        task_id: str,
        *,
        cached_meta: dict[str, Any] | None = None,
        cached_step_results: dict[str, dict[str, Any]] | None = None,
        min_step_index: int = 0,
    ) -> tuple[TaskStatus, bool, bool, int]:
        """Advance a task by one durable step tick.

        Returns ``(task_status, progressed, claimed_by_other, next_min_step_index)``.
        """
        if cached_meta is not None:
            with self._lock:
                trow = self._conn.execute(
                    "SELECT status FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
            if trow is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            task_status = cast(TaskStatus, str(trow[0]))
            mission_id = str(cached_meta["mission_id"])
            goal = str(cached_meta["goal"])
            metadata = dict(cached_meta["metadata"])
        else:
            with self._lock:
                trow = self._conn.execute(
                    "SELECT mission_id, goal, status, metadata_json FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
            if trow is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            mission_id = str(trow[0])
            goal = str(trow[1])
            task_status = cast(TaskStatus, str(trow[2]))
            metadata = {} if str(trow[3]) == "{}" else _loads_dict(str(trow[3]))

        if task_status in _TERMINAL_STATUSES:
            return (task_status, False, False, min_step_index)

        loaded = self._load_target_step(task_id, min_step_index=min_step_index)
        if loaded is None:
            now = time.time_ns()
            pending: list[tuple[str, dict[str, Any]]] = []
            with self._immediate_tx() as conn:
                if self._all_steps_succeeded_on_conn(conn, task_id):
                    cur = conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'SUCCEEDED', updated_ns = ?
                        WHERE task_id = ? AND status NOT IN ('SUCCEEDED', 'FAILED', 'CANCELLED', 'BLOCKED')
                        """,
                        (now, task_id),
                    )
                    if cur.rowcount == 1:
                        pending = self._emit_events_in_tx(
                            conn,
                            task_id,
                            [("task.succeeded", {"task_id": task_id})],
                            ts_ns=now,
                        )
                    final_st: TaskStatus = "SUCCEEDED"
                else:
                    row_st = conn.execute(
                        "SELECT status FROM tasks WHERE task_id = ?",
                        (task_id,),
                    ).fetchone()
                    final_st = cast(TaskStatus, str(row_st[0])) if row_st is not None else task_status
            self._flush_pending_events(task_id, pending)
            return (final_st, True, False, min_step_index)

        target, claim_owner, lease_expires_ns = loaded
        now_ns = time.time_ns()

        # If another live worker currently holds an active claim on this step, do NOT interfere.
        if (
            target.status in _CRASH_RECOVERY_STATUSES
            and claim_owner
            and claim_owner != self._worker_id
            and lease_expires_ns >= now_ns
        ):
            return (task_status, False, True, target.step_index)

        if cached_step_results is not None:
            if len(cached_step_results) < target.step_index:
                with self._lock:
                    done_rows = self._conn.execute(
                        """
                        SELECT step_id, result_json FROM steps
                        WHERE task_id = ? AND status = 'SUCCEEDED' AND step_index < ?
                        ORDER BY step_index ASC
                        """,
                        (task_id, target.step_index),
                    ).fetchall()
                for sid, rjson in done_rows:
                    sid_str = str(sid)
                    if sid_str not in cached_step_results:
                        cached_step_results[sid_str] = (
                            {} if str(rjson) == "{}" else _loads_dict(str(rjson))
                        )
            step_results = dict(cached_step_results)
        elif target.step_index == 0:
            step_results = {}
        else:
            with self._lock:
                done_rows = self._conn.execute(
                    """
                    SELECT step_id, result_json FROM steps
                    WHERE task_id = ? AND status = 'SUCCEEDED'
                    ORDER BY step_index ASC
                    """,
                    (task_id,),
                ).fetchall()
            step_results = {
                str(sid): ({} if str(rjson) == "{}" else _loads_dict(str(rjson)))
                for sid, rjson in done_rows
            }

        ctx: dict[str, Any] = {
            "task_id": task_id,
            "mission_id": mission_id,
            "goal": goal,
            "metadata": metadata,
            "step_results": step_results,
        }
        step_spec = target.to_spec()

        # Crash / Resume Reconciliation Gate with atomic claim
        claimed_for_recovery = False
        needs_reconcile = target.status in _CRASH_RECOVERY_STATUSES and (
            target.side_effect == "external_write"
            or (target.reconcile_before_retry and target.action in self._reconcilers)
        )
        if needs_reconcile:
            lease_exp_ns = now_ns + int(self.step_lease_ttl_s * 1_000_000_000)
            pending_rec: list[tuple[str, dict[str, Any]]] = []
            claimed_rec = False
            with self._immediate_tx() as conn:
                cur = conn.execute(
                    """
                    UPDATE steps
                    SET status = 'RECOVERING', claim_owner = ?, lease_expires_ns = ?, updated_ns = ?
                    WHERE task_id = ? AND step_id = ?
                      AND status IN ('RUNNING', 'VERIFYING', 'RECOVERING')
                      AND (claim_owner = '' OR claim_owner = ? OR lease_expires_ns < ?)
                    """,
                    (
                        self._worker_id,
                        lease_exp_ns,
                        now_ns,
                        task_id,
                        target.step_id,
                        self._worker_id,
                        now_ns,
                    ),
                )
                if cur.rowcount == 1:
                    claimed_rec = True
                    conn.execute(
                        "UPDATE tasks SET status = 'RECOVERING', updated_ns = ? WHERE task_id = ?",
                        (now_ns, task_id),
                    )
                    pending_rec = self._emit_events_in_tx(
                        conn,
                        task_id,
                        [
                            (
                                "step.reconciling",
                                {
                                    "task_id": task_id,
                                    "step_id": target.step_id,
                                    "action": target.action,
                                    "operation_id": target.operation_id,
                                    "prior_status": target.status,
                                    "side_effect": target.side_effect,
                                },
                            )
                        ],
                        ts_ns=now_ns,
                    )
            if not claimed_rec:
                return (task_status, False, True, target.step_index)
            self._flush_pending_events(task_id, pending_rec)

            reconciler = self._reconcilers.get(target.action)
            if reconciler is None:
                # Fail-closed for interrupted external_write without a reconciler
                err = (
                    f"No reconciler registered for interrupted external_write step "
                    f"'{target.step_id}' (operation_id={target.operation_id})"
                )
                now = time.time_ns()
                pending_blk: list[tuple[str, dict[str, Any]]] = []
                with self._immediate_tx() as conn:
                    self._close_open_attempts_on_conn(
                        conn, task_id, target.step_id, "BLOCKED", now_ns=now, error=err
                    )
                    conn.execute(
                        """
                        UPDATE steps
                        SET status = 'BLOCKED', reconcile_outcome = 'AMBIGUOUS',
                            last_error = ?, claim_owner = '', lease_expires_ns = 0, updated_ns = ?
                        WHERE task_id = ? AND step_id = ?
                        """,
                        (err, now, task_id, target.step_id),
                    )
                    conn.execute(
                        "UPDATE tasks SET status = 'BLOCKED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                        (err, now, task_id),
                    )
                    pending_blk = self._emit_events_in_tx(
                        conn,
                        task_id,
                        [
                            (
                                "step.blocked",
                                {
                                    "task_id": task_id,
                                    "step_id": target.step_id,
                                    "operation_id": target.operation_id,
                                    "reconcile_outcome": "AMBIGUOUS",
                                    "reason": err,
                                },
                            ),
                            (
                                "task.blocked",
                                {"task_id": task_id, "step_id": target.step_id, "reason": err},
                            ),
                        ],
                        ts_ns=now,
                    )
                self._flush_pending_events(task_id, pending_blk)
                return ("BLOCKED", True, False, target.step_index)

            try:
                outcome: ReconcileOutcome = reconciler(step_spec, ctx)
            except Exception as exc:
                outcome = "AMBIGUOUS"
                rec_err = f"Reconciler raised exception: {exc}"
            else:
                rec_err = ""

            reconciled_ev = (
                "step.reconciled",
                {
                    "task_id": task_id,
                    "step_id": target.step_id,
                    "operation_id": target.operation_id,
                    "outcome": outcome,
                    "error": rec_err,
                },
            )

            if outcome == "ALREADY_DONE":
                now = time.time_ns()
                reconciled_result = dict(target.result)
                reconciled_result.setdefault("reconciled", True)
                reconciled_result.setdefault("reconcile_outcome", "ALREADY_DONE")
                res_json = json.dumps(reconciled_result, ensure_ascii=False, separators=(",", ":"))
                pending_done: list[tuple[str, dict[str, Any]]] = []
                with self._immediate_tx() as conn:
                    self._close_open_attempts_on_conn(
                        conn,
                        task_id,
                        target.step_id,
                        "SUCCEEDED",
                        now_ns=now,
                        result_json=res_json,
                    )
                    conn.execute(
                        """
                        UPDATE steps
                        SET status = 'SUCCEEDED', reconcile_outcome = 'ALREADY_DONE',
                            result_json = ?, last_error = '', claim_owner = '',
                            lease_expires_ns = 0, updated_ns = ?
                        WHERE task_id = ? AND step_id = ?
                        """,
                        (res_json, now, task_id, target.step_id),
                    )
                    all_done = self._all_steps_succeeded_on_conn(conn, task_id)
                    next_task_status: TaskStatus = "SUCCEEDED" if all_done else "RUNNING"
                    conn.execute(
                        "UPDATE tasks SET status = ?, last_error = '', updated_ns = ? WHERE task_id = ?",
                        (next_task_status, now, task_id),
                    )
                    evs: list[tuple[str, dict[str, Any]]] = [
                        reconciled_ev,
                        (
                            "step.succeeded",
                            {
                                "task_id": task_id,
                                "step_id": target.step_id,
                                "operation_id": target.operation_id,
                                "reconciled": True,
                            },
                        ),
                    ]
                    if all_done:
                        evs.append(("task.succeeded", {"task_id": task_id}))
                    pending_done = self._emit_events_in_tx(conn, task_id, evs, ts_ns=now)
                self._flush_pending_events(task_id, pending_done)
                if cached_step_results is not None:
                    cached_step_results[target.step_id] = reconciled_result
                return (next_task_status, True, False, target.step_index + 1)

            if outcome == "AMBIGUOUS":
                err = rec_err or (
                    f"Ambiguous reconciliation for step '{target.step_id}' "
                    f"(operation_id={target.operation_id})"
                )
                now = time.time_ns()
                pending_amb: list[tuple[str, dict[str, Any]]] = []
                with self._immediate_tx() as conn:
                    self._close_open_attempts_on_conn(
                        conn, task_id, target.step_id, "BLOCKED", now_ns=now, error=err
                    )
                    conn.execute(
                        """
                        UPDATE steps
                        SET status = 'BLOCKED', reconcile_outcome = 'AMBIGUOUS',
                            last_error = ?, claim_owner = '', lease_expires_ns = 0, updated_ns = ?
                        WHERE task_id = ? AND step_id = ?
                        """,
                        (err, now, task_id, target.step_id),
                    )
                    conn.execute(
                        "UPDATE tasks SET status = 'BLOCKED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                        (err, now, task_id),
                    )
                    pending_amb = self._emit_events_in_tx(
                        conn,
                        task_id,
                        [
                            reconciled_ev,
                            (
                                "step.blocked",
                                {
                                    "task_id": task_id,
                                    "step_id": target.step_id,
                                    "operation_id": target.operation_id,
                                    "side_effect": target.side_effect,
                                    "attempts": target.attempts,
                                    "reconcile_outcome": "AMBIGUOUS",
                                    "reason": err,
                                },
                            ),
                            (
                                "task.blocked",
                                {"task_id": task_id, "step_id": target.step_id, "reason": err},
                            ),
                        ],
                        ts_ns=now,
                    )
                self._flush_pending_events(task_id, pending_amb)
                return ("BLOCKED", True, False, target.step_index)

            # outcome == "NOT_EXECUTED" -> close interrupted attempt, hold claim for execution handoff
            now = time.time_ns()
            pending_ne: list[tuple[str, dict[str, Any]]] = []
            with self._immediate_tx() as conn:
                self._close_open_attempts_on_conn(
                    conn,
                    task_id,
                    target.step_id,
                    "FAILED",
                    now_ns=now,
                    error="interrupted_before_execution",
                )
                conn.execute(
                    """
                    UPDATE steps
                    SET reconcile_outcome = 'NOT_EXECUTED', updated_ns = ?
                    WHERE task_id = ? AND step_id = ? AND claim_owner = ?
                    """,
                    (now, task_id, target.step_id, self._worker_id),
                )
                pending_ne = self._emit_events_in_tx(conn, task_id, [reconciled_ev], ts_ns=now)
            self._flush_pending_events(task_id, pending_ne)
            claimed_for_recovery = True

        # Check attempt budget
        if target.attempts >= target.max_attempts:
            err = f"Step '{target.step_id}' exhausted max_attempts ({target.max_attempts})"
            now = time.time_ns()
            pending_fail: list[tuple[str, dict[str, Any]]] = []
            with self._immediate_tx() as conn:
                conn.execute(
                    """
                    UPDATE steps
                    SET status = 'FAILED', last_error = ?, claim_owner = '',
                        lease_expires_ns = 0, updated_ns = ?
                    WHERE task_id = ? AND step_id = ?
                    """,
                    (err, now, task_id, target.step_id),
                )
                conn.execute(
                    "UPDATE tasks SET status = 'FAILED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                    (err, now, task_id),
                )
                pending_fail = self._emit_events_in_tx(
                    conn,
                    task_id,
                    [
                        ("step.failed", {"task_id": task_id, "step_id": target.step_id, "error": err}),
                        ("task.failed", {"task_id": task_id, "step_id": target.step_id, "error": err}),
                    ],
                    ts_ns=now,
                )
            self._flush_pending_events(task_id, pending_fail)
            return ("FAILED", True, False, target.step_index)

        handler = self._handlers.get(target.action)
        if handler is None:
            err = f"No handler registered for action '{target.action}'"
            now = time.time_ns()
            pending_noh: list[tuple[str, dict[str, Any]]] = []
            with self._immediate_tx() as conn:
                conn.execute(
                    """
                    UPDATE steps
                    SET status = 'FAILED', last_error = ?, claim_owner = '',
                        lease_expires_ns = 0, updated_ns = ?
                    WHERE task_id = ? AND step_id = ?
                    """,
                    (err, now, task_id, target.step_id),
                )
                conn.execute(
                    "UPDATE tasks SET status = 'FAILED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                    (err, now, task_id),
                )
                pending_noh = self._emit_events_in_tx(
                    conn,
                    task_id,
                    [
                        ("step.failed", {"task_id": task_id, "step_id": target.step_id, "error": err}),
                        ("task.failed", {"task_id": task_id, "step_id": target.step_id, "error": err}),
                    ],
                    ts_ns=now,
                )
            self._flush_pending_events(task_id, pending_noh)
            return ("FAILED", True, False, target.step_index)

        # Atomic SQLite CAS step claiming BEFORE invoking handler
        start_ns = time.time_ns()
        lease_exp_ns = start_ns + int(self.step_lease_ttl_s * 1_000_000_000)
        claimed = False
        attempt_no = target.attempts + 1
        attempt_row_id = 0
        pending_start: list[tuple[str, dict[str, Any]]] = []
        observed_task_status: TaskStatus = task_status
        observed_claimed_other = False

        with self._immediate_tx() as conn:
            if claimed_for_recovery:
                cur = conn.execute(
                    """
                    UPDATE steps
                    SET status = 'RUNNING', attempts = attempts + 1,
                        lease_expires_ns = ?, updated_ns = ?
                    WHERE task_id = ? AND step_id = ?
                      AND status = 'RECOVERING' AND claim_owner = ?
                      AND attempts < max_attempts
                    """,
                    (lease_exp_ns, start_ns, task_id, target.step_id, self._worker_id),
                )
            elif target.status in ("PENDING", "RETRYING"):
                cur = conn.execute(
                    """
                    UPDATE steps
                    SET status = 'RUNNING', attempts = attempts + 1,
                        claim_owner = ?, lease_expires_ns = ?, updated_ns = ?
                    WHERE task_id = ? AND step_id = ?
                      AND status IN ('PENDING', 'RETRYING')
                      AND attempts < max_attempts
                    """,
                    (self._worker_id, lease_exp_ns, start_ns, task_id, target.step_id),
                )
            else:
                # Non-reconcile crashed step (e.g. read_only/local_write with expired/empty lease)
                cur = conn.execute(
                    """
                    UPDATE steps
                    SET status = 'RUNNING', attempts = attempts + 1,
                        claim_owner = ?, lease_expires_ns = ?, updated_ns = ?
                    WHERE task_id = ? AND step_id = ?
                      AND status IN ('RUNNING', 'VERIFYING', 'RECOVERING')
                      AND (claim_owner = '' OR claim_owner = ? OR lease_expires_ns < ?)
                      AND attempts < max_attempts
                    """,
                    (
                        self._worker_id,
                        lease_exp_ns,
                        start_ns,
                        task_id,
                        target.step_id,
                        self._worker_id,
                        start_ns,
                    ),
                )

            if cur.rowcount == 1:
                claimed = True
                att_row = conn.execute(
                    "SELECT attempts FROM steps WHERE task_id = ? AND step_id = ?",
                    (task_id, target.step_id),
                ).fetchone()
                if att_row is not None:
                    attempt_no = int(att_row[0])
                att_cur = conn.execute(
                    """
                    INSERT INTO attempts (task_id, step_id, attempt_no, status, started_ns, finished_ns, result_json, error)
                    VALUES (?, ?, ?, 'RUNNING', ?, NULL, '{}', '')
                    """,
                    (task_id, target.step_id, attempt_no, start_ns),
                )
                attempt_row_id = int(att_cur.lastrowid or 0)
                conn.execute(
                    "UPDATE tasks SET status = 'RUNNING', updated_ns = ? WHERE task_id = ?",
                    (start_ns, task_id),
                )
                pending_start = self._emit_events_in_tx(
                    conn,
                    task_id,
                    [
                        (
                            "step.started",
                            {
                                "task_id": task_id,
                                "step_id": target.step_id,
                                "action": target.action,
                                "operation_id": target.operation_id,
                                "attempt_no": attempt_no,
                            },
                        )
                    ],
                    ts_ns=start_ns,
                )
            else:
                st_row = conn.execute(
                    "SELECT status, claim_owner, lease_expires_ns FROM steps WHERE task_id = ? AND step_id = ?",
                    (task_id, target.step_id),
                ).fetchone()
                t_row = conn.execute(
                    "SELECT status FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if t_row is not None:
                    observed_task_status = cast(TaskStatus, str(t_row[0]))
                if st_row is not None:
                    cur_step_st = str(st_row[0])
                    cur_owner = str(st_row[1] or "")
                    cur_exp = int(st_row[2] or 0)
                    observed_claimed_other = (
                        cur_step_st in _CRASH_RECOVERY_STATUSES
                        and cur_owner != ""
                        and cur_owner != self._worker_id
                        and cur_exp >= start_ns
                    )

        if not claimed:
            return (observed_task_status, False, observed_claimed_other, target.step_index)

        self._flush_pending_events(task_id, pending_start)

        # Background claim heartbeat keeps lease alive while handler/verifier runs (N-02)
        stop_hb = threading.Event()
        hb_interval = max(0.05, min(self.step_lease_ttl_s / 3.0, 5.0))
        ttl_ns = int(self.step_lease_ttl_s * 1_000_000_000)

        def _heartbeat_loop() -> None:
            while not stop_hb.wait(hb_interval):
                now_hb = time.time_ns()
                new_exp = now_hb + ttl_ns
                try:
                    with self._immediate_tx() as hb_conn:
                        hb_cur = hb_conn.execute(
                            """
                            UPDATE steps
                            SET lease_expires_ns = ?, updated_ns = ?
                            WHERE task_id = ? AND step_id = ?
                              AND status IN ('RUNNING', 'VERIFYING')
                              AND claim_owner = ?
                            """,
                            (new_exp, now_hb, task_id, target.step_id, self._worker_id),
                        )
                        if hb_cur.rowcount == 0:
                            break
                except (sqlite3.Error, RuntimeError):
                    break

        hb_thread = threading.Thread(
            target=_heartbeat_loop,
            name=f"pw-step-hb-{target.step_id[:16]}",
            daemon=True,
        )
        hb_thread.start()

        try:
            # Execute handler
            try:
                raw_result = handler(step_spec, ctx)
                result: dict[str, Any] = (
                    dict(raw_result) if isinstance(raw_result, dict) else {"value": raw_result}
                )
            except Exception as exc:
                err = str(exc) or exc.__class__.__name__
                fail_status = self._record_step_failure(
                    task_id=task_id,
                    step=target,
                    attempt_row_id=attempt_row_id,
                    attempt_no=attempt_no,
                    error=err,
                    result_json="{}",
                    verify_failed=False,
                )
                return (fail_status, True, False, target.step_index)

            res_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            verifier = self._verifiers.get(target.action)
            if verifier is not None:
                verify_ns = time.time_ns()
                pending_ver: list[tuple[str, dict[str, Any]]] = []
                claim_lost_ver = False
                cur_task_st_ver: TaskStatus = task_status
                with self._immediate_tx() as conn:
                    ver_cur = conn.execute(
                        """
                        UPDATE steps
                        SET status = 'VERIFYING', result_json = ?, updated_ns = ?
                        WHERE task_id = ? AND step_id = ? AND claim_owner = ?
                        """,
                        (res_json, verify_ns, task_id, target.step_id, self._worker_id),
                    )
                    if ver_cur.rowcount == 0:
                        claim_lost_ver = True
                        t_row = conn.execute(
                            "SELECT status FROM tasks WHERE task_id = ?",
                            (task_id,),
                        ).fetchone()
                        if t_row is not None:
                            cur_task_st_ver = cast(TaskStatus, str(t_row[0]))
                        pending_ver = self._emit_events_in_tx(
                            conn,
                            task_id,
                            [
                                (
                                    "step.claim_lost",
                                    {
                                        "task_id": task_id,
                                        "step_id": target.step_id,
                                        "phase": "verifying",
                                        "worker_id": self._worker_id,
                                    },
                                )
                            ],
                            ts_ns=verify_ns,
                        )
                    else:
                        conn.execute(
                            "UPDATE tasks SET status = 'VERIFYING', updated_ns = ? WHERE task_id = ?",
                            (verify_ns, task_id),
                        )
                        pending_ver = self._emit_events_in_tx(
                            conn,
                            task_id,
                            [
                                (
                                    "step.verifying",
                                    {"task_id": task_id, "step_id": target.step_id, "attempt_no": attempt_no},
                                )
                            ],
                            ts_ns=verify_ns,
                        )
                self._flush_pending_events(task_id, pending_ver)
                if claim_lost_ver:
                    return (cur_task_st_ver, False, True, target.step_index)

                verify_ctx = {**ctx, "result": result}
                try:
                    ok, reason = verifier(step_spec, verify_ctx)
                except Exception as exc:
                    ok, reason = False, f"Verifier exception: {exc}"
                if not ok:
                    fail_status = self._record_step_failure(
                        task_id=task_id,
                        step=target,
                        attempt_row_id=attempt_row_id,
                        attempt_no=attempt_no,
                        error=reason or "verification_failed",
                        result_json=res_json,
                        verify_failed=True,
                    )
                    return (fail_status, True, False, target.step_index)

            # Mark step SUCCEEDED (fenced by claim_owner)
            done_ns = time.time_ns()
            pending_ok: list[tuple[str, dict[str, Any]]] = []
            claim_lost_ok = False
            final_task_status: TaskStatus = task_status
            with self._immediate_tx() as conn:
                ok_cur = conn.execute(
                    """
                    UPDATE steps
                    SET status = 'SUCCEEDED', result_json = ?, last_error = '',
                        claim_owner = '', lease_expires_ns = 0, updated_ns = ?
                    WHERE task_id = ? AND step_id = ? AND claim_owner = ?
                    """,
                    (res_json, done_ns, task_id, target.step_id, self._worker_id),
                )
                if ok_cur.rowcount == 0:
                    claim_lost_ok = True
                    t_row = conn.execute(
                        "SELECT status FROM tasks WHERE task_id = ?",
                        (task_id,),
                    ).fetchone()
                    if t_row is not None:
                        final_task_status = cast(TaskStatus, str(t_row[0]))
                    pending_ok = self._emit_events_in_tx(
                        conn,
                        task_id,
                        [
                            (
                                "step.claim_lost",
                                {
                                    "task_id": task_id,
                                    "step_id": target.step_id,
                                    "phase": "succeeded",
                                    "worker_id": self._worker_id,
                                },
                            )
                        ],
                        ts_ns=done_ns,
                    )
                else:
                    conn.execute(
                        """
                        UPDATE attempts
                        SET status = 'SUCCEEDED', finished_ns = ?, result_json = ?, error = ''
                        WHERE attempt_id = ?
                        """,
                        (done_ns, res_json, attempt_row_id),
                    )
                    all_done = self._all_steps_succeeded_on_conn(conn, task_id)
                    final_task_status = "SUCCEEDED" if all_done else "RUNNING"
                    conn.execute(
                        "UPDATE tasks SET status = ?, last_error = '', updated_ns = ? WHERE task_id = ?",
                        (final_task_status, done_ns, task_id),
                    )
                    evs_ok: list[tuple[str, dict[str, Any]]] = []
                    if verifier is None:
                        evs_ok.append(
                            (
                                "step.verifying",
                                {"task_id": task_id, "step_id": target.step_id, "attempt_no": attempt_no},
                            )
                        )
                    evs_ok.append(
                        (
                            "step.succeeded",
                            {
                                "task_id": task_id,
                                "step_id": target.step_id,
                                "attempt_no": attempt_no,
                                "reconciled": False,
                            },
                        )
                    )
                    if all_done:
                        evs_ok.append(("task.succeeded", {"task_id": task_id}))
                    pending_ok = self._emit_events_in_tx(conn, task_id, evs_ok, ts_ns=done_ns)
            self._flush_pending_events(task_id, pending_ok)
            if claim_lost_ok:
                return (final_task_status, False, True, target.step_index)

            if cached_step_results is not None:
                cached_step_results[target.step_id] = result
            return (final_task_status, True, False, target.step_index + 1)
        finally:
            stop_hb.set()
            hb_thread.join(timeout=1.0)

    def run_step(self, task_id: str) -> TaskSnapshot:
        """Advance a task by one durable step tick with crash-safe reconciliation."""
        self._run_step_internal(task_id)
        return self.status(task_id)

    def _record_step_failure(
        self,
        *,
        task_id: str,
        step: StepCheckpoint,
        attempt_row_id: int,
        attempt_no: int,
        error: str,
        result_json: str,
        verify_failed: bool,
    ) -> TaskStatus:
        now = time.time_ns()
        can_retry = attempt_no < step.max_attempts
        next_status: TaskStatus = "RETRYING" if can_retry else "FAILED"
        pending: list[tuple[str, dict[str, Any]]] = []
        final_status: TaskStatus = next_status
        with self._immediate_tx() as conn:
            f_cur = conn.execute(
                """
                UPDATE steps
                SET status = ?, last_error = ?, claim_owner = '',
                    lease_expires_ns = 0, updated_ns = ?
                WHERE task_id = ? AND step_id = ? AND claim_owner = ?
                """,
                (next_status, error, now, task_id, step.step_id, self._worker_id),
            )
            if f_cur.rowcount == 0:
                t_row = conn.execute(
                    "SELECT status FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if t_row is not None:
                    final_status = cast(TaskStatus, str(t_row[0]))
                pending = self._emit_events_in_tx(
                    conn,
                    task_id,
                    [
                        (
                            "step.claim_lost",
                            {
                                "task_id": task_id,
                                "step_id": step.step_id,
                                "phase": "failed",
                                "worker_id": self._worker_id,
                            },
                        )
                    ],
                    ts_ns=now,
                )
            else:
                conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'FAILED', finished_ns = ?, result_json = ?, error = ?
                    WHERE attempt_id = ?
                    """,
                    (now, result_json, error, attempt_row_id),
                )
                conn.execute(
                    "UPDATE tasks SET status = ?, last_error = ?, updated_ns = ? WHERE task_id = ?",
                    (next_status, error, now, task_id),
                )
                if can_retry:
                    evs = [
                        (
                            "step.retrying",
                            {
                                "task_id": task_id,
                                "step_id": step.step_id,
                                "attempt_no": attempt_no,
                                "max_attempts": step.max_attempts,
                                "error": error,
                                "verify_failed": verify_failed,
                            },
                        )
                    ]
                else:
                    evs = [
                        (
                            "step.failed",
                            {
                                "task_id": task_id,
                                "step_id": step.step_id,
                                "attempt_no": attempt_no,
                                "error": error,
                                "verify_failed": verify_failed,
                            },
                        ),
                        (
                            "task.failed",
                            {"task_id": task_id, "step_id": step.step_id, "error": error},
                        ),
                    ]
                pending = self._emit_events_in_tx(conn, task_id, evs, ts_ns=now)
        self._flush_pending_events(task_id, pending)
        return final_status

    def run_until_done(self, task_id: str, *, max_ticks: int = 100) -> TaskSnapshot:
        """Drive ``run_step`` until the task reaches a terminal state or ``max_ticks``."""
        with self._lock:
            trow = self._conn.execute(
                "SELECT mission_id, goal, status, metadata_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if trow is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            cur_status = cast(TaskStatus, str(trow[2]))
            if cur_status in _TERMINAL_STATUSES:
                return self.status(task_id)
            cached_meta: dict[str, Any] = {
                "mission_id": str(trow[0]),
                "goal": str(trow[1]),
                "metadata": {} if str(trow[3]) == "{}" else _loads_dict(str(trow[3])),
            }
            done_rows = self._conn.execute(
                """
                SELECT step_id, result_json FROM steps
                WHERE task_id = ? AND status = 'SUCCEEDED'
                ORDER BY step_index ASC
                """,
                (task_id,),
            ).fetchall()

        cached_step_results: dict[str, dict[str, Any]] = {
            str(sid): ({} if str(rjson) == "{}" else _loads_dict(str(rjson)))
            for sid, rjson in done_rows
        }

        limit = max(1, int(max_ticks))
        ticks = 0
        min_step_index = 0
        wait_deadline = time.monotonic() + self.step_lease_ttl_s + 5.0
        while cur_status not in _TERMINAL_STATUSES and ticks < limit:
            cur_status, progressed, claimed_by_other, next_idx = self._run_step_internal(
                task_id,
                cached_meta=cached_meta,
                cached_step_results=cached_step_results,
                min_step_index=min_step_index,
            )
            if next_idx > min_step_index:
                wait_deadline = time.monotonic() + self.step_lease_ttl_s + 5.0
            min_step_index = next_idx
            if cur_status in _TERMINAL_STATUSES:
                break
            if claimed_by_other and not progressed:
                if time.monotonic() >= wait_deadline:
                    break
                time.sleep(0.01)
                continue
            wait_deadline = time.monotonic() + self.step_lease_ttl_s + 5.0
            ticks += 1
        return self.status(task_id)

    def resume(self, task_id: str, *, max_ticks: int = 100) -> TaskSnapshot:
        """Reload persisted state from SQLite and resume execution cleanly."""
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        cur_status = cast(TaskStatus, str(row[0]))
        if cur_status not in _TERMINAL_STATUSES:
            self._emit(
                task_id,
                "task.resumed",
                {"task_id": task_id, "resumed_from_status": cur_status},
            )
        return self.run_until_done(task_id, max_ticks=max_ticks)

    def cancel(self, task_id: str, reason: str = "CANCELLED") -> TaskSnapshot:
        """Cancel a non-terminal task and any non-succeeded steps."""
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        if str(row[0]) in _TERMINAL_STATUSES:
            return self.status(task_id)
        now = time.time_ns()
        pending: list[tuple[str, dict[str, Any]]] = []
        with self._immediate_tx() as conn:
            conn.execute(
                """
                UPDATE steps
                SET status = 'CANCELLED', last_error = ?, claim_owner = '',
                    lease_expires_ns = 0, updated_ns = ?
                WHERE task_id = ? AND status != 'SUCCEEDED'
                """,
                (reason, now, task_id),
            )
            conn.execute(
                "UPDATE tasks SET status = 'CANCELLED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                (reason, now, task_id),
            )
            pending = self._emit_events_in_tx(
                conn,
                task_id,
                [("task.cancelled", {"task_id": task_id, "reason": reason})],
                ts_ns=now,
            )
        self._flush_pending_events(task_id, pending)
        return self.status(task_id)

    def simulate_mid_step_crash(
        self,
        task_id: str,
        step_id: str,
        *,
        crash_status: Literal["RUNNING", "VERIFYING", "RECOVERING"] = "RUNNING",
    ) -> TaskSnapshot:
        """Force a step and task into an interrupted in-flight state for fault-injection tests."""
        with self._lock:
            srow = self._conn.execute(
                "SELECT attempts FROM steps WHERE task_id = ? AND step_id = ?",
                (task_id, step_id),
            ).fetchone()
        if srow is None:
            raise KeyError(f"Unknown step_id '{step_id}' in task '{task_id}'")
        now = time.time_ns()
        next_attempt = max(1, int(srow[0]))
        pending: list[tuple[str, dict[str, Any]]] = []
        with self._immediate_tx() as conn:
            open_row = conn.execute(
                "SELECT attempt_id FROM attempts WHERE task_id = ? AND step_id = ? AND finished_ns IS NULL",
                (task_id, step_id),
            ).fetchone()
            if open_row is None:
                conn.execute(
                    """
                    INSERT INTO attempts (
                        task_id, step_id, attempt_no, status, started_ns, finished_ns, result_json, error
                    )
                    VALUES (?, ?, ?, 'RUNNING', ?, NULL, '{}', '')
                    """,
                    (task_id, step_id, next_attempt, now),
                )
            conn.execute(
                """
                UPDATE steps
                SET status = ?, attempts = ?, claim_owner = '', lease_expires_ns = 0, updated_ns = ?
                WHERE task_id = ? AND step_id = ?
                """,
                (crash_status, next_attempt, now, task_id, step_id),
            )
            conn.execute(
                "UPDATE tasks SET status = ?, updated_ns = ? WHERE task_id = ?",
                (crash_status, now, task_id),
            )
            pending = self._emit_events_in_tx(
                conn,
                task_id,
                [
                    (
                        "step.crash_simulated",
                        {
                            "task_id": task_id,
                            "step_id": step_id,
                            "crash_status": crash_status,
                            "attempts": next_attempt,
                        },
                    )
                ],
                ts_ns=now,
            )
        self._flush_pending_events(task_id, pending)
        return self.status(task_id)

    def close(self) -> None:
        """Close the SQLite connection (and owned internal EventStore, if any)."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True
        if self._owns_event_store:
            self.event_store.close()

    def __enter__(self) -> TaskEngine:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


__all__ = [
    "ReconcileOutcome",
    "SideEffectKind",
    "StepCheckpoint",
    "StepHandler",
    "StepReconciler",
    "StepSpec",
    "StepVerifier",
    "TaskEngine",
    "TaskSnapshot",
    "TaskSpec",
    "TaskStatus",
]
