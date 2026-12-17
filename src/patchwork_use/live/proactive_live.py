"""Persistent long-lived ``gemini-4-live`` Proactive Video + ``NON_BLOCKING`` Tool Calling session.

Uses ``google-genai >= 3.1.0`` ``v1beta`` Live API primitives:
- ``types.ProactivityConfig(proactive_audio=True, proactive_video=True)``
- ``types.SessionResumptionConfig(handle=...)``
- ``types.RealtimeInputConfig(turn_coverage=types.TurnCoverage.TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO)``
- ``types.FunctionDeclaration(..., behavior=types.Behavior.NON_BLOCKING)``

Runs a dedicated daemon thread with its own ``asyncio`` event loop so callers can
drive the persistent WebSocket from synchronous code via thread-safe methods:
``start()``, ``push_video_frame()``, ``send_directive()``, ``drain_events()``,
``get_stats()``, and ``stop()``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import inspect
import json
from pathlib import Path
import threading
import time
from typing import Any, Literal

from ..core.config import ApiKeyResolver, KeyTier, mask_key, normalize_proxy_env, resolve_api_key

ProactiveEventKind = Literal[
    "transcript",
    "tool_call",
    "anomaly_flagged",
    "stage_done",
    "resumption_handle",
    "error",
]


@dataclass(slots=True)
class ProactiveEvent:
    """Thread-safe event emitted by ``GeminiLiveProactiveSession``."""

    ts: float
    kind: ProactiveEventKind
    payload: dict[str, Any]


def build_v2_tool_declarations() -> list[Any]:
    """Build the 6 built-in ``NON_BLOCKING`` ``types.FunctionDeclaration`` tools for v2."""
    from google.genai import types  # type: ignore[import-not-found]

    specs: list[tuple[str, str, dict[str, Any]]] = [
        (
            "click_ui",
            "Click a UI element described visually on the current application screen.",
            {
                "type": "object",
                "properties": {
                    "target_desc": {
                        "type": "string",
                        "description": "Concise visual description of the UI element to click.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short rationale for clicking this element.",
                    },
                },
                "required": ["target_desc", "reason"],
            },
        ),
        (
            "press_key",
            "Press a keyboard key (e.g. ESC, SPACE, ENTER, F, TAB, W).",
            {
                "type": "object",
                "properties": {
                    "key_name": {
                        "type": "string",
                        "description": "Key name to press.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short rationale for pressing this key.",
                    },
                },
                "required": ["key_name", "reason"],
            },
        ),
        (
            "invoke_ok_skill",
            "Invoke a deterministic automation skill/routine on the active adapter.",
            {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": "Registered skill or task name.",
                    },
                    "timeout_s": {
                        "type": "number",
                        "description": "Maximum execution time in seconds.",
                    },
                },
                "required": ["skill_name", "timeout_s"],
            },
        ),
        (
            "query_truth_db",
            "Query the local backend truth database or telemetry snapshot for a topic.",
            {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "Topic or entity to query (e.g. state, items, tasks, login).",
                    },
                },
                "required": ["topic"],
            },
        ),
        (
            "flag_anomaly",
            "Flag a visual, protocol, or backend anomaly observed on screen.",
            {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": "string",
                        "description": "Severity level: LOW, MEDIUM, HIGH, or CRITICAL.",
                    },
                    "category": {
                        "type": "string",
                        "description": "Anomaly category (e.g. ui_freeze, rpc_error, desync, crash).",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Concise factual summary of the observed anomaly.",
                    },
                },
                "required": ["severity", "category", "summary"],
            },
        ),
        (
            "report_stage_complete",
            "Report that the current workflow stage has finished with a verdict and summary.",
            {
                "type": "object",
                "properties": {
                    "verdict": {
                        "type": "string",
                        "description": "Stage verdict (e.g. PASS, FAIL, BLOCKED).",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Concise summary of stage outcome and evidence.",
                    },
                },
                "required": ["verdict", "summary"],
            },
        ),
    ]

    return [
        types.FunctionDeclaration(
            name=name,
            description=desc,
            behavior=types.Behavior.NON_BLOCKING,
            parameters_json_schema=schema,
        )
        for name, desc, schema in specs
    ]


def _is_quota_or_api_error(exc: BaseException) -> bool:
    """Return True if ``exc`` represents a 429, quota, or Gemini API error eligible for free->paid fallback."""
    cls_name = type(exc).__name__.lower()
    mod_name = type(exc).__module__.lower()
    msg = str(exc).lower()
    if "genai" in mod_name and "error" in cls_name:
        return True
    tokens = (
        "429",
        "quota",
        "resource_exhausted",
        "resource exhausted",
        "rate limit",
        "ratelimit",
        "too many requests",
        "apierror",
        "api_error",
        "api error",
        "permission_denied",
        "unavailable",
        "503",
        "500",
        "403",
        "401",
    )
    return any(tok in msg or tok in cls_name for tok in tokens)


def _invoke_tool_handler(
    handler: Callable[..., Any],
    args: dict[str, Any],
) -> Any:
    """Call ``handler`` with either ``**args`` or a single ``args`` dict based on its signature."""
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return handler(**args)

    params = list(sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    if has_var_kw:
        return handler(**args)

    if len(params) == 1 and params[0].name not in args and params[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        return handler(args)

    return handler(**args)


class GeminiLiveProactiveSession:
    """Thread-safe persistent ``gemini-4-live`` Proactive Video + ``NON_BLOCKING`` Tool Calling session."""

    def __init__(
        self,
        *,
        model: str = "gemini-4-live",
        api_version: str = "v1beta",
        env_file: Path | None = None,
        usage_path: Path | None = None,
        max_fps: float = 1.5,
        default_tier: Literal["free", "paid"] = "free",
        fallback_to_paid: bool = True,
        client_factory: Callable[..., Any] | None = None,
        api_key_resolver: ApiKeyResolver | None = None,
        default_proxy: str | None = None,
        on_cancel_callback: Callable[[list[str]], None] | None = None,
    ) -> None:
        self.model = model
        self.api_version = api_version
        self.env_file = env_file
        self.usage_path = usage_path
        self.max_fps = max(0.05, float(max_fps))
        self.default_tier: KeyTier = default_tier
        self.fallback_to_paid = fallback_to_paid
        self._client_factory = client_factory
        self._api_key_resolver: ApiKeyResolver = (
            api_key_resolver if api_key_resolver is not None else resolve_api_key
        )
        self._default_proxy = default_proxy
        self._on_cancel_callback: Callable[[list[str]], None] | None = on_cancel_callback

        self._lock = threading.Lock()
        self._events: list[ProactiveEvent] = []
        self._frame_queue: deque[bytes] = deque(maxlen=4)
        self._directive_queue: deque[str] = deque()
        self._last_frame_push_t: float = 0.0

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._global_stop_async: asyncio.Event | None = None

        self._connected_evt = threading.Event()
        self._fatal_evt = threading.Event()
        self._stop_requested = threading.Event()

        self._system_instruction: str = ""
        self._tool_handlers: dict[str, Callable[..., dict[str, Any]]] = {}
        self._resumption_handle: str | None = None
        self._in_flight_tools: dict[str, asyncio.Task[Any]] = {}
        self._in_flight_cancel_events: dict[str, threading.Event] = {}

        self._connected: bool = False
        self._tier_used: KeyTier = default_tier
        self._fallback_reason: str = ""
        self._frames_sent: int = 0
        self._directives_sent: int = 0
        self._transcripts_count: int = 0
        self._tool_calls_count: int = 0
        self._anomalies_flagged: int = 0
        self._resumption_handles_seen: int = 0
        self._reconnects: int = 0
        self._last_error: str = ""
        self._key_masked: str = ""
        self._key_source: str = ""

    def get_cancel_event(self, fc_id: str) -> threading.Event | None:
        """Return the synchronous cancel ``threading.Event`` for an in-flight tool call, if any."""
        with self._lock:
            return self._in_flight_cancel_events.get(str(fc_id))

    def _emit_event(self, kind: ProactiveEventKind, payload: dict[str, Any]) -> None:
        ev = ProactiveEvent(ts=time.time(), kind=kind, payload=payload)
        with self._lock:
            self._events.append(ev)

    def _append_usage(self, usage_metadata: Any) -> None:
        if self.usage_path is None or usage_metadata is None:
            return
        with self._lock:
            tier_used = self._tier_used
            key_masked = self._key_masked
            key_source = self._key_source
        record: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "model": self.model,
            "tier": tier_used,
            "key_masked": key_masked,
            "key_source": key_source,
        }
        for field_name in (
            "prompt_token_count",
            "response_token_count",
            "candidates_token_count",
            "total_token_count",
        ):
            val = getattr(usage_metadata, field_name, None)
            if isinstance(val, int):
                record[field_name] = val
        try:
            self.usage_path.parent.mkdir(parents=True, exist_ok=True)
            with self.usage_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def _build_client(self, tier: KeyTier) -> tuple[Any, str, str]:
        try:
            api_key, source = self._api_key_resolver(tier, self.env_file)
        except RuntimeError:
            if self._client_factory is None:
                raise
            api_key, source = f"mock-{tier}-key", f"mock:{tier}"

        masked = mask_key(api_key)
        if self._client_factory is not None:
            client = self._client_factory(
                api_key=api_key,
                api_version=self.api_version,
                tier=tier,
            )
            return client, masked, source

        from google import genai  # type: ignore[import-not-found]

        client = genai.Client(
            api_key=api_key,
            http_options={"api_version": self.api_version},
        )
        return client, masked, source

    def _build_live_config(self) -> Any:
        from google.genai import types  # type: ignore[import-not-found]

        decls = build_v2_tool_declarations()
        kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
            "output_audio_transcription": types.AudioTranscriptionConfig(),
            "proactivity": types.ProactivityConfig(
                proactive_audio=True,
                proactive_video=True,
            ),
            "session_resumption": types.SessionResumptionConfig(
                handle=self._resumption_handle,
            ),
            "realtime_input_config": types.RealtimeInputConfig(
                turn_coverage=types.TurnCoverage.TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO,
            ),
            "tools": [types.Tool(function_declarations=decls)],
        }
        if self._system_instruction.strip():
            kwargs["system_instruction"] = types.Content(
                parts=[types.Part.from_text(text=self._system_instruction.strip())]
            )
        return types.LiveConnectConfig(**kwargs)

    def start(
        self,
        *,
        system_instruction: str = "",
        tool_handlers: dict[str, Callable[..., dict[str, Any]]] | None = None,
        connect_timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        """Start the background daemon thread and wait until the WebSocket session connects."""
        if self._thread is not None and self._thread.is_alive():
            stats = self.get_stats()
            return {"ok": bool(stats["connected"]), "already_running": True, **stats}

        normalize_proxy_env(self._default_proxy)
        self._system_instruction = system_instruction
        self._tool_handlers = dict(tool_handlers) if tool_handlers else {}
        self._stop_requested.clear()
        self._connected_evt.clear()
        self._fatal_evt.clear()
        with self._lock:
            self._connected = False
            self._tier_used = self.default_tier
            self._fallback_reason = ""
            self._last_error = ""

        self._thread = threading.Thread(
            target=self._thread_main,
            name="patchwork-proactive-live",
            daemon=True,
        )
        self._thread.start()

        deadline = time.monotonic() + max(0.1, float(connect_timeout_s))
        while time.monotonic() < deadline:
            if self._connected_evt.is_set() or self._fatal_evt.is_set():
                break
            self._connected_evt.wait(timeout=min(0.05, max(0.005, deadline - time.monotonic())))

        stats = self.get_stats()
        connected = bool(stats["connected"])
        if not connected and not stats["last_error"]:
            with self._lock:
                self._last_error = f"connect_timeout_after_{connect_timeout_s}s"
            stats = self.get_stats()
        return {"ok": connected, **stats}

    def _wake_sender(self) -> None:
        loop = self._loop
        wake = self._wake_event
        if loop is not None and wake is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    def push_video_frame(self, jpeg_bytes: bytes) -> bool:
        """Enqueue a JPEG video frame (rate-limited to ``max_fps``, drop-oldest queue size 4)."""
        if not jpeg_bytes or self._stop_requested.is_set():
            return False
        if self._thread is None or not self._thread.is_alive():
            return False

        now = time.monotonic()
        min_interval = 1.0 / self.max_fps
        with self._lock:
            if self._last_frame_push_t > 0.0 and (now - self._last_frame_push_t) < min_interval:
                return False
            self._last_frame_push_t = now
            self._frame_queue.append(bytes(jpeg_bytes))

        self._wake_sender()
        return True

    def send_directive(self, text: str) -> bool:
        """Push a live text directive on the already-open WebSocket without reconnecting."""
        cleaned = text.strip()
        if not cleaned or self._stop_requested.is_set():
            return False
        if self._thread is None or not self._thread.is_alive():
            return False

        with self._lock:
            self._directive_queue.append(cleaned)

        self._wake_sender()
        return True

    def drain_events(self) -> list[ProactiveEvent]:
        """Return and clear all queued ``ProactiveEvent`` items."""
        with self._lock:
            out = list(self._events)
            self._events.clear()
            return out

    def get_stats(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of session counters and state."""
        with self._lock:
            return {
                "connected": self._connected,
                "tier_used": self._tier_used,
                "fallback_reason": self._fallback_reason,
                "frames_sent": self._frames_sent,
                "directives_sent": self._directives_sent,
                "transcripts_count": self._transcripts_count,
                "tool_calls_count": self._tool_calls_count,
                "anomalies_flagged": self._anomalies_flagged,
                "resumption_handles_seen": self._resumption_handles_seen,
                "reconnects": self._reconnects,
                "last_error": self._last_error,
            }

    def stop(self, timeout_s: float = 8.0) -> dict[str, Any]:
        """Gracefully close the WebSocket session and join the background daemon thread."""
        self._stop_requested.set()
        loop = self._loop
        stop_async = self._global_stop_async
        wake = self._wake_event
        if loop is not None and not loop.is_closed():
            try:
                if stop_async is not None:
                    loop.call_soon_threadsafe(stop_async.set)
                if wake is not None:
                    loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout_s)))

        with self._lock:
            self._connected = False
        return {"ok": True, **self.get_stats()}

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._session_supervisor())
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._connected = False
                self._last_error = err_msg
            self._emit_event("error", {"error": err_msg})
            self._fatal_evt.set()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:  # noqa: BLE001
                pass
            loop.close()
            self._loop = None

    async def _run_tool_call(self, session: Any, fc: Any) -> None:
        from google.genai import types  # type: ignore[import-not-found]

        fc_id = getattr(fc, "id", None)
        fc_name = str(getattr(fc, "name", "") or "")
        fc_args = dict(getattr(fc, "args", None) or {})

        with self._lock:
            self._tool_calls_count += 1
            if fc_name == "flag_anomaly":
                self._anomalies_flagged += 1

        self._emit_event("tool_call", {"id": fc_id, "name": fc_name, "args": fc_args})
        if fc_name == "flag_anomaly":
            self._emit_event("anomaly_flagged", dict(fc_args))
        elif fc_name == "report_stage_complete":
            self._emit_event("stage_done", dict(fc_args))

        handler = self._tool_handlers.get(fc_name)
        res_dict: dict[str, Any]
        try:
            if handler is not None:
                if inspect.iscoroutinefunction(handler):
                    raw_res = await _invoke_tool_handler(handler, fc_args)
                else:
                    raw_res = await asyncio.to_thread(_invoke_tool_handler, handler, fc_args)
                res_dict = dict(raw_res) if isinstance(raw_res, dict) else {"result": raw_res}
            elif fc_name in ("flag_anomaly", "report_stage_complete"):
                res_dict = {"ok": True, "recorded": True, "name": fc_name}
            else:
                res_dict = {"ok": True, "handled": False, "name": fc_name}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            res_dict = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        try:
            await session.send_tool_response(
                function_responses=[
                    types.FunctionResponse(id=fc_id, name=fc_name, response=res_dict)
                ]
            )
        except Exception as exc:  # noqa: BLE001
            self._emit_event("error", {"error": f"send_tool_response_failed:{exc}"})
        finally:
            if fc_id is not None:
                cid = str(fc_id)
                self._in_flight_tools.pop(cid, None)
                with self._lock:
                    self._in_flight_cancel_events.pop(cid, None)

    def _cancel_tools(self, cancellation: Any) -> None:
        cancelled_ids: list[str] = []
        for cid_raw in getattr(cancellation, "ids", None) or []:
            cid = str(cid_raw)
            cancelled_ids.append(cid)
            with self._lock:
                evt = self._in_flight_cancel_events.get(cid)
                if evt is None:
                    evt = threading.Event()
                    self._in_flight_cancel_events[cid] = evt
                evt.set()
            task = self._in_flight_tools.pop(cid, None)
            if task is not None and not task.done():
                task.cancel()
        if cancelled_ids and self._on_cancel_callback is not None:
            try:
                self._on_cancel_callback(list(cancelled_ids))
            except Exception:  # noqa: BLE001
                pass

    async def _cancel_all_tools(self) -> None:
        cancelled_ids = list(self._in_flight_tools.keys())
        tasks = list(self._in_flight_tools.values())
        self._in_flight_tools.clear()
        with self._lock:
            for cid, evt in self._in_flight_cancel_events.items():
                evt.set()
                if cid not in cancelled_ids:
                    cancelled_ids.append(cid)
        for t in tasks:
            if not t.done():
                t.cancel()
        if cancelled_ids and self._on_cancel_callback is not None:
            try:
                self._on_cancel_callback(list(cancelled_ids))
            except Exception:  # noqa: BLE001
                pass
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _receiver_loop(
        self,
        session: Any,
        session_stop: asyncio.Event,
        reconnect_requested: asyncio.Event,
    ) -> None:
        while not session_stop.is_set() and not self._stop_requested.is_set():
            got_any = False
            async for msg in session.receive():
                got_any = True

                usage = getattr(msg, "usage_metadata", None)
                if usage is not None:
                    self._append_usage(usage)

                upd = getattr(msg, "session_resumption_update", None)
                if upd is not None:
                    resumable = bool(getattr(upd, "resumable", True))
                    new_handle = getattr(upd, "new_handle", None)
                    if resumable and new_handle:
                        self._resumption_handle = str(new_handle)
                        with self._lock:
                            self._resumption_handles_seen += 1
                        self._emit_event(
                            "resumption_handle",
                            {"handle": self._resumption_handle},
                        )

                if getattr(msg, "go_away", None) is not None:
                    reconnect_requested.set()
                    session_stop.set()
                    break

                cancel = getattr(msg, "tool_call_cancellation", None)
                if cancel is not None:
                    self._cancel_tools(cancel)

                sc = getattr(msg, "server_content", None)
                if sc is not None:
                    out_tr = getattr(sc, "output_transcription", None)
                    if out_tr is not None:
                        txt = str(getattr(out_tr, "text", "") or "").strip()
                        if txt:
                            with self._lock:
                                self._transcripts_count += 1
                            self._emit_event("transcript", {"text": txt})
                    model_turn = getattr(sc, "model_turn", None)
                    if model_turn is not None:
                        for part in getattr(model_turn, "parts", None) or []:
                            ptxt = str(getattr(part, "text", "") or "").strip()
                            if ptxt:
                                with self._lock:
                                    self._transcripts_count += 1
                                self._emit_event("transcript", {"text": ptxt})

                tc = getattr(msg, "tool_call", None)
                if tc is not None:
                    for fc in getattr(tc, "function_calls", None) or []:
                        cid = str(getattr(fc, "id", "") or f"fc_{time.monotonic_ns()}")
                        with self._lock:
                            self._in_flight_cancel_events.setdefault(cid, threading.Event())
                        self._in_flight_tools[cid] = asyncio.create_task(
                            self._run_tool_call(session, fc)
                        )

                if session_stop.is_set() or self._stop_requested.is_set():
                    break

            if not got_any:
                break

    async def _sender_loop(
        self,
        session: Any,
        session_stop: asyncio.Event,
    ) -> None:
        from google.genai import types  # type: ignore[import-not-found]

        wake = self._wake_event
        assert wake is not None

        while not session_stop.is_set() and not self._stop_requested.is_set():
            while not session_stop.is_set() and not self._stop_requested.is_set():
                directive: str | None = None
                frame: bytes | None = None
                with self._lock:
                    if self._directive_queue:
                        directive = self._directive_queue.popleft()
                    elif self._frame_queue:
                        frame = self._frame_queue.popleft()

                if directive is not None:
                    await session.send_client_content(
                        turns=types.Content(
                            role="user",
                            parts=[types.Part.from_text(text=directive)],
                        ),
                        turn_complete=True,
                    )
                    with self._lock:
                        self._directives_sent += 1
                    continue

                if frame is not None:
                    await session.send_realtime_input(
                        video=types.Blob(data=frame, mime_type="image/jpeg")
                    )
                    with self._lock:
                        self._frames_sent += 1
                    continue

                break

            if session_stop.is_set() or self._stop_requested.is_set():
                break

            wake.clear()
            with self._lock:
                has_work = bool(self._directive_queue or self._frame_queue)
            if has_work:
                continue

            stop_async = self._global_stop_async
            assert stop_async is not None
            wait_tasks = [
                asyncio.create_task(wake.wait()),
                asyncio.create_task(session_stop.wait()),
                asyncio.create_task(stop_async.wait()),
            ]
            done, pending = await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for d in done:
                _ = d.exception()

    async def _session_supervisor(self) -> None:
        self._wake_event = asyncio.Event()
        self._global_stop_async = asyncio.Event()
        max_reconnects = 8
        current_tier: KeyTier = self.default_tier

        while not self._stop_requested.is_set():
            try:
                client, masked, key_src = self._build_client(current_tier)
                with self._lock:
                    self._tier_used = current_tier
                    self._key_masked = masked
                    self._key_source = key_src

                config = self._build_live_config()
                session_stop = asyncio.Event()
                reconnect_requested = asyncio.Event()

                async with client.aio.live.connect(model=self.model, config=config) as session:
                    with self._lock:
                        self._connected = True
                    self._connected_evt.set()

                    recv_task = asyncio.create_task(
                        self._receiver_loop(session, session_stop, reconnect_requested)
                    )
                    send_task = asyncio.create_task(
                        self._sender_loop(session, session_stop)
                    )
                    try:
                        stop_wait = asyncio.create_task(self._global_stop_async.wait())
                        done, _pending = await asyncio.wait(
                            [recv_task, send_task, stop_wait],
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not stop_wait.done():
                            stop_wait.cancel()
                            await asyncio.gather(stop_wait, return_exceptions=True)

                        if (
                            recv_task in done
                            and not recv_task.cancelled()
                            and recv_task.exception() is None
                            and not reconnect_requested.is_set()
                            and not self._stop_requested.is_set()
                        ):
                            stop_wait2 = asyncio.create_task(self._global_stop_async.wait())
                            done2, _ = await asyncio.wait(
                                [send_task, stop_wait2],
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if not stop_wait2.done():
                                stop_wait2.cancel()
                                await asyncio.gather(stop_wait2, return_exceptions=True)
                            done = done | done2

                        for task in (recv_task, send_task):
                            if task.done() and not task.cancelled():
                                exc = task.exception()
                                if exc is not None:
                                    raise exc
                    finally:
                        session_stop.set()
                        self._wake_event.set()
                        await self._cancel_all_tools()
                        for task in (recv_task, send_task):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(recv_task, send_task, return_exceptions=True)
                        with self._lock:
                            self._connected = False

                if self._stop_requested.is_set():
                    break

                if reconnect_requested.is_set():
                    with self._lock:
                        if self._reconnects >= max_reconnects:
                            self._last_error = "max_reconnects_exceeded"
                            self._emit_event("error", {"error": "max_reconnects_exceeded"})
                            self._fatal_evt.set()
                            break
                        self._reconnects += 1
                    continue

                break
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {exc}"
                with self._lock:
                    self._connected = False

                if self._stop_requested.is_set():
                    break

                if (
                    current_tier == "free"
                    and self.fallback_to_paid
                    and _is_quota_or_api_error(exc)
                ):
                    current_tier = "paid"
                    self._resumption_handle = None
                    with self._lock:
                        self._tier_used = "paid"
                        self._fallback_reason = err_msg[:200]
                        self._reconnects += 1
                    continue

                with self._lock:
                    self._last_error = err_msg
                self._emit_event("error", {"error": err_msg})
                self._fatal_evt.set()
                break


__all__ = [
    "GeminiLiveProactiveSession",
    "ProactiveEvent",
    "ProactiveEventKind",
    "build_v2_tool_declarations",
]
