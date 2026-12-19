"""In-memory creative canvas app and local in-proc / HTTP JSON-RPC bridge transport."""

from __future__ import annotations

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import struct
import tempfile
import threading
from typing import Any
import urllib.request
import uuid
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_minimal_png(
    width: int,
    height: int,
    rgb: tuple[int, int, int] = (44, 112, 184),
) -> bytes:
    """Encode a valid 8-bit RGB PNG image using only the Python standard library."""
    w = max(1, int(width))
    h = max(1, int(height))
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    ihdr_data = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    scanline = b"\x00" + bytes((r, g, b)) * w
    raw_image = scanline * h
    compressed = zlib.compress(raw_image, level=1)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr_data)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def write_minimal_png(
    path: Path | str,
    width: int,
    height: int,
    rgb: tuple[int, int, int] = (44, 112, 184),
) -> tuple[Path, bytes]:
    """Write a valid minimal PNG to ``path`` and return ``(resolved_path, raw_bytes)``."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = encode_minimal_png(width, height, rgb=rgb)
    dest.write_bytes(raw)
    return dest, raw


def inspect_png_header(path: Path | str) -> dict[str, Any]:
    """Validate PNG magic bytes and decode IHDR width/height."""
    p = Path(path)
    if not p.is_file():
        return {"valid": False, "exists": False, "size_bytes": 0, "reason": "FILE_NOT_FOUND"}
    data = p.read_bytes()
    size_bytes = len(data)
    if size_bytes < 24:
        return {"valid": False, "exists": True, "size_bytes": size_bytes, "reason": "FILE_TOO_SMALL"}
    if data[:8] != PNG_SIGNATURE:
        return {"valid": False, "exists": True, "size_bytes": size_bytes, "reason": "INVALID_PNG_MAGIC"}
    if data[12:16] != b"IHDR":
        return {"valid": False, "exists": True, "size_bytes": size_bytes, "reason": "MISSING_IHDR"}
    width, height = struct.unpack(">II", data[16:24])
    return {
        "valid": width > 0 and height > 0,
        "exists": True,
        "size_bytes": size_bytes,
        "width": int(width),
        "height": int(height),
        "reason": "" if (width > 0 and height > 0) else "INVALID_DIMENSIONS",
    }


class StudioCanvasApp:
    """Stateful in-memory creative canvas application implementing ``SnapshotProviderProtocol``."""

    def __init__(
        self,
        *,
        doc_id: str = "doc_hero_01",
        width: int = 1920,
        height: int = 1080,
        workspace_dir: Path | str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.doc_id: str = doc_id
        self.width: int = int(width)
        self.height: int = int(height)
        self.workspace_dir: Path = (
            Path(workspace_dir)
            if workspace_dir is not None
            else Path(tempfile.mkdtemp(prefix="patchwork_pack_example_"))
        )
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.layers: list[dict[str, Any]] = [
            {
                "id": "layer_bg",
                "name": "Background",
                "kind": "raster",
                "visible": True,
                "opacity": 1.0,
                "mask_coverage": 1.0,
                "effects": [],
            },
            {
                "id": "layer_hero",
                "name": "HeroSubject",
                "kind": "subject",
                "visible": True,
                "opacity": 1.0,
                "mask_coverage": 0.86,
                "effects": [],
            },
        ]
        self.active_layer_id: str = "layer_hero"
        self.publish_log: list[dict[str, Any]] = []

        # Deterministic fault/drift injection knobs for tests & demos
        self.simulated_ocr_layer_count_offset: int = 0
        self.fail_p0_select_subject: bool = False
        self.p0_select_subject_confidence: float = 0.96
        self.simulated_mask_coverage: float | None = None

        self._snapshots: dict[str, dict[str, Any]] = {}
        self._snapshot_seq: int = 0
        self._layer_seq: int = 2

    def _find_layer(self, layer_id: str | None) -> dict[str, Any] | None:
        target = layer_id or self.active_layer_id
        for layer in self.layers:
            if layer["id"] == target or layer["name"] == target:
                return layer
        return None

    def get_document(self) -> dict[str, Any]:
        with self._lock:
            active = self._find_layer(self.active_layer_id)
            return {
                "ok": True,
                "doc_id": self.doc_id,
                "width": self.width,
                "height": self.height,
                "active_layer_id": self.active_layer_id,
                "active_layer": copy.deepcopy(active) if active is not None else None,
                "layer_count": len(self.layers),
                "layers": copy.deepcopy(self.layers),
                "published_count": len(self.publish_log),
            }

    def get_visual_ocr_observation(self) -> dict[str, Any]:
        with self._lock:
            observed_count = max(0, len(self.layers) + int(self.simulated_ocr_layer_count_offset))
            return {
                "ok": True,
                "doc_id": self.doc_id,
                "layer_count": observed_count,
                "active_layer_id": self.active_layer_id,
            }

    def add_layer(
        self,
        *,
        name: str = "NewLayer",
        kind: str = "raster",
        visible: bool = True,
        opacity: float = 1.0,
        mask_coverage: float = 1.0,
        layer_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._layer_seq += 1
            lid = (layer_id or "").strip() or f"layer_{self._layer_seq:02d}"
            layer = {
                "id": lid,
                "name": str(name).strip() or lid,
                "kind": str(kind).strip() or "raster",
                "visible": bool(visible),
                "opacity": max(0.0, min(1.0, float(opacity))),
                "mask_coverage": max(0.0, min(1.0, float(mask_coverage))),
                "effects": [],
            }
            self.layers.append(layer)
            self.active_layer_id = lid
            return {
                "ok": True,
                "id": lid,
                "layer_id": lid,
                "layer": copy.deepcopy(layer),
                "layer_count": len(self.layers),
            }

    def select_subject(
        self,
        *,
        layer_id: str | None = None,
        via_fallback: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if not via_fallback and self.fail_p0_select_subject:
                return {
                    "ok": False,
                    "execution_status": "not_applied",
                    "reason": "P0_NATIVE_SELECT_SUBJECT_UNAVAILABLE",
                    "confidence": 0.0,
                }
            layer = self._find_layer(layer_id)
            if layer is None:
                return {
                    "ok": False,
                    "reason": f"LAYER_NOT_FOUND:{layer_id or self.active_layer_id}",
                    "confidence": 0.0,
                }
            self.active_layer_id = str(layer["id"])
            coverage = (
                float(self.simulated_mask_coverage)
                if self.simulated_mask_coverage is not None
                else float(layer.get("mask_coverage", 0.85))
            )
            layer["mask_coverage"] = max(0.0, min(1.0, coverage))
            conf = 0.78 if via_fallback else float(self.p0_select_subject_confidence)
            return {
                "ok": True,
                "id": layer["id"],
                "layer_id": layer["id"],
                "mask": {"coverage": layer["mask_coverage"]},
                "confidence": conf,
                "channel": "p2_local_cv_fallback" if via_fallback else "p0_native_api",
            }

    def add_drop_shadow(
        self,
        *,
        layer_id: str | None = None,
        radius: float = 12.0,
        opacity: float = 0.65,
        offset_x: int = 0,
        offset_y: int = 6,
    ) -> dict[str, Any]:
        with self._lock:
            layer = self._find_layer(layer_id)
            if layer is None:
                return {"ok": False, "reason": f"LAYER_NOT_FOUND:{layer_id or self.active_layer_id}"}
            effect = {
                "type": "drop_shadow",
                "radius": float(radius),
                "opacity": max(0.0, min(1.0, float(opacity))),
                "offset_x": int(offset_x),
                "offset_y": int(offset_y),
            }
            effects = layer.setdefault("effects", [])
            effects.append(effect)
            return {
                "ok": True,
                "id": layer["id"],
                "layer_id": layer["id"],
                "effect": copy.deepcopy(effect),
                "effect_count": len(effects),
            }

    def export_png(
        self,
        *,
        path: str | Path | None = None,
        output_dir: str | Path | None = None,
        filename: str | None = None,
        width: int | None = None,
        height: int | None = None,
        layer_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            w = max(1, int(width if width is not None else self.width))
            h = max(1, int(height if height is not None else self.height))
            if path is not None and str(path).strip():
                candidate = Path(str(path))
                out_path = candidate if candidate.is_absolute() else (self.workspace_dir / candidate)
            else:
                base_dir = Path(str(output_dir)) if output_dir else self.workspace_dir
                if not base_dir.is_absolute():
                    base_dir = self.workspace_dir / base_dir
                fname = (filename or f"{self.doc_id}_{w}x{h}.png").strip()
                out_path = base_dir / fname

            layer = self._find_layer(layer_id)
            has_shadow = bool(layer and any(e.get("type") == "drop_shadow" for e in layer.get("effects", [])))
            rgb = (36, 98, 170) if has_shadow else (64, 128, 196)
            resolved, raw_bytes = write_minimal_png(out_path, w, h, rgb=rgb)
            return {
                "ok": True,
                "path": str(resolved),
                "file": {"exists": True, "size_bytes": len(raw_bytes)},
                "image": {"width": w, "height": h},
                "raw_bytes": raw_bytes,
            }

    def publish(
        self,
        *,
        channel: str = "cdn",
        paths: list[str] | None = None,
        title: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            entry = {
                "publish_id": f"pub_{uuid.uuid4().hex[:8]}",
                "doc_id": self.doc_id,
                "channel": str(channel).strip() or "cdn",
                "title": str(title).strip() or self.doc_id,
                "paths": [str(p) for p in (paths or [])],
            }
            self.publish_log.append(entry)
            return {
                "ok": True,
                "publish_id": entry["publish_id"],
                "published_count": len(self.publish_log),
                "entry": copy.deepcopy(entry),
            }

    def take_snapshot(self) -> str:
        with self._lock:
            self._snapshot_seq += 1
            snap_id = f"snap_{self._snapshot_seq:04d}_{uuid.uuid4().hex[:6]}"
            self._snapshots[snap_id] = {
                "doc_id": self.doc_id,
                "width": self.width,
                "height": self.height,
                "active_layer_id": self.active_layer_id,
                "layers": copy.deepcopy(self.layers),
                "publish_log": copy.deepcopy(self.publish_log),
                "layer_seq": self._layer_seq,
            }
            return snap_id

    def restore_snapshot(self, snapshot_id: str) -> bool:
        with self._lock:
            snap = self._snapshots.get(snapshot_id)
            if snap is None:
                return False
            self.doc_id = str(snap["doc_id"])
            self.width = int(snap["width"])
            self.height = int(snap["height"])
            self.active_layer_id = str(snap["active_layer_id"])
            self.layers = copy.deepcopy(snap["layers"])
            self.publish_log = copy.deepcopy(snap["publish_log"])
            self._layer_seq = int(snap["layer_seq"])
            return True


class StudioBridge:
    """In-proc and optional loopback HTTP JSON-RPC bridge implementing ``BridgeTransportProtocol``."""

    def __init__(self, app: StudioCanvasApp | None = None) -> None:
        self.app: StudioCanvasApp = app if app is not None else StudioCanvasApp()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._address: tuple[str, int] | None = None

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params or {})
        if method == "document.get":
            return self.app.get_document()
        if method == "document.visual_ocr":
            return self.app.get_visual_ocr_observation()
        if method == "layer.add":
            return self.app.add_layer(
                name=str(payload.get("name", "NewLayer")),
                kind=str(payload.get("kind", "raster")),
                visible=bool(payload.get("visible", True)),
                opacity=float(payload.get("opacity", 1.0)),
                mask_coverage=float(payload.get("mask_coverage", 1.0)),
                layer_id=payload.get("layer_id"),
            )
        if method == "subject.select":
            return self.app.select_subject(
                layer_id=payload.get("layer_id"),
                via_fallback=bool(payload.get("via_fallback", False)),
            )
        if method == "effect.add_drop_shadow":
            return self.app.add_drop_shadow(
                layer_id=payload.get("layer_id"),
                radius=float(payload.get("radius", 12.0)),
                opacity=float(payload.get("opacity", 0.65)),
                offset_x=int(payload.get("offset_x", 0)),
                offset_y=int(payload.get("offset_y", 6)),
            )
        if method == "document.export":
            return self.app.export_png(
                path=payload.get("path"),
                output_dir=payload.get("output_dir"),
                filename=payload.get("filename"),
                width=int(payload["width"]) if payload.get("width") is not None else None,
                height=int(payload["height"]) if payload.get("height") is not None else None,
                layer_id=payload.get("layer_id"),
            )
        if method == "document.publish":
            raw_paths = payload.get("paths")
            paths_list = [str(p) for p in raw_paths] if isinstance(raw_paths, list) else []
            return self.app.publish(
                channel=str(payload.get("channel", "cdn")),
                paths=paths_list,
                title=str(payload.get("title", "")),
            )
        if method == "snapshot.take":
            return {"ok": True, "snapshot_id": self.app.take_snapshot()}
        if method == "snapshot.restore":
            sid = str(payload.get("snapshot_id", ""))
            return {"ok": self.app.restore_snapshot(sid), "snapshot_id": sid}
        return {"ok": False, "reason": f"UNKNOWN_RPC_METHOD:{method}"}

    def take_snapshot(self) -> str:
        return self.app.take_snapshot()

    def restore_snapshot(self, snapshot_id: str) -> bool:
        return self.app.restore_snapshot(snapshot_id)

    def start_http_server(self, host: str = "127.0.0.1", port: int = 0) -> tuple[str, int]:
        """Start a lightweight loopback HTTP JSON-RPC 2.0 server (Blender/PS/AE bridge pattern)."""
        if self._server is not None and self._address is not None:
            return self._address

        bridge = self

        class _RpcHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                req_id: Any = None
                try:
                    msg = json.loads(raw_body.decode("utf-8"))
                    req_id = msg.get("id")
                    method = str(msg.get("method") or "")
                    rpc_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    res = bridge.call(method, rpc_params)
                    # Strip non-JSON binary bytes before HTTP serialization
                    if "raw_bytes" in res:
                        res = {k: v for k, v in res.items() if k != "raw_bytes"}
                    body = json.dumps(
                        {"jsonrpc": "2.0", "id": req_id, "result": res},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = 200
                except Exception as exc:  # noqa: BLE001
                    body = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32000, "message": f"{type(exc).__name__}:{exc}"},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = 500
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer((host, int(port)), _RpcHandler)
        bound_host, bound_port = server.server_address[0], int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="studio-bridge-rpc",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        self._address = (str(bound_host), bound_port)
        return self._address

    def stop_http_server(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        self._address = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def close(self) -> None:
        self.stop_http_server()


class HttpStudioBridgeClient:
    """Loopback HTTP JSON-RPC 2.0 client implementing ``BridgeTransportProtocol``."""

    def __init__(self, host: str, port: int, *, timeout_s: float = 5.0) -> None:
        self.url: str = f"http://{host}:{int(port)}/rpc"
        self.timeout_s: float = float(timeout_s)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._req_seq: int = 0

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._req_seq += 1
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self._req_seq,
                "method": method,
                "params": dict(params or {}),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with self._opener.open(req, timeout=self.timeout_s) as resp:
            raw = resp.read().decode("utf-8")
        decoded = json.loads(raw)
        if "error" in decoded:
            return {"ok": False, "reason": str(decoded["error"].get("message", "RPC_ERROR"))}
        result = decoded.get("result")
        return dict(result) if isinstance(result, dict) else {"ok": True, "value": result}

    def close(self) -> None:
        return None


__all__ = [
    "HttpStudioBridgeClient",
    "PNG_SIGNATURE",
    "StudioBridge",
    "StudioCanvasApp",
    "encode_minimal_png",
    "inspect_png_header",
    "write_minimal_png",
]
