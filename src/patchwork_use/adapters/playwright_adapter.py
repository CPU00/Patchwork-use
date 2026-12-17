"""Tier S1 browser semantic SkillAdapter powered by optional Playwright (CDP / headless).

Zero hard dependency on ``playwright``: offline ``dry_run=True`` mode and mock
``page`` injection work without installing Playwright, while ``dry_run=False``
lazily imports ``playwright.sync_api`` and degrades gracefully with
``PLAYWRIGHT_NOT_INSTALLED`` if absent.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import time
from typing import Any

from PIL import Image, ImageDraw

from ..core.protocol import (
    ActionResult,
    ActionSpec,
    AdapterEvent,
    AdapterState,
    AdapterStatus,
    FramePacket,
    SomBox,
)
from .base import SkillAdapter

_DOM_SOM_SELECTOR = "button, a, input, select, textarea, [role=button]"

_DOM_SOM_EXTRACTOR_JS = f"""() => {{
  const nodes = Array.from(document.querySelectorAll({_DOM_SOM_SELECTOR!r}));
  const out = [];
  for (const el of nodes) {{
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width < 2 || rect.height < 2) continue;
    const label = (
      el.getAttribute('aria-label') ||
      el.innerText ||
      el.getAttribute('placeholder') ||
      el.getAttribute('name') ||
      el.getAttribute('id') ||
      el.tagName ||
      ''
    ).trim().slice(0, 80);
    out.push({{
      label,
      tag: (el.tagName || '').toLowerCase(),
      role: el.getAttribute('role') || '',
      x1: Math.round(rect.left),
      y1: Math.round(rect.top),
      x2: Math.round(rect.right),
      y2: Math.round(rect.bottom),
    }});
  }}
  return out;
}}"""


@dataclass(slots=True)
class PlaywrightConfig:
    """Configuration for :class:`PlaywrightAdapter`."""

    cdp_url: str | None = None
    headless: bool = False
    viewport: tuple[int, int] = (1280, 720)
    dry_run: bool = True


class PlaywrightAdapter(SkillAdapter):
    """Tier S1 semantic browser adapter bridging DOM actions and SoM into ``PatchworkArbitrator``."""

    name: str = "playwright"

    def __init__(
        self,
        cfg: PlaywrightConfig | None = None,
        *,
        page: Any = None,
        _force_missing_playwright: bool = False,
    ) -> None:
        self.cfg = cfg if cfg is not None else PlaywrightConfig()
        self._page: Any = page
        self._force_missing_playwright = bool(_force_missing_playwright)
        self._pw_cm: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._dry_run: bool = bool(self.cfg.dry_run)
        self._state: AdapterState = "IDLE"
        self._active_task: str = ""
        self._last_nodes: list[str] = []
        self._events: list[AdapterEvent] = []
        self._logs: list[str] = []
        self._current_url: str = "about:blank"

    def _log(self, msg: str) -> None:
        self._logs.append(f"[{int(time.time() * 1000)}] {msg}")
        if len(self._logs) > 200:
            self._logs = self._logs[-200:]

    def _push_node(self, node_name: str) -> None:
        if node_name:
            self._last_nodes.append(node_name)
            self._last_nodes = self._last_nodes[-5:]

    def _emit_event(
        self,
        kind: str,
        *,
        task_name: str = "",
        node_name: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        self._events.append(
            AdapterEvent(
                timestamp_ms=int(time.time() * 1000),
                adapter=self.name,
                kind=kind,
                task_name=task_name or self._active_task,
                node_name=node_name,
                detail=dict(detail or {}),
            )
        )

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        self._dry_run = bool(dry_run)
        self._state = "IDLE"
        if self._dry_run:
            self._log("attach(dry_run=True)")
            return {
                "ok": True,
                "adapter": self.name,
                "dry_run": True,
                "viewport": self.cfg.viewport,
            }

        if self._page is not None:
            self._log("attach(dry_run=False, mode=injected_page)")
            return {
                "ok": True,
                "adapter": self.name,
                "dry_run": False,
                "attached_mode": "injected_page",
                "viewport": self.cfg.viewport,
            }

        if self._force_missing_playwright:
            self._state = "ERROR"
            self._log("attach failed: PLAYWRIGHT_NOT_INSTALLED (forced)")
            return {
                "ok": False,
                "adapter": self.name,
                "dry_run": False,
                "reason": "PLAYWRIGHT_NOT_INSTALLED",
            }

        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError:
            self._state = "ERROR"
            self._log("attach failed: PLAYWRIGHT_NOT_INSTALLED")
            return {
                "ok": False,
                "adapter": self.name,
                "dry_run": False,
                "reason": "PLAYWRIGHT_NOT_INSTALLED",
            }

        try:
            self._pw_cm = sync_playwright().start()
            w, h = self.cfg.viewport
            if self.cfg.cdp_url:
                self._browser = self._pw_cm.chromium.connect_over_cdp(self.cfg.cdp_url)
                contexts = list(self._browser.contexts)
                self._context = (
                    contexts[0]
                    if contexts
                    else self._browser.new_context(viewport={"width": w, "height": h})
                )
                pages = list(self._context.pages)
                self._page = pages[0] if pages else self._context.new_page()
            else:
                self._browser = self._pw_cm.chromium.launch(headless=self.cfg.headless)
                self._context = self._browser.new_context(viewport={"width": w, "height": h})
                self._page = self._context.new_page()
            self._log(f"attach(dry_run=False, cdp_url={self.cfg.cdp_url!r})")
            return {
                "ok": True,
                "adapter": self.name,
                "dry_run": False,
                "attached_mode": "cdp" if self.cfg.cdp_url else "launch",
                "viewport": self.cfg.viewport,
            }
        except Exception as exc:  # noqa: BLE001
            self._state = "ERROR"
            self._log(f"attach error: {exc}")
            return {"ok": False, "adapter": self.name, "dry_run": False, "reason": str(exc)}

    def list_skills(self) -> list[str]:
        return ["navigate", "click_selector", "fill_selector", "evaluate_js", "extract_som"]

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(options or {})
        self._active_task = skill_name
        self._state = "RUNNING"
        self._push_node(skill_name)

        if skill_name not in self.list_skills():
            reason = f"UNKNOWN_SKILL:{skill_name}"
            self._state = "ERROR"
            self._emit_event("on_error", task_name=skill_name, node_name=skill_name, detail={"reason": reason})
            return {"ok": False, "skill": skill_name, "reason": reason}

        if skill_name == "extract_som":
            pkt = self.grab_frame_som()
            self._state = "IDLE"
            if pkt is None:
                return {"ok": False, "skill": skill_name, "reason": "NO_FRAME"}
            return {
                "ok": True,
                "skill": skill_name,
                "dry_run": self._dry_run,
                "som_count": len(pkt.som_boxes),
                "som_boxes": [b.to_dict() for b in pkt.som_boxes],
            }

        if self._dry_run:
            if skill_name == "navigate":
                self._current_url = str(opts.get("url", self._current_url))
            self._state = "IDLE"
            self._log(f"dry_run skill={skill_name} opts={opts}")
            self._emit_event(
                "skill_completed",
                task_name=skill_name,
                node_name=skill_name,
                detail={"dry_run": True, "options": opts},
            )
            return {"ok": True, "skill": skill_name, "dry_run": True, "options": opts}

        if self._page is None:
            reason = "PAGE_NOT_ATTACHED"
            self._state = "ERROR"
            self._emit_event("on_error", task_name=skill_name, node_name=skill_name, detail={"reason": reason})
            return {"ok": False, "skill": skill_name, "reason": reason}

        try:
            result_val: Any = None
            if skill_name == "navigate":
                url = str(opts.get("url", "")).strip()
                if not url:
                    raise ValueError("navigate requires 'url' option")
                self._page.goto(url)
                self._current_url = url
                result_val = {"url": url}
            elif skill_name == "click_selector":
                selector = str(opts.get("selector", "")).strip()
                if not selector:
                    raise ValueError("click_selector requires 'selector' option")
                self._page.locator(selector).click()
                result_val = {"selector": selector}
            elif skill_name == "fill_selector":
                selector = str(opts.get("selector", "")).strip()
                if not selector:
                    raise ValueError("fill_selector requires 'selector' option")
                value = str(opts.get("value", ""))
                self._page.locator(selector).fill(value)
                result_val = {"selector": selector, "value": value}
            elif skill_name == "evaluate_js":
                expr = str(opts.get("expression", opts.get("script", ""))).strip()
                if not expr:
                    raise ValueError("evaluate_js requires 'expression' option")
                result_val = self._page.evaluate(expr)

            self._state = "IDLE"
            self._log(f"run_skill ok: {skill_name}")
            self._emit_event(
                "skill_completed",
                task_name=skill_name,
                node_name=skill_name,
                detail={"dry_run": False},
            )
            return {"ok": True, "skill": skill_name, "dry_run": False, "result": result_val}
        except Exception as exc:  # noqa: BLE001
            self._state = "ERROR"
            self._log(f"run_skill error ({skill_name}): {exc}")
            self._emit_event(
                "on_error",
                task_name=skill_name,
                node_name=skill_name,
                detail={"reason": str(exc)},
            )
            return {"ok": False, "skill": skill_name, "dry_run": False, "reason": str(exc)}

    def stop_skill(self) -> dict[str, Any]:
        prev = self._active_task
        self._active_task = ""
        self._state = "STOPPED"
        self._log(f"stop_skill(prev={prev})")
        return {"ok": True, "stopped_task": prev}

    def close(self) -> None:
        """Close any Playwright browser/runtime resources opened by :meth:`attach`."""
        for obj in (self._browser, self._pw_cm):
            if obj is not None:
                try:
                    if hasattr(obj, "close"):
                        obj.close()
                    elif hasattr(obj, "stop"):
                        obj.stop()
                except Exception:  # noqa: BLE001
                    pass
        self._browser = None
        self._context = None
        self._pw_cm = None

    def invoke_autofight(
        self,
        *,
        timeout_s: float = 90.0,
        exit_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        _ = (timeout_s, exit_nodes)
        return {"ok": False, "reason": "AUTOFIGHT_NOT_SUPPORTED_IN_PLAYWRIGHT_ADAPTER"}

    def _synthetic_viewport_frame(self) -> tuple[Image.Image, list[SomBox]]:
        w, h = self.cfg.viewport
        img = Image.new("RGB", (w, h), (22, 26, 36))
        draw = ImageDraw.Draw(img)
        draw.rectangle([40, 40, 260, 96], fill=(45, 95, 180), outline=(240, 240, 255), width=2)
        draw.rectangle([40, 120, 420, 170], fill=(35, 42, 58), outline=(180, 190, 210), width=2)
        boxes = [
            SomBox(box_id="D1", label="Submit", x1=40, y1=40, x2=260, y2=96, score=1.0, source="dom"),
            SomBox(box_id="D2", label="Search", x1=40, y1=120, x2=420, y2=170, score=1.0, source="dom"),
        ]
        return img, boxes

    def grab_frame_som(self) -> FramePacket | None:
        ts_ms = int(time.time() * 1000)
        if self._dry_run or self._page is None:
            img, boxes = self._synthetic_viewport_frame()
            w, h = img.size
            return FramePacket(
                image=img,
                timestamp_ms=ts_ms,
                source_label=f"playwright:dry_run:{self._current_url}",
                width=w,
                height=h,
                som_boxes=boxes,
            )

        w, h = self.cfg.viewport
        img: Image.Image | None = None
        try:
            raw = self._page.screenshot(type="png")
            if isinstance(raw, (bytes, bytearray)) and raw:
                with Image.open(io.BytesIO(raw)) as loaded:
                    img = loaded.convert("RGB")
        except Exception as exc:  # noqa: BLE001
            self._log(f"screenshot fallback: {exc}")

        if img is None:
            img = Image.new("RGB", (w, h), (22, 26, 36))

        som_boxes: list[SomBox] = []
        try:
            raw_elems = self._page.evaluate(_DOM_SOM_EXTRACTOR_JS)
            if isinstance(raw_elems, list):
                for idx, item in enumerate(raw_elems, start=1):
                    if not isinstance(item, dict):
                        continue
                    if all(k in item for k in ("x1", "y1", "x2", "y2")):
                        x1, y1, x2, y2 = (
                            int(round(float(item["x1"]))),
                            int(round(float(item["y1"]))),
                            int(round(float(item["x2"]))),
                            int(round(float(item["y2"]))),
                        )
                    elif all(k in item for k in ("x", "y", "width", "height")):
                        x1 = int(round(float(item["x"])))
                        y1 = int(round(float(item["y"])))
                        x2 = x1 + int(round(float(item["width"])))
                        y2 = y1 + int(round(float(item["height"])))
                    else:
                        continue
                    if x2 <= x1 or y2 <= y1:
                        continue
                    label = str(item.get("label") or item.get("text") or item.get("tag") or f"el_{idx}")
                    som_boxes.append(
                        SomBox(
                            box_id=f"D{idx}",
                            label=label,
                            x1=x1,
                            y1=y1,
                            x2=x2,
                            y2=y2,
                            score=1.0,
                            source="dom",
                            coord_space="pixel",
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            self._log(f"dom som extraction failed: {exc}")

        iw, ih = img.size
        return FramePacket(
            image=img,
            timestamp_ms=ts_ms,
            source_label=f"playwright:{self._current_url}",
            width=iw,
            height=ih,
            som_boxes=som_boxes,
        )

    def _resolve_xy_px(self, params: dict[str, Any], x_key: str = "x", y_key: str = "y") -> tuple[int, int]:
        w, h = self.cfg.viewport
        px_x_key = f"{x_key}_px"
        px_y_key = f"{y_key}_px"
        norm_x_key = f"{x_key}_norm"
        norm_y_key = f"{y_key}_norm"
        if px_x_key in params and px_y_key in params:
            return int(params[px_x_key]), int(params[px_y_key])
        if x_key in params and y_key in params:
            return int(params[x_key]), int(params[y_key])
        xn = int(params.get(norm_x_key, 500))
        yn = int(params.get(norm_y_key, 500))
        return int(round(w * max(0, min(1000, xn)) / 1000.0)), int(
            round(h * max(0, min(1000, yn)) / 1000.0)
        )

    def send_input(self, action: ActionSpec) -> ActionResult:
        p = action.params
        if self._dry_run:
            self._log(f"dry_run send_input({action.kind}, {p})")
            return ActionResult(ok=True, kind=action.kind, detail={"params": dict(p)}, dry_run=True)

        if self._page is None:
            return ActionResult(
                ok=False,
                kind=action.kind,
                detail={"reason": "PAGE_NOT_ATTACHED"},
                dry_run=False,
            )

        try:
            if action.kind == "click":
                x_px, y_px = self._resolve_xy_px(p)
                button = str(p.get("button", "left"))
                clicks = max(1, int(p.get("clicks", 1)))
                self._page.mouse.click(x_px, y_px, button=button, click_count=clicks)
                return ActionResult(
                    ok=True,
                    kind="click",
                    detail={"x_px": x_px, "y_px": y_px, "button": button, "clicks": clicks},
                    dry_run=False,
                )

            if action.kind == "key":
                key_name = str(p.get("key") or p.get("vk_name") or "Enter")
                self._page.keyboard.press(key_name)
                return ActionResult(
                    ok=True,
                    kind="key",
                    detail={"key": key_name},
                    dry_run=False,
                )

            if action.kind == "scroll":
                dx = int(p.get("delta_x", 0))
                dy = int(p.get("delta_y", p.get("delta", 120)))
                self._page.mouse.wheel(dx, dy)
                return ActionResult(
                    ok=True,
                    kind="scroll",
                    detail={"delta_x": dx, "delta_y": dy},
                    dry_run=False,
                )

            if action.kind == "drag":
                x1, y1 = self._resolve_xy_px(p, "x1", "y1")
                x2, y2 = self._resolve_xy_px(p, "x2", "y2")
                self._page.mouse.move(x1, y1)
                self._page.mouse.down()
                self._page.mouse.move(x2, y2)
                self._page.mouse.up()
                return ActionResult(
                    ok=True,
                    kind="drag",
                    detail={"x1_px": x1, "y1_px": y1, "x2_px": x2, "y2_px": y2},
                    dry_run=False,
                )

            return ActionResult(
                ok=False,
                kind=action.kind,
                detail={"reason": f"UNSUPPORTED_ACTION:{action.kind}"},
                dry_run=False,
            )
        except Exception as exc:  # noqa: BLE001
            return ActionResult(
                ok=False,
                kind=action.kind,
                detail={"reason": str(exc)},
                dry_run=False,
            )

    def poll_events(self) -> list[AdapterEvent]:
        out = list(self._events)
        self._events.clear()
        return out

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._last_nodes[-1] if self._last_nodes else "",
            last_5_nodes=list(self._last_nodes),
            supports_background=True,
            pid=None,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        return list(self._logs[-max(1, int(lines)) :])


__all__ = [
    "PlaywrightAdapter",
    "PlaywrightConfig",
]
