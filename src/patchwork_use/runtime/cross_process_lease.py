"""Cross-process desktop control lease store backed by SQLite WAL.

Uses pure stdlib SQLite with ``PRAGMA journal_mode=WAL``, ``PRAGMA busy_timeout=5000``,
and atomic ``BEGIN IMMEDIATE`` transactions so multiple OS processes (e.g. MCP servers,
CLI workers, live loops) share a single epoch-fenced control lock with human takeover
and emergency-stop preemption.
"""

from __future__ import annotations

from collections.abc import Iterator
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

                if emergency_stopped and eff_prio < PRIORITY_EMERGENCY_STOP:
                    return CrossProcessLease(
                        granted=False,
                        lease_id="",
                        owner=owner,
                        pid=eff_pid,
                        priority=eff_prio,
                        epoch=cur_epoch,
                        expires_at_ms=0,
                        resource_key=resource_key,
                        reason="EMERGENCY_STOPPED",
                    )

                if human_locked and eff_prio < PRIORITY_HUMAN:
                    return CrossProcessLease(
                        granted=False,
                        lease_id="",
                        owner=owner,
                        pid=eff_pid,
                        priority=eff_prio,
                        epoch=cur_epoch,
                        expires_at_ms=0,
                        resource_key=resource_key,
                        reason="HUMAN_LOCKED",
                    )

                is_active = bool(cur_lease_id) and cur_exp_ms > now_ms
                same_holder = (str(cur_owner) == owner) and (cur_pid == eff_pid)
                if is_active and not same_holder and eff_prio <= cur_prio:
                    return CrossProcessLease(
                        granted=False,
                        lease_id="",
                        owner=owner,
                        pid=eff_pid,
                        priority=eff_prio,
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
                        eff_prio,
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
                        eff_prio,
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
                priority=eff_prio,
                epoch=new_epoch,
                expires_at_ms=expires_at_ms,
                resource_key=resource_key,
                reason="",
            )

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
            row = self._conn.execute(
                """
                SELECT lease_id, epoch, expires_at_ms, human_locked, emergency_stopped
                FROM leases WHERE resource_key = ?
                """,
                (resource_key,),
            ).fetchone()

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

    def force_human_takeover(
        self,
        reason: str = "",
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Lock ``resource_key`` to human control, clearing any active lease and bumping epoch."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            row = conn.execute(
                "SELECT epoch FROM leases WHERE resource_key = ?",
                (resource_key,),
            ).fetchone()
            if row is not None:
                new_epoch = int(row[0]) + 1
                conn.execute(
                    """
                    UPDATE leases
                    SET lease_id = '', owner = 'human', pid = ?, priority = ?,
                        epoch = ?, expires_at_ms = 0, human_locked = 1,
                        lock_reason = ?, updated_ms = ?
                    WHERE resource_key = ?
                    """,
                    (
                        os.getpid(),
                        PRIORITY_HUMAN,
                        new_epoch,
                        str(reason),
                        now_ms,
                        resource_key,
                    ),
                )
            else:
                new_epoch = 1
                conn.execute(
                    """
                    INSERT INTO leases (
                        resource_key, lease_id, owner, pid, priority, epoch,
                        expires_at_ms, human_locked, emergency_stopped, lock_reason, updated_ms
                    )
                    VALUES (?, '', 'human', ?, ?, ?, 0, 1, 0, ?, ?)
                    """,
                    (
                        resource_key,
                        os.getpid(),
                        PRIORITY_HUMAN,
                        new_epoch,
                        str(reason),
                        now_ms,
                    ),
                )
            return new_epoch

    def release_human_takeover(
        self,
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Clear ``human_locked`` on ``resource_key`` and bump epoch."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            row = conn.execute(
                "SELECT epoch FROM leases WHERE resource_key = ?",
                (resource_key,),
            ).fetchone()
            if row is not None:
                new_epoch = int(row[0]) + 1
                conn.execute(
                    """
                    UPDATE leases
                    SET owner = '', pid = 0, priority = 0, epoch = ?,
                        human_locked = 0, lock_reason = '', updated_ms = ?
                    WHERE resource_key = ?
                    """,
                    (new_epoch, now_ms, resource_key),
                )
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

    def trigger_emergency_stop(
        self,
        reason: str = "",
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Engage cross-process emergency stop on ``resource_key`` and bump epoch."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            row = conn.execute(
                "SELECT epoch FROM leases WHERE resource_key = ?",
                (resource_key,),
            ).fetchone()
            if row is not None:
                new_epoch = int(row[0]) + 1
                conn.execute(
                    """
                    UPDATE leases
                    SET lease_id = '', owner = 'emergency_stop', pid = ?, priority = ?,
                        epoch = ?, expires_at_ms = 0, emergency_stopped = 1,
                        lock_reason = ?, updated_ms = ?
                    WHERE resource_key = ?
                    """,
                    (
                        os.getpid(),
                        PRIORITY_EMERGENCY_STOP,
                        new_epoch,
                        str(reason),
                        now_ms,
                        resource_key,
                    ),
                )
            else:
                new_epoch = 1
                conn.execute(
                    """
                    INSERT INTO leases (
                        resource_key, lease_id, owner, pid, priority, epoch,
                        expires_at_ms, human_locked, emergency_stopped, lock_reason, updated_ms
                    )
                    VALUES (?, '', 'emergency_stop', ?, ?, ?, 0, 0, 1, ?, ?)
                    """,
                    (
                        resource_key,
                        os.getpid(),
                        PRIORITY_EMERGENCY_STOP,
                        new_epoch,
                        str(reason),
                        now_ms,
                    ),
                )
            return new_epoch

    def reset_emergency_stop(
        self,
        *,
        resource_key: str = "desktop_input",
    ) -> int:
        """Clear cross-process emergency stop on ``resource_key`` and bump epoch."""
        with self._immediate_tx() as conn:
            now_ms = _now_ms()
            row = conn.execute(
                "SELECT epoch FROM leases WHERE resource_key = ?",
                (resource_key,),
            ).fetchone()
            if row is not None:
                new_epoch = int(row[0]) + 1
                conn.execute(
                    """
                    UPDATE leases
                    SET owner = '', pid = 0, priority = 0, epoch = ?,
                        emergency_stopped = 0, lock_reason = '', updated_ms = ?
                    WHERE resource_key = ?
                    """,
                    (new_epoch, now_ms, resource_key),
                )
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
]
