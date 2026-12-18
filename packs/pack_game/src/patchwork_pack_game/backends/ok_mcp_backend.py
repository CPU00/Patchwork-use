"""Generic loopback-only Streamable HTTP JSON-RPC 2.0 + SSE backend for ok-script MCP servers."""

from __future__ import annotations

import atexit
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import time
from typing import IO, Any
from urllib import error as url_error
from urllib import request as url_request
from urllib.parse import urlsplit
import weakref

from PIL import Image

from ..capture import TimestampedFrame
from ..profile import BackendConfig
from .protocol import BackendTaskResult

MCP_PROTOCOL_VERSION = "2025-03-26"
TERMINAL_RUN_STATES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})


def _assert_loopback_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError(f"Refusing non-loopback MCP endpoint URL: {url!r}")


def parse_mcp_http_body(raw: str, content_type: str = "") -> dict[str, Any]:
    """Parse either ``application/json`` or ``text/event-stream`` (SSE) MCP HTTP response."""
    text = raw.strip()
    if not text:
        return {}
    ct = (content_type or "").lower()
    if "text/event-stream" in ct or text.startswith("event:") or text.startswith("data:"):
        parsed_events: list[dict[str, Any]] = []
        data_buf: list[str] = []
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("data:"):
                chunk = stripped[5:].strip()
                if chunk and chunk != "[DONE]":
                    data_buf.append(chunk)
            elif not stripped and data_buf:
                joined = "\n".join(data_buf)
                data_buf.clear()
                try:
                    obj = json.loads(joined)
                    if isinstance(obj, dict):
                        parsed_events.append(obj)
                except json.JSONDecodeError:
                    pass
        if data_buf:
            try:
                obj = json.loads("\n".join(data_buf))
                if isinstance(obj, dict):
                    parsed_events.append(obj)
            except json.JSONDecodeError:
                pass
        for ev in reversed(parsed_events):
            if "result" in ev or "error" in ev:
                return ev
        if parsed_events:
            return parsed_events[-1]
        raise RuntimeError(f"ok_mcp SSE response contained no JSON-RPC payload: {text[:200]}")
    obj = json.loads(text)
    if not isinstance(obj, dict):
        return {"result": obj}
    return obj


def _cleanup_backend_weak(ref: weakref.ReferenceType[OkMcpBackend]) -> None:
    inst = ref()
    if inst is not None:
        try:
            inst.detach()
        except Exception:  # noqa: BLE001
            pass


