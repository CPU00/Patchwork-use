"""Discrete-choice SoM & coarse-to-fine labeled-grid GUI grounder.

Converts continuous pixel grounding into discrete choice selection over
``gemini-decision-2`` (10,000 RPD FREE) and/or ``gemini-4-live`` (UNLIMITED RPD
FREE), breaking the 20 RPD ceiling of scarce spatial pointing VLMs.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import io
import json
import re
import time
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont

from .grounding import GroundingResult, GroundingTier, SomBoxLike, clamp_norm

ChoiceSelectorFn = Callable[
    [Image.Image, str, Sequence[str], dict[str, Any]],
    str | None,
]


def _box_to_pixel_rect(
    box: SomBoxLike,
    img_w: int,
    img_h: int,
) -> tuple[int, int, int, int]:
    """Convert a ``SomBoxLike`` into clamped pixel ``(x1, y1, x2, y2)`` coordinates."""
    coord_space = getattr(box, "coord_space", None)
    x1, y1, x2, y2 = float(box.x1), float(box.y1), float(box.x2), float(box.y2)
    use_norm = coord_space == "norm" or (
        coord_space is None and (max(x1, x2) > img_w or max(y1, y2) > img_h)
    )
    if use_norm:
        px1 = int(round((x1 / 1000.0) * img_w))
        py1 = int(round((y1 / 1000.0) * img_h))
        px2 = int(round((x2 / 1000.0) * img_w))
        py2 = int(round((y2 / 1000.0) * img_h))
    else:
        px1, py1, px2, py2 = int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2))

    px1 = max(0, min(img_w - 1, px1))
    py1 = max(0, min(img_h - 1, py1))
    px2 = max(px1 + 1, min(img_w, px2))
    py2 = max(py1 + 1, min(img_h, py2))
    return px1, py1, px2, py2


def _box_center_norm(
    box: SomBoxLike,
    effective_size: tuple[int, int] | None,
) -> tuple[int, int]:
    """Compute a ``SomBoxLike`` center in ``Normalized1000`` (``0..1000``)."""
    raw_cx = (int(box.x1) + int(box.x2)) / 2.0
    raw_cy = (int(box.y1) + int(box.y2)) / 2.0
    coord_space = getattr(box, "coord_space", None)
    if coord_space == "norm":
        return clamp_norm(raw_cx), clamp_norm(raw_cy)
    if effective_size is not None and effective_size[0] > 0 and effective_size[1] > 0:
        w, h = effective_size
        if coord_space == "pixel" or (max(int(box.x1), int(box.x2)) <= w and max(int(box.y1), int(box.y2)) <= h):
            return clamp_norm((raw_cx * 1000.0) / float(w)), clamp_norm((raw_cy * 1000.0) / float(h))
    return clamp_norm(raw_cx), clamp_norm(raw_cy)


def render_som_overlay(
    image: Image.Image,
    boxes: Sequence[SomBoxLike],
) -> Image.Image:
    """Render high-contrast numbered Set-of-Mark boxes (``[1]..[N]``) on a copy of ``image``."""
    canvas = image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    w, h = canvas.size

    palette: tuple[tuple[int, int, int], ...] = (
        (255, 64, 64),
        (255, 210, 0),
        (0, 220, 255),
        (80, 255, 120),
        (255, 110, 230),
    )

    for idx, box in enumerate(boxes, start=1):
        px1, py1, px2, py2 = _box_to_pixel_rect(box, w, h)
        color = palette[(idx - 1) % len(palette)]
        # Dark outer stroke for contrast on bright backgrounds
        draw.rectangle([max(0, px1 - 1), max(0, py1 - 1), min(w - 1, px2 + 1), min(h - 1, py2 + 1)], outline=(0, 0, 0), width=3)
        draw.rectangle([px1, py1, min(w - 1, px2), min(h - 1, py2)], outline=color, width=2)

        tag = f"[{idx}]"
        bbox = draw.textbbox((0, 0), tag, font=font)
        tw = max(12, bbox[2] - bbox[0])
        th = max(10, bbox[3] - bbox[1])
        pad = 2
        bx1 = max(0, min(w - tw - pad * 2 - 1, px1))
        by1 = max(0, py1 - th - pad * 2) if py1 >= th + pad * 2 else py1
        bx2 = min(w - 1, bx1 + tw + pad * 2)
        by2 = min(h - 1, by1 + th + pad * 2)
        draw.rectangle([bx1, by1, bx2, by2], fill=(0, 0, 0), outline=color, width=1)
        draw.text((bx1 + pad, by1 + pad), tag, fill=(255, 255, 255), font=font)

    return canvas


def render_labeled_grid(
    image: Image.Image,
    *,
    rows: int = 4,
    cols: int = 4,
) -> tuple[Image.Image, dict[str, tuple[int, int, int, int]]]:
    """Draw a high-contrast labeled grid (e.g. ``A1..D4``) and return normalized cell bounds.

    Returns ``(annotated_img, cell_bounds_norm)`` where each label maps to
    ``(x1_norm, y1_norm, x2_norm, y2_norm)`` in ``0..1000``.
    """
    n_rows = max(1, min(26, int(rows)))
    n_cols = max(1, int(cols))
    canvas = image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    w, h = canvas.size

    # Draw grid lines with dark shadow + bright yellow-cyan foreground for visibility.
    for c in range(1, n_cols):
        gx = int(round((c / float(n_cols)) * w))
        draw.line([(gx - 1, 0), (gx - 1, h)], fill=(0, 0, 0), width=1)
        draw.line([(gx + 1, 0), (gx + 1, h)], fill=(0, 0, 0), width=1)
        draw.line([(gx, 0), (gx, h)], fill=(255, 230, 0), width=1)

    for r in range(1, n_rows):
        gy = int(round((r / float(n_rows)) * h))
        draw.line([(0, gy - 1), (w, gy - 1)], fill=(0, 0, 0), width=1)
        draw.line([(0, gy + 1), (w, gy + 1)], fill=(0, 0, 0), width=1)
        draw.line([(0, gy), (w, gy)], fill=(255, 230, 0), width=1)

    cell_bounds_norm: dict[str, tuple[int, int, int, int]] = {}
    for r in range(n_rows):
        row_ch = chr(ord("A") + r)
        y1_norm = clamp_norm((r / float(n_rows)) * 1000.0)
        y2_norm = clamp_norm(((r + 1) / float(n_rows)) * 1000.0)
        py1 = int(round((r / float(n_rows)) * h))
        for c in range(n_cols):
            label = f"{row_ch}{c + 1}"
            x1_norm = clamp_norm((c / float(n_cols)) * 1000.0)
            x2_norm = clamp_norm(((c + 1) / float(n_cols)) * 1000.0)
            cell_bounds_norm[label] = (x1_norm, y1_norm, x2_norm, y2_norm)

            px1 = int(round((c / float(n_cols)) * w))
            bbox = draw.textbbox((0, 0), label, font=font)
            tw = max(10, bbox[2] - bbox[0])
            th = max(10, bbox[3] - bbox[1])
            pad = 2
            bx1 = min(max(0, px1 + 2), max(0, w - tw - pad * 2 - 1))
            by1 = min(max(0, py1 + 2), max(0, h - th - pad * 2 - 1))
            bx2 = min(w - 1, bx1 + tw + pad * 2)
            by2 = min(h - 1, by1 + th + pad * 2)
            draw.rectangle([bx1, by1, bx2, by2], fill=(0, 0, 0), outline=(255, 230, 0), width=1)
            draw.text((bx1 + pad, by1 + pad), label, fill=(255, 255, 255), font=font)

    return canvas, cell_bounds_norm


def _normalize_choice(raw: Any, valid_choices: Sequence[str]) -> str | None:
    """Normalize a model response into one of ``valid_choices`` (or ``None``)."""
    if raw is None:
        return None
    canonical = {c.strip().upper(): c for c in valid_choices}
    text = str(raw).strip()
    if not text:
        return None

    # Direct match (including bracketed "[2]")
    direct = text.strip("[](){}\"'` ").upper()
    if direct in canonical:
        return canonical[direct]

    # Try parsing JSON payload (e.g. {"choice": "B2"}, {"box_id": 2}, {"cell": "A1"}, {"not_found": true})
    try:
        parsed = json.loads(text)
    except Exception:  # noqa: BLE001
        parsed = None
    if isinstance(parsed, dict):
        if parsed.get("not_found") is True and "NONE" in canonical:
            return canonical["NONE"]
        for key in ("choice", "cell", "box_id", "selected", "label"):
            val = parsed.get(key)
            if val is not None:
                norm = str(val).strip("[](){}\"'` ").upper()
                if norm in canonical:
                    return canonical[norm]

    # Token scan inside free-form text
    for match in re.finditer(r"\[?([A-Za-z0-9_]+)\]?", text):
        tok = match.group(1).upper()
        if tok in canonical:
            return canonical[tok]

    return None


def _pil_to_jpeg_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def make_decision2_choice_selector(engine_or_router: Any) -> ChoiceSelectorFn:
    """Adapt ``GeminiDecision2Engine`` or ``CapabilityRouter`` (``FAST_CLASSIFICATION``) into a ``ChoiceSelectorFn``."""

    def _selector(
        image: Image.Image,
        target_desc: str,
        choices: Sequence[str],
        meta: dict[str, Any],
    ) -> str | None:
        mode = str(meta.get("mode", "som_choice"))
        criteria = {
            c: (
                "The target element is NOT visible anywhere in this image."
                if c.upper() == "NONE"
                else f"The target element '{target_desc}' is inside {c}."
            )
            for c in choices
        }
        question_spec: dict[str, Any] = {
            "som_choice": {
                "type": "choice",
                "instructions": (
                    f"Select which labeled {'box' if mode == 'som_choice' else 'grid cell'} "
                    f"contains the UI target: '{target_desc}'. Choose NONE if not visible."
                ),
                "criteria": criteria,
            }
        }
        prompt = (
            f"Locate '{target_desc}'. Choose exactly one label from: {', '.join(choices)}."
        )

        # Case 1: CapabilityRouter (has .invoke)
        if callable(getattr(engine_or_router, "invoke", None)):
            from ..providers.base import ModelCapability, ProviderRequest

            req = ProviderRequest(
                capability=ModelCapability.FAST_CLASSIFICATION,
                prompt=prompt,
                image=image,
                payload={
                    "extra_questions": question_spec,
                    "choices": list(choices),
                    "purpose": "som_selection",
                    **meta,
                },
            )
            resp = engine_or_router.invoke(req)
            if not getattr(resp, "ok", False):
                return None
            data = getattr(resp, "data", {}) or {}
            answers = data.get("answers")
            if isinstance(answers, dict):
                ans = answers.get("som_choice")
                if isinstance(ans, dict) and "choice" in ans:
                    picked = _normalize_choice(ans["choice"], choices)
                    if picked is not None:
                        return picked
            for key in ("choice", "cell", "box_id", "screen_state"):
                if key in data:
                    picked = _normalize_choice(data[key], choices)
                    if picked is not None:
                        return picked
            return _normalize_choice(getattr(resp, "text", ""), choices)

        # Case 2: GeminiDecision2Engine (has .classify_frame)
        if callable(getattr(engine_or_router, "classify_frame", None)):
            jpeg_bytes = _pil_to_jpeg_bytes(image)
            res = engine_or_router.classify_frame(
                jpeg_bytes,
                context=prompt,
                extra_questions=question_spec,
            )
            if not isinstance(res, dict) or not res.get("ok", False):
                return None
            answers = res.get("answers")
            if isinstance(answers, dict):
                ans = answers.get("som_choice")
                if isinstance(ans, dict) and "choice" in ans:
                    picked = _normalize_choice(ans["choice"], choices)
                    if picked is not None:
                        return picked
            return _normalize_choice(res.get("screen_state"), choices)

        raise TypeError(
            "engine_or_router must implement classify_frame(...) or invoke(...)"
        )

    return _selector


def make_live_choice_selector(live_fn_or_router: Any) -> ChoiceSelectorFn:
    """Adapt a ``gemini-4-live`` callback or ``CapabilityRouter`` (``REALTIME_VIDEO``) into a ``ChoiceSelectorFn``."""

    def _selector(
        image: Image.Image,
        target_desc: str,
        choices: Sequence[str],
        meta: dict[str, Any],
    ) -> str | None:
        prompt = (
            f"Locate the UI target '{target_desc}'. "
            f"Reply with ONLY one choice from: {', '.join(choices)}."
        )

        # Case 1: CapabilityRouter (has .invoke)
        if callable(getattr(live_fn_or_router, "invoke", None)):
            from ..providers.base import ModelCapability, ProviderRequest

            req = ProviderRequest(
                capability=ModelCapability.REALTIME_VIDEO,
                prompt=prompt,
                image=image,
                payload={
                    "choices": list(choices),
                    "purpose": "som_selection",
                    **meta,
                },
            )
            resp = live_fn_or_router.invoke(req)
            if not getattr(resp, "ok", False):
                return None
            data = getattr(resp, "data", {}) or {}
            for key in ("choice", "cell", "box_id"):
                if key in data:
                    picked = _normalize_choice(data[key], choices)
                    if picked is not None:
                        return picked
            return _normalize_choice(getattr(resp, "text", ""), choices)

        # Case 2: Direct callback
        if callable(live_fn_or_router):
            try:
                raw = live_fn_or_router(image, target_desc, choices, meta)
            except TypeError:
                raw = live_fn_or_router(image, prompt)
            return _normalize_choice(raw, choices)

        raise TypeError("live_fn_or_router must be callable or implement invoke(...)")

    return _selector


class SoMGridGrounder:
    """Discrete-choice SoM overlay & multi-pass labeled-grid zoom grounder."""

    def __init__(
        self,
        *,
        decision_selector: ChoiceSelectorFn | None = None,
        live_selector: ChoiceSelectorFn | None = None,
        grid_rows: int = 4,
        grid_cols: int = 4,
        zoom_passes: int = 2,
        zoom_padding_frac: float = 0.10,
    ) -> None:
        self.decision_selector: ChoiceSelectorFn | None = decision_selector
        self.live_selector: ChoiceSelectorFn | None = live_selector
        self.grid_rows: int = max(1, min(26, int(grid_rows)))
        self.grid_cols: int = max(1, int(grid_cols))
        self.zoom_passes: int = max(1, int(zoom_passes))
        self.zoom_padding_frac: float = max(0.0, min(0.5, float(zoom_padding_frac)))

    def is_available(self) -> bool:
        """Return True if at least one discrete-choice selector is configured."""
        return self.decision_selector is not None or self.live_selector is not None

    def _select_choice(
        self,
        image: Image.Image,
        target_desc: str,
        choices: Sequence[str],
        meta: dict[str, Any],
    ) -> tuple[str | None, Literal["decision2", "live"] | None]:
        if self.decision_selector is not None:
            try:
                raw = self.decision_selector(image, target_desc, choices, meta)
                picked = _normalize_choice(raw, choices)
                if picked is not None:
                    return picked, "decision2"
            except Exception:  # noqa: BLE001
                pass

        if self.live_selector is not None:
            try:
                raw = self.live_selector(image, target_desc, choices, meta)
                picked = _normalize_choice(raw, choices)
                if picked is not None:
                    return picked, "live"
            except Exception:  # noqa: BLE001
                pass

        return None, None

    def ground(
        self,
        image: Image.Image,
        target_desc: str,
        *,
        som_boxes: Sequence[SomBoxLike] | None = None,
        image_size: tuple[int, int] | None = None,
    ) -> GroundingResult:
        """Resolve ``target_desc`` via SoM box choice or coarse-to-fine labeled grid zoom."""
        t0 = time.perf_counter()
        desc = target_desc.strip()
        if not desc:
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="none",
                latency_ms=0.0,
                reason="empty_target_desc",
            )
        if not self.is_available():
            return GroundingResult(
                ok=False,
                x_norm=None,
                y_norm=None,
                tier="none",
                latency_ms=0.0,
                reason="som_grid_grounder_unavailable",
            )

        effective_size = image_size if image_size is not None else image.size

        # Branch 1: Discrete Set-of-Mark box selection
        if som_boxes:
            overlay = render_som_overlay(image, som_boxes)
            choices = [str(i) for i in range(1, len(som_boxes) + 1)] + ["NONE"]
            chosen, source = self._select_choice(
                overlay,
                desc,
                choices,
                {"mode": "som_choice", "num_boxes": len(som_boxes)},
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            tier: GroundingTier = (
                "som_choice_decision2"
                if source == "decision2"
                else ("som_choice_live" if source == "live" else "none")
            )
            if chosen == "NONE":
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier=tier,
                    not_found=True,
                    latency_ms=round(elapsed_ms, 2),
                    raw_output="NONE",
                    reason=f"{tier}:not_found",
                )
            if chosen is None:
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="none",
                    not_found=False,
                    latency_ms=round(elapsed_ms, 2),
                    reason="som_choice_selector_failed",
                )
            try:
                box_idx = int(chosen) - 1
            except ValueError:
                box_idx = -1
            if box_idx < 0 or box_idx >= len(som_boxes):
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier=tier,
                    not_found=False,
                    latency_ms=round(elapsed_ms, 2),
                    raw_output=chosen,
                    reason=f"{tier}:invalid_box_index:{chosen}",
                )
            selected_box = som_boxes[box_idx]
            cx, cy = _box_center_norm(selected_box, effective_size)
            return GroundingResult(
                ok=True,
                x_norm=cx,
                y_norm=cy,
                tier=tier,
                not_found=False,
                latency_ms=round(elapsed_ms, 2),
                raw_output=chosen,
                reason=f"{tier}:box_{chosen}:{selected_box.label}",
            )

        # Branch 2: Coarse-to-fine labeled grid zoom
        full_rgb = image.convert("RGB")
        full_w, full_h = full_rgb.size
        win_x1, win_y1, win_x2, win_y2 = 0.0, 0.0, 1000.0, 1000.0
        current_img = full_rgb
        last_source: Literal["decision2", "live"] | None = None
        trace: list[str] = []

        for pass_idx in range(self.zoom_passes):
            grid_img, cell_bounds = render_labeled_grid(
                current_img,
                rows=self.grid_rows,
                cols=self.grid_cols,
            )
            choices = list(cell_bounds.keys()) + ["NONE"]
            chosen, source = self._select_choice(
                grid_img,
                desc,
                choices,
                {
                    "mode": "grid_choice",
                    "pass_idx": pass_idx,
                    "zoom_passes": self.zoom_passes,
                    "window_norm": (win_x1, win_y1, win_x2, win_y2),
                },
            )
            if source is not None:
                last_source = source

            grid_tier: GroundingTier = (
                "grid_choice_decision2"
                if last_source == "decision2"
                else ("grid_choice_live" if last_source == "live" else "none")
            )

            if chosen == "NONE":
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier=grid_tier,
                    not_found=True,
                    latency_ms=round(elapsed_ms, 2),
                    raw_output="->".join([*trace, "NONE"]),
                    reason=f"{grid_tier}:not_found",
                )

            if chosen is None or chosen not in cell_bounds:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return GroundingResult(
                    ok=False,
                    x_norm=None,
                    y_norm=None,
                    tier="none",
                    not_found=False,
                    latency_ms=round(elapsed_ms, 2),
                    raw_output="->".join(trace),
                    reason="grid_choice_selector_failed",
                )

            trace.append(chosen)
            cx1, cy1, cx2, cy2 = cell_bounds[chosen]
            span_x = win_x2 - win_x1
            span_y = win_y2 - win_y1
            abs_x1 = win_x1 + span_x * (cx1 / 1000.0)
            abs_y1 = win_y1 + span_y * (cy1 / 1000.0)
            abs_x2 = win_x1 + span_x * (cx2 / 1000.0)
            abs_y2 = win_y1 + span_y * (cy2 / 1000.0)

            if pass_idx == self.zoom_passes - 1:
                gx = clamp_norm((abs_x1 + abs_x2) / 2.0)
                gy = clamp_norm((abs_y1 + abs_y2) / 2.0)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return GroundingResult(
                    ok=True,
                    x_norm=gx,
                    y_norm=gy,
                    tier=grid_tier,
                    not_found=False,
                    latency_ms=round(elapsed_ms, 2),
                    raw_output="->".join(trace),
                    reason=f"{grid_tier}:{','.join(trace)}",
                )

            # Prepare padded crop for the next zoom pass
            pad_x = (abs_x2 - abs_x1) * self.zoom_padding_frac
            pad_y = (abs_y2 - abs_y1) * self.zoom_padding_frac
            crop_x1_norm = max(0.0, abs_x1 - pad_x)
            crop_y1_norm = max(0.0, abs_y1 - pad_y)
            crop_x2_norm = min(1000.0, abs_x2 + pad_x)
            crop_y2_norm = min(1000.0, abs_y2 + pad_y)

            px1 = max(0, min(full_w - 1, int(round((crop_x1_norm / 1000.0) * full_w))))
            py1 = max(0, min(full_h - 1, int(round((crop_y1_norm / 1000.0) * full_h))))
            px2 = max(px1 + 1, min(full_w, int(round((crop_x2_norm / 1000.0) * full_w))))
            py2 = max(py1 + 1, min(full_h, int(round((crop_y2_norm / 1000.0) * full_h))))

            # Align normalized window strictly to integer pixel crop boundaries.
            win_x1 = (px1 / float(full_w)) * 1000.0
            win_y1 = (py1 / float(full_h)) * 1000.0
            win_x2 = (px2 / float(full_w)) * 1000.0
            win_y2 = (py2 / float(full_h)) * 1000.0
            current_img = full_rgb.crop((px1, py1, px2, py2))

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return GroundingResult(
            ok=False,
            x_norm=None,
            y_norm=None,
            tier="none",
            not_found=False,
            latency_ms=round(elapsed_ms, 2),
            reason="grid_choice_exhausted",
        )


__all__ = [
    "ChoiceSelectorFn",
    "SoMGridGrounder",
    "make_decision2_choice_selector",
    "make_live_choice_selector",
    "render_labeled_grid",
    "render_som_overlay",
]
