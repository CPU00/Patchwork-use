"""Production Gemini 4 Live (``gemini-4-live``) WebSocket driver for ``google-genai >= 3.1.0``.

Handles multi-turn streaming, non-blocking tool call dispatch & cancellation,
inline HD ROI JPEG attachments, mid-session ``send_context_update`` phase swaps,
and ``GoAway`` session resumption with automatic free -> paid fallback.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any

from ..core.config import (
    ApiKeyResolver,
    KeyTier,
    PatchworkConfig,
    mask_key,
    normalize_proxy_env,
    resolve_api_key,
)
from ..core.cost_guard import (
    BudgetExceededError,
    CostGuard,
    StagnationDetectedError,
    extract_usage_fields,
)
from ..core.protocol import FramePacket
from .frame_pipeline import FrameSource, SyntheticFrameSource, prepare_jpeg_frame, should_send_frame
from .prompts import PromptMode, build_system_prompt, build_tool_declarations

ToolDispatcher = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]


@dataclass(slots=True)
class LiveSessionStats:
    frames_captured: int = 0
    frames_sent: int = 0
    frames_skipped_static: int = 0
    tool_calls_handled: int = 0
    tool_calls_cancelled: int = 0
    audio_bytes_received: int = 0
    transcripts: list[str] = field(default_factory=list)
    resumption_handles_seen: int = 0
    go_away_received: bool = False
    reconnects: int = 0
    context_updates_sent: int = 0
    usage_events: list[dict[str, Any]] = field(default_factory=list)
    last_interaction_status: str = ""


class GeminiLiveDriver:
    """Manages a resilient bidirectional ``gemini-4-live`` WebSocket session."""

    def __init__(
        self,
        cfg: PatchworkConfig,
        cost_guard: CostGuard,
        tool_dispatcher: ToolDispatcher,
        *,
        env_file: Path | None = None,
        api_key_resolver: ApiKeyResolver | None = None,
        default_proxy: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.cost_guard = cost_guard
        self.tool_dispatcher = tool_dispatcher
        self._env_file: Path | None = env_file if env_file is not None else cfg.env_file
        self._api_key_resolver: ApiKeyResolver = (
            api_key_resolver if api_key_resolver is not None else resolve_api_key
        )
        self._default_proxy = default_proxy
        self.resumption_handle: str | None = None
        self.stats = LiveSessionStats()
        self._in_flight_tools: dict[str, asyncio.Task[Any]] = {}
        self._active_tier: KeyTier = cfg.tier
        self._fallback_reason: str = ""

    def _build_client(self, tier: KeyTier | None = None) -> tuple[Any, str, str]:
        from google import genai  # type: ignore[import-not-found]

        normalize_proxy_env(self._default_proxy)
        use_tier = tier if tier is not None else self._active_tier
        api_key, source = self._api_key_resolver(use_tier, self._env_file)
        if self.cfg.live_model.use_vertexai:
            client = genai.Client(vertexai=True, api_key=api_key)
        else:
            client = genai.Client(
                api_key=api_key,
                http_options={"api_version": self.cfg.live_model.api_version},
            )
        return client, mask_key(api_key), source

    def _build_tools_arg(self, mode: PromptMode) -> list[Any]:
        from google.genai import types  # type: ignore[import-not-found]

        decls_raw = build_tool_declarations(mode)
        if not decls_raw:
            return []
        decls = [types.FunctionDeclaration(**d) for d in decls_raw]
        return [types.Tool(function_declarations=decls)]

    def _build_live_config(
        self,
        *,
        mode: PromptMode = "MODE_LIVE",
        active_mode: bool | None = None,
        include_tools: bool = True,
        available_skills: list[str] | None = None,
    ) -> Any:
        from google.genai import types  # type: ignore[import-not-found]

        lm = self.cfg.live_model
        if active_mode is not None:
            mode = "MODE_LIVE" if active_mode else "MODE_MAA"
        thinking_level = lm.active_thinking_level if mode == "MODE_LIVE" else lm.monitor_thinking_level
        sys_prompt = build_system_prompt(mode, zone=self.cfg.zone, available_skills=available_skills)

        kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
            "output_audio_transcription": types.AudioTranscriptionConfig(),
            "proactivity": types.ProactivityConfig(
                proactive_audio=True,
                proactive_video=lm.proactive_video,
            ),
            "thinking_config": types.ThinkingConfig(
                thinking_level=types.ThinkingLevel(thinking_level)
            ),
            "realtime_input_config": types.RealtimeInputConfig(
                turn_coverage=types.TurnCoverage(lm.turn_coverage),
            ),
            "media_resolution": types.MediaResolution(lm.media_resolution),
            "context_window_compression": types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow(target_tokens=lm.sliding_window_target_tokens),
            ),
            "session_resumption": types.SessionResumptionConfig(handle=self.resumption_handle),
            "system_instruction": types.Content(parts=[types.Part(text=sys_prompt)]),
        }
        if include_tools:
            tools_arg = self._build_tools_arg(mode)
            if tools_arg:
                kwargs["tools"] = tools_arg
        return types.LiveConnectConfig(**kwargs)

    async def switch_phase(
        self,
        session: Any,
        mode: PromptMode,
        *,
        available_skills: list[str] | None = None,
    ) -> dict[str, Any]:
        """Hot-swap system instructions and tool declarations mid-session via ``send_context_update``."""
        from google.genai import types  # type: ignore[import-not-found]

        sys_prompt = build_system_prompt(mode, zone=self.cfg.zone, available_skills=available_skills)
        tools_arg = self._build_tools_arg(mode)
        await session.send_context_update(
            system_instruction=types.Content(parts=[types.Part(text=sys_prompt)]),
            tools=tools_arg,
        )
        self.stats.context_updates_sent += 1
        return {
            "ok": True,
            "mode": mode,
            "tools_count": len(build_tool_declarations(mode)),
            "context_updates_sent": self.stats.context_updates_sent,
        }

    def _build_function_response(self, call_id: str | None, name: str, result: Any) -> Any:
        from google.genai import types  # type: ignore[import-not-found]

        payload: dict[str, Any] = dict(result) if isinstance(result, dict) else {"result": result}
        parts: list[Any] | None = None

        inline_jpeg = payload.pop("_inline_jpeg_bytes", None)
        if isinstance(inline_jpeg, (bytes, bytearray)) and inline_jpeg:
            parts = [
                types.FunctionResponsePart(
                    inline_data=types.FunctionResponseBlob(
                        mime_type="image/jpeg",
                        data=bytes(inline_jpeg),
                    )
                )
            ]

        sched_raw = payload.pop("_scheduling", None)
        scheduling: Any = None
        if isinstance(sched_raw, str) and hasattr(types, "FunctionResponseScheduling"):
            try:
                scheduling = types.FunctionResponseScheduling(sched_raw.upper())
            except ValueError:
                scheduling = None

        fr_kwargs: dict[str, Any] = {
            "id": call_id,
            "name": name,
            "response": payload,
        }
        if parts is not None:
            fr_kwargs["parts"] = parts
        if scheduling is not None:
            fr_kwargs["scheduling"] = scheduling
        return types.FunctionResponse(**fr_kwargs)

    async def _run_single_tool_call(self, session: Any, call: Any) -> None:
        call_id = getattr(call, "id", None)
        name = str(getattr(call, "name", ""))
        args = dict(getattr(call, "args", None) or {})
        try:
            res = self.tool_dispatcher(name, args)
            if asyncio.iscoroutine(res):
                res = await res
            self.stats.tool_calls_handled += 1
            fr = self._build_function_response(call_id, name, res)
            await session.send_tool_response(function_responses=[fr])
        except asyncio.CancelledError:
            self.stats.tool_calls_cancelled += 1
            raise
        except Exception as exc:  # noqa: BLE001
            fr = self._build_function_response(
                call_id,
                name,
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
            )
            try:
                await session.send_tool_response(function_responses=[fr])
            except Exception:  # noqa: BLE001
                pass
        finally:
            if call_id is not None:
                self._in_flight_tools.pop(str(call_id), None)

    def _schedule_tool_calls(self, session: Any, tool_call: Any) -> None:
        """Dispatch all function calls concurrently without blocking ``_receiver``."""
        for call in getattr(tool_call, "function_calls", None) or []:
            call_id = str(getattr(call, "id", "") or f"anon_{time.monotonic_ns()}")
            task = asyncio.create_task(self._run_single_tool_call(session, call))
            self._in_flight_tools[call_id] = task

    def _cancel_tool_calls(self, cancellation: Any) -> None:
        ids = getattr(cancellation, "ids", None) or []
        for cid in ids:
            task = self._in_flight_tools.pop(str(cid), None)
            if task is not None and not task.done():
                task.cancel()

    async def _cancel_all_in_flight(self) -> None:
        tasks = list(self._in_flight_tools.values())
        self._in_flight_tools.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _process_server_message(
        self,
        session: Any,
        msg: Any,
        *,
        on_tool_called: Callable[[], None] | None = None,
        on_idle: Callable[[], None] | None = None,
        on_go_away: Callable[[], None] | None = None,
    ) -> None:
        usage = getattr(msg, "usage_metadata", None)
        if usage is not None:
            fields = extract_usage_fields(usage)
            self.stats.usage_events.append(fields)
            self.cost_guard.record_usage_metadata(usage)

        upd = getattr(msg, "session_resumption_update", None)
        if upd is not None:
            resumable = bool(getattr(upd, "resumable", True))
            new_handle = getattr(upd, "new_handle", None)
            if resumable and new_handle:
                self.resumption_handle = str(new_handle)
                self.stats.resumption_handles_seen += 1

        if getattr(msg, "go_away", None) is not None:
            self.stats.go_away_received = True
            if on_go_away is not None:
                on_go_away()

        cancel = getattr(msg, "tool_call_cancellation", None)
        if cancel is not None:
            self._cancel_tool_calls(cancel)

        sc = getattr(msg, "server_content", None)
        if sc is not None:
            if getattr(sc, "model_turn", None) is not None:
                for part in sc.model_turn.parts or []:
                    if getattr(part, "inline_data", None) is not None and part.inline_data.data:
                        self.stats.audio_bytes_received += len(part.inline_data.data)
            if getattr(sc, "output_transcription", None) is not None:
                txt = getattr(sc.output_transcription, "text", "") or ""
                if txt.strip():
                    self.stats.transcripts.append(txt.strip())
            status_val = getattr(sc, "interaction_status", None)
            if status_val is not None:
                status_str = str(getattr(status_val, "value", status_val))
                self.stats.last_interaction_status = status_str
                if status_str.upper() == "IDLE" and on_idle is not None:
                    on_idle()

        tc = getattr(msg, "tool_call", None)
        if tc is not None:
            if on_tool_called is not None:
                on_tool_called()
            self._schedule_tool_calls(session, tc)

    async def _receiver_loop(
        self,
        session: Any,
        stop_event: asyncio.Event,
        *,
        on_tool_called: Callable[[], None] | None = None,
        on_idle: Callable[[], None] | None = None,
        on_go_away: Callable[[], None] | None = None,
    ) -> None:
        """Persistent multi-turn receiver loop (re-enters ``session.receive()`` across turns)."""
        while not stop_event.is_set():
            got_any = False
            async for msg in session.receive():
                got_any = True
                self._process_server_message(
                    session,
                    msg,
                    on_tool_called=on_tool_called,
                    on_idle=on_idle,
                    on_go_away=on_go_away,
                )
                if stop_event.is_set():
                    break
            if not got_any:
                break

    async def stream_frame_source(
        self,
        source: FrameSource,
        *,
        active_mode: bool = False,
        max_frames: int = 5,
        prompt_text: str | None = None,
        listen_tail_s: float = 4.0,
        test_context_update: bool = False,
        on_frame: Callable[[FramePacket], None] | None = None,
        mode_provider: Callable[[], PromptMode] | None = None,
        available_skills_provider: Callable[[], list[str]] | None = None,
    ) -> dict[str, Any]:
        """Stream frames from ``source`` into ``gemini-4-live`` with GoAway reconnect support."""
        from google.genai import types  # type: ignore[import-not-found]

        client, masked, key_src = self._build_client()
        mode: PromptMode = mode_provider() if mode_provider is not None else ("MODE_LIVE" if active_mode else "MODE_MAA")
        lm = self.cfg.live_model

        t0 = time.monotonic()
        frames_remaining = max_frames
        prev_img = None
        last_send_t = 0.0
        prompt_sent = False
        context_update_ok: bool | None = None

        def _skills() -> list[str] | None:
            if available_skills_provider is None:
                return None
            try:
                return list(available_skills_provider())
            except Exception:  # noqa: BLE001
                return None

        async def _check_recv_health(recv_task: asyncio.Task[None]) -> None:
            if recv_task.done() and not recv_task.cancelled():
                exc = recv_task.exception()
                if exc is not None:
                    raise exc

        async def _sync_phase(session: Any, current_mode: PromptMode) -> PromptMode:
            if mode_provider is None:
                return current_mode
            latest = mode_provider()
            if latest != current_mode:
                await self.switch_phase(session, latest, available_skills=_skills())
                return latest
            return current_mode

        for attempt in range(max(1, lm.max_reconnect_attempts)):
            if mode_provider is not None:
                mode = mode_provider()
            if attempt > 0:
                prev_img = None
                last_send_t = 0.0
            config = self._build_live_config(
                mode=mode,
                include_tools=True,
                available_skills=_skills(),
            )
            stop_event = asyncio.Event()
            reconnect_requested = asyncio.Event()

            def _on_go_away() -> None:
                reconnect_requested.set()
                stop_event.set()

            try:
                self.cost_guard.reset_connection_usage_baseline()
                async with client.aio.live.connect(model=lm.model, config=config) as session:
                    recv_task = asyncio.create_task(
                        self._receiver_loop(session, stop_event, on_go_away=_on_go_away)
                    )
                    try:
                        if test_context_update and context_update_ok is None and not reconnect_requested.is_set():
                            cu_res = await self.switch_phase(session, mode, available_skills=_skills())
                            context_update_ok = bool(cu_res.get("ok"))

                        while frames_remaining > 0 and not reconnect_requested.is_set():
                            await _check_recv_health(recv_task)
                            self.cost_guard.check_budget()
                            mode = await _sync_phase(session, mode)
                            if mode == "MODE_HUMAN":
                                break
                            frame = source.grab()
                            if frame is None:
                                frames_remaining = 0
                                break
                            if on_frame is not None:
                                on_frame(frame)
                            frames_remaining -= 1
                            self.stats.frames_captured += 1
                            now_t = time.monotonic()
                            elapsed = now_t - last_send_t if last_send_t > 0 else lm.heartbeat_interval_s
                            send_ok, _mad = should_send_frame(
                                frame.image,
                                prev_img,
                                elapsed,
                                mad_threshold=lm.static_mad_threshold,
                                heartbeat_interval_s=lm.heartbeat_interval_s,
                            )
                            if not send_ok:
                                self.stats.frames_skipped_static += 1
                            else:
                                jpg = prepare_jpeg_frame(
                                    frame.image,
                                    target_size=lm.frame_size,
                                    jpeg_quality=lm.jpeg_quality,
                                    with_grid=(mode == "MODE_LIVE"),
                                    som_boxes=frame.som_boxes or None,
                                )
                                await session.send_realtime_input(
                                    video=types.Blob(data=jpg, mime_type="image/jpeg")
                                )
                                prev_img = frame.image
                                last_send_t = now_t
                                self.stats.frames_sent += 1
                            if frames_remaining > 0:
                                fps = lm.active_fps if mode == "MODE_LIVE" else lm.monitor_fps
                                await asyncio.sleep(1.0 / max(0.1, fps))

                        if prompt_text and not prompt_sent and not reconnect_requested.is_set():
                            await _check_recv_health(recv_task)
                            mode = await _sync_phase(session, mode)
                            await asyncio.sleep(lm.settle_after_video_s)
                            await session.send_realtime_input(text=prompt_text)
                            prompt_sent = True

                        if not reconnect_requested.is_set():
                            if prompt_text:
                                deadline = time.monotonic() + max(listen_tail_s, 14.0)
                                while time.monotonic() < deadline and not reconnect_requested.is_set():
                                    await _check_recv_health(recv_task)
                                    mode = await _sync_phase(session, mode)
                                    if (
                                        self.stats.tool_calls_handled > 0
                                        and self.stats.last_interaction_status.upper() == "IDLE"
                                        and not self._in_flight_tools
                                    ):
                                        break
                                    await asyncio.sleep(0.25)
                            else:
                                deadline = time.monotonic() + max(0.0, listen_tail_s)
                                while time.monotonic() < deadline and not reconnect_requested.is_set():
                                    await _check_recv_health(recv_task)
                                    mode = await _sync_phase(session, mode)
                                    await asyncio.sleep(min(0.25, max(0.01, deadline - time.monotonic())))
                    finally:
                        stop_event.set()
                        await self._cancel_all_in_flight()
                        recv_task.cancel()
                        try:
                            await recv_task
                        except asyncio.CancelledError:
                            pass
                        except (BudgetExceededError, StagnationDetectedError):
                            self.cost_guard.persist_daily_spend()
                            raise
                        self.cost_guard.persist_daily_spend()

                if reconnect_requested.is_set() and (frames_remaining > 0 or (prompt_text and not prompt_sent)):
                    self.stats.reconnects += 1
                    continue
                break
            except (BudgetExceededError, StagnationDetectedError):
                raise
            except Exception as exc:
                if self._active_tier == "free" and attempt + 1 < lm.max_reconnect_attempts:
                    self._active_tier = "paid"
                    self._fallback_reason = f"{type(exc).__name__}: {exc}"[:200]
                    self.resumption_handle = None
                    client, masked, key_src = self._build_client(tier="paid")
                    self.stats.reconnects += 1
                    await asyncio.sleep(0.5)
                    continue
                if self.resumption_handle and attempt + 1 < lm.max_reconnect_attempts:
                    self.stats.reconnects += 1
                    await asyncio.sleep(0.5)
                    continue
                raise

        return {
            "ok": True,
            "model": lm.model,
            "mode": mode,
            "key_masked": masked,
            "key_source": key_src,
            "tier_used": self._active_tier,
            "fallback_reason": self._fallback_reason,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "frames_captured": self.stats.frames_captured,
            "frames_sent": self.stats.frames_sent,
            "frames_skipped_static": self.stats.frames_skipped_static,
            "tool_calls_handled": self.stats.tool_calls_handled,
            "tool_calls_cancelled": self.stats.tool_calls_cancelled,
            "tool_called": self.stats.tool_calls_handled > 0,
            "audio_bytes_received": self.stats.audio_bytes_received,
            "transcript": " ".join(self.stats.transcripts),
            "context_updates_sent": self.stats.context_updates_sent,
            "context_update_ok": context_update_ok,
            "resumption_handles_seen": self.stats.resumption_handles_seen,
            "go_away_received": self.stats.go_away_received,
            "reconnects": self.stats.reconnects,
            "last_interaction_status": self.stats.last_interaction_status,
            "usage_events": self.stats.usage_events[-10:],
            "cost": self.cost_guard.summary(),
        }

    async def check_api_connectivity(self, tier: KeyTier) -> dict[str, Any]:
        """Minimal read-only models.list + 1-frame ``gemini-4-live`` WebSocket smoke test."""
        from google.genai import types  # type: ignore[import-not-found]

        t0 = time.monotonic()
        client, masked, key_src = self._build_client(tier=tier)
        live_models = [
            m.name for m in client.models.list() if "live" in (getattr(m, "name", "") or "").lower()
        ]
        has_g4_live = any("gemini-4-live" in m for m in live_models)

        ws_ok = False
        ws_error = ""
        tool_called = False
        context_update_ok = False
        lm = self.cfg.live_model

        if has_g4_live:
            src = SyntheticFrameSource(max_frames=1)
            frame = src.grab()
            assert frame is not None
            jpg = prepare_jpeg_frame(
                frame.image,
                target_size=lm.frame_size,
                jpeg_quality=lm.jpeg_quality,
                som_boxes=frame.som_boxes,
            )
            cfg = self._build_live_config(mode="MODE_MAA", include_tools=True)
            stop_event = asyncio.Event()
            done_event = asyncio.Event()

            def _on_tool() -> None:
                nonlocal tool_called
                tool_called = True

            def _on_idle() -> None:
                if tool_called:
                    done_event.set()

            try:
                self.cost_guard.reset_connection_usage_baseline()
                async with client.aio.live.connect(model=lm.model, config=cfg) as session:
                    recv_task = asyncio.create_task(
                        self._receiver_loop(
                            session,
                            stop_event,
                            on_tool_called=_on_tool,
                            on_idle=_on_idle,
                        )
                    )
                    try:
                        cu = await self.switch_phase(session, "MODE_MAA")
                        context_update_ok = bool(cu.get("ok"))

                        await session.send_realtime_input(
                            video=types.Blob(data=jpg, mime_type="image/jpeg")
                        )
                        await asyncio.sleep(lm.settle_after_video_s)
                        await session.send_realtime_input(
                            text=(
                                "An ERROR: SERVER TIMEOUT 500 dialog is visible on screen. "
                                "Immediately call report_visual_anomaly with severity HIGH and symptom 'SERVER TIMEOUT 500'."
                            )
                        )
                        try:
                            await asyncio.wait_for(done_event.wait(), timeout=14.0)
                        except asyncio.TimeoutError:
                            pass
                        if self._in_flight_tools:
                            await asyncio.sleep(0.5)
                    finally:
                        stop_event.set()
                        await self._cancel_all_in_flight()
                        recv_task.cancel()
                        try:
                            await recv_task
                        except asyncio.CancelledError:
                            pass
                        self.cost_guard.persist_daily_spend()

                    ws_ok = (
                        (self.stats.audio_bytes_received > 0)
                        or tool_called
                        or bool(self.stats.transcripts)
                    )
            except Exception as exc:  # noqa: BLE001
                ws_error = f"{type(exc).__name__}: {exc}"

        return {
            "tier": tier,
            "key_masked": masked,
            "key_source": key_src,
            "tier_used": self._active_tier,
            "fallback_reason": self._fallback_reason,
            "models_list_ok": True,
            "has_gemini_4_live": has_g4_live,
            "live_models_count": len(live_models),
            "ws_smoke_ok": ws_ok,
            "ws_error": ws_error,
            "tool_called": tool_called,
            "tool_calls_handled": self.stats.tool_calls_handled,
            "context_update_ok": context_update_ok,
            "audio_bytes_received": self.stats.audio_bytes_received,
            "transcript": " ".join(self.stats.transcripts),
            "usage_events": self.stats.usage_events[-10:],
            "elapsed_s": round(time.monotonic() - t0, 3),
            "cost": self.cost_guard.summary(),
        }


__all__ = [
    "GeminiLiveDriver",
    "LiveSessionStats",
    "ToolDispatcher",
]