class OkMcpBackend:
    """Loopback Streamable HTTP MCP client for any ``ok-script`` MCP server."""

    kind: str = "ok_mcp"

    def __init__(
        self,
        *,
        name: str = "ok_mcp",
        config: BackendConfig | None = None,
        endpoint_url: str = "",
        bearer_token: str = "",
        timeout_s: float = 10.0,
        stop_poll_timeout_s: float = 10.0,
        python_executable: str | Path | None = None,
        project_dir: str | Path | None = None,
        config_target: str = "src.config:config",
        port: int = 8765,
        log_dir: str | Path | None = None,
        dry_run: bool = False,
    ) -> None:
        if config is not None:
            name = config.name or name
            endpoint_url = config.endpoint_url or endpoint_url
            bearer_token = config.bearer_token or bearer_token
            timeout_s = float(config.timeout_s)
            if "python_executable" in config.extra:
                python_executable = str(config.extra["python_executable"])
            if "project_dir" in config.extra:
                project_dir = str(config.extra["project_dir"])
            if "config_target" in config.extra:
                config_target = str(config.extra["config_target"])
            if "port" in config.extra:
                port = int(config.extra["port"])
            if "log_dir" in config.extra:
                log_dir = str(config.extra["log_dir"])
            if "dry_run" in config.extra:
                dry_run = bool(config.extra["dry_run"])

        self.name: str = name
        self.endpoint_url: str = endpoint_url
        self.bearer_token: str = bearer_token
        self.timeout_s: float = max(0.5, float(timeout_s))
        self.stop_poll_timeout_s: float = max(0.5, float(stop_poll_timeout_s))
        self.python_executable: Path | None = Path(python_executable) if python_executable else None
        self.project_dir: Path | None = Path(project_dir) if project_dir else None
        self.config_target: str = config_target
        self.port: int = int(port)
        self.log_dir: Path | None = Path(log_dir) if log_dir else None

        self._dry_run: bool = bool(dry_run)
        self._attached: bool = False
        self._req_seq: int = 0
        self._frame_seq: int = 0
        self._session_id: str = ""
        self._session_url: str = ""
        self._session_initialized: bool = False
        self._active_task: str = ""
        self._active_run_id: str = ""
        self._proc: subprocess.Popen[Any] | None = None
        self._proc_log_fh: IO[Any] | None = None
        atexit.register(_cleanup_backend_weak, weakref.ref(self))

    def launch_subprocess(self) -> dict[str, Any]:
        """Launch an ``ok-script`` MCP server using explicit caller-supplied python and project_dir."""
        if self.python_executable is None or not self.python_executable.is_file():
            return {"ok": False, "reason": "python_executable_not_found"}
        if self.project_dir is None or not self.project_dir.is_dir():
            return {"ok": False, "reason": "project_dir_not_found"}
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        stdout_target: Any = subprocess.DEVNULL
        log_path_str = ""
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / f"ok_mcp_{self.name}_{self.port}.log"
            self._close_log_fh()
            self._proc_log_fh = log_path.open("a", encoding="utf-8")
            stdout_target = self._proc_log_fh
            log_path_str = str(log_path)
        cmd = [
            str(self.python_executable),
            "-B",
            "-m",
            "ok.cli",
            "mcp",
            "-c",
            self.config_target,
            "--port",
            str(self.port),
        ]
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self.project_dir),
            env=env,
            stdout=stdout_target,
            stderr=subprocess.STDOUT,
        )
        return {"ok": True, "pid": self._proc.pid, "cmd": cmd, "log_file": log_path_str}

    def _close_log_fh(self) -> None:
        if self._proc_log_fh is not None:
            try:
                self._proc_log_fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._proc_log_fh = None

    def terminate_subprocess(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self._close_log_fh()

    def _post_jsonrpc(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        include_session: bool = True,
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        _assert_loopback_url(url)
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if include_session and self._session_id:
            headers["Mcp-Session-Id"] = self._session_id

        req = url_request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with url_request.urlopen(req, timeout=self.timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw = resp.read().decode("utf-8", errors="replace")
        except url_error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"ok_mcp HTTP {exc.code}: {detail}") from exc

        doc = parse_mcp_http_body(raw, resp_headers.get("content-type", "")) if raw.strip() else {}
        return status, resp_headers, doc

    def _ensure_session(self, url: str) -> None:
        if self._session_initialized and self._session_url == url:
            return
        self._session_id = ""
        self._session_url = url
        self._req_seq += 1
        init_payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._req_seq,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "patchwork-pack-game", "version": "0.1.0"},
            },
        }
        try:
            _, resp_headers, doc = self._post_jsonrpc(url, init_payload, include_session=False)
        except (RuntimeError, OSError):
            self._session_initialized = True
            return

        sid = resp_headers.get("mcp-session-id", "").strip()
        if sid:
            self._session_id = sid

        if "error" in doc and doc["error"] is not None:
            self._session_initialized = True
            return

        notif_payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }
        try:
            self._post_jsonrpc(url, notif_payload, include_session=True)
        except RuntimeError:
            pass
        self._session_initialized = True

    def _call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        if not self.endpoint_url:
            raise RuntimeError("ok_mcp endpoint_url is not configured")
        _assert_loopback_url(self.endpoint_url)
        self._ensure_session(self.endpoint_url)

        self._req_seq += 1
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._req_seq,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": dict(arguments or {})},
        }
        _, _, doc = self._post_jsonrpc(self.endpoint_url, payload, include_session=True)
        if "error" in doc and doc["error"] is not None:
            raise RuntimeError(f"ok_mcp JSON-RPC error: {doc['error']}")
        result = doc.get("result")
        if isinstance(result, dict):
            if result.get("isError"):
                content = result.get("content")
                if isinstance(content, list) and content and isinstance(content[0], dict):
                    err_txt = str(content[0].get("text", result))
                else:
                    err_txt = str(result)
                raise RuntimeError(f"ok_mcp tool {tool_name} error: {err_txt}")
            if "structuredContent" in result and result["structuredContent"] is not None:
                sc = result["structuredContent"]
                if isinstance(sc, dict) and set(sc.keys()) == {"result"}:
                    return sc["result"]
                return sc
            content = result.get("content")
            if isinstance(content, list) and content and isinstance(content[0], dict) and "text" in content[0]:
                try:
                    return json.loads(str(content[0]["text"]))
                except json.JSONDecodeError:
                    return str(content[0]["text"])
        return result

    def attach(self, *, dry_run: bool = False) -> dict[str, Any]:
        self._dry_run = bool(dry_run or self._dry_run)
        if self._dry_run:
            self._attached = True
            return {"ok": True, "backend": self.name, "kind": self.kind, "dry_run": True}
        try:
            tasks = self.list_tasks()
            self._attached = True
            return {
                "ok": True,
                "backend": self.name,
                "kind": self.kind,
                "dry_run": False,
                "endpoint_url": self.endpoint_url,
                "session_id": self._session_id,
                "task_count": len(tasks),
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
        self.terminate_subprocess()
        self._attached = False

    def health(self) -> dict[str, Any]:
        return {
            "ok": self._attached or self._dry_run,
            "backend": self.name,
            "kind": self.kind,
            "attached": self._attached,
            "dry_run": self._dry_run,
            "endpoint_url": self.endpoint_url,
            "session_id": self._session_id,
            "active_task": self._active_task,
            "pid": self._proc.pid if self._proc is not None else None,
        }

    def list_tasks(self) -> list[str]:
        if self._dry_run:
            return ["DailyTask", "AutoCombatTask", "CollectRewardTask"]
        res = self._call_tool("list_tasks", {})
        if isinstance(res, dict) and "result" in res:
            res = res["result"]
        if isinstance(res, list):
            names: list[str] = []
            for item in res:
                if isinstance(item, dict):
                    nm = str(item.get("name") or item.get("task_id") or "")
                    if nm:
                        names.append(nm)
                elif isinstance(item, str) and item:
                    names.append(item)
            return names
        return []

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
            self._active_run_id = ""
            self._active_task = ""
            return BackendTaskResult(
                ok=True,
                backend=self.name,
                task_name=task_name,
                state="succeeded",
                duration_ms=(time.monotonic() - t0) * 1000.0,
                data={"run_id": run_id, "dry_run": True, "params": dict(params or {})},
            )

        try:
            started = self._call_tool(
                "run_named_task",
                {"task_name": task_name, "config_overrides": dict(params or {})},
            )
            run_id = str(started.get("run_id", "")) if isinstance(started, dict) else ""
            self._active_run_id = run_id

            status: dict[str, Any] = dict(started) if isinstance(started, dict) else {}
            if run_id and str(status.get("state", "")) not in TERMINAL_RUN_STATES:
                deadline = time.monotonic() + max(0.2, float(timeout_s))
                while time.monotonic() < deadline:
                    polled = self._call_tool("get_run_status", {"run_id": run_id})
                    if isinstance(polled, dict):
                        status = polled
                        if str(status.get("state", "")) in TERMINAL_RUN_STATES:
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
            ok = final_state == "succeeded"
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
            return {"ok": True, "stopped_task": prev, "state": "cancelled", "dry_run": self._dry_run}

        status = self._call_tool("stop_task", {"run_id": run_id})
        deadline = time.monotonic() + self.stop_poll_timeout_s
        while (
            isinstance(status, dict)
            and str(status.get("state", "")) not in TERMINAL_RUN_STATES
            and time.monotonic() < deadline
        ):
            time.sleep(0.1)
            status = self._call_tool("get_run_status", {"run_id": run_id})

        self._active_task = ""
        self._active_run_id = ""
        return {"ok": True, "stopped_task": prev, "run_id": run_id, "status": status, "dry_run": False}

    def grab_frame(self) -> TimestampedFrame | None:
        self._frame_seq += 1
        if self._dry_run:
            img = Image.new("RGB", (64, 36), color=(20, 24, 30))
            return TimestampedFrame(
                frame_id=self._frame_seq,
                timestamp_ns=time.time_ns(),
                width=img.width,
                height=img.height,
                image=img,
                source=f"{self.name}:dry_run",
            )
        res = self._call_tool("grab_frame_som", {})
        if not isinstance(res, dict) or not res.get("image_b64"):
            return None
        raw = base64.b64decode(str(res["image_b64"]))
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        boxes = res.get("boxes")
        return TimestampedFrame(
            frame_id=self._frame_seq,
            timestamp_ns=time.time_ns(),
            width=img.width,
            height=img.height,
            image=img,
            source=f"{self.name}:mcp",
            metadata={"som_boxes": list(boxes) if isinstance(boxes, list) else []},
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
            res = self._call_tool("send_input", {"kind": kind, "params": payload_params})
            ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
            return {"ok": ok, "kind": kind, "raw": res, "dry_run": False}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "kind": kind, "error": str(exc), "dry_run": False}


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "OkMcpBackend",
    "TERMINAL_RUN_STATES",
    "parse_mcp_http_body",
]
