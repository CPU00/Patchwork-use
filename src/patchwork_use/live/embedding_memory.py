"""Gemini Embedding 2 (``gemini-embedding-2``) multimodal vector memory backed by SQLite.

Stores 768-D float32 vectors (stdlib ``sqlite3`` + ``struct`` + pure-Python ``math`` cosine
similarity, zero extra dependencies) for:
- Consecutive-clip stuck/loop detection (cosine similarity >= ``stuck_threshold``).
- Historical anomaly & known-bug retrieval across recorded video slices and screenshots.
- Free-first -> automatic Paid fallback with persistent ``genai.Client`` per tier and
  ``record_v2_api_usage`` accounting.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import random
import sqlite3
import struct
import threading
import time
from typing import Any

from ..core.config import ApiKeyResolver, KeyTier, normalize_proxy_env, resolve_api_key
from ..core.grounding import is_quota_or_transient_error
from .decision_engine import (
    VideoAuditReport,
    default_usage_path,
    record_v2_api_usage,
)
from .video_recorder import TimeSlicePacket

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]


def _pack_f32(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack_f32(blob: bytes) -> list[float]:
    count = len(blob) // 4
    if count == 0:
        return []
    return list(struct.unpack(f"<{count}f", blob))


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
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


def normalize_vector(vec: Sequence[float]) -> list[float]:
    """Return an L2-normalized copy of ``vec`` (zero vectors stay zero)."""
    vals = [float(x) for x in vec]
    if not vals:
        return []
    norm = math.sqrt(sum(x * x for x in vals))
    if norm <= 1e-12:
        return [0.0] * len(vals)
    return [x / norm for x in vals]


def subtract_vectors(a: Sequence[float], b: Sequence[float]) -> list[float]:
    """Return element-wise difference ``a - b`` for two equal-length float vectors."""
    if len(a) != len(b):
        raise ValueError(f"Vector dimension mismatch: {len(a)} != {len(b)}")
    return [float(x) - float(y) for x, y in zip(a, b)]


def centered_cosine_similarity(
    a: Sequence[float],
    b: Sequence[float],
    mean_vec: Sequence[float] | None,
) -> float:
    """Cosine similarity after subtracting ``mean_vec`` (falls back to raw cosine if unavailable)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    if mean_vec is not None and len(mean_vec) == len(a):
        return cosine_similarity(subtract_vectors(a, mean_vec), subtract_vectors(b, mean_vec))
    return cosine_similarity(a, b)


def compute_state_delta(
    before_vec: Sequence[float],
    after_vec: Sequence[float],
    *,
    normalize: bool = True,
) -> list[float]:
    """Compute state-transition delta ``after_vec - before_vec``, L2-normalized by default."""
    delta = subtract_vectors(after_vec, before_vec)
    if normalize:
        return normalize_vector(delta)
    return delta


def truncate_and_normalize(vec: Sequence[float], dim: int) -> list[float]:
    """Matryoshka (MRL) prefix truncation to ``dim`` followed by L2 re-normalization."""
    target_dim = int(dim)
    if target_dim <= 0:
        raise ValueError(f"dim must be positive, got {dim!r}")
    if target_dim > len(vec):
        raise ValueError(f"Cannot truncate vector of length {len(vec)} to dim={target_dim}")
    return normalize_vector(vec[:target_dim])


