"""Stdlib-only handle-based ArtifactStore keeping large payloads out of LLM context."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import threading
from typing import Any
import uuid

from .paths import is_unc_or_device_path
from .types import ArtifactRef


class ArtifactStore:
    """Thread-safe artifact store issuing compact ``art_<id>`` handles."""

    def __init__(self, root_dir: Path | str | None = None) -> None:
        self._lock = threading.RLock()
        self._root_dir: Path | None = None
        if root_dir is not None:
            raw = str(root_dir).strip()
            if raw and is_unc_or_device_path(raw):
                raise ValueError(f"Refusing UNC or device path for ArtifactStore root_dir: {raw}")
            if raw:
                p = Path(raw)
                p.mkdir(parents=True, exist_ok=True)
                self._root_dir = p
        self._refs: dict[str, ArtifactRef] = {}
        self._payloads: dict[str, bytes] = {}
        self._paths: dict[str, Path] = {}

    def put_bytes(
        self,
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
        summary: str = "",
        metadata: dict[str, Any] | None = None,
        handle: str | None = None,
    ) -> ArtifactRef:
        raw_bytes = bytes(data)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        art_handle = handle.strip() if handle and handle.strip() else f"art_{uuid.uuid4().hex[:12]}"
        ref = ArtifactRef(
            handle=art_handle,
            media_type=media_type,
            size_bytes=len(raw_bytes),
            sha256=digest,
            summary=summary,
            metadata=dict(metadata or {}),
        )
        with self._lock:
            self._refs[art_handle] = ref
            if self._root_dir is not None:
                dest = self._root_dir / f"{art_handle}.bin"
                dest.write_bytes(raw_bytes)
                self._paths[art_handle] = dest
            else:
                self._payloads[art_handle] = raw_bytes
        return ref

    def put_text(
        self,
        text: str,
        *,
        media_type: str = "text/plain; charset=utf-8",
        summary: str = "",
        metadata: dict[str, Any] | None = None,
        handle: str | None = None,
    ) -> ArtifactRef:
        return self.put_bytes(
            text.encode("utf-8"),
            media_type=media_type,
            summary=summary,
            metadata=metadata,
            handle=handle,
        )

    def put_json(
        self,
        obj: Any,
        *,
        summary: str = "",
        metadata: dict[str, Any] | None = None,
        handle: str | None = None,
    ) -> ArtifactRef:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        return self.put_bytes(
            raw,
            media_type="application/json",
            summary=summary,
            metadata=metadata,
            handle=handle,
        )

    def get_ref(self, handle: str) -> ArtifactRef | None:
        with self._lock:
            return self._refs.get(handle)

    def _read_raw(self, handle: str) -> tuple[ArtifactRef, bytes]:
        with self._lock:
            ref = self._refs.get(handle)
            if ref is None:
                raise KeyError(f"Unknown artifact handle: {handle}")
            if handle in self._payloads:
                return ref, self._payloads[handle]
            path = self._paths.get(handle)
            if path is not None and path.is_file():
                return ref, path.read_bytes()
            raise FileNotFoundError(f"Artifact payload missing for handle: {handle}")

    def get(
        self,
        handle: str,
        *,
        format: str = "auto",
        max_bytes: int | None = None,
        region: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Retrieve an artifact payload on demand in ``metadata|text|json|base64|auto`` format."""
        ref, raw = self._read_raw(handle)
        out: dict[str, Any] = {
            "ok": True,
            "ref": ref.to_dict(),
        }
        if region is not None:
            out["region"] = dict(region)

        fmt = format.strip().lower() if format else "auto"
        if fmt == "metadata":
            return out

        truncated = False
        slice_bytes = raw
        if max_bytes is not None and max_bytes >= 0 and len(raw) > max_bytes:
            slice_bytes = raw[:max_bytes]
            truncated = True
        out["truncated"] = truncated

        if fmt == "auto":
            if "json" in ref.media_type:
                fmt = "json"
            elif ref.media_type.startswith("text/"):
                fmt = "text"
            else:
                fmt = "base64"

        if fmt == "json":
            try:
                out["content"] = json.loads(slice_bytes.decode("utf-8"))
                out["format"] = "json"
            except (UnicodeDecodeError, json.JSONDecodeError):
                out["content"] = slice_bytes.decode("utf-8", errors="replace")
                out["format"] = "text"
        elif fmt == "text":
            out["content"] = slice_bytes.decode("utf-8", errors="replace")
            out["format"] = "text"
        else:
            out["content"] = base64.b64encode(slice_bytes).decode("ascii")
            out["format"] = "base64"
        return out

    def list_refs(self) -> list[ArtifactRef]:
        with self._lock:
            return list(self._refs.values())

    def delete(self, handle: str) -> bool:
        with self._lock:
            existed = self._refs.pop(handle, None) is not None
            self._payloads.pop(handle, None)
            path = self._paths.pop(handle, None)
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            return existed


__all__ = [
    "ArtifactStore",
]
