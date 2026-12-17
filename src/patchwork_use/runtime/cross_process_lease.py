"""Cross-process desktop control lease store backed by SQLite WAL.

Uses pure stdlib SQLite with ``PRAGMA journal_mode=WAL``, ``PRAGMA busy_timeout=5000``,
and atomic ``BEGIN IMMEDIATE`` transactions so multiple OS processes (e.g. MCP servers,
CLI workers, live loops) share a single epoch-fenced control lock with human takeover
and emergency-stop preemption.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid

PRIORITY_EMERGENCY_STOP: int = 1000
PRIORITY_HUMAN: int = 900
GLOBAL_ESTOP_KEY: str = "__global__"


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(slots=True)
class CrossProcessLease:
    """Result of an atomic :meth:`CrossProcessLeaseStore.acquire` request."""

    granted: bool
    lease_id: str
    owner: str
    pid: int
    priority: int
    epoch: int
    expires_at_ms: int
    resource_key: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "granted": self.granted,
            "lease_id": self.lease_id,
            "owner": self.owner,
            "pid": self.pid,
            "priority": self.priority,
            "epoch": self.epoch,
            "expires_at_ms": self.expires_at_ms,
            "resource_key": self.resource_key,
            "reason": self.reason,
        }


class _BatchAcquireDenied(Exception):
    """Internal rollback signal when any resource in ``acquire_many`` is denied."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class CrossProcessLeaseStore:
    """SQLite WAL cross-process lease store with atomic ``BEGIN IMMEDIATE`` arbitration."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._closed = False
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leases (
                    resource_key TEXT PRIMARY KEY,
                    lease_id TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    pid INTEGER NOT NULL,
                    priority INTEGER NOT NULL,
                    epoch INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    human_locked INTEGER NOT NULL,
                    emergency_stopped INTEGER NOT NULL,
                    lock_reason TEXT NOT NULL,
                    updated_ms INTEGER NOT NULL
                )
                """
            )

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

    def _acquire_in_tx(
        self,
        conn: sqlite3.Connection,
        owner: str,
        *,
        priority: int,
        ttl_ms: int,
        resource_key: str,
        eff_pid: int,
        now_ms: int,
    ) -> CrossProcessLease:
        if resource_key != GLOBAL_ESTOP_KEY:
            global_row = conn.execute(
                """
                SELECT epoch, human_locked, emergency_stopped
                FROM leases WHERE resource_key = ?
                """,
                (GLOBAL_ESTOP_KEY,),
            ).fetchone()
            if global_row is not None:
                g_epoch, g_human, g_estop = int(global_row[0]), int(global_row[1]), int(global_row[2])
                if g_estop and priority < PRIORITY_EMERGENCY_STOP:
                    return CrossProcessLease(
                        granted=False,
                        lease_id="",
                        owner=owner,
                        pid=eff_pid,
                        priority=priority,
                        epoch=g_epoch,
                        expires_at_ms=0,
                        resource_key=resource_key,
                        reason="EMERGENCY_STOPPED",
                    )
                if g_human and priority < PRIORITY_HUMAN:
                    return CrossProcessLease(
                        granted=False,
                        lease_id="",
                        owner=owner,
                        pid=eff_pid,
                        priority=priority,
                        epoch=g_epoch,
                        expires_at_ms=0,
                        resource_key=resource_key,
                        reason="HUMAN_LOCKED",
                    )

        row = conn.execute(
            """
            SELECT lease_id, owner, pid, priority, epoch, expires_at_ms,
                   human_locked, emergency_stopped, lock_reason
            FROM leases WHERE resource_key = ?
            """,
            (resource_key,),
        ).fetchone()

        if row is not None:
            (
                cur_lease_id,
                cur_owner,
                cur_pid,
                cur_prio,
                cur_epoch,
                cur_exp_ms,
                human_locked,
                emergency_stopped,
                _lock_reason,
            ) = row
            cur_epoch = int(cur_epoch)
            cur_prio = int(cur_prio)
            cur_pid = int(cur_pid)
            cur_exp_ms = int(cur_exp_ms)
            human_locked = int(human_locked)
            emergency_stopped = int(emergency_stopped)

            if emergency_stopped and priority < PRIORITY_EMERGENCY_STOP:
                return CrossProcessLease(
                    granted=False,
                    lease_id="",
                    owner=owner,
                    pid=eff_pid,
                    priority=priority,
                    epoch=cur_epoch,
                    expires_at_ms=0,
                    resource_key=resource_key,
                    reason="EMERGENCY_STOPPED",
                )

            if human_locked and priority < PRIORITY_HUMAN:
                return CrossProcessLease(
                    granted=False,
                    lease_id="",
                    owner=owner,
                    pid=eff_pid,
                    priority=priority,
                    epoch=cur_epoch,
                    expires_at_ms=0,
                    resource_key=resource_key,
                    reason="HUMAN_LOCKED",
                )

            is_active = bool(cur_lease_id) and cur_exp_ms > now_ms
            same_holder = (str(cur_owner) == owner) and (cur_pid == eff_pid)
            if is_active and not same_holder and priority <= cur_prio:
                return CrossProcessLease(
                    granted=False,
                    lease_id="",
                    owner=owner,
                    pid=eff_pid,
                    priority=priority,
                    epoch=cur_epoch,
                    expires_at_ms=cur_exp_ms,
                    resource_key=resource_key,
                    reason="HELD_BY_OTHER_PROCESS",
                )

            new_epoch = cur_epoch + 1
            new_lease_id = f"xlease_{new_epoch}_{uuid.uuid4().hex[:8]}"
            expires_at_ms = now_ms + ttl_ms
            conn.execute(
                """
                UPDATE leases
                SET lease_id = ?, owner = ?, pid = ?, priority = ?,
                    epoch = ?, expires_at_ms = ?, updated_ms = ?
                WHERE resource_key = ?
                """,
                (
                    new_lease_id,
                    owner,
                    eff_pid,
                    priority,
                    new_epoch,
                    expires_at_ms,
                    now_ms,
                    resource_key,
                ),
            )
        else:
            new_epoch = 1
            new_lease_id = f"xlease_{new_epoch}_{uuid.uuid4().hex[:8]}"
            expires_at_ms = now_ms + ttl_ms
            conn.execute(
                """
                INSERT INTO leases (
                    resource_key, lease_id, owner, pid, priority, epoch,
                    expires_at_ms, human_locked, emergency_stopped, lock_reason, updated_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, '', ?)
                """,
                (
                    resource_key,
                    new_lease_id,
                    owner,
                    eff_pid,
                    priority,
                    new_epoch,
                    expires_at_ms,
                    now_ms,
                ),
            )

        return CrossProcessLease(
            granted=True,
            lease_id=new_lease_id,
            owner=owner,
            pid=eff_pid,
            priority=priority,
            epoch=new_epoch,
            expires_at_ms=expires_at_ms,
            resource_key=resource_key,
            reason="",
        )

    def _release_in_tx(
        self,
        conn: sqlite3.Connection,
        lease_id: str,
        *,
        resource_key: str,
        now_ms: int,
    ) -> bool:
        row = conn.execute(
            "SELECT lease_id, epoch FROM leases WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()
        if row is None or str(row[0]) != lease_id:
            return False
        new_epoch = int(row[1]) + 1
        conn.execute(
            """
            UPDATE leases
            SET lease_id = '', owner = '', pid = 0, priority = 0,
                epoch = ?, expires_at_ms = 0, updated_ms = ?
            WHERE resource_key = ?
            """,
            (new_epoch, now_ms, resource_key),
        )
        return True

    def acquire(
        self,
        owner: str,
        *,
        priority: int = 600,
        ttl_s: float = 30.0,
        resource_key: str = "desktop_input",
        pid: int | None = None,
    ) -> CrossProcessLease:
        """Atomically acquire or renew a cross-process lease for ``resource_key``."""
        eff_pid = os.getpid() if pid is None else int(pid)
        eff_prio = int(priority)
        ttl_ms = int(max(0.0, float(ttl_s)) * 1000)

        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            return self._acquire_in_tx(
                conn,
                owner,
                priority=eff_prio,
                ttl_ms=ttl_ms,
                resource_key=resource_key,
                eff_pid=eff_pid,
                now_ms=now_ms,
            )

    def acquire_many(
        self,
        owner: str,
        resources: Sequence[str],
        *,
        priority: int = 600,
        ttl_s: float = 30.0,
        pid: int | None = None,
    ) -> tuple[bool, str, list[CrossProcessLease]]:
        """Atomically acquire sorted unique ``resources`` in ascending order, or roll back all."""
        unique_keys = sorted({str(r).strip() for r in resources if r and str(r).strip()})
        if not unique_keys:
            return True, "", []
        eff_pid = os.getpid() if pid is None else int(pid)
        eff_prio = int(priority)
        ttl_ms = int(max(0.0, float(ttl_s)) * 1000)

        acquired: list[CrossProcessLease] = []
        try:
            with self._immediate_tx() as conn:
                now_ms = _now_ms()
                for rk in unique_keys:
                    lease = self._acquire_in_tx(
                        conn,
                        owner,
                        priority=eff_prio,
                        ttl_ms=ttl_ms,
                        resource_key=rk,
                        eff_pid=eff_pid,
                        now_ms=now_ms,
                    )
                    if not lease.granted:
                        raise _BatchAcquireDenied(lease.reason or "HELD_BY_OTHER_PROCESS")
                    acquired.append(lease)
        except _BatchAcquireDenied as exc:
            return False, exc.reason, []
        return True, "", acquired

    def heartbeat(
        self,
        lease_id: str,
        *,
        ttl_s: float = 30.0,
        resource_key: str = "desktop_input",
    ) -> bool:
        """Extend the TTL of an active, non-revoked ``lease_id``."""
        ttl_ms = int(max(0.0, float(ttl_s)) * 1000)
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            if resource_key != GLOBAL_ESTOP_KEY:
                global_row = conn.execute(
                    "SELECT human_locked, emergency_stopped FROM leases WHERE resource_key = ?",
                    (GLOBAL_ESTOP_KEY,),
                ).fetchone()
                if global_row is not None and (int(global_row[0]) or int(global_row[1])):
                    return False
            row = conn.execute(
                """
                SELECT lease_id, expires_at_ms, human_locked, emergency_stopped
                FROM leases WHERE resource_key = ?
                """,
                (resource_key,),
            ).fetchone()
            if row is None:
                return False
            cur_lease_id, cur_exp_ms, human_locked, emergency_stopped = row
            if int(emergency_stopped) or int(human_locked):
                return False
            if not cur_lease_id or str(cur_lease_id) != lease_id:
                return False
            if int(cur_exp_ms) <= now_ms:
                return False
            conn.execute(
                """
                UPDATE leases
                SET expires_at_ms = ?, updated_ms = ?
                WHERE resource_key = ?
                """,
                (now_ms + ttl_ms, now_ms, resource_key),
            )
            return True

    def validate(
        self,
        lease_id: str | None = None,
        *,
        expected_epoch: int | None = None,
        resource_key: str = "desktop_input",
    ) -> tuple[bool, str]:
        """Validate ``lease_id``, ``expected_epoch``, and global lock flags."""
        with self._lock:
            now_ms = _now_ms()
            global_row = (
                self._conn.execute(
                    """
                    SELECT human_locked, emergency_stopped
                    FROM leases WHERE resource_key = ?
                    """,
                    (GLOBAL_ESTOP_KEY,),
                ).fetchone()
                if resource_key != GLOBAL_ESTOP_KEY
                else None
            )
            row = self._conn.execute(
                """
                SELECT lease_id, epoch, expires_at_ms, human_locked, emergency_stopped
                FROM leases WHERE resource_key = ?
                """,
                (resource_key,),
            ).fetchone()

        if global_row is not None:
            if int(global_row[1]):
                return False, "EMERGENCY_STOPPED"
            if int(global_row[0]):
                return False, "HUMAN_LOCKED"

        if row is None:
            if lease_id is not None:
                return False, "LEASE_REVOKED"
            if expected_epoch is not None and int(expected_epoch) != 0:
                return False, "STALE_LEASE_EPOCH"
            return True, ""

        cur_lease_id, cur_epoch, cur_exp_ms, human_locked, emergency_stopped = row
        cur_epoch = int(cur_epoch)
        cur_exp_ms = int(cur_exp_ms)

        if int(emergency_stopped):
            return False, "EMERGENCY_STOPPED"
        if int(human_locked):
            return False, "HUMAN_LOCKED"

        if lease_id is not None:
            if not cur_lease_id or str(cur_lease_id) != lease_id:
                return False, "LEASE_REVOKED"
            if cur_exp_ms <= now_ms:
                return False, "LEASE_EXPIRED"
            if expected_epoch is not None and int(expected_epoch) != cur_epoch:
                return False, "STALE_LEASE_EPOCH"
            return True, ""

        if expected_epoch is not None and int(expected_epoch) != cur_epoch:
            return False, "STALE_LEASE_EPOCH"
        return True, ""

    def release(
        self,
        lease_id: str,
        *,
        resource_key: str = "desktop_input",
    ) -> bool:
        """Release ``lease_id`` if it is currently the active holder."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            return self._release_in_tx(
                conn,
                lease_id,
                resource_key=resource_key,
                now_ms=now_ms,
            )

    def release_many(self, leases: Sequence[CrossProcessLease]) -> int:
        """Atomically release all active leases in ``leases``; returns count released."""
        if not leases:
            return 0
        released = 0
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            for lease in leases:
                if not lease.lease_id:
                    continue
                if self._release_in_tx(
                    conn,
                    lease.lease_id,
                    resource_key=lease.resource_key,
                    now_ms=now_ms,
                ):
                    released += 1
        return released

    def _set_lock_flag_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        resource_key: str,
        is_emergency: bool,
        owner: str,
        priority: int,
        reason: str,
        now_ms: int,
    ) -> int:
        row = conn.execute(
            "SELECT epoch FROM leases WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()
        if row is not None:
            new_epoch = int(row[0]) + 1
            update_sql = (
                """
                UPDATE leases
                SET lease_id = '', owner = ?, pid = ?, priority = ?,
                    epoch = ?, expires_at_ms = 0, emergency_stopped = 1,
                    lock_reason = ?, updated_ms = ?
                WHERE resource_key = ?
                """
                if is_emergency
                else """
                UPDATE leases
                SET lease_id = '', owner = ?, pid = ?, priority = ?,
                    epoch = ?, expires_at_ms = 0, human_locked = 1,
                    lock_reason = ?, updated_ms = ?
                WHERE resource_key = ?
                """
            )
            conn.execute(
                update_sql,
                (
                    owner,
                    os.getpid(),
                    priority,
                    new_epoch,
                    str(reason),
                    now_ms,
                    resource_key,
                ),
            )
        else:
            new_epoch = 1
            human_val = 0 if is_emergency else 1
            estop_val = 1 if is_emergency else 0
            conn.execute(
                """
                INSERT INTO leases (
                    resource_key, lease_id, owner, pid, priority, epoch,
                    expires_at_ms, human_locked, emergency_stopped, lock_reason, updated_ms
                )
                VALUES (?, '', ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    resource_key,
                    owner,
                    os.getpid(),
                    priority,
                    new_epoch,
                    human_val,
                    estop_val,
                    str(reason),
                    now_ms,
                ),
            )
        return new_epoch

    def _clear_lock_flag_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        resource_key: str,
        is_emergency: bool,
        now_ms: int,
    ) -> int:
        row = conn.execute(
            "SELECT epoch FROM leases WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()
        if row is not None:
            new_epoch = int(row[0]) + 1
            clear_sql = (
                """
                UPDATE leases
                SET owner = '', pid = 0, priority = 0, epoch = ?,
                    emergency_stopped = 0, lock_reason = '', updated_ms = ?
                WHERE resource_key = ?
                """
                if is_emergency
                else """
                UPDATE leases
                SET owner = '', pid = 0, priority = 0, epoch = ?,
                    human_locked = 0, lock_reason = '', updated_ms = ?
                WHERE resource_key = ?
                """
            )
            conn.execute(clear_sql, (new_epoch, now_ms, resource_key))
        else:
            new_epoch = 1
            conn.execute(
                """
                INSERT INTO leases (
                    resource_key, lease_id, owner, pid, priority, epoch,
                    expires_at_ms, human_locked, emergency_stopped, lock_reason, updated_ms
                )
                VALUES (?, '', '', 0, 0, ?, 0, 0, 0, '', ?)
                """,
                (resource_key, new_epoch, now_ms),
            )
        return new_epoch

    def force_human_takeover(
        self,
        reason: str = "",
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Lock ``resource_key`` and global sentinel to human control, bumping epoch."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            new_epoch = self._set_lock_flag_in_tx(
                conn,
                resource_key=resource_key,
                is_emergency=False,
                owner="human",
                priority=PRIORITY_HUMAN,
                reason=reason,
                now_ms=now_ms,
            )
            if resource_key != GLOBAL_ESTOP_KEY:
                self._set_lock_flag_in_tx(
                    conn,
                    resource_key=GLOBAL_ESTOP_KEY,
                    is_emergency=False,
                    owner="human",
                    priority=PRIORITY_HUMAN,
                    reason=reason,
                    now_ms=now_ms,
                )
            return new_epoch

    def release_human_takeover(
        self,
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Clear ``human_locked`` on ``resource_key`` and global sentinel, bumping epoch."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            new_epoch = self._clear_lock_flag_in_tx(
                conn,
                resource_key=resource_key,
                is_emergency=False,
                now_ms=now_ms,
            )
            if resource_key != GLOBAL_ESTOP_KEY:
                self._clear_lock_flag_in_tx(
                    conn,
                    resource_key=GLOBAL_ESTOP_KEY,
                    is_emergency=False,
                    now_ms=now_ms,
                )
            return new_epoch

    def trigger_emergency_stop(
        self,
        reason: str = "",
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Engage cross-process emergency stop on ``resource_key`` and global sentinel."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            new_epoch = self._set_lock_flag_in_tx(
                conn,
                resource_key=resource_key,
                is_emergency=True,
                owner="emergency_stop",
                priority=PRIORITY_EMERGENCY_STOP,
                reason=reason,
                now_ms=now_ms,
            )
            if resource_key != GLOBAL_ESTOP_KEY:
                self._set_lock_flag_in_tx(
                    conn,
                    resource_key=GLOBAL_ESTOP_KEY,
                    is_emergency=True,
                    owner="emergency_stop",
                    priority=PRIORITY_EMERGENCY_STOP,
                    reason=reason,
                    now_ms=now_ms,
                )
            return new_epoch

    def reset_emergency_stop(
        self,
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Clear cross-process emergency stop on ``resource_key`` and global sentinel."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            new_epoch = self._clear_lock_flag_in_tx(
                conn,
                resource_key=resource_key,
                is_emergency=True,
                now_ms=now_ms,
            )
            if resource_key != GLOBAL_ESTOP_KEY:
                self._clear_lock_flag_in_tx(
                    conn,
                    resource_key=GLOBAL_ESTOP_KEY,
                    is_emergency=True,
                    now_ms=now_ms,
                )
            return new_epoch

    def snapshot(self, *, resource_key: str = "desktop_input") -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the current lease state."""
        with self._lock:
            now_ms = _now_ms()
            row = self._conn.execute(
                """
                SELECT lease_id, owner, pid, priority, epoch, expires_at_ms,
                       human_locked, emergency_stopped, lock_reason, updated_ms
                FROM leases WHERE resource_key = ?
                """,
                (resource_key,),
            ).fetchone()
        if row is None:
            return {
                "resource_key": resource_key,
                "lease_id": "",
                "owner": "",
                "pid": 0,
                "priority": 0,
                "epoch": 0,
                "expires_at_ms": 0,
                "active": False,
                "human_locked": False,
                "emergency_stopped": False,
                "lock_reason": "",
                "updated_ms": 0,
            }
        (
            lease_id,
            owner,
            pid,
            priority,
            epoch,
            expires_at_ms,
            human_locked,
            emergency_stopped,
            lock_reason,
            updated_ms,
        ) = row
        exp_ms = int(expires_at_ms)
        return {
            "resource_key": resource_key,
            "lease_id": str(lease_id),
            "owner": str(owner),
            "pid": int(pid),
            "priority": int(priority),
            "epoch": int(epoch),
            "expires_at_ms": exp_ms,
            "active": bool(lease_id) and exp_ms > now_ms and not int(human_locked) and not int(emergency_stopped),
            "human_locked": bool(human_locked),
            "emergency_stopped": bool(emergency_stopped),
            "lock_reason": str(lock_reason),
            "updated_ms": int(updated_ms),
        }

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> CrossProcessLeaseStore:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


__all__ = [
    "CrossProcessLease",
    "CrossProcessLeaseStore",
    "GLOBAL_ESTOP_KEY",
]
