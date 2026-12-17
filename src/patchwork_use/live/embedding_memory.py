"""Gemini Embedding 2 (``gemini-embedding-2``) multimodal vector memory backed by SQLite.

Stores 768-D float32 vectors (stdlib ``sqlite3`` + ``struct`` + pure-Python ``math`` cosine
similarity, zero extra dependencies) for:
- Consecutive-clip stuck/loop detection (cosine similarity >= ``stuck_threshold``).
- Historical anomaly & known-bug retrieval across recorded video slices and screenshots.
- Free-first -> automatic Paid fallback with persistent ``genai.Client`` per tier and
  ``record_v2_api_usage`` accounting.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import struct
import threading
import time
from typing import Any

from ..core.config import ApiKeyResolver, KeyTier, normalize_proxy_env, resolve_api_key
from .decision_engine import (
    VideoAuditReport,
    default_usage_path,
    record_v2_api_usage,
)
from .video_recorder import TimeSlicePacket


def _pack_f32(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack_f32(blob: bytes) -> list[float]:
    count = len(blob) // 4
    if count == 0:
        return []
    return list(struct.unpack(f"<{count}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Pure-Python cosine similarity for two equal-length float vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


def _deterministic_dry_run_vector(seed_bytes: bytes, dim: int) -> list[float]:
    """Generate a reproducible unit-normalized ``dim``-dimensional float vector for ``dry_run``."""
    out: list[float] = []
    counter = 0
    while len(out) < dim:
        digest = hashlib.sha256(seed_bytes + struct.pack("<I", counter)).digest()
        counter += 1
        for i in range(0, len(digest), 4):
            if len(out) >= dim:
                break
            val_u32 = struct.unpack("<I", digest[i : i + 4])[0]
            out.append((val_u32 / 2147483647.5) - 1.0)
    norm = math.sqrt(sum(v * v for v in out))
    if norm <= 1e-12:
        return [0.0] * dim
    return [v / norm for v in out]


@dataclass(slots=True)
class SimilarMatch:
    """One vector-similarity search match from ``vector_memory.db``."""

    entry_id: int
    similarity: float
    zone: str
    stage_id: str
    summary: str
    is_anomaly: bool
    fixed_bug_id: str
    clip_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "similarity": round(self.similarity, 4),
            "zone": self.zone,
            "stage_id": self.stage_id,
            "summary": self.summary,
            "is_anomaly": self.is_anomaly,
            "fixed_bug_id": self.fixed_bug_id,
            "clip_path": self.clip_path,
        }


class GeminiEmbedding2Memory:
    """SQLite-backed multimodal vector memory powered by ``gemini-embedding-2``."""

    def __init__(
        self,
        db_path: Path,
        *,
        env_file: Path | None = None,
        usage_path: Path | None = None,
        model: str = "gemini-embedding-2",
        output_dimensionality: int = 768,
        api_version: str = "v1beta",
        client_factory: Callable[[KeyTier], Any] | None = None,
        api_key_resolver: ApiKeyResolver | None = None,
        default_proxy: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.env_file = env_file
        self.usage_path = Path(usage_path) if usage_path is not None else default_usage_path()
        self.model = model
        self.output_dimensionality = int(output_dimensionality)
        self.api_version = api_version
        self._client_factory = client_factory
        self._api_key_resolver: ApiKeyResolver = (
            api_key_resolver if api_key_resolver is not None else resolve_api_key
        )
        self._default_proxy = default_proxy
        self._clients: dict[KeyTier, Any] = {}
        self._client_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._db_lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS memory_entries (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        zone TEXT NOT NULL,
                        stage_id TEXT NOT NULL,
                        segment_id TEXT NOT NULL DEFAULT '',
                        clip_path TEXT NOT NULL DEFAULT '',
                        summary TEXT NOT NULL DEFAULT '',
                        is_anomaly INTEGER NOT NULL DEFAULT 0,
                        fixed_bug_id TEXT NOT NULL DEFAULT '',
                        visual_score REAL NOT NULL DEFAULT 0.0,
                        dim INTEGER NOT NULL,
                        vec_blob BLOB NOT NULL,
                        meta_json TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE INDEX IF NOT EXISTS idx_mem_zone_id
                        ON memory_entries(zone, id DESC);
                    CREATE INDEX IF NOT EXISTS idx_mem_anomaly_zone
                        ON memory_entries(is_anomaly, zone);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _get_client(self, tier: KeyTier) -> Any:
        with self._client_lock:
            existing = self._clients.get(tier)
            if existing is not None:
                return existing

            normalize_proxy_env(self._default_proxy)
            if self._client_factory is not None:
                client = self._client_factory(tier)
            else:
                from google import genai  # type: ignore[import-not-found]

                api_key, _source = self._api_key_resolver(tier, self.env_file)
                client = genai.Client(
                    api_key=api_key,
                    http_options={"api_version": self.api_version},
                )
            self._clients[tier] = client
            return client

    def _extract_embedding_values(self, resp: Any) -> list[float]:
        embeddings = (
            resp.get("embeddings")
            if isinstance(resp, dict)
            else getattr(resp, "embeddings", None)
        )
        if not embeddings:
            raise ValueError("embed_content response contained no embeddings")
        first = embeddings[0]
        values = first.get("values") if isinstance(first, dict) else getattr(first, "values", None)
        if not values:
            raise ValueError("embed_content embedding contained no values")
        return [float(x) for x in values]

    def _call_embed_content(
        self,
        *,
        contents: list[Any],
        meta: dict[str, Any] | None = None,
    ) -> tuple[list[float], dict[str, Any]]:
        """Invoke ``client.models.embed_content`` with free-first -> paid fallback."""
        from google.genai import types  # type: ignore[import-not-found]

        cfg = types.EmbedContentConfig(output_dimensionality=self.output_dimensionality)
        fallback_reason = ""
        t0 = time.perf_counter()

        try:
            free_client = self._get_client("free")
            resp = free_client.models.embed_content(
                model=self.model,
                contents=contents,
                config=cfg,
            )
            vec = self._extract_embedding_values(resp)
            latency_ms = (time.perf_counter() - t0) * 1000.0
            record_v2_api_usage(
                self.usage_path,
                model=self.model,
                tier_used="free",
                fallback_reason="",
                ok=True,
                latency_ms=latency_ms,
                meta=meta,
            )
            return vec, {
                "tier_used": "free",
                "fallback_reason": "",
                "latency_ms": round(latency_ms, 2),
                "dim": len(vec),
                "dry_run": False,
            }
        except Exception as free_exc:
            fallback_reason = f"{type(free_exc).__name__}: {str(free_exc)[:200]}"

        t1 = time.perf_counter()
        try:
            paid_client = self._get_client("paid")
            resp = paid_client.models.embed_content(
                model=self.model,
                contents=contents,
                config=cfg,
            )
            vec = self._extract_embedding_values(resp)
            latency_ms = (time.perf_counter() - t1) * 1000.0
            record_v2_api_usage(
                self.usage_path,
                model=self.model,
                tier_used="paid",
                fallback_reason=fallback_reason,
                ok=True,
                latency_ms=latency_ms,
                meta=meta,
            )
            return vec, {
                "tier_used": "paid",
                "fallback_reason": fallback_reason,
                "latency_ms": round(latency_ms, 2),
                "dim": len(vec),
                "dry_run": False,
            }
        except Exception as paid_exc:
            latency_ms = (time.perf_counter() - t1) * 1000.0
            record_v2_api_usage(
                self.usage_path,
                model=self.model,
                tier_used="paid",
                fallback_reason=f"{fallback_reason} | paid_err={type(paid_exc).__name__}",
                ok=False,
                latency_ms=latency_ms,
                meta=meta,
            )
            raise

    def embed_text(
        self,
        text: str,
        *,
        dry_run: bool = False,
    ) -> tuple[list[float], dict[str, Any]]:
        """Embed plain text into a 768-D float vector."""
        effective_text = text.strip() or "empty_clip_summary"
        return self.embed_text_or_image(text=effective_text, jpeg_bytes=None, dry_run=dry_run)

    def embed_video_clip(
        self,
        clip_path: Path,
        summary_text: str = "",
        *,
        dry_run: bool = False,
        min_clip_bytes: int = 1024,
    ) -> tuple[list[float], dict[str, Any]]:
        """Embed an MP4 clip (plus optional summary text) into a 768-D float vector."""
        path = Path(clip_path)
        clip_bytes = path.read_bytes() if path.is_file() else b""
        if dry_run:
            seed = summary_text.encode("utf-8") + b"\x00" + clip_bytes
            vec = _deterministic_dry_run_vector(seed, self.output_dimensionality)
            return vec, {
                "tier_used": "dry_run",
                "fallback_reason": "",
                "latency_ms": 0.0,
                "dim": len(vec),
                "dry_run": True,
            }

        fallback_text = summary_text.strip() or f"clip={path.name}"
        if not path.is_file() or len(clip_bytes) < min_clip_bytes:
            reason = f"clip_missing_or_too_small ({len(clip_bytes)}B < {min_clip_bytes}B)"
            vec, meta = self.embed_text(fallback_text, dry_run=False)
            meta["video_fallback"] = reason
            meta["clip_bytes"] = len(clip_bytes)
            return vec, meta

        from google.genai import types  # type: ignore[import-not-found]

        contents: list[Any] = []
        if summary_text.strip():
            contents.append(summary_text.strip())
        contents.append(types.Part.from_bytes(data=clip_bytes, mime_type="video/mp4"))
        try:
            return self._call_embed_content(
                contents=contents,
                meta={"op": "embed_video_clip", "clip_bytes": len(clip_bytes)},
            )
        except Exception as video_exc:  # noqa: BLE001
            vec, meta = self.embed_text(fallback_text, dry_run=False)
            meta["video_fallback"] = f"{type(video_exc).__name__}: {str(video_exc)[:200]}"
            meta["clip_bytes"] = len(clip_bytes)
            return vec, meta

    def embed_text_or_image(
        self,
        text: str = "",
        jpeg_bytes: bytes | None = None,
        *,
        dry_run: bool = False,
    ) -> tuple[list[float], dict[str, Any]]:
        """Embed text and/or a JPEG screenshot into a 768-D float vector."""
        if not text.strip() and not jpeg_bytes:
            raise ValueError("Provide at least one of text or jpeg_bytes.")

        if dry_run:
            seed = text.encode("utf-8") + b"\x00" + (jpeg_bytes or b"")
            vec = _deterministic_dry_run_vector(seed, self.output_dimensionality)
            return vec, {
                "tier_used": "dry_run",
                "fallback_reason": "",
                "latency_ms": 0.0,
                "dim": len(vec),
                "dry_run": True,
            }

        from google.genai import types  # type: ignore[import-not-found]

        contents: list[Any] = []
        if text.strip():
            contents.append(text.strip())
        if jpeg_bytes:
            contents.append(types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"))
        return self._call_embed_content(
            contents=contents,
            meta={
                "op": "embed_text_or_image",
                "text_len": len(text),
                "jpeg_bytes": len(jpeg_bytes) if jpeg_bytes else 0,
            },
        )

    def _get_latest_zone_vector(self, zone: str) -> list[float] | None:
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT vec_blob FROM memory_entries WHERE zone = ? AND segment_id != '' ORDER BY id DESC LIMIT 1",
                    (zone,),
                ).fetchone()
                if row is None:
                    return None
                return _unpack_f32(bytes(row["vec_blob"]))
            finally:
                conn.close()

    def search_similar(
        self,
        query_vec: list[float],
        *,
        top_k: int = 5,
        zone: str | None = None,
        only_anomalies: bool = False,
    ) -> list[SimilarMatch]:
        """Return up to ``top_k`` highest cosine-similarity matches from SQLite."""
        if top_k <= 0 or not query_vec:
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if zone is not None:
            clauses.append("zone = ?")
            params.append(zone)
        if only_anomalies:
            clauses.append("is_anomaly = 1")

        sql = (
            "SELECT id, zone, stage_id, summary, is_anomaly, fixed_bug_id, clip_path, vec_blob "
            "FROM memory_entries"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)

        with self._db_lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()

        scored: list[SimilarMatch] = []
        for row in rows:
            vec = _unpack_f32(bytes(row["vec_blob"]))
            sim = cosine_similarity(query_vec, vec)
            scored.append(
                SimilarMatch(
                    entry_id=int(row["id"]),
                    similarity=sim,
                    zone=str(row["zone"]),
                    stage_id=str(row["stage_id"]),
                    summary=str(row["summary"]),
                    is_anomaly=bool(row["is_anomaly"]),
                    fixed_bug_id=str(row["fixed_bug_id"]),
                    clip_path=str(row["clip_path"]),
                )
            )
        scored.sort(key=lambda m: m.similarity, reverse=True)
        return scored[:top_k]

    def _insert_entry(
        self,
        *,
        zone: str,
        stage_id: str,
        segment_id: str,
        clip_path: str,
        summary: str,
        is_anomaly: bool,
        fixed_bug_id: str,
        visual_score: float,
        vec: list[float],
        meta: dict[str, Any],
    ) -> int:
        blob = _pack_f32(vec)
        with self._db_lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO memory_entries (
                        ts, zone, stage_id, segment_id, clip_path, summary,
                        is_anomaly, fixed_bug_id, visual_score, dim, vec_blob, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        time.time(),
                        zone,
                        stage_id,
                        segment_id,
                        clip_path,
                        summary,
                        1 if is_anomaly else 0,
                        fixed_bug_id,
                        float(visual_score),
                        len(vec),
                        blob,
                        json.dumps(meta, ensure_ascii=False),
                    ),
                )
                conn.commit()
                return int(cur.lastrowid or 0)
            finally:
                conn.close()

    def index_clip(
        self,
        packet: TimeSlicePacket,
        audit: VideoAuditReport | None = None,
        *,
        is_anomaly: bool = False,
        fixed_bug_id: str = "",
        summary: str = "",
        stuck_threshold: float = 0.96,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Embed a recorded clip, detect stuck loops vs prior clip, query top-3 anomalies, and store."""
        effective_summary = summary.strip()
        if not effective_summary:
            parts = [f"zone={packet.zone}", f"stage={packet.stage_id}"]
            if audit is not None:
                parts.append(f"visual_score={audit.visual_score}")
                if audit.anomalies:
                    names = ",".join(str(a.get("question", "")) for a in audit.anomalies)
                    parts.append(f"anomalies={names}")
            if packet.actions_log:
                parts.append("actions=" + ";".join(packet.actions_log[-5:]))
            effective_summary = " | ".join(parts)

        effective_is_anomaly = bool(
            is_anomaly or (audit is not None and (not audit.passed or bool(audit.anomalies)))
        )
        visual_score = audit.visual_score if audit is not None else 0.0

        try:
            vec, embed_meta = self.embed_video_clip(
                packet.clip_path,
                summary_text=effective_summary,
                dry_run=dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "entry_id": 0,
                "segment_id": packet.segment_id,
                "zone": packet.zone,
                "stage_id": packet.stage_id,
                "is_anomaly": effective_is_anomaly,
                "prev_similarity": None,
                "stuck_detected": False,
                "similar_anomalies": [],
                "embed_meta": {},
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }

        prev_vec = self._get_latest_zone_vector(packet.zone)
        prev_similarity: float | None = None
        stuck_detected = False
        if prev_vec is not None:
            prev_similarity = cosine_similarity(vec, prev_vec)
            stuck_detected = prev_similarity >= stuck_threshold

        similar_anomalies = self.search_similar(
            vec,
            top_k=3,
            zone=packet.zone,
            only_anomalies=True,
        )

        entry_id = self._insert_entry(
            zone=packet.zone,
            stage_id=packet.stage_id,
            segment_id=packet.segment_id,
            clip_path=str(packet.clip_path),
            summary=effective_summary,
            is_anomaly=effective_is_anomaly,
            fixed_bug_id=fixed_bug_id,
            visual_score=visual_score,
            vec=vec,
            meta={
                "embed_meta": embed_meta,
                "prev_similarity": prev_similarity,
                "stuck_detected": stuck_detected,
                "frame_count": packet.frame_count,
                "duration_s": round(packet.duration_s, 3),
            },
        )

        return {
            "ok": True,
            "entry_id": entry_id,
            "segment_id": packet.segment_id,
            "zone": packet.zone,
            "stage_id": packet.stage_id,
            "is_anomaly": effective_is_anomaly,
            "prev_similarity": round(prev_similarity, 4) if prev_similarity is not None else None,
            "stuck_detected": stuck_detected,
            "similar_anomalies": [m.to_dict() for m in similar_anomalies],
            "embed_meta": embed_meta,
        }

    def seed_known_bug(
        self,
        *,
        zone: str,
        stage_id: str,
        fixed_bug_id: str,
        summary: str,
        jpeg_bytes: bytes | None = None,
        dry_run: bool = False,
    ) -> int:
        """Insert a known historical bug signature (anomaly=True) into ``vector_memory.db``."""
        vec, embed_meta = self.embed_text_or_image(
            text=summary,
            jpeg_bytes=jpeg_bytes,
            dry_run=dry_run,
        )
        return self._insert_entry(
            zone=zone,
            stage_id=stage_id,
            segment_id="",
            clip_path="",
            summary=summary,
            is_anomaly=True,
            fixed_bug_id=fixed_bug_id,
            visual_score=1.0,
            vec=vec,
            meta={"seeded": True, "embed_meta": embed_meta},
        )


__all__ = [
    "GeminiEmbedding2Memory",
    "SimilarMatch",
    "cosine_similarity",
]
