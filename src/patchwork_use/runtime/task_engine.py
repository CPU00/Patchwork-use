"""Durable Mission -> Task -> Step -> Attempt SQLite WAL execution engine.

State is persisted independently of any model WebSocket session. Interrupted
``external_write`` steps (or steps with ``reconcile_before_retry=True`` and a
registered reconciler) ALWAYS reconcile before retry to guarantee zero
duplicate external commits.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Literal, cast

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
    ) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._closed = False
        self._owns_event_store = event_store is None
        self.event_store: EventStore = (
            event_store if event_store is not None else EventStore(self.db_path)
        )
        self._handlers: dict[str, StepHandler] = {}
        self._reconcilers: dict[str, StepReconciler] = {}
        self._verifiers: dict[str, StepVerifier] = {}
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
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
                    PRIMARY KEY (task_id, step_id)
                )
                """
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
                "CREATE INDEX IF NOT EXISTS idx_attempts_task_step ON attempts(task_id, step_id, attempt_no)"
            )
            self._conn.commit()

    def _emit(self, task_id: str, kind: str, payload: dict[str, Any]) -> None:
        self.event_store.append(stream_id=f"task:{task_id}", kind=kind, payload=payload)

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
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO missions (mission_id, created_ns, updated_ns)
                VALUES (?, ?, ?)
                ON CONFLICT(mission_id) DO UPDATE SET updated_ns = excluded.updated_ns
                """,
                (spec.mission_id, now, now),
            )
            self._conn.execute(
                """
                INSERT INTO tasks (
                    task_id, mission_id, goal, status, metadata_json, last_error, created_ns, updated_ns
                )
                VALUES (?, ?, ?, ?, ?, '', ?, ?)
                """,
                (spec.task_id, spec.mission_id, spec.goal, initial_status, meta_json, now, now),
            )
            for idx, step in enumerate(spec.steps):
                self._conn.execute(
                    """
                    INSERT INTO steps (
                        task_id, step_id, step_index, action, operation_id, side_effect,
                        status, attempts, max_attempts, reconcile_before_retry,
                        params_json, preconditions_json, postconditions_json,
                        result_json, last_error, reconcile_outcome, updated_ns
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, ?, ?, '{}', '', '', ?)
                    """,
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
                    ),
                )
            self._conn.commit()

        self._emit(
            spec.task_id,
            "task.submitted",
            {
                "task_id": spec.task_id,
                "mission_id": spec.mission_id,
                "goal": spec.goal,
                "step_count": len(spec.steps),
            },
        )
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
        with self._lock:
            if result_json is not None:
                self._conn.execute(
                    """
                    UPDATE attempts
                    SET status = ?, finished_ns = ?, result_json = ?, error = ?
                    WHERE task_id = ? AND step_id = ? AND finished_ns IS NULL
                    """,
                    (final_status, now, result_json, error, task_id, step_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE attempts
                    SET status = ?, finished_ns = ?, error = ?
                    WHERE task_id = ? AND step_id = ? AND finished_ns IS NULL
                    """,
                    (final_status, now, error, task_id, step_id),
                )
            self._conn.commit()

    def _all_steps_succeeded(self, task_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM steps WHERE task_id = ? AND status != 'SUCCEEDED'",
                (task_id,),
            ).fetchone()
        return int(row[0]) == 0 if row is not None else True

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

    def run_step(self, task_id: str) -> TaskSnapshot:
        """Advance a task by one durable step tick with crash-safe reconciliation."""
        snap = self.status(task_id)
        if snap.status in _TERMINAL_STATUSES:
            return snap

        target: StepCheckpoint | None = None
        for step in snap.steps:
            if step.status != "SUCCEEDED":
                target = step
                break

        if target is None:
            now = time.time_ns()
            with self._lock:
                self._conn.execute(
                    "UPDATE tasks SET status = 'SUCCEEDED', updated_ns = ? WHERE task_id = ?",
                    (now, task_id),
                )
                self._conn.commit()
            self._emit(task_id, "task.succeeded", {"task_id": task_id})
            return self.status(task_id)

        ctx = self._build_context(snap)
        step_spec = target.to_spec()

        # Crash / Resume Reconciliation Gate
        needs_reconcile = target.status in _CRASH_RECOVERY_STATUSES and (
            target.side_effect == "external_write"
            or (target.reconcile_before_retry and target.action in self._reconcilers)
        )
        if needs_reconcile:
            now = time.time_ns()
            with self._lock:
                self._conn.execute(
                    "UPDATE steps SET status = 'RECOVERING', updated_ns = ? WHERE task_id = ? AND step_id = ?",
                    (now, task_id, target.step_id),
                )
                self._conn.execute(
                    "UPDATE tasks SET status = 'RECOVERING', updated_ns = ? WHERE task_id = ?",
                    (now, task_id),
                )
                self._conn.commit()
            self._emit(
                task_id,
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

            reconciler = self._reconcilers.get(target.action)
            if reconciler is None:
                # Fail-closed for interrupted external_write without a reconciler
                err = (
                    f"No reconciler registered for interrupted external_write step "
                    f"'{target.step_id}' (operation_id={target.operation_id})"
                )
                now = time.time_ns()
                self._close_open_attempts(task_id, target.step_id, "BLOCKED", error=err)
                with self._lock:
                    self._conn.execute(
                        """
                        UPDATE steps
                        SET status = 'BLOCKED', reconcile_outcome = 'AMBIGUOUS',
                            last_error = ?, updated_ns = ?
                        WHERE task_id = ? AND step_id = ?
                        """,
                        (err, now, task_id, target.step_id),
                    )
                    self._conn.execute(
                        "UPDATE tasks SET status = 'BLOCKED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                        (err, now, task_id),
                    )
                    self._conn.commit()
                self._emit(
                    task_id,
                    "step.blocked",
                    {
                        "task_id": task_id,
                        "step_id": target.step_id,
                        "operation_id": target.operation_id,
                        "reconcile_outcome": "AMBIGUOUS",
                        "reason": err,
                    },
                )
                self._emit(
                    task_id,
                    "task.blocked",
                    {"task_id": task_id, "step_id": target.step_id, "reason": err},
                )
                return self.status(task_id)

            try:
                outcome: ReconcileOutcome = reconciler(step_spec, ctx)
            except Exception as exc:
                outcome = "AMBIGUOUS"
                rec_err = f"Reconciler raised exception: {exc}"
            else:
                rec_err = ""

            self._emit(
                task_id,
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
                self._close_open_attempts(task_id, target.step_id, "SUCCEEDED", result_json=res_json)
                with self._lock:
                    self._conn.execute(
                        """
                        UPDATE steps
                        SET status = 'SUCCEEDED', reconcile_outcome = 'ALREADY_DONE',
                            result_json = ?, last_error = '', updated_ns = ?
                        WHERE task_id = ? AND step_id = ?
                        """,
                        (res_json, now, task_id, target.step_id),
                    )
                    self._conn.commit()
                self._emit(
                    task_id,
                    "step.succeeded",
                    {
                        "task_id": task_id,
                        "step_id": target.step_id,
                        "operation_id": target.operation_id,
                        "reconciled": True,
                    },
                )
                all_done = self._all_steps_succeeded(task_id)
                next_task_status: TaskStatus = "SUCCEEDED" if all_done else "RUNNING"
                with self._lock:
                    self._conn.execute(
                        "UPDATE tasks SET status = ?, last_error = '', updated_ns = ? WHERE task_id = ?",
                        (next_task_status, now, task_id),
                    )
                    self._conn.commit()
                if all_done:
                    self._emit(task_id, "task.succeeded", {"task_id": task_id})
                return self.status(task_id)

            if outcome == "AMBIGUOUS":
                err = rec_err or (
                    f"Ambiguous reconciliation for step '{target.step_id}' "
                    f"(operation_id={target.operation_id})"
                )
                now = time.time_ns()
                self._close_open_attempts(task_id, target.step_id, "BLOCKED", error=err)
                with self._lock:
                    self._conn.execute(
                        """
                        UPDATE steps
                        SET status = 'BLOCKED', reconcile_outcome = 'AMBIGUOUS',
                            last_error = ?, updated_ns = ?
                        WHERE task_id = ? AND step_id = ?
                        """,
                        (err, now, task_id, target.step_id),
                    )
                    self._conn.execute(
                        "UPDATE tasks SET status = 'BLOCKED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                        (err, now, task_id),
                    )
                    self._conn.commit()
                self._emit(
                    task_id,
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
                )
                self._emit(
                    task_id,
                    "task.blocked",
                    {"task_id": task_id, "step_id": target.step_id, "reason": err},
                )
                return self.status(task_id)

            # outcome == "NOT_EXECUTED" -> close interrupted attempt and proceed to execution
            self._close_open_attempts(
                task_id,
                target.step_id,
                "FAILED",
                error="interrupted_before_execution",
            )
            now = time.time_ns()
            with self._lock:
                self._conn.execute(
                    """
                    UPDATE steps
                    SET reconcile_outcome = 'NOT_EXECUTED', updated_ns = ?
                    WHERE task_id = ? AND step_id = ?
                    """,
                    (now, task_id, target.step_id),
                )
                self._conn.commit()

        # Check attempt budget
        if target.attempts >= target.max_attempts:
            err = f"Step '{target.step_id}' exhausted max_attempts ({target.max_attempts})"
            now = time.time_ns()
            with self._lock:
                self._conn.execute(
                    "UPDATE steps SET status = 'FAILED', last_error = ?, updated_ns = ? WHERE task_id = ? AND step_id = ?",
                    (err, now, task_id, target.step_id),
                )
                self._conn.execute(
                    "UPDATE tasks SET status = 'FAILED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                    (err, now, task_id),
                )
                self._conn.commit()
            self._emit(task_id, "step.failed", {"task_id": task_id, "step_id": target.step_id, "error": err})
            self._emit(task_id, "task.failed", {"task_id": task_id, "step_id": target.step_id, "error": err})
            return self.status(task_id)

        handler = self._handlers.get(target.action)
        if handler is None:
            err = f"No handler registered for action '{target.action}'"
            now = time.time_ns()
            with self._lock:
                self._conn.execute(
                    "UPDATE steps SET status = 'FAILED', last_error = ?, updated_ns = ? WHERE task_id = ? AND step_id = ?",
                    (err, now, task_id, target.step_id),
                )
                self._conn.execute(
                    "UPDATE tasks SET status = 'FAILED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                    (err, now, task_id),
                )
                self._conn.commit()
            self._emit(task_id, "step.failed", {"task_id": task_id, "step_id": target.step_id, "error": err})
            self._emit(task_id, "task.failed", {"task_id": task_id, "step_id": target.step_id, "error": err})
            return self.status(task_id)

        # Persist RUNNING + attempt record BEFORE calling handler
        attempt_no = target.attempts + 1
        start_ns = time.time_ns()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO attempts (task_id, step_id, attempt_no, status, started_ns, finished_ns, result_json, error)
                VALUES (?, ?, ?, 'RUNNING', ?, NULL, '{}', '')
                """,
                (task_id, target.step_id, attempt_no, start_ns),
            )
            attempt_row_id = int(cur.lastrowid or 0)
            self._conn.execute(
                """
                UPDATE steps
                SET status = 'RUNNING', attempts = ?, updated_ns = ?
                WHERE task_id = ? AND step_id = ?
                """,
                (attempt_no, start_ns, task_id, target.step_id),
            )
            self._conn.execute(
                "UPDATE tasks SET status = 'RUNNING', updated_ns = ? WHERE task_id = ?",
                (start_ns, task_id),
            )
            self._conn.commit()

        self._emit(
            task_id,
            "step.started",
            {
                "task_id": task_id,
                "step_id": target.step_id,
                "action": target.action,
                "operation_id": target.operation_id,
                "attempt_no": attempt_no,
            },
        )

        # Execute handler
        try:
            raw_result = handler(step_spec, ctx)
            result: dict[str, Any] = dict(raw_result) if isinstance(raw_result, dict) else {"value": raw_result}
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
            return self._record_step_failure(
                task_id=task_id,
                step=target,
                attempt_row_id=attempt_row_id,
                attempt_no=attempt_no,
                error=err,
                result_json="{}",
                verify_failed=False,
            )

        res_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        verify_ns = time.time_ns()
        with self._lock:
            self._conn.execute(
                """
                UPDATE steps
                SET status = 'VERIFYING', result_json = ?, updated_ns = ?
                WHERE task_id = ? AND step_id = ?
                """,
                (res_json, verify_ns, task_id, target.step_id),
            )
            self._conn.execute(
                "UPDATE tasks SET status = 'VERIFYING', updated_ns = ? WHERE task_id = ?",
                (verify_ns, task_id),
            )
            self._conn.commit()
        self._emit(
            task_id,
            "step.verifying",
            {"task_id": task_id, "step_id": target.step_id, "attempt_no": attempt_no},
        )

        # Optional postcondition verifier
        verifier = self._verifiers.get(target.action)
        if verifier is not None:
            verify_ctx = {**ctx, "result": result}
            try:
                ok, reason = verifier(step_spec, verify_ctx)
            except Exception as exc:
                ok, reason = False, f"Verifier exception: {exc}"
            if not ok:
                return self._record_step_failure(
                    task_id=task_id,
                    step=target,
                    attempt_row_id=attempt_row_id,
                    attempt_no=attempt_no,
                    error=reason or "verification_failed",
                    result_json=res_json,
                    verify_failed=True,
                )

        # Mark step SUCCEEDED
        done_ns = time.time_ns()
        with self._lock:
            self._conn.execute(
                """
                UPDATE attempts
                SET status = 'SUCCEEDED', finished_ns = ?, result_json = ?, error = ''
                WHERE attempt_id = ?
                """,
                (done_ns, res_json, attempt_row_id),
            )
            self._conn.execute(
                """
                UPDATE steps
                SET status = 'SUCCEEDED', result_json = ?, last_error = '', updated_ns = ?
                WHERE task_id = ? AND step_id = ?
                """,
                (res_json, done_ns, task_id, target.step_id),
            )
            self._conn.commit()
        self._emit(
            task_id,
            "step.succeeded",
            {
                "task_id": task_id,
                "step_id": target.step_id,
                "attempt_no": attempt_no,
                "reconciled": False,
            },
        )

        all_done = self._all_steps_succeeded(task_id)
        final_task_status: TaskStatus = "SUCCEEDED" if all_done else "RUNNING"
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status = ?, last_error = '', updated_ns = ? WHERE task_id = ?",
                (final_task_status, done_ns, task_id),
            )
            self._conn.commit()
        if all_done:
            self._emit(task_id, "task.succeeded", {"task_id": task_id})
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
    ) -> TaskSnapshot:
        now = time.time_ns()
        can_retry = attempt_no < step.max_attempts
        next_status: TaskStatus = "RETRYING" if can_retry else "FAILED"
        with self._lock:
            self._conn.execute(
                """
                UPDATE attempts
                SET status = 'FAILED', finished_ns = ?, result_json = ?, error = ?
                WHERE attempt_id = ?
                """,
                (now, result_json, error, attempt_row_id),
            )
            self._conn.execute(
                """
                UPDATE steps
                SET status = ?, last_error = ?, updated_ns = ?
                WHERE task_id = ? AND step_id = ?
                """,
                (next_status, error, now, task_id, step.step_id),
            )
            self._conn.execute(
                "UPDATE tasks SET status = ?, last_error = ?, updated_ns = ? WHERE task_id = ?",
                (next_status, error, now, task_id),
            )
            self._conn.commit()
        if can_retry:
            self._emit(
                task_id,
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
        else:
            self._emit(
                task_id,
                "step.failed",
                {
                    "task_id": task_id,
                    "step_id": step.step_id,
                    "attempt_no": attempt_no,
                    "error": error,
                    "verify_failed": verify_failed,
                },
            )
            self._emit(
                task_id,
                "task.failed",
                {"task_id": task_id, "step_id": step.step_id, "error": error},
            )
        return self.status(task_id)

    def run_until_done(self, task_id: str, *, max_ticks: int = 100) -> TaskSnapshot:
        """Drive ``run_step`` until the task reaches a terminal state or ``max_ticks``."""
        snap = self.status(task_id)
        ticks = 0
        while snap.status not in _TERMINAL_STATUSES and ticks < max(1, int(max_ticks)):
            snap = self.run_step(task_id)
            ticks += 1
        return snap

    def resume(self, task_id: str, *, max_ticks: int = 100) -> TaskSnapshot:
        """Reload persisted state from SQLite and resume execution cleanly."""
        snap = self.status(task_id)
        if snap.status not in _TERMINAL_STATUSES:
            self._emit(
                task_id,
                "task.resumed",
                {"task_id": task_id, "resumed_from_status": snap.status},
            )
        return self.run_until_done(task_id, max_ticks=max_ticks)

    def cancel(self, task_id: str, reason: str = "CANCELLED") -> TaskSnapshot:
        """Cancel a non-terminal task and any non-succeeded steps."""
        snap = self.status(task_id)
        if snap.status in _TERMINAL_STATUSES:
            return snap
        now = time.time_ns()
        with self._lock:
            self._conn.execute(
                """
                UPDATE steps
                SET status = 'CANCELLED', last_error = ?, updated_ns = ?
                WHERE task_id = ? AND status != 'SUCCEEDED'
                """,
                (reason, now, task_id),
            )
            self._conn.execute(
                "UPDATE tasks SET status = 'CANCELLED', last_error = ?, updated_ns = ? WHERE task_id = ?",
                (reason, now, task_id),
            )
            self._conn.commit()
        self._emit(task_id, "task.cancelled", {"task_id": task_id, "reason": reason})
        return self.status(task_id)

    def simulate_mid_step_crash(
        self,
        task_id: str,
        step_id: str,
        *,
        crash_status: Literal["RUNNING", "VERIFYING", "RECOVERING"] = "RUNNING",
    ) -> TaskSnapshot:
        """Force a step and task into an interrupted in-flight state for fault-injection tests."""
        snap = self.status(task_id)
        target = next((s for s in snap.steps if s.step_id == step_id), None)
        if target is None:
            raise KeyError(f"Unknown step_id '{step_id}' in task '{task_id}'")
        now = time.time_ns()
        next_attempt = max(1, target.attempts)
        with self._lock:
            open_row = self._conn.execute(
                "SELECT attempt_id FROM attempts WHERE task_id = ? AND step_id = ? AND finished_ns IS NULL",
                (task_id, step_id),
            ).fetchone()
            if open_row is None:
                self._conn.execute(
                    """
                    INSERT INTO attempts (
                        task_id, step_id, attempt_no, status, started_ns, finished_ns, result_json, error
                    )
                    VALUES (?, ?, ?, 'RUNNING', ?, NULL, '{}', '')
                    """,
                    (task_id, step_id, next_attempt, now),
                )
            self._conn.execute(
                """
                UPDATE steps
                SET status = ?, attempts = ?, updated_ns = ?
                WHERE task_id = ? AND step_id = ?
                """,
                (crash_status, next_attempt, now, task_id, step_id),
            )
            self._conn.execute(
                "UPDATE tasks SET status = ?, updated_ns = ? WHERE task_id = ?",
                (crash_status, now, task_id),
            )
            self._conn.commit()
        self._emit(
            task_id,
            "step.crash_simulated",
            {
                "task_id": task_id,
                "step_id": step_id,
                "crash_status": crash_status,
                "attempts": next_attempt,
            },
        )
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
