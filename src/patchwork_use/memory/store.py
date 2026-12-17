"""4-Layer Memory Facade: Working, Episodic, Semantic (SQLite FTS5), and Procedural."""

from __future__ import annotations

from dataclasses import dataclass, field
import inspect
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Literal

from ..core.gateway import WorldStateStore
from ..live.embedding_memory import GeminiEmbedding2Memory

EpisodeOutcome = Literal["success", "failure", "recovered"]

_VALID_OUTCOMES: frozenset[str] = frozenset({"success", "failure", "recovered"})
_TOKEN_RE = re.compile(r"[0-9A-Za-z_\u4e00-\u9fff]+")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _tokenize(text: str) -> list[str]:
    return [m.group(0).lower() for m in _TOKEN_RE.finditer(text)]


@dataclass(slots=True)
class EpisodicEntry:
    """Single episodic memory record capturing an execution outcome and context."""

    episode_id: str
    session_id: str
    app_name: str
    summary: str
    outcome: EpisodeOutcome
    clip_path: str = ""
    tags: list[str] = field(default_factory=list)
    created_at_ms: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "session_id": self.session_id,
            "app_name": self.app_name,
            "summary": self.summary,
            "outcome": self.outcome,
            "clip_path": self.clip_path,
            "tags": list(self.tags),
            "created_at_ms": self.created_at_ms,
            "metadata": dict(self.metadata),
        }


@dataclass(slots=True)
class SemanticRule:
    """Distilled semantic knowledge rule scoped to an application and topic."""

    rule_id: str
    app_name: str
    topic: str
    content: str
    confidence: float = 1.0
    updated_at_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "app_name": self.app_name,
            "topic": self.topic,
            "content": self.content,
            "confidence": self.confidence,
            "updated_at_ms": self.updated_at_ms,
        }


