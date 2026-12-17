"""Deterministic MacroGraph execution engine and SkillAdapter bridge."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Any

from PIL import Image

from ..adapters.base import SkillAdapter
from ..core.gateway import ActionGateway, ActionIntent
from ..core.input_guard import InputBackend
from ..core.protocol import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterState,
    AdapterStatus,
    FramePacket,
)
from ..live.frame_pipeline import FrameSource, mad_frame_diff
from .recognizers import (
    ColorMatchRecognizer,
    DirectHitRecognizer,
    FeatureMatchRecognizer,
    LogicalAndRecognizer,
    LogicalOrRecognizer,
    MockOcrBackend,
    OcrBackend,
    OcrRecognizer,
    PywinautoUiaProvider,
    RecognitionHit,
    Recognizer,
    SpatialRelation,
    TemplateMatchRecognizer,
    UiaProvider,
    UiaRecognizer,
    VlmDecisionRecognizer,
)


@dataclass(slots=True)
class MacroActionSpec:
    """Action dispatched when a :class:`MacroNode` matches."""

    kind: str = "click"
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WaitFreezeSpec:
    """Visual stability barrier enforced after executing a node action."""

    duration_ms: int = 350
    mad_threshold: float = 1.5
    timeout_ms: int = 4000
    poll_interval_ms: int = 50


@dataclass(slots=True)
class MacroNode:
    """Single node in a :class:`MacroGraph`."""

    name: str
    recognizer: Recognizer
    action: MacroActionSpec = field(default_factory=MacroActionSpec)
    next_nodes: list[str] = field(default_factory=list)
    on_error: list[str] = field(default_factory=list)
    wait_freeze: WaitFreezeSpec | None = None
    timeout_ms: int = 5000
    pre_delay_ms: int = 0
    post_delay_ms: int = 0


def _to_roi_tuple(raw: Any) -> tuple[int, int, int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
    raise ValueError(f"Expected 4-element roi_norm, got: {raw!r}")


def _build_recognizer_from_dict(
    spec: dict[str, Any],
    *,
    ocr_backend: OcrBackend | None = None,
    uia_provider: UiaProvider | None = None,
    vlm_decision_fn: Callable[[Image.Image], dict[str, Any]] | None = None,
    base_dir: Path | None = None,
) -> Recognizer:
    rec_type = str(spec.get("type", "direct")).strip().lower()
    roi = _to_roi_tuple(spec.get("roi_norm"))

    if rec_type == "direct":
        return DirectHitRecognizer(roi_norm=roi)

    if rec_type == "template":
        raw_tmpls = spec.get("templates") or []
        tmpls: list[Image.Image | Path] = []
        for item in raw_tmpls:
            if isinstance(item, Image.Image):
                tmpls.append(item)
            else:
                p = Path(str(item))
                if not p.is_absolute() and base_dir is not None:
                    p = base_dir / p
                tmpls.append(p)
        scales = tuple(float(s) for s in (spec.get("scales") or (1.0,)))
        return TemplateMatchRecognizer(
            tmpls,
            roi_norm=roi,
            threshold=float(spec.get("threshold", 0.82)),
            scales=scales,
            green_mask=bool(spec.get("green_mask", False)),
            prefer_cv2=bool(spec.get("prefer_cv2", True)),
        )

    if rec_type == "feature":
        raw_tmpls = spec.get("templates") or []
        tmpls_f: list[Image.Image | Path] = []
        for item in raw_tmpls:
            if isinstance(item, Image.Image):
                tmpls_f.append(item)
            else:
                p = Path(str(item))
                if not p.is_absolute() and base_dir is not None:
                    p = base_dir / p
                tmpls_f.append(p)
        det = str(spec.get("detector", "orb")).lower()
        return FeatureMatchRecognizer(
            tmpls_f,
            roi_norm=roi,
            min_matches=int(spec.get("min_matches", 8)),
            detector="akaze" if det == "akaze" else "orb",
            ratio_test=float(spec.get("ratio_test", 0.75)),
        )

    if rec_type == "color":
        lo = spec.get("lower_rgb", (0, 0, 0))
        hi = spec.get("upper_rgb", (255, 255, 255))
        return ColorMatchRecognizer(
            (int(lo[0]), int(lo[1]), int(lo[2])),
            (int(hi[0]), int(hi[1]), int(hi[2])),
            roi_norm=roi,
            min_ratio=float(spec.get("min_ratio", 0.05)),
        )

    if rec_type == "ocr":
        expected = spec.get("expected")
        if isinstance(expected, str):
            expected_list = [expected]
        elif isinstance(expected, list):
            expected_list = [str(x) for x in expected]
        else:
            expected_list = []
        rel_str = str(spec.get("relation", "none")).lower()
        rel: SpatialRelation = (
            rel_str  # type: ignore[assignment]
            if rel_str in ("none", "right_of", "below", "above", "left_of")
            else "none"
        )
        backend: OcrBackend = ocr_backend if ocr_backend is not None else MockOcrBackend()
        return OcrRecognizer(
            expected_list,
            backend,
            roi_norm=roi,
            regex=bool(spec.get("regex", False)),
            relation=rel,
            anchor_text=spec.get("anchor_text"),
            case_sensitive=bool(spec.get("case_sensitive", False)),
        )

    if rec_type == "uia":
        prov: UiaProvider = uia_provider if uia_provider is not None else PywinautoUiaProvider()
        return UiaRecognizer(
            name=str(spec.get("name", "")),
            control_type=str(spec.get("control_type", "")),
            automation_id=str(spec.get("automation_id", "")),
            provider=prov,
        )

    if rec_type == "vlm":
        if vlm_decision_fn is None:
            raise ValueError("VlmDecisionRecognizer requires vlm_decision_fn to be provided.")
        return VlmDecisionRecognizer(
            vlm_decision_fn,
            expected_key=str(spec.get("expected_key", "state")),
            expected_value=spec.get("expected_value"),
            min_score=float(spec.get("min_score", 0.0)),
        )

    if rec_type in ("and", "all"):
        children = [
            _build_recognizer_from_dict(
                c,
                ocr_backend=ocr_backend,
                uia_provider=uia_provider,
                vlm_decision_fn=vlm_decision_fn,
                base_dir=base_dir,
            )
            for c in (spec.get("children") or [])
        ]
        return LogicalAndRecognizer(children)

    if rec_type in ("or", "any"):
        children = [
            _build_recognizer_from_dict(
                c,
                ocr_backend=ocr_backend,
                uia_provider=uia_provider,
                vlm_decision_fn=vlm_decision_fn,
                base_dir=base_dir,
            )
            for c in (spec.get("children") or [])
        ]
        return LogicalOrRecognizer(children)

    raise ValueError(f"Unsupported recognizer type: {rec_type!r}")


@dataclass(slots=True)
class MacroGraph:
    """Directed graph of :class:`MacroNode` transitions with global interrupt handlers."""

    entry: str
    nodes: dict[str, MacroNode]
    interrupt: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        ocr_backend: OcrBackend | None = None,
        uia_provider: UiaProvider | None = None,
        vlm_decision_fn: Callable[[Image.Image], dict[str, Any]] | None = None,
        base_dir: Path | None = None,
    ) -> MacroGraph:
        entry = str(data.get("entry", "")).strip()
        if not entry:
            raise ValueError("MacroGraph dict requires non-empty 'entry'.")
        raw_nodes = data.get("nodes")
        if not isinstance(raw_nodes, dict) or not raw_nodes:
            raise ValueError("MacroGraph dict requires non-empty 'nodes' mapping.")

        nodes: dict[str, MacroNode] = {}
        for node_name, node_cfg in raw_nodes.items():
            if not isinstance(node_cfg, dict):
                raise ValueError(f"Node {node_name!r} must be a mapping.")
            rec_cfg = node_cfg.get("recognizer") or {"type": "direct"}
            recognizer = _build_recognizer_from_dict(
                rec_cfg,
                ocr_backend=ocr_backend,
                uia_provider=uia_provider,
                vlm_decision_fn=vlm_decision_fn,
                base_dir=base_dir,
            )
            act_raw = node_cfg.get("action")
            if isinstance(act_raw, str):
                action = MacroActionSpec(kind=act_raw)
            elif isinstance(act_raw, dict):
                action = MacroActionSpec(
                    kind=str(act_raw.get("kind", "click")),
                    params=dict(act_raw.get("params") or {}),
                )
            else:
                action = MacroActionSpec()

            wf_raw = node_cfg.get("wait_freeze")
            wait_freeze: WaitFreezeSpec | None = None
            if isinstance(wf_raw, dict):
                wait_freeze = WaitFreezeSpec(
                    duration_ms=int(wf_raw.get("duration_ms", 350)),
                    mad_threshold=float(wf_raw.get("mad_threshold", 1.5)),
                    timeout_ms=int(wf_raw.get("timeout_ms", 4000)),
                    poll_interval_ms=int(wf_raw.get("poll_interval_ms", 50)),
                )

            next_raw = node_cfg.get("next_nodes", node_cfg.get("next", []))
            on_err_raw = node_cfg.get("on_error", [])
            nodes[str(node_name)] = MacroNode(
                name=str(node_name),
                recognizer=recognizer,
                action=action,
                next_nodes=[str(x) for x in (next_raw or [])],
                on_error=[str(x) for x in (on_err_raw or [])],
                wait_freeze=wait_freeze,
                timeout_ms=int(node_cfg.get("timeout_ms", 5000)),
                pre_delay_ms=int(node_cfg.get("pre_delay_ms", 0)),
                post_delay_ms=int(node_cfg.get("post_delay_ms", 0)),
            )

        interrupt = [str(x) for x in (data.get("interrupt") or [])]
        return cls(entry=entry, nodes=nodes, interrupt=interrupt)

    @classmethod
    def from_json_file(
        cls,
        path: Path | str,
        *,
        ocr_backend: OcrBackend | None = None,
        uia_provider: UiaProvider | None = None,
        vlm_decision_fn: Callable[[Image.Image], dict[str, Any]] | None = None,
    ) -> MacroGraph:
        file_path = Path(path)
        raw_text = file_path.read_text(encoding="utf-8")
        suffix = file_path.suffix.lower()
        if suffix in (".yaml", ".yml"):
            try:
                import yaml  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "Loading YAML MacroGraph requires optional dependency 'pyyaml'."
                ) from exc
            data = yaml.safe_load(raw_text)
        else:
            data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError(f"MacroGraph file must decode to a JSON/YAML object: {file_path}")
        return cls.from_dict(
            data,
            ocr_backend=ocr_backend,
            uia_provider=uia_provider,
            vlm_decision_fn=vlm_decision_fn,
            base_dir=file_path.parent,
        )


@dataclass(slots=True)
class MacroRunResult:
    """Execution summary of a single :meth:`MacroRunner.run` invocation."""

    ok: bool
    entry: str
    visited_nodes: list[str] = field(default_factory=list)
    interrupts_handled: list[str] = field(default_factory=list)
    escalated: bool = False
    failed_node: str = ""
    reason: str = ""


def _hit_center_norm(
    hit: RecognitionHit,
    frame_size: tuple[int, int],
) -> tuple[int, int]:
    w = max(1, int(frame_size[0]))
    h = max(1, int(frame_size[1]))
    center = hit.center_px
    if center is None:
        return (500, 500)
    cx, cy = center
    xn = max(0, min(1000, int(round(cx * 1000.0 / w))))
    yn = max(0, min(1000, int(round(cy * 1000.0 / h))))
    return (xn, yn)


class MacroRunner:
    """Executes :class:`MacroGraph` pipelines with interrupt priority and WaitFreeze barriers."""

    def __init__(
        self,
        frame_source: FrameSource,
        input_backend: InputBackend,
        *,
        event_sink: list[AdapterEvent] | None = None,
        adapter_name: str = "macro_runner",
        poll_interval_ms: int = 20,
        max_steps: int = 200,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        gateway: ActionGateway | None = None,
    ) -> None:
        self.frame_source = frame_source
        self.input_backend = input_backend
        self.event_sink: list[AdapterEvent] = event_sink if event_sink is not None else []
        self.adapter_name = adapter_name
        self.poll_interval_ms = max(0, int(poll_interval_ms))
        self.max_steps = max(1, int(max_steps))
        self._clock = clock_fn if clock_fn is not None else time.monotonic
        self._sleep = sleep_fn if sleep_fn is not None else time.sleep
        self.gateway: ActionGateway | None = gateway
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True

    def _emit_error_event(
        self,
        *,
        task_name: str,
        node_name: str,
        reason: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.event_sink.append(
            AdapterEvent(
                timestamp_ms=int(time.time() * 1000),
                adapter=self.adapter_name,
                kind="on_error",
                task_name=task_name,
                node_name=node_name,
                detail={"reason": reason, **(detail or {})},
            )
        )

    def _sleep_ms(self, ms: int) -> None:
        if ms > 0:
            self._sleep(ms / 1000.0)

    _KNOWN_ACTION_KINDS: frozenset[str] = frozenset(
        {
            "click",
            "double_click",
            "right_click",
            "drag",
            "scroll",
            "key",
            "key_chord",
            "type_text",
            "wait",
            "noop",
            "none",
            "escalate_to_live",
        }
    )

    def _run_via_gateway(
        self,
        kind: str,
        params: dict[str, Any],
        executor: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        if self.gateway is None:
            return executor()
        intent = ActionIntent(
            action_id=f"macro_{kind}_{time.monotonic_ns()}",
            source="macro",
            capability=kind,
            target=str(params.get("target", "")),
            arguments=dict(params),
        )
        decision = self.gateway.dispatch(intent, executor)
        if not decision.ok:
            return {
                "ok": False,
                "kind": kind,
                "reason": decision.blocked_reason or "GATEWAY_BLOCKED",
                "detail": decision.detail,
            }
        out = dict(decision.detail)
        out.setdefault("ok", True)
        out.setdefault("kind", kind)
        return out

    def _dispatch_action(
        self,
        action: MacroActionSpec,
        hit: RecognitionHit,
        frame_size: tuple[int, int],
    ) -> dict[str, Any]:
        kind = action.kind.strip().lower()
        params = action.params

        if kind not in self._KNOWN_ACTION_KINDS:
            return {"ok": False, "kind": kind, "reason": f"UNKNOWN_ACTION_KIND:{kind}"}

        if kind in ("none", "noop"):
            return {"ok": True, "kind": kind}

        if kind == "wait":
            dur_ms = int(params.get("duration_ms", params.get("ms", 100)))
            self._sleep_ms(dur_ms)
            return {"ok": True, "kind": "wait", "duration_ms": dur_ms}

        if kind in ("click", "double_click", "right_click"):
            cx_norm, cy_norm = _hit_center_norm(hit, frame_size)
            xn = int(params["x_norm"]) if "x_norm" in params else cx_norm
            yn = int(params["y_norm"]) if "y_norm" in params else cy_norm
            button = str(params.get("button", "right" if kind == "right_click" else "left"))
            clicks = int(params.get("clicks", 2 if kind == "double_click" else 1))
            return self._run_via_gateway(
                kind,
                params,
                lambda: self.input_backend.click_norm(xn, yn, button=button, clicks=clicks),
            )

        if kind == "drag":
            cx_norm, cy_norm = _hit_center_norm(hit, frame_size)
            x1 = int(params.get("x1_norm", cx_norm))
            y1 = int(params.get("y1_norm", cy_norm))
            x2 = int(params.get("x2_norm", x1))
            y2 = int(params.get("y2_norm", y1))
            dur = int(params.get("duration_ms", 250))
            return self._run_via_gateway(
                kind,
                params,
                lambda: self.input_backend.drag_norm(x1, y1, x2, y2, duration_ms=dur),
            )

        if kind == "scroll":
            delta = int(params.get("delta", -120))
            return self._run_via_gateway(
                kind,
                params,
                lambda: self.input_backend.scroll(delta),
            )

        if kind == "key":
            vk_name = str(params.get("vk_name", params.get("key", "ENTER")))
            hold_ms = int(params.get("hold_ms", 80))
            return self._run_via_gateway(
                kind,
                params,
                lambda: self.input_backend.key_action(vk_name, hold_ms=hold_ms),
            )

        if kind == "key_chord":
            keys = [str(k) for k in (params.get("keys") or [])]
            hold_ms = int(params.get("hold_ms", 40))
            chord_fn: Any = getattr(self.input_backend, "key_chord", None)
            if callable(chord_fn):
                def _do_chord() -> dict[str, Any]:
                    raw: Any = chord_fn(keys, hold_ms=hold_ms)
                    return dict(raw) if isinstance(raw, dict) else {"ok": True}

                return self._run_via_gateway(kind, params, _do_chord)
            return {"ok": False, "kind": kind, "reason": "KEY_CHORD_NOT_SUPPORTED"}

        if kind == "type_text":
            text = str(params.get("text", ""))
            type_fn: Any = getattr(self.input_backend, "type_text", None) or getattr(
                self.input_backend, "type_unicode", None
            )
            if callable(type_fn):
                def _do_type() -> dict[str, Any]:
                    raw: Any = type_fn(text)
                    return dict(raw) if isinstance(raw, dict) else {"ok": True}

                return self._run_via_gateway(kind, params, _do_type)
            return {"ok": False, "kind": kind, "reason": "TYPE_TEXT_NOT_SUPPORTED"}

        return {"ok": False, "kind": kind, "reason": f"UNKNOWN_ACTION_KIND:{kind}"}

    def _wait_freeze(self, spec: WaitFreezeSpec) -> tuple[bool, str]:
        start_s = self._clock()
        prev_pkt = self.frame_source.grab()
        if prev_pkt is None:
            return False, "WAIT_FREEZE_NO_FRAME"
        prev_time_s = self._clock()
        stable_since_s: float | None = None

        while True:
            elapsed_ms = (self._clock() - start_s) * 1000.0
            if elapsed_ms >= spec.timeout_ms:
                return False, f"WAIT_FREEZE_TIMEOUT({spec.timeout_ms}ms)"
            self._sleep_ms(spec.poll_interval_ms)
            curr_pkt = self.frame_source.grab()
            if curr_pkt is None:
                return False, "WAIT_FREEZE_FRAME_EXHAUSTED"
            now_s = self._clock()
            mad = mad_frame_diff(prev_pkt.image, curr_pkt.image)
            if mad <= spec.mad_threshold:
                if stable_since_s is None:
                    stable_since_s = prev_time_s
                if (now_s - stable_since_s) * 1000.0 >= spec.duration_ms:
                    return True, ""
            else:
                stable_since_s = None
            prev_pkt = curr_pkt
            prev_time_s = now_s

    def run(self, graph: MacroGraph, *, task_name: str = "") -> MacroRunResult:
        self._stop_requested = False
        effective_task = task_name or graph.entry
        visited: list[str] = []
        interrupts: list[str] = []

        if graph.entry not in graph.nodes:
            reason = f"MISSING_ENTRY_NODE:{graph.entry}"
            self._emit_error_event(task_name=effective_task, node_name=graph.entry, reason=reason)
            return MacroRunResult(
                ok=False,
                entry=graph.entry,
                visited_nodes=visited,
                interrupts_handled=interrupts,
                escalated=True,
                failed_node=graph.entry,
                reason=reason,
            )

        candidates: list[str] = [graph.entry]
        interrupt_nodes = [graph.nodes[n] for n in graph.interrupt if n in graph.nodes]

        for _ in range(self.max_steps):
            if self._stop_requested:
                return MacroRunResult(
                    ok=False,
                    entry=graph.entry,
                    visited_nodes=visited,
                    interrupts_handled=interrupts,
                    escalated=False,
                    failed_node=candidates[0] if candidates else "",
                    reason="STOP_REQUESTED",
                )

            step_timeout_ms = max(graph.nodes[c].timeout_ms for c in candidates if c in graph.nodes)
            step_start_s = self._clock()
            matched_node: MacroNode | None = None
            matched_hit: RecognitionHit | None = None
            matched_frame: FramePacket | None = None

            while True:
                pkt = self.frame_source.grab()
                if pkt is None:
                    failed = candidates[0]
                    reason = "FRAME_SOURCE_EXHAUSTED"
                    self._emit_error_event(
                        task_name=effective_task,
                        node_name=failed,
                        reason=reason,
                        detail={"on_error_nodes": list(graph.nodes[failed].on_error)},
                    )
                    return MacroRunResult(
                        ok=False,
                        entry=graph.entry,
                        visited_nodes=visited,
                        interrupts_handled=interrupts,
                        escalated=True,
                        failed_node=failed,
                        reason=reason,
                    )

                # 1. Always evaluate global interrupts FIRST without losing candidate state.
                intr_fired = False
                for intr in interrupt_nodes:
                    ihit = intr.recognizer.match(pkt.image)
                    if ihit.ok:
                        interrupts.append(intr.name)
                        self._sleep_ms(intr.pre_delay_ms)
                        if intr.action.kind.strip().lower() == "escalate_to_live":
                            reason = str(intr.action.params.get("reason", "INTERRUPT_ESCALATE_TO_LIVE"))
                            self._emit_error_event(
                                task_name=effective_task,
                                node_name=intr.name,
                                reason=reason,
                                detail={"interrupt": True, "hit_label": ihit.label},
                            )
                            return MacroRunResult(
                                ok=False,
                                entry=graph.entry,
                                visited_nodes=visited,
                                interrupts_handled=interrupts,
                                escalated=True,
                                failed_node=intr.name,
                                reason=reason,
                            )
                        intr_res = self._dispatch_action(intr.action, ihit, (pkt.width, pkt.height))
                        if not intr_res.get("ok", False):
                            act_reason = str(intr_res.get("reason", "ACTION_EXECUTION_FAILED"))
                            self._emit_error_event(
                                task_name=effective_task,
                                node_name=intr.name,
                                reason=act_reason,
                                detail={"interrupt": True, "action_result": dict(intr_res)},
                            )
                            return MacroRunResult(
                                ok=False,
                                entry=graph.entry,
                                visited_nodes=visited,
                                interrupts_handled=interrupts,
                                escalated=True,
                                failed_node=intr.name,
                                reason=act_reason,
                            )
                        self._sleep_ms(intr.post_delay_ms)
                        if intr.wait_freeze is not None:
                            wf_ok, wf_reason = self._wait_freeze(intr.wait_freeze)
                            if not wf_ok:
                                self._emit_error_event(
                                    task_name=effective_task,
                                    node_name=intr.name,
                                    reason=wf_reason,
                                    detail={"interrupt": True},
                                )
                                return MacroRunResult(
                                    ok=False,
                                    entry=graph.entry,
                                    visited_nodes=visited,
                                    interrupts_handled=interrupts,
                                    escalated=True,
                                    failed_node=intr.name,
                                    reason=wf_reason,
                                )
                        step_start_s = self._clock()
                        intr_fired = True
                        break

                if intr_fired:
                    continue

                # 2. Evaluate active candidate nodes in order.
                for cname in candidates:
                    node = graph.nodes.get(cname)
                    if node is None:
                        continue
                    hit = node.recognizer.match(pkt.image)
                    if hit.ok:
                        matched_node = node
                        matched_hit = hit
                        matched_frame = pkt
                        break

                if matched_node is not None:
                    break

                elapsed_ms = (self._clock() - step_start_s) * 1000.0
                if elapsed_ms >= step_timeout_ms:
                    failed = candidates[0]
                    node_obj = graph.nodes[failed]
                    reason = f"NODE_TIMEOUT({step_timeout_ms}ms)"
                    self._emit_error_event(
                        task_name=effective_task,
                        node_name=failed,
                        reason=reason,
                        detail={"candidates": list(candidates), "on_error_nodes": list(node_obj.on_error)},
                    )
                    return MacroRunResult(
                        ok=False,
                        entry=graph.entry,
                        visited_nodes=visited,
                        interrupts_handled=interrupts,
                        escalated=True,
                        failed_node=failed,
                        reason=reason,
                    )

                self._sleep_ms(self.poll_interval_ms)

            assert matched_node is not None and matched_hit is not None and matched_frame is not None
            visited.append(matched_node.name)

            if matched_node.action.kind.strip().lower() == "escalate_to_live":
                reason = str(matched_node.action.params.get("reason", "ESCALATE_TO_LIVE"))
                self._emit_error_event(
                    task_name=effective_task,
                    node_name=matched_node.name,
                    reason=reason,
                    detail={
                        "hit_label": matched_hit.label,
                        "on_error_nodes": list(matched_node.on_error),
                    },
                )
                return MacroRunResult(
                    ok=False,
                    entry=graph.entry,
                    visited_nodes=visited,
                    interrupts_handled=interrupts,
                    escalated=True,
                    failed_node=matched_node.name,
                    reason=reason,
                )

            self._sleep_ms(matched_node.pre_delay_ms)
            act_res = self._dispatch_action(
                matched_node.action,
                matched_hit,
                (matched_frame.width, matched_frame.height),
            )
            if not act_res.get("ok", False):
                act_reason = str(act_res.get("reason", "ACTION_EXECUTION_FAILED"))
                self._emit_error_event(
                    task_name=effective_task,
                    node_name=matched_node.name,
                    reason=act_reason,
                    detail={
                        "action_result": dict(act_res),
                        "on_error_nodes": list(matched_node.on_error),
                    },
                )
                return MacroRunResult(
                    ok=False,
                    entry=graph.entry,
                    visited_nodes=visited,
                    interrupts_handled=interrupts,
                    escalated=True,
                    failed_node=matched_node.name,
                    reason=act_reason,
                )
            self._sleep_ms(matched_node.post_delay_ms)

            if matched_node.wait_freeze is not None:
                wf_ok, wf_reason = self._wait_freeze(matched_node.wait_freeze)
                if not wf_ok:
                    self._emit_error_event(
                        task_name=effective_task,
                        node_name=matched_node.name,
                        reason=wf_reason,
                        detail={"on_error_nodes": list(matched_node.on_error)},
                    )
                    return MacroRunResult(
                        ok=False,
                        entry=graph.entry,
                        visited_nodes=visited,
                        interrupts_handled=interrupts,
                        escalated=True,
                        failed_node=matched_node.name,
                        reason=wf_reason,
                    )

            next_cands = [n for n in matched_node.next_nodes if n in graph.nodes]
            if not next_cands:
                return MacroRunResult(
                    ok=True,
                    entry=graph.entry,
                    visited_nodes=visited,
                    interrupts_handled=interrupts,
                )
            candidates = next_cands

        failed = candidates[0] if candidates else graph.entry
        reason = f"MAX_STEPS_EXCEEDED({self.max_steps})"
        self._emit_error_event(task_name=effective_task, node_name=failed, reason=reason)
        return MacroRunResult(
            ok=False,
            entry=graph.entry,
            visited_nodes=visited,
            interrupts_handled=interrupts,
            escalated=True,
            failed_node=failed,
            reason=reason,
        )


class MacroSkillAdapter(SkillAdapter):
    """Plugs named :class:`MacroGraph` skills into :class:`PatchworkArbitrator`."""

    name: str = "macro_skill"

    def __init__(
        self,
        graphs: dict[str, MacroGraph],
        frame_source: FrameSource,
        input_backend: InputBackend,
        *,
        name: str = "macro_skill",
        poll_interval_ms: int = 20,
        max_steps: int = 200,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        gateway: ActionGateway | None = None,
    ) -> None:
        self.name = name
        self.graphs = dict(graphs)
        self.frame_source = frame_source
        self.input_backend = input_backend
        self._state: AdapterState = "IDLE"
        self._active_task: str = ""
        self._last_nodes: list[str] = []
        self._events: list[AdapterEvent] = []
        self._logs: list[str] = []
        self._dry_run: bool = True
        self._runner = MacroRunner(
            frame_source=frame_source,
            input_backend=input_backend,
            event_sink=self._events,
            adapter_name=self.name,
            poll_interval_ms=poll_interval_ms,
            max_steps=max_steps,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            gateway=gateway,
        )

    def _log(self, msg: str) -> None:
        self._logs.append(f"[{int(time.time() * 1000)}] {msg}")
        if len(self._logs) > 200:
            self._logs = self._logs[-200:]

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        self._dry_run = dry_run
        self._state = "IDLE"
        self._log(f"attach(dry_run={dry_run}, graphs={len(self.graphs)})")
        return {
            "ok": True,
            "adapter": self.name,
            "dry_run": dry_run,
            "skills": self.list_skills(),
        }

    def list_skills(self) -> list[str]:
        return list(self.graphs.keys())

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        _ = options
        graph = self.graphs.get(skill_name)
        if graph is None:
            reason = f"UNKNOWN_MACRO_SKILL:{skill_name}"
            self._state = "ERROR"
            self._events.append(
                AdapterEvent(
                    timestamp_ms=int(time.time() * 1000),
                    adapter=self.name,
                    kind="on_error",
                    task_name=skill_name,
                    node_name=skill_name,
                    detail={"reason": reason},
                )
            )
            self._log(f"run_skill failed: {reason}")
            return {"ok": False, "escalated": True, "reason": reason}

        self._active_task = skill_name
        self._state = "RUNNING"
        self._log(f"run_skill start: {skill_name} (entry={graph.entry})")
        result = self._runner.run(graph, task_name=skill_name)
        for node_name in result.visited_nodes:
            self._last_nodes.append(node_name)
        if result.failed_node and (not self._last_nodes or self._last_nodes[-1] != result.failed_node):
            self._last_nodes.append(result.failed_node)
        self._last_nodes = self._last_nodes[-5:]

        self._state = "IDLE" if result.ok else "ERROR"
        self._log(
            f"run_skill end: {skill_name} ok={result.ok} escalated={result.escalated} "
            f"visited={result.visited_nodes} reason={result.reason}"
        )
        return {
            "ok": result.ok,
            "skill": skill_name,
            "escalated": result.escalated,
            "visited_nodes": list(result.visited_nodes),
            "interrupts_handled": list(result.interrupts_handled),
            "failed_node": result.failed_node,
            "reason": result.reason,
            "result": result,
        }

    def stop_skill(self) -> dict[str, Any]:
        prev = self._active_task
        self._runner.request_stop()
        self._active_task = ""
        self._state = "STOPPED"
        self._log(f"stop_skill(prev={prev})")
        return {"ok": True, "stopped_task": prev}

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        _ = (timeout_s, exit_nodes)
        if "autofight" in self.graphs:
            return self.run_skill("autofight")
        return {"ok": False, "reason": "AUTOFIGHT_GRAPH_NOT_CONFIGURED"}

    def grab_frame_som(self) -> FramePacket | None:
        return self.frame_source.grab()

    def send_input(self, action: ActionSpec) -> ActionResult:
        p = action.params
        if action.kind == "click":
            xn = int(p.get("x_norm", 500))
            yn = int(p.get("y_norm", 500))
            res = self.input_backend.click_norm(
                xn,
                yn,
                button=str(p.get("button", "left")),
                clicks=int(p.get("clicks", 1)),
            )
            return ActionResult(ok=bool(res.get("ok", True)), kind="click", detail=res, dry_run=self._dry_run)
        if action.kind == "key":
            res = self.input_backend.key_action(
                str(p.get("vk_name", p.get("key", "ENTER"))),
                hold_ms=int(p.get("hold_ms", 80)),
            )
            return ActionResult(ok=bool(res.get("ok", True)), kind="key", detail=res, dry_run=self._dry_run)
        if action.kind == "drag":
            res = self.input_backend.drag_norm(
                int(p.get("x1_norm", 500)),
                int(p.get("y1_norm", 500)),
                int(p.get("x2_norm", 500)),
                int(p.get("y2_norm", 500)),
                duration_ms=int(p.get("duration_ms", 250)),
            )
            return ActionResult(ok=bool(res.get("ok", True)), kind="drag", detail=res, dry_run=self._dry_run)
        if action.kind == "scroll":
            res = self.input_backend.scroll(int(p.get("delta", -120)))
            return ActionResult(ok=bool(res.get("ok", True)), kind="scroll", detail=res, dry_run=self._dry_run)
        if action.kind == "relative_move":
            res = self.input_backend.relative_move(int(p.get("dx", 0)), int(p.get("dy", 0)))
            return ActionResult(
                ok=bool(res.get("ok", True)),
                kind="relative_move",
                detail=res,
                dry_run=self._dry_run,
            )
        return ActionResult(
            ok=False,
            kind=action.kind,
            detail={"reason": f"UNSUPPORTED_ACTION:{action.kind}"},
            dry_run=self._dry_run,
        )

    def poll_events(self) -> list[AdapterEvent]:
        events = list(self._events)
        self._events.clear()
        return events

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._last_nodes[-1] if self._last_nodes else "",
            last_5_nodes=list(self._last_nodes),
            supports_background=False,
            pid=None,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        return list(self._logs[-max(1, int(lines)) :])


__all__ = [
    "MacroActionSpec",
    "MacroGraph",
    "MacroNode",
    "MacroRunResult",
    "MacroRunner",
    "MacroSkillAdapter",
    "WaitFreezeSpec",
]
