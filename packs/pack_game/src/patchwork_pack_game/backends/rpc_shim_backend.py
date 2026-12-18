"""Uniform 8-method loopback-only JSON-RPC 2.0 backend for generic external game runners."""

from __future__ import annotations

import base64
import io
import json
import time
from typing import Any
from urllib import error as url_error
from urllib import request as url_request
from urllib.parse import urlsplit

from PIL import Image

from ..capture import TimestampedFrame
from ..profile import BackendConfig
from .protocol import BackendTaskResult

RPC_SHIM_METHODS: tuple[str, ...] = (
    "health",
    "list_tasks",
    "run_task",
    "poll_task",
    "stop_task",
    "grab_frame",
    "send_input",
    "get_state",
)

TERMINAL_TASK_STATES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})


def _assert_loopback_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError(f"Refusing non-loopback RPC shim URL: {url!r}")


class GenericRpcShimBackend:
    """Uniform 8-method loopback JSON-RPC 2.0 client with optional Bearer auth and dry-run mode."""

    kind: str = "rpc_shim"

    def __init__(
        self,
        *,
        name: str = "rpc_shim",
        config: BackendConfig | None = None,
        endpoint_url: str = "http://127.0.0.1:18765/rpc",
        bearer_token: str = "",
        timeout_s: float = 10.0,
        dry_run: bool = False,
    ) -> None:
        if config is not None:
            name = config.name or name
            endpoint_url = config.endpoint_url or endpoint_url
            bearer_token = config.bearer_token or bearer_token
            timeout_s = float(config.timeout_s)
            if "dry_run" in config.extra:
                dry_run = bool(config.extra["dry_run"])

        self.name: str = name
        self.endpoint_url: str = endpoint_url
        self.bearer_token: str = bearer_token
        self.timeout_s: float = max(0.5, float(timeout_s))
        self._dry_run: bool = bool(dry_run)
        self._attached: bool = False
        self._req_seq: int = 0
        self._frame_seq: int = 0
        self._active_task: str = ""
        self._active_run_id: str = ""

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        _assert_loopback_url(self.endpoint_url)
        self._req_seq += 1
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self._req_seq,
                "method": method,
                "params": dict(params or {}),
            }
        ).encode("utf-8")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        req = url_request.Request(self.endpoint_url, data=body, headers=headers, method="POST")
        try:
            with url_request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except url_error.HTTPError as exc:
            raise RuntimeError(f"rpc_shim HTTP {exc.code}: {exc.reason}") from exc
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            return doc
        if "error" in doc and doc["error"] is not None:
            raise RuntimeError(f"rpc_shim JSON-RPC error: {doc['error']}")
        return doc.get("result")

    def attach(self, *, dry_run: bool = False) -> dict[str, Any]:
        self._dry_run = bool(dry_run or self._dry_run)
        if self._dry_run:
            self._attached = True
            return {"ok": True, "backend": self.name, "kind": self.kind, "dry_run": True}
        try:
            health_res = self._rpc("health")
            self._attached = True
            return {
                "ok": True,
                "backend": self.name,
                "kind": self.kind,
                "dry_run": False,
                "health": health_res,
            }
        except Exception as exc:  # noqa: BLE001
            self._attached = False
            return {"ok": False, "backend": self.name, "kind": self.kind, "error": str(exc)}

    def detach(self) -> None:
        if not self._dry_run and self._active_run_id:
            try:
                self.stop_task()
            except Exception:  # noqa: BLE001
                pass
        self._attached = False

    def health(self) -> dict[str, Any]:
        if self._dry_run:
            return {
                "ok": True,
                "backend": self.name,
                "kind": self.kind,
                "attached": self._attached,
                "dry_run": True,
            }
        try:
            res = self._rpc("health")
            return {
                "ok": True,
                "backend": self.name,
                "kind": self.kind,
                "attached": self._attached,
                "dry_run": False,
                "remote": res,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "backend": self.name,
                "kind": self.kind,
                "attached": self._attached,
                "dry_run": False,
                "error": str(exc),
            }

    def list_tasks(self) -> list[str]:
        if self._dry_run:
            return ["default_daily", "default_combat", "dismiss_popups"]
        res = self._rpc("list_tasks")
        if isinstance(res, list):
            names: list[str] = []
            for item in res:
                if isinstance(item, dict):
                    nm = str(item.get("name") or item.get("id") or "")
                    if nm:
                        names.append(nm)
                elif isinstance(item, str) and item:
                    names.append(item)
            return names
        return []

    def poll_task(self, run_id: str | None = None) -> dict[str, Any]:
        rid = run_id or self._active_run_id
        if self._dry_run or not rid:
            return {"run_id": rid, "state": "succeeded", "dry_run": self._dry_run}
        res = self._rpc("poll_task", {"run_id": rid})
        return res if isinstance(res, dict) else {"run_id": rid, "raw": res}

    def get_state(self) -> dict[str, Any]:
        if self._dry_run:
            return {"screen": "lobby", "dry_run": True}
        res = self._rpc("get_state")
        return res if isinstance(res, dict) else {"raw": res}

    def run_task(
        self,
        task_name: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 60.0,
    ) -> BackendTaskResult:
        t0 = time.monotonic()
        self._active_task = task_name
        if self._dry_run:
            run_id = f"dry_{int(time.time() * 1000)}"
            self._active_task = ""
            self._active_run_id = ""
            return BackendTaskResult(
                ok=True,
                backend=self.name,
                task_name=task_name,
                state="succeeded",
                duration_ms=(time.monotonic() - t0) * 1000.0,
                data={"run_id": run_id, "dry_run": True, "params": dict(params or {})},
            )

        try:
            res = self._rpc("run_task", {"task_name": task_name, "params": dict(params or {})})
            run_id = str(res.get("run_id", "")) if isinstance(res, dict) else ""
            self._active_run_id = run_id

            status: dict[str, Any] = dict(res) if isinstance(res, dict) else {}
            if run_id and str(status.get("state", "")) not in TERMINAL_TASK_STATES:
                deadline = time.monotonic() + max(0.2, float(timeout_s))
                while time.monotonic() < deadline:
                    polled = self.poll_task(run_id)
                    status = polled
                    if str(status.get("state", "")) in TERMINAL_TASK_STATES:
                        break
                    time.sleep(0.1)
                else:
                    stop_res = self.stop_task()
                    status = {
                        "run_id": run_id,
                        "state": "cancelled",
                        "timed_out": True,
                        "stop": stop_res,
                    }

            final_state = str(status.get("state", "succeeded"))
            ok = final_state == "succeeded" and bool(status.get("ok", True))
            self._active_task = ""
            self._active_run_id = ""
            return BackendTaskResult(
                ok=ok,
                backend=self.name,
                task_name=task_name,
                state=final_state,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                data={"run_id": run_id, "status": status},
                error="" if ok else str(status.get("error", final_state)),
            )
        except Exception as exc:  # noqa: BLE001
            self._active_task = ""
            self._active_run_id = ""
            return BackendTaskResult(
                ok=False,
                backend=self.name,
                task_name=task_name,
                state="failed",
                duration_ms=(time.monotonic() - t0) * 1000.0,
                error=str(exc),
            )

    def stop_task(self) -> dict[str, Any]:
        prev = self._active_task
        run_id = self._active_run_id
        if self._dry_run or not run_id:
            self._active_task = ""
            self._active_run_id = ""
            return {"ok": True, "stopped_task": prev, "dry_run": self._dry_run}
        res = self._rpc("stop_task", {"run_id": run_id})
        self._active_task = ""
        self._active_run_id = ""
        return {"ok": True, "stopped_task": prev, "run_id": run_id, "raw": res, "dry_run": False}

    def grab_frame(self) -> TimestampedFrame | None:
        self._frame_seq += 1
        if self._dry_run:
            img = Image.new("RGB", (64, 36), color=(18, 22, 28))
            return TimestampedFrame(
                frame_id=self._frame_seq,
                timestamp_ns=time.time_ns(),
                width=img.width,
                height=img.height,
                image=img,
                source=f"{self.name}:dry_run",
            )
        res = self._rpc("grab_frame")
        if not isinstance(res, dict) or not res.get("image_b64"):
            return None
        img = Image.open(io.BytesIO(base64.b64decode(str(res["image_b64"])))).convert("RGB")
        return TimestampedFrame(
            frame_id=self._frame_seq,
            timestamp_ns=time.time_ns(),
            width=img.width,
            height=img.height,
            image=img,
            source=self.name,
            metadata={"boxes": list(res.get("boxes") or [])},
        )

    def send_input(
        self,
        kind: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload_params = dict(params or {})
        if self._dry_run:
            return {"ok": True, "kind": kind, "params": payload_params, "dry_run": True}
        try:
            res = self._rpc("send_input", {"kind": kind, "params": payload_params})
            ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
            return {"ok": ok, "kind": kind, "raw": res, "dry_run": False}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "kind": kind, "error": str(exc), "dry_run": False}


__all__ = [
    "GenericRpcShimBackend",
    "RPC_SHIM_METHODS",
    "TERMINAL_TASK_STATES",
]