class MemoryManager:
    """Unified 4-layer memory facade backed by SQLite WAL + FTS5.

    Layers:
    1. Working Memory: live snapshot delegated to :class:`WorldStateStore`.
    2. Episodic Memory: durable SQLite ``episodes`` table + optional vector search.
    3. Semantic Memory: durable SQLite ``semantic_rules`` + ``FTS5`` (with ``LIKE`` fallback).
    4. Procedural Memory: skill lookup delegated to ``procedural_provider``.
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        world_state: WorldStateStore | None = None,
        embedding_memory: GeminiEmbedding2Memory | None = None,
        procedural_provider: Any = None,
    ) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.world_state = world_state
        self.embedding_memory = embedding_memory
        self.procedural_provider = procedural_provider
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        self._fts5_enabled = False
        self._init_schema()

    @property
    def fts5_enabled(self) -> bool:
        """Whether SQLite FTS5 virtual table indexing is active."""
        return self._fts5_enabled

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS episodes (
                    episode_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    app_name TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    clip_path TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at_ms INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_episodes_app_created
                    ON episodes(app_name, created_at_ms DESC);
                CREATE INDEX IF NOT EXISTS idx_episodes_created
                    ON episodes(created_at_ms DESC);

                CREATE TABLE IF NOT EXISTS semantic_rules (
                    rule_id TEXT PRIMARY KEY,
                    app_name TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    content TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 1.0,
                    updated_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_semantic_rules_app
                    ON semantic_rules(app_name, updated_at_ms DESC);
                """
            )
            try:
                self._conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS semantic_rules_fts USING fts5(
                        rule_id UNINDEXED,
                        app_name,
                        topic,
                        content
                    );
                    """
                )
                self._fts5_enabled = True
            except sqlite3.OperationalError:
                self._fts5_enabled = False
            self._conn.commit()

    # ------------------------------------------------------------------
    # Layer 1: Working Memory
    # ------------------------------------------------------------------

    def working_snapshot(self) -> dict[str, Any]:
        """Return the current working-memory snapshot from ``WorldStateStore``."""
        if self.world_state is None:
            return {}
        return self.world_state.to_dict()

    # ------------------------------------------------------------------
    # Layer 2: Episodic Memory
    # ------------------------------------------------------------------

    def record_episode(self, entry: EpisodicEntry) -> EpisodicEntry:
        """Persist an episodic memory record (upsert by ``episode_id``)."""
        if entry.outcome not in _VALID_OUTCOMES:
            raise ValueError(f"Invalid episode outcome: {entry.outcome!r}")
        created_ms = int(entry.created_at_ms) if entry.created_at_ms > 0 else _now_ms()
        persisted = EpisodicEntry(
            episode_id=str(entry.episode_id),
            session_id=str(entry.session_id),
            app_name=str(entry.app_name),
            summary=str(entry.summary),
            outcome=entry.outcome,
            clip_path=str(entry.clip_path),
            tags=[str(t) for t in entry.tags],
            created_at_ms=created_ms,
            metadata=dict(entry.metadata),
        )
        tags_json = json.dumps(persisted.tags, ensure_ascii=False)
        metadata_json = json.dumps(persisted.metadata, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO episodes (
                    episode_id, session_id, app_name, summary, outcome,
                    clip_path, tags_json, created_at_ms, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    persisted.episode_id,
                    persisted.session_id,
                    persisted.app_name,
                    persisted.summary,
                    persisted.outcome,
                    persisted.clip_path,
                    tags_json,
                    persisted.created_at_ms,
                    metadata_json,
                ),
            )
            self._conn.commit()
        return persisted

    def _row_to_episode(self, row: sqlite3.Row) -> EpisodicEntry:
        try:
            raw_tags = json.loads(str(row["tags_json"]))
            tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
        except json.JSONDecodeError:
            tags = []
        try:
            raw_meta = json.loads(str(row["metadata_json"]))
            metadata: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        except json.JSONDecodeError:
            metadata = {}
        outcome_str = str(row["outcome"])
        outcome: EpisodeOutcome = (
            outcome_str if outcome_str in _VALID_OUTCOMES else "failure"  # type: ignore[assignment]
        )
        return EpisodicEntry(
            episode_id=str(row["episode_id"]),
            session_id=str(row["session_id"]),
            app_name=str(row["app_name"]),
            summary=str(row["summary"]),
            outcome=outcome,
            clip_path=str(row["clip_path"]),
            tags=tags,
            created_at_ms=int(row["created_at_ms"]),
            metadata=metadata,
        )

    def recent_episodes(
        self,
        *,
        app_name: str | None = None,
        limit: int = 10,
    ) -> list[EpisodicEntry]:
        """Return the most recent episodic records, optionally filtered by ``app_name``."""
        safe_limit = max(1, int(limit))
        clauses: list[str] = []
        params: list[Any] = []
        if app_name:
            clauses.append("app_name = ?")
            params.append(app_name)
        sql = "SELECT * FROM episodes"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at_ms DESC, rowid DESC LIMIT ?"
        params.append(safe_limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_episode(row) for row in rows]

    def search_episodes(
        self,
        query: str,
        *,
        app_name: str | None = None,
        limit: int = 10,
        dry_run_embed: bool = True,
    ) -> list[EpisodicEntry]:
        """Search episodes combining keyword scoring and optional ``embedding_memory``."""
        safe_limit = max(1, int(limit))
        cleaned = query.strip()
        if not cleaned:
            return self.recent_episodes(app_name=app_name, limit=safe_limit)

        clauses: list[str] = []
        params: list[Any] = []
        if app_name:
            clauses.append("app_name = ?")
            params.append(app_name)
        sql = "SELECT * FROM episodes"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at_ms DESC, rowid DESC"

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        tokens = _tokenize(cleaned)
        lowered_query = cleaned.lower()
        scored: dict[str, tuple[float, EpisodicEntry]] = {}

        for row in rows:
            ep = self._row_to_episode(row)
            haystack = " ".join(
                [
                    ep.summary,
                    ep.app_name,
                    ep.outcome,
                    " ".join(ep.tags),
                ]
            ).lower()
            score = 0.0
            if lowered_query in haystack:
                score += 2.0
            for tok in tokens:
                if tok in haystack:
                    score += 1.0
            if score > 0.0:
                scored[ep.episode_id] = (score, ep)

        if self.embedding_memory is not None:
            try:
                q_vec, _meta = self.embedding_memory.embed_text(cleaned, dry_run=dry_run_embed)
                vec_matches = self.embedding_memory.search_similar(
                    q_vec,
                    top_k=max(safe_limit, 5),
                    zone=app_name or None,
                )
                for match in vec_matches:
                    boost = max(0.0, float(match.similarity)) * 2.0
                    matched_existing = False
                    for ep_id, (cur_score, ep) in list(scored.items()):
                        if (match.clip_path and ep.clip_path == match.clip_path) or (
                            match.summary and match.summary in ep.summary
                        ):
                            scored[ep_id] = (cur_score + boost, ep)
                            matched_existing = True
                    if not matched_existing and match.summary:
                        syn_id = f"vec-{match.entry_id}"
                        syn_outcome: EpisodeOutcome = "failure" if match.is_anomaly else "success"
                        syn_entry = EpisodicEntry(
                            episode_id=syn_id,
                            session_id=match.stage_id,
                            app_name=match.zone,
                            summary=match.summary,
                            outcome=syn_outcome,
                            clip_path=match.clip_path,
                            tags=["vector_match"],
                            created_at_ms=0,
                            metadata={
                                "source": "embedding_memory",
                                "similarity": round(float(match.similarity), 4),
                                "fixed_bug_id": match.fixed_bug_id,
                            },
                        )
                        scored[syn_id] = (boost, syn_entry)
            except Exception:  # noqa: BLE001
                pass

        ranked = sorted(
            scored.values(),
            key=lambda item: (item[0], item[1].created_at_ms),
            reverse=True,
        )
        return [ep for _score, ep in ranked[:safe_limit]]

    # ------------------------------------------------------------------
    # Layer 3: Semantic Memory (SQLite FTS5 + LIKE fallback)
    # ------------------------------------------------------------------

    def upsert_rule(self, rule: SemanticRule) -> SemanticRule:
        """Insert or update a semantic rule and refresh its FTS5 index row."""
        updated_ms = int(rule.updated_at_ms) if rule.updated_at_ms > 0 else _now_ms()
        persisted = SemanticRule(
            rule_id=str(rule.rule_id),
            app_name=str(rule.app_name),
            topic=str(rule.topic),
            content=str(rule.content),
            confidence=float(rule.confidence),
            updated_at_ms=updated_ms,
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO semantic_rules (
                    rule_id, app_name, topic, content, confidence, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    persisted.rule_id,
                    persisted.app_name,
                    persisted.topic,
                    persisted.content,
                    persisted.confidence,
                    persisted.updated_at_ms,
                ),
            )
            if self._fts5_enabled:
                self._conn.execute(
                    "DELETE FROM semantic_rules_fts WHERE rule_id = ?",
                    (persisted.rule_id,),
                )
                self._conn.execute(
                    """
                    INSERT INTO semantic_rules_fts (rule_id, app_name, topic, content)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        persisted.rule_id,
                        persisted.app_name,
                        persisted.topic,
                        persisted.content,
                    ),
                )
            self._conn.commit()
        return persisted

    def _row_to_rule(self, row: sqlite3.Row) -> SemanticRule:
        return SemanticRule(
            rule_id=str(row["rule_id"]),
            app_name=str(row["app_name"]),
            topic=str(row["topic"]),
            content=str(row["content"]),
            confidence=float(row["confidence"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def _build_fts5_match_expr(self, query: str) -> str:
        tokens = _tokenize(query)
        if not tokens:
            return ""
        escaped = [f'"{tok.replace(chr(34), "")}"*' for tok in tokens if tok]
        return " OR ".join(escaped)

    def _query_rules_like(
        self,
        query: str,
        app_name: str | None,
        limit: int,
    ) -> list[SemanticRule]:
        tokens = _tokenize(query)
        cleaned = query.strip().lower()
        search_terms = tokens if tokens else ([cleaned] if cleaned else [])
        clauses: list[str] = []
        params: list[Any] = []
        if app_name:
            clauses.append("app_name = ?")
            params.append(app_name)
        if search_terms:
            term_clauses: list[str] = []
            for term in search_terms:
                pat = f"%{term}%"
                term_clauses.append(
                    "(LOWER(topic) LIKE ? OR LOWER(content) LIKE ? OR LOWER(app_name) LIKE ?)"
                )
                params.extend([pat, pat, pat])
            clauses.append("(" + " OR ".join(term_clauses) + ")")

        sql = "SELECT * FROM semantic_rules"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY confidence DESC, updated_at_ms DESC"

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        rules = [self._row_to_rule(r) for r in rows]
        if not search_terms:
            return rules[:limit]

        def _score(r: SemanticRule) -> tuple[int, float, int]:
            haystack = f"{r.app_name} {r.topic} {r.content}".lower()
            hits = sum(1 for t in search_terms if t in haystack)
            return (hits, r.confidence, r.updated_at_ms)

        rules.sort(key=_score, reverse=True)
        return rules[:limit]

    def query_rules(
        self,
        query: str,
        app_name: str | None = None,
        limit: int = 10,
    ) -> list[SemanticRule]:
        """Query semantic rules using FTS5 BM25 ranking with graceful ``LIKE`` fallback."""
        safe_limit = max(1, int(limit))
        cleaned = query.strip()
        if not cleaned:
            clauses: list[str] = []
            params: list[Any] = []
            if app_name:
                clauses.append("app_name = ?")
                params.append(app_name)
            sql = "SELECT * FROM semantic_rules"
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY confidence DESC, updated_at_ms DESC LIMIT ?"
            params.append(safe_limit)
            with self._lock:
                rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_rule(r) for r in rows]

        if self._fts5_enabled:
            match_expr = self._build_fts5_match_expr(cleaned)
            if match_expr:
                try:
                    params_fts: list[Any] = [match_expr]
                    app_clause = ""
                    if app_name:
                        app_clause = " AND sr.app_name = ?"
                        params_fts.append(app_name)
                    params_fts.append(safe_limit)
                    sql_fts = (
                        "SELECT sr.* FROM semantic_rules_fts fts "
                        "JOIN semantic_rules sr ON sr.rule_id = fts.rule_id "
                        f"WHERE semantic_rules_fts MATCH ?{app_clause} "
                        "ORDER BY bm25(semantic_rules_fts) ASC, sr.confidence DESC, sr.updated_at_ms DESC "
                        "LIMIT ?"
                    )
                    with self._lock:
                        rows = self._conn.execute(sql_fts, params_fts).fetchall()
                    if rows:
                        return [self._row_to_rule(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

        return self._query_rules_like(cleaned, app_name=app_name, limit=safe_limit)

    # ------------------------------------------------------------------
    # Layer 4: Procedural Memory
    # ------------------------------------------------------------------

    def find_skills(self, query: str, *, limit: int = 10) -> list[Any]:
        """Delegate procedural skill retrieval to ``procedural_provider``."""
        provider = self.procedural_provider
        if provider is None:
            return []
        safe_limit = max(1, int(limit))
        search_fn: Any = getattr(provider, "search", None)
        result: Any = None
        if callable(search_fn):
            try:
                sig = inspect.signature(search_fn)
                if "limit" in sig.parameters:
                    result = search_fn(query, limit=safe_limit)
                else:
                    result = search_fn(query)
            except (TypeError, ValueError):
                result = search_fn(query)
        elif callable(provider):
            result = provider(query)
        if result is None:
            return []
        return list(result)[:safe_limit]

    # ------------------------------------------------------------------
    # Unified 4-Layer Recall
    # ------------------------------------------------------------------

    def recall(
        self,
        task_query: str,
        *,
        app_name: str = "",
        limit: int = 5,
    ) -> dict[str, Any]:
        """Recall context across all 4 memory layers for ``task_query``."""
        effective_app = app_name.strip() or None
        rules = self.query_rules(task_query, app_name=effective_app, limit=limit)
        episodes = self.search_episodes(task_query, app_name=effective_app, limit=limit)
        return {
            "working": self.working_snapshot(),
            "procedural_skills": self.find_skills(task_query, limit=limit),
            "semantic_rules": [r.to_dict() for r in rules],
            "similar_episodes": [e.to_dict() for e in episodes],
        }

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> MemoryManager:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


__all__ = [
    "EpisodeOutcome",
    "EpisodicEntry",
    "MemoryManager",
    "SemanticRule",
]
