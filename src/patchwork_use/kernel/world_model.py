"""Thread-safe typed WorldModel with monotonic revisions, incremental deltas, and event-driven waits."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import threading
import time
from typing import Any

from .types import ArtifactRef, ObservationDelta, ObservationSnapshot, StateEntity


def _entity_key(scope: str, entity_id: str) -> str:
    return f"{scope}:{entity_id}"


def _clone_entity(entity: StateEntity) -> StateEntity:
    return StateEntity(
        scope=entity.scope,
        entity_id=entity.entity_id,
        kind=entity.kind,
        attributes=dict(entity.attributes),
        source=entity.source,
        confidence=float(entity.confidence),
        attr_sources=dict(entity.attr_sources),
        attr_confidences=dict(entity.attr_confidences),
        revision=int(entity.revision),
        updated_ns=int(entity.updated_ns),
    )


@dataclass(slots=True)
class _ChangeRecord:
    revision: int
    scope: str
    entity_key: str
    op: str  # "add" | "update" | "remove"
    snapshot: dict[str, Any] | None


class WorldModel:
    """Thread-safe semantic world state store supporting delta observation and Condition-based wait."""

    def __init__(self, *, max_history: int = 512) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._revision: int = 0
        self._entities: dict[tuple[str, str], StateEntity] = {}
        self._source_obs: dict[tuple[str, str], dict[str, StateEntity]] = {}
        self._history: deque[_ChangeRecord] = deque(maxlen=max(32, int(max_history)))
        self._min_history_rev: int = 0

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def _scope_matches(self, entity_scope: str, requested_scope: str | None) -> bool:
        if not requested_scope:
            return True
        if entity_scope == requested_scope:
            return True
        return entity_scope.startswith(f"{requested_scope}.")

    def _record_change(
        self,
        *,
        rev: int,
        scope: str,
        entity_id: str,
        op: str,
        entity: StateEntity | None,
    ) -> None:
        if len(self._history) == self._history.maxlen and self._history:
            oldest = self._history[0]
            self._min_history_rev = max(self._min_history_rev, oldest.revision)
        self._history.append(
            _ChangeRecord(
                revision=rev,
                scope=scope,
                entity_key=_entity_key(scope, entity_id),
                op=op,
                snapshot=entity.to_dict() if entity is not None else None,
            )
        )

    def upsert_entity(self, entity: StateEntity, *, primary: bool = True) -> int:
        """Insert or update ``entity``, increment revision, and wake any ``wait_until`` waiters."""
        now_ns = time.time_ns()
        key = (entity.scope, entity.entity_id)
        with self._cond:
            self._revision += 1
            rev = self._revision
            stored = _clone_entity(entity)
            stored.revision = rev
            stored.updated_ns = now_ns
            for attr_name in stored.attributes:
                stored.attr_sources.setdefault(attr_name, stored.source)
                stored.attr_confidences.setdefault(attr_name, float(stored.confidence))

            src_bucket = self._source_obs.setdefault(key, {})
            src_bucket[stored.source] = _clone_entity(stored)

            if primary or key not in self._entities:
                existed = key in self._entities
                self._entities[key] = stored
                self._record_change(
                    rev=rev,
                    scope=stored.scope,
                    entity_id=stored.entity_id,
                    op="update" if existed else "add",
                    entity=stored,
                )
            else:
                # Secondary source updated: still notify waiters and record update on primary view.
                current = self._entities[key]
                current.revision = rev
                current.updated_ns = now_ns
                self._record_change(
                    rev=rev,
                    scope=stored.scope,
                    entity_id=stored.entity_id,
                    op="update",
                    entity=current,
                )
            self._cond.notify_all()
            return rev

    def remove_entity(self, scope: str, entity_id: str) -> int | None:
        """Remove an entity by ``(scope, entity_id)``, returning the new revision if removed."""
        key = (scope, entity_id)
        with self._cond:
            removed = self._entities.pop(key, None)
            self._source_obs.pop(key, None)
            if removed is None:
                return None
            self._revision += 1
            rev = self._revision
            self._record_change(
                rev=rev,
                scope=scope,
                entity_id=entity_id,
                op="remove",
                entity=None,
            )
            self._cond.notify_all()
            return rev

    def replace_scope(
        self,
        scope: str,
        entities: Sequence[StateEntity],
        *,
        source: str | None = None,
        primary: bool = True,
    ) -> int:
        """Atomically replace all entities belonging to ``scope`` and wake waiters."""
        now_ns = time.time_ns()
        with self._cond:
            incoming_keys: set[tuple[str, str]] = set()
            changed = False

            for raw_ent in entities:
                ent = _clone_entity(raw_ent)
                if not ent.scope:
                    ent.scope = scope
                if source:
                    ent.source = source
                key = (ent.scope, ent.entity_id)
                incoming_keys.add(key)

                existing = self._entities.get(key)
                self._revision += 1
                rev = self._revision
                ent.revision = rev
                ent.updated_ns = now_ns
                for attr_name in ent.attributes:
                    ent.attr_sources.setdefault(attr_name, ent.source)
                    ent.attr_confidences.setdefault(attr_name, float(ent.confidence))

                src_bucket = self._source_obs.setdefault(key, {})
                src_bucket[ent.source] = _clone_entity(ent)

                if primary or existing is None:
                    op = "update" if existing is not None else "add"
                    self._entities[key] = ent
                    self._record_change(
                        rev=rev,
                        scope=ent.scope,
                        entity_id=ent.entity_id,
                        op=op,
                        entity=ent,
                    )
                else:
                    existing.revision = rev
                    existing.updated_ns = now_ns
                    self._record_change(
                        rev=rev,
                        scope=existing.scope,
                        entity_id=existing.entity_id,
                        op="update",
                        entity=existing,
                    )
                changed = True

            if primary:
                stale_keys = [
                    k for k in list(self._entities.keys()) if k[0] == scope and k not in incoming_keys
                ]
                for stale_key in stale_keys:
                    self._entities.pop(stale_key, None)
                    self._source_obs.pop(stale_key, None)
                    self._revision += 1
                    rev = self._revision
                    self._record_change(
                        rev=rev,
                        scope=stale_key[0],
                        entity_id=stale_key[1],
                        op="remove",
                        entity=None,
                    )
                    changed = True

            if changed:
                self._cond.notify_all()
            return self._revision

    def get_entity(self, scope: str, entity_id: str) -> StateEntity | None:
        with self._lock:
            ent = self._entities.get((scope, entity_id))
            return _clone_entity(ent) if ent is not None else None

    def get_entities(self, scope: str | None = None) -> dict[str, StateEntity]:
        with self._lock:
            out: dict[str, StateEntity] = {}
            for (ent_scope, ent_id), ent in self._entities.items():
                if self._scope_matches(ent_scope, scope):
                    out[_entity_key(ent_scope, ent_id)] = _clone_entity(ent)
            return out

    def get_source_observations(self, scope: str, entity_id: str) -> dict[str, StateEntity]:
        """Return all per-source observations recorded for ``(scope, entity_id)``."""
        with self._lock:
            bucket = self._source_obs.get((scope, entity_id), {})
            return {src: _clone_entity(ent) for src, ent in bucket.items()}

    def get_scope_source_observations(self, scope: str) -> list[StateEntity]:
        """Return all per-source observations across entities matching ``scope``."""
        with self._lock:
            out: list[StateEntity] = []
            for (ent_scope, _ent_id), bucket in self._source_obs.items():
                if self._scope_matches(ent_scope, scope):
                    for ent in bucket.values():
                        out.append(_clone_entity(ent))
            return out

    def query(self, path: str) -> tuple[bool, Any, StateEntity | None]:
        """Resolve a dotted query like ``scope.attr``, ``scope.entity.attr``, or ``attr``."""
        clean = path.strip()
        if not clean:
            return False, None, None
        with self._lock:
            # 1. Exact "<scope>:<entity_id>.<attr>"
            if ":" in clean:
                left, _, rest = clean.partition(":")
                parts = rest.split(".")
                if parts:
                    ent = self._entities.get((left, parts[0]))
                    if ent is not None:
                        ok, val = _dig_dict(ent.attributes, parts[1:])
                        if ok:
                            return True, val, _clone_entity(ent)

            # 2. Longest matching scope prefix: "<scope>.<rest>"
            best_matches: list[tuple[int, StateEntity, str]] = []
            for (ent_scope, ent_id), ent in self._entities.items():
                if clean == ent_scope:
                    best_matches.append((len(ent_scope), ent, ""))
                elif clean.startswith(f"{ent_scope}."):
                    rest = clean[len(ent_scope) + 1 :]
                    best_matches.append((len(ent_scope), ent, rest))
            best_matches.sort(key=lambda item: item[0], reverse=True)
            for _slen, ent, rest in best_matches:
                if not rest:
                    return True, dict(ent.attributes), _clone_entity(ent)
                parts = rest.split(".")
                if parts[0] == ent.entity_id:
                    if len(parts) == 1:
                        return True, dict(ent.attributes), _clone_entity(ent)
                    ok, val = _dig_dict(ent.attributes, parts[1:])
                    if ok:
                        return True, val, _clone_entity(ent)
                ok, val = _dig_dict(ent.attributes, parts)
                if ok:
                    return True, val, _clone_entity(ent)

            # 3. Direct attribute lookup across entities (e.g. "layer_count" or "layer.count")
            parts = clean.split(".")
            for ent in self._entities.values():
                if clean in ent.attributes:
                    return True, ent.attributes[clean], _clone_entity(ent)
                ok, val = _dig_dict(ent.attributes, parts)
                if ok:
                    return True, val, _clone_entity(ent)
            return False, None, None

    def observe(
        self,
        scope: str | None = None,
        *,
        detail: str = "semantic",
        since: int | None = None,
        artifacts: Sequence[ArtifactRef] | None = None,
    ) -> ObservationSnapshot | ObservationDelta:
        """Return either a full :class:`ObservationSnapshot` or an incremental :class:`ObservationDelta`."""
        art_list = list(artifacts or ())
        with self._lock:
            cur_rev = self._revision
            if since is None:
                return ObservationSnapshot(
                    revision=cur_rev,
                    scope=scope,
                    detail=detail,
                    entities=self.get_entities(scope=scope),
                    artifacts=art_list,
                )

            since_rev = int(since)
            if since_rev >= cur_rev:
                return ObservationDelta(
                    from_revision=since_rev,
                    to_revision=cur_rev,
                    scope=scope,
                    detail=detail,
                    artifacts=art_list,
                )

            if since_rev < self._min_history_rev:
                entities = self.get_entities(scope=scope)
                return ObservationDelta(
                    from_revision=since_rev,
                    to_revision=cur_rev,
                    scope=scope,
                    detail=detail,
                    added={k: v.to_dict() for k, v in entities.items()},
                    artifacts=art_list,
                    full_resync=True,
                )

            added: dict[str, dict[str, Any]] = {}
            updated: dict[str, dict[str, Any]] = {}
            removed_set: set[str] = set()

            for rec in self._history:
                if rec.revision <= since_rev:
                    continue
                if not self._scope_matches(rec.scope, scope):
                    continue
                ek = rec.entity_key
                if rec.op == "add":
                    removed_set.discard(ek)
                    if rec.snapshot is not None:
                        added[ek] = dict(rec.snapshot)
                elif rec.op == "update":
                    removed_set.discard(ek)
                    if rec.snapshot is not None:
                        if ek in added:
                            added[ek] = dict(rec.snapshot)
                        else:
                            updated[ek] = dict(rec.snapshot)
                elif rec.op == "remove":
                    added.pop(ek, None)
                    updated.pop(ek, None)
                    removed_set.add(ek)

            return ObservationDelta(
                from_revision=since_rev,
                to_revision=cur_rev,
                scope=scope,
                detail=detail,
                added=added,
                updated=updated,
                removed=sorted(removed_set),
                artifacts=art_list,
                full_resync=False,
            )

    def wait_until(
        self,
        predicate: Callable[[ObservationSnapshot], Any],
        *,
        timeout_s: float = 5.0,
        scope: str | None = None,
        detail: str = "semantic",
    ) -> tuple[bool, ObservationSnapshot]:
        """Event-driven wait using ``threading.Condition`` (zero sleep-polling)."""
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while True:
                snap = ObservationSnapshot(
                    revision=self._revision,
                    scope=scope,
                    detail=detail,
                    entities=self.get_entities(scope=scope),
                )
                if bool(predicate(snap)):
                    return True, snap
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False, snap
                self._cond.wait(timeout=remaining)


def _dig_dict(data: Any, parts: Sequence[str]) -> tuple[bool, Any]:
    cur = data
    for part in parts:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, (list, tuple)):
            try:
                idx = int(part)
            except ValueError:
                return False, None
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return False, None
        else:
            return False, None
    return True, cur


__all__ = [
    "WorldModel",
]