def match_centered_prototypes(
    query_vec: Sequence[float],
    prototypes_by_class: Mapping[str, Sequence[float]],
    mean_vec: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Score a query vector against labeled class prototypes using corpus-mean-centered cosine."""
    if not prototypes_by_class:
        raise ValueError("prototypes_by_class must not be empty")
    scores: dict[str, float] = {}
    for cls_name, proto in prototypes_by_class.items():
        scores[str(cls_name)] = round(centered_cosine_similarity(query_vec, proto, mean_vec), 4)
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    best_cls, best_score = ranked[0]
    if len(ranked) >= 2:
        ru_cls, ru_score = ranked[1]
        margin = round(best_score - ru_score, 4)
    else:
        ru_cls, ru_score, margin = "", 0.0, round(best_score, 4)
    return {
        "best_class": best_cls,
        "best_score": best_score,
        "runner_up_class": ru_cls,
        "runner_up_score": ru_score,
        "margin": margin,
        "scores": scores,
    }


def cluster_near_duplicates(
    vectors_by_id: Mapping[str, Sequence[float]],
    *,
    threshold: float = 0.87,
    centered: bool = True,
    mean_vec: Sequence[float] | None = None,
) -> list[list[str]]:
    """Group near-duplicate items via connected components over (optionally centered) cosine >= ``threshold``."""
    ids = sorted(str(k) for k in vectors_by_id.keys())
    n = len(ids)
    if n == 0:
        return []
    if n == 1:
        return [[ids[0]]]

    vecs = [[float(x) for x in vectors_by_id[i]] for i in ids]
    dim = len(vecs[0])
    if any(len(v) != dim for v in vecs):
        raise ValueError("All vectors in vectors_by_id must share the same dimension")

    eff_mean: list[float] | None = None
    if centered:
        if mean_vec is not None:
            if len(mean_vec) != dim:
                raise ValueError(f"mean_vec dimension mismatch: {len(mean_vec)} != {dim}")
            eff_mean = [float(x) for x in mean_vec]
        else:
            inv_n = 1.0 / float(n)
            eff_mean = [sum(vecs[r][c] for r in range(n)) * inv_n for c in range(dim)]

    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    if np is not None:
        mat = np.asarray(vecs, dtype=np.float64)
        if eff_mean is not None:
            mat = mat - np.asarray(eff_mean, dtype=np.float64)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        safe = np.where(norms > 1e-12, norms, 1.0)
        unit = mat / safe
        unit[norms[:, 0] <= 1e-12] = 0.0
        sim_mat = unit @ unit.T
        rows, cols = np.where(np.triu(sim_mat >= float(threshold), k=1))
        for r, c in zip(rows.tolist(), cols.tolist()):
            _union(int(r), int(c))
    else:
        proc = [normalize_vector(subtract_vectors(v, eff_mean)) if eff_mean is not None else normalize_vector(v) for v in vecs]
        for i in range(n):
            vi = proc[i]
            for j in range(i + 1, n):
                dot = sum(x * y for x, y in zip(vi, proc[j]))
                if dot >= threshold:
                    _union(i, j)

    buckets: dict[int, list[str]] = {}
    for idx, iid in enumerate(ids):
        root = _find(idx)
        buckets.setdefault(root, []).append(iid)

    clusters = [sorted(members) for members in buckets.values()]
    clusters.sort(key=lambda grp: (-len(grp), grp[0]))
    return clusters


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


@dataclass(slots=True)
class TransitionMatch:
    """One state-transition delta (Δz) similarity search match from ``vector_memory.db``."""

    transition_id: int
    similarity: float
    zone: str
    action_label: str
    stage_id: str
    summary: str
    outcome_ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "transition_id": self.transition_id,
            "similarity": round(self.similarity, 4),
            "zone": self.zone,
            "action_label": self.action_label,
            "stage_id": self.stage_id,
            "summary": self.summary,
            "outcome_ok": self.outcome_ok,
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
        budget_controller: Any | None = None,
        timeout_s: float | None = None,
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
        self.budget_controller: Any | None = budget_controller
        self.timeout_s: float | None = float(timeout_s) if timeout_s is not None else None
        self._clients: dict[KeyTier, Any] = {}
        self._client_lock = threading.Lock()
        self._db_lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        with self._db_lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed GeminiEmbedding2Memory.")
            if self._conn is None:
                if str(self.db_path) != ":memory:":
                    self.db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                self._conn = conn
            return self._conn

    def close(self) -> None:
        """Close the persistent SQLite connection cleanly."""
        with self._db_lock:
            if self._conn is not None and not self._closed:
                self._conn.close()
                self._conn = None
                self._closed = True

    def __enter__(self) -> GeminiEmbedding2Memory:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _init_db(self) -> None:
        with self._db_lock:
            conn = self._get_conn()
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

                CREATE TABLE IF NOT EXISTS corpus_means (
                    zone TEXT PRIMARY KEY,
                    dim INTEGER NOT NULL,
                    count INTEGER NOT NULL,
                    mean_blob BLOB NOT NULL,
                    updated_ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS state_transitions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_ts REAL NOT NULL,
                    zone TEXT NOT NULL,
                    stage_id TEXT NOT NULL DEFAULT '',
                    action_label TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    outcome_ok INTEGER NOT NULL DEFAULT 1,
                    dim INTEGER NOT NULL,
                    delta_blob BLOB NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_trans_zone_id
                    ON state_transitions(zone, id DESC);
                """
            )
            conn.commit()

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
                http_opts: Any = {"api_version": self.api_version}
                if self.timeout_s is not None and self.timeout_s > 0:
                    http_opts["timeout"] = int(round(self.timeout_s * 1000.0))
                client = genai.Client(
                    api_key=api_key,
                    http_options=http_opts,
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
        free_only: bool = False,
        max_retries: int = 0,
        retry_backoff_s: float = 1.0,
    ) -> tuple[list[float], dict[str, Any]]:
        """Invoke ``client.models.embed_content`` with free-first -> optional paid fallback.

        When ``free_only=True``, the paid client/key is NEVER accessed; transient/quota errors
        are retried strictly on the free tier up to ``max_retries``.
        """
        from google.genai import types  # type: ignore[import-not-found]

        cfg = types.EmbedContentConfig(output_dimensionality=self.output_dimensionality)
        fallback_reason = ""
        t0 = time.perf_counter()
        attempts_allowed = max(1, int(max_retries) + 1)

        last_free_exc: Exception | None = None
        for attempt in range(attempts_allowed):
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
                    meta={**(meta or {}), "attempts": attempt + 1} if meta is not None else {"attempts": attempt + 1},
                )
                return vec, {
                    "tier_used": "free",
                    "fallback_reason": "",
                    "latency_ms": round(latency_ms, 2),
                    "dim": len(vec),
                    "dry_run": False,
                }
            except Exception as free_exc:
                last_free_exc = free_exc
                fallback_reason = f"{type(free_exc).__name__}: {str(free_exc)[:200]}"
                if not is_quota_or_transient_error(free_exc):
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    record_v2_api_usage(
                        self.usage_path,
                        model=self.model,
                        tier_used="free",
                        fallback_reason="",
                        ok=False,
                        latency_ms=latency_ms,
                        meta=meta,
                    )
                    raise
                if attempt + 1 < attempts_allowed:
                    delay = min(20.0, retry_backoff_s * (1.5 ** attempt) + random.uniform(0.0, 0.25))
                    time.sleep(delay)

        if free_only:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            record_v2_api_usage(
                self.usage_path,
                model=self.model,
                tier_used="free",
                fallback_reason=f"{fallback_reason} | free_only=True",
                ok=False,
                latency_ms=latency_ms,
                meta=meta,
            )
            assert last_free_exc is not None
            raise last_free_exc

        if self.budget_controller is not None:
            auth = self.budget_controller.authorize_call(
                self.model,
                preferred_tier="paid",
            )
            if not auth.allowed:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                record_v2_api_usage(
                    self.usage_path,
                    model=self.model,
                    tier_used="paid",
                    fallback_reason=f"{fallback_reason} | budget_denied={auth.reason}",
                    ok=False,
                    latency_ms=latency_ms,
                    meta=meta,
                )
                raise RuntimeError(f"Budget denied paid fallback for {self.model}: {auth.reason}")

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
        free_only: bool = False,
        max_retries: int = 0,
        retry_backoff_s: float = 1.0,
        dry_run: bool = False,
    ) -> tuple[list[float], dict[str, Any]]:
        """Embed plain text into an ``output_dimensionality``-D float vector."""
        effective_text = text.strip() or "empty_clip_summary"
        return self.embed_text_or_image(
            text=effective_text,
            jpeg_bytes=None,
            free_only=free_only,
            max_retries=max_retries,
            retry_backoff_s=retry_backoff_s,
            dry_run=dry_run,
        )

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
        free_only: bool = False,
        max_retries: int = 0,
        retry_backoff_s: float = 1.0,
        dry_run: bool = False,
    ) -> tuple[list[float], dict[str, Any]]:
        """Embed text and/or a JPEG screenshot into an ``output_dimensionality``-D float vector."""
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
            free_only=free_only,
            max_retries=max_retries,
            retry_backoff_s=retry_backoff_s,
        )

    def embed_image_visual(
        self,
        jpeg_bytes: bytes,
        *,
        visual_hint: str = "picture of visual scene and subject",
        free_only: bool = False,
        max_retries: int = 1,
        retry_backoff_s: float = 1.0,
        dry_run: bool = False,
    ) -> tuple[list[float], dict[str, Any]]:
        """Embed an image with a neutral visual prompt prefix to suppress OCR-text subspace drift."""
        if not jpeg_bytes:
            raise ValueError("jpeg_bytes must not be empty.")
        hint = visual_hint.strip() or "picture of visual scene and subject"
        return self.embed_text_or_image(
            text=hint,
            jpeg_bytes=jpeg_bytes,
            free_only=free_only,
            max_retries=max_retries,
            retry_backoff_s=retry_backoff_s,
            dry_run=dry_run,
        )

    def _get_latest_zone_vector(self, zone: str) -> list[float] | None:
        with self._db_lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT vec_blob FROM memory_entries WHERE zone = ? AND segment_id != '' ORDER BY id DESC LIMIT 1",
                (zone,),
            ).fetchone()
            if row is None:
                return None
            return _unpack_f32(bytes(row["vec_blob"]))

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
            conn = self._get_conn()
            cur = conn.cursor()
            cur.row_factory = None
            rows = cur.execute(sql, params).fetchall()

        if not rows:
            return []

        qdim = len(query_vec)
        expected_nbytes = qdim * 4
        if np is not None and all(len(r[7]) == expected_nbytes for r in rows):
            buf = b"".join(r[7] if isinstance(r[7], bytes) else bytes(r[7]) for r in rows)
            mat = np.frombuffer(buf, dtype="<f4").reshape(len(rows), qdim)
            qv = np.asarray(query_vec, dtype=np.float32)
            q_norm = float(np.linalg.norm(qv))
            if q_norm <= 1e-12:
                sims = np.zeros(len(rows), dtype=np.float64)
            else:
                denom = np.linalg.norm(mat, axis=1).astype(np.float64) * q_norm
                dots = (mat @ qv).astype(np.float64)
                sims = np.where(denom > 1e-12, dots / np.maximum(denom, 1e-12), 0.0)
                sims = np.clip(sims, -1.0, 1.0)

            n = len(rows)
            k = min(top_k, n)
            if k < n:
                part = np.argpartition(-sims, k)[:k]
                order = part[np.argsort(-sims[part], kind="stable")]
            else:
                order = np.argsort(-sims, kind="stable")

            return [
                SimilarMatch(
                    entry_id=int(rows[idx][0]),
                    similarity=float(sims[idx]),
                    zone=str(rows[idx][1]),
                    stage_id=str(rows[idx][2]),
                    summary=str(rows[idx][3]),
                    is_anomaly=bool(rows[idx][4]),
                    fixed_bug_id=str(rows[idx][5]),
                    clip_path=str(rows[idx][6]),
                )
                for idx in order
            ]

        scored: list[SimilarMatch] = []
        for row in rows:
            vec = _unpack_f32(bytes(row[7]))
            sim = cosine_similarity(query_vec, vec)
            scored.append(
                SimilarMatch(
                    entry_id=int(row[0]),
                    similarity=sim,
                    zone=str(row[1]),
                    stage_id=str(row[2]),
                    summary=str(row[3]),
                    is_anomaly=bool(row[4]),
                    fixed_bug_id=str(row[5]),
                    clip_path=str(row[6]),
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
            conn = self._get_conn()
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

    def update_corpus_mean(self, zone: str, vec: Sequence[float]) -> list[float]:
        """Update per-zone running corpus mean via Welford's online algorithm."""
        vals = [float(x) for x in vec]
        if not vals:
            return []
        dim = len(vals)
        now_ts = time.time()
        with self._db_lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT dim, count, mean_blob FROM corpus_means WHERE zone = ?",
                (zone,),
            ).fetchone()
            if row is None or int(row["dim"]) != dim or int(row["count"]) <= 0:
                new_count = 1
                new_mean = list(vals)
            else:
                old_count = int(row["count"])
                old_mean = _unpack_f32(bytes(row["mean_blob"]))
                if len(old_mean) != dim:
                    new_count = 1
                    new_mean = list(vals)
                else:
                    new_count = old_count + 1
                    inv_n = 1.0 / float(new_count)
                    new_mean = [m + (x - m) * inv_n for m, x in zip(old_mean, vals)]
            blob = _pack_f32(new_mean)
            conn.execute(
                """
                INSERT INTO corpus_means (zone, dim, count, mean_blob, updated_ts)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(zone) DO UPDATE SET
                    dim = excluded.dim,
                    count = excluded.count,
                    mean_blob = excluded.mean_blob,
                    updated_ts = excluded.updated_ts
                """,
                (zone, dim, new_count, blob, now_ts),
            )
            conn.commit()
            return _unpack_f32(blob)

    def get_corpus_mean(self, zone: str) -> list[float] | None:
        """Fetch persisted corpus mean vector for ``zone``, or ``None`` if unset."""
        with self._db_lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT mean_blob FROM corpus_means WHERE zone = ?",
                (zone,),
            ).fetchone()
            if row is None:
                return None
            return _unpack_f32(bytes(row["mean_blob"]))

    def record_transition(
        self,
        before_vec: Sequence[float],
        after_vec: Sequence[float],
        *,
        zone: str,
        action_label: str,
        stage_id: str = "",
        summary: str = "",
        outcome_ok: bool = True,
        meta: dict[str, Any] | None = None,
    ) -> int:
        """Compute and persist normalized state-transition delta ``after_vec - before_vec``."""
        delta = compute_state_delta(before_vec, after_vec, normalize=True)
        blob = _pack_f32(delta)
        with self._db_lock:
            conn = self._get_conn()
            cur = conn.execute(
                """
                INSERT INTO state_transitions (
                    created_ts, zone, stage_id, action_label, summary,
                    outcome_ok, dim, delta_blob, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    zone,
                    stage_id,
                    action_label,
                    summary,
                    1 if outcome_ok else 0,
                    len(delta),
                    blob,
                    json.dumps(meta or {}, ensure_ascii=False),
                ),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def search_similar_transitions(
        self,
        delta_vec: Sequence[float],
        *,
        zone: str | None = None,
        top_k: int = 5,
        min_similarity: float = 0.0,
    ) -> list[TransitionMatch]:
        """Return up to ``top_k`` recorded state transitions ordered by cosine similarity."""
        if top_k <= 0 or not delta_vec:
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if zone is not None:
            clauses.append("zone = ?")
            params.append(zone)

        sql = (
            "SELECT id, zone, stage_id, action_label, summary, outcome_ok, delta_blob "
            "FROM state_transitions"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)

        with self._db_lock:
            conn = self._get_conn()
            cur = conn.cursor()
            cur.row_factory = None
            rows = cur.execute(sql, params).fetchall()

        if not rows:
            return []

        qdim = len(delta_vec)
        expected_nbytes = qdim * 4
        if np is not None and all(len(r[6]) == expected_nbytes for r in rows):
            buf = b"".join(r[6] if isinstance(r[6], bytes) else bytes(r[6]) for r in rows)
            mat = np.frombuffer(buf, dtype="<f4").reshape(len(rows), qdim)
            qv = np.asarray(delta_vec, dtype=np.float32)
            q_norm = float(np.linalg.norm(qv))
            if q_norm <= 1e-12:
                sims = np.zeros(len(rows), dtype=np.float64)
            else:
                denom = np.linalg.norm(mat, axis=1).astype(np.float64) * q_norm
                dots = (mat @ qv).astype(np.float64)
                sims = np.where(denom > 1e-12, dots / np.maximum(denom, 1e-12), 0.0)
                sims = np.clip(sims, -1.0, 1.0)

            valid_idx = np.flatnonzero(sims >= float(min_similarity))
            if len(valid_idx) == 0:
                return []
            k = min(top_k, len(valid_idx))
            if k < len(valid_idx):
                sub = sims[valid_idx]
                part = np.argpartition(-sub, k)[:k]
                order = valid_idx[part[np.argsort(-sub[part], kind="stable")]]
            else:
                order = valid_idx[np.argsort(-sims[valid_idx], kind="stable")]

            return [
                TransitionMatch(
                    transition_id=int(rows[idx][0]),
                    similarity=float(sims[idx]),
                    zone=str(rows[idx][1]),
                    action_label=str(rows[idx][3]),
                    stage_id=str(rows[idx][2]),
                    summary=str(rows[idx][4]),
                    outcome_ok=bool(rows[idx][5]),
                )
                for idx in order
            ]

        scored: list[TransitionMatch] = []
        for row in rows:
            vec = _unpack_f32(bytes(row[6]))
            sim = cosine_similarity(delta_vec, vec)
            if sim < min_similarity:
                continue
            scored.append(
                TransitionMatch(
                    transition_id=int(row[0]),
                    similarity=sim,
                    zone=str(row[1]),
                    action_label=str(row[3]),
                    stage_id=str(row[2]),
                    summary=str(row[4]),
                    outcome_ok=bool(row[5]),
                )
            )
        scored.sort(key=lambda m: m.similarity, reverse=True)
        return scored[:top_k]

    def check_stuck_centered(
        self,
        current_vec: Sequence[float],
        previous_vec: Sequence[float],
        *,
        zone: str,
        raw_threshold: float = 0.96,
        centered_threshold: float = 0.92,
    ) -> tuple[bool, float, float]:
        """Check stuckness using both raw cosine similarity and corpus-mean-centered cosine."""
        if not current_vec or not previous_vec or len(current_vec) != len(previous_vec):
            return (False, 0.0, 0.0)

        raw_sim = cosine_similarity(current_vec, previous_vec)
        mean_vec = self.get_corpus_mean(zone)
        if mean_vec is None or len(mean_vec) != len(current_vec):
            return (raw_sim >= raw_threshold, raw_sim, raw_sim)

        ca = subtract_vectors(current_vec, mean_vec)
        cb = subtract_vectors(previous_vec, mean_vec)
        na = math.sqrt(sum(x * x for x in ca))
        nb = math.sqrt(sum(x * x for x in cb))
        if na <= 1e-6 and nb <= 1e-6:
            # Both states coincide with the corpus mean within float32 precision (zero residual change).
            return (raw_sim >= raw_threshold, raw_sim, 0.0)

        centered_sim = cosine_similarity(ca, cb)
        is_stuck = (raw_sim >= raw_threshold) and (centered_sim >= centered_threshold)
        return (is_stuck, raw_sim, centered_sim)


__all__ = [
    "GeminiEmbedding2Memory",
    "SimilarMatch",
    "TransitionMatch",
    "centered_cosine_similarity",
    "cluster_near_duplicates",
    "compute_state_delta",
    "cosine_similarity",
    "is_quota_or_transient_error",
    "match_centered_prototypes",
    "normalize_vector",
    "subtract_vectors",
    "truncate_and_normalize",
]
