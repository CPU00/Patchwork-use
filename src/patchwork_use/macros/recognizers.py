"""Zero-dependency visual and semantic recognizers for MacroGraph execution.

Baseline requires only stdlib + Pillow + NumPy. Optional accelerators
(OpenCV, RapidOCR, WinRT OCR, Pywinauto UIA) are imported lazily and
degrade gracefully when absent.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import re
import sys
from typing import Any, Literal, Protocol

import numpy as np
from PIL import Image


@dataclass(slots=True)
class RecognitionHit:
    """Outcome of evaluating a :class:`Recognizer` against a frame."""

    ok: bool
    kind: str
    box_px: tuple[int, int, int, int] | None = None
    score: float = 0.0
    label: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def center_px(self) -> tuple[int, int] | None:
        if self.box_px is None:
            return None
        x1, y1, x2, y2 = self.box_px
        return ((x1 + x2) // 2, (y1 + y2) // 2)


class Recognizer(ABC):
    """Abstract recognizer producing a :class:`RecognitionHit` from a PIL image."""

    @abstractmethod
    def match(self, image: Image.Image) -> RecognitionHit: ...


def _crop_roi_norm(
    image: Image.Image,
    roi_norm: tuple[int, int, int, int] | None,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Crop ``image`` using normalized ``0..1000`` ``(x1, y1, x2, y2)`` coordinates."""
    w, h = image.size
    if roi_norm is None:
        return image, (0, 0, w, h)
    nx1, ny1, nx2, ny2 = (
        max(0, min(1000, int(roi_norm[0]))),
        max(0, min(1000, int(roi_norm[1]))),
        max(0, min(1000, int(roi_norm[2]))),
        max(0, min(1000, int(roi_norm[3]))),
    )
    x1 = max(0, min(w - 1, int(round(w * nx1 / 1000.0))))
    y1 = max(0, min(h - 1, int(round(h * ny1 / 1000.0))))
    x2 = max(x1 + 1, min(w, int(round(w * nx2 / 1000.0))))
    y2 = max(y1 + 1, min(h, int(round(h * ny2 / 1000.0))))
    return image.crop((x1, y1, x2, y2)), (x1, y1, x2, y2)


def _load_rgb_image(source: Image.Image | Path) -> Image.Image:
    if isinstance(source, Image.Image):
        return source.convert("RGB")
    with Image.open(source) as im:
        return im.convert("RGB")


def _fft_correlate2d_valid(image_2d: np.ndarray, kernel_2d: np.ndarray) -> np.ndarray:
    """Compute valid-region 2D cross-correlation via real FFT."""
    ih, iw = image_2d.shape
    kh, kw = kernel_2d.shape
    out_h = ih - kh + 1
    out_w = iw - kw + 1
    fft_h = 1 << (ih + kh - 2).bit_length()
    fft_w = 1 << (iw + kw - 2).bit_length()
    flipped = kernel_2d[::-1, ::-1]
    fa = np.fft.rfft2(image_2d, s=(fft_h, fft_w))
    fb = np.fft.rfft2(flipped, s=(fft_h, fft_w))
    conv = np.fft.irfft2(fa * fb, s=(fft_h, fft_w))
    return conv[kh - 1 : kh - 1 + out_h, kw - 1 : kw - 1 + out_w]


def _box_sum_2d(arr: np.ndarray, kh: int, kw: int) -> np.ndarray:
    """Exact O(H*W) sliding window sum using a 2D summed-area table."""
    h, w = arr.shape
    sat = np.zeros((h + 1, w + 1), dtype=np.float64)
    sat[1:, 1:] = np.cumsum(np.cumsum(arr, axis=0), axis=1)
    return sat[kh:, kw:] - sat[:-kh, kw:] - sat[kh:, :-kw] + sat[:-kh, :-kw]


def _numpy_ncc_match(
    img_rgb: np.ndarray,
    tmpl_rgb: np.ndarray,
    *,
    green_mask: bool = False,
) -> tuple[float, tuple[int, int]]:
    """Pure-NumPy zero-mean normalized cross-correlation (TM_CCOEFF_NORMED equivalent).

    Returns ``(best_score, (best_x, best_y))`` in ROI-local pixel coordinates.
    """
    ih, iw, _ = img_rgb.shape
    th, tw, _ = tmpl_rgb.shape
    if th <= 0 or tw <= 0 or th > ih or tw > iw:
        return -1.0, (0, 0)

    if green_mask:
        mask = ~(
            (tmpl_rgb[:, :, 1] >= 230)
            & (tmpl_rgb[:, :, 0] <= 40)
            & (tmpl_rgb[:, :, 2] <= 40)
        )
        mask_f = mask.astype(np.float64)
        valid_count = float(mask_f.sum())
        if valid_count < 1.0:
            return -1.0, (0, 0)
    else:
        mask_f = None
        valid_count = float(th * tw)

    img_f = img_rgb.astype(np.float64)
    tmpl_f = tmpl_rgb.astype(np.float64)

    out_h = ih - th + 1
    out_w = iw - tw + 1
    num = np.zeros((out_h, out_w), dtype=np.float64)
    img_var = np.zeros((out_h, out_w), dtype=np.float64)
    tmpl_energy = 0.0

    for c in range(3):
        ic = img_f[:, :, c]
        tc = tmpl_f[:, :, c]
        if mask_f is not None:
            t_mean = float((tc * mask_f).sum() / valid_count)
            t0 = (tc - t_mean) * mask_f
            tmpl_energy += float((t0 * t0).sum())
            num += _fft_correlate2d_valid(ic, t0)
            sum_i = _fft_correlate2d_valid(ic, mask_f)
            sum_i2 = _fft_correlate2d_valid(ic * ic, mask_f)
        else:
            t_mean = float(tc.mean())
            t0 = tc - t_mean
            tmpl_energy += float((t0 * t0).sum())
            num += _fft_correlate2d_valid(ic, t0)
            sum_i = _box_sum_2d(ic, th, tw)
            sum_i2 = _box_sum_2d(ic * ic, th, tw)
        ch_var = np.maximum(0.0, sum_i2 - (sum_i * sum_i) / valid_count)
        img_var += ch_var

    if tmpl_energy < 1e-8:
        # Constant-color template fallback: match by negative normalized L1 error
        err = np.zeros((out_h, out_w), dtype=np.float64)
        for c in range(3):
            ic = img_f[:, :, c]
            t_val = (
                float((tmpl_f[:, :, c] * mask_f).sum() / valid_count)
                if mask_f is not None
                else float(tmpl_f[:, :, c].mean())
            )
            diff = np.abs(ic - t_val)
            if mask_f is not None:
                err += _fft_correlate2d_valid(diff, mask_f) / valid_count
            else:
                err += _box_sum_2d(diff, th, tw) / valid_count
        score_map = np.clip(1.0 - err / (3.0 * 255.0), -1.0, 1.0)
    else:
        denom = np.sqrt(np.maximum(0.0, img_var * tmpl_energy))
        score_map = np.where(denom > 1e-8, num / np.where(denom > 1e-8, denom, 1.0), 0.0)
        score_map = np.clip(score_map, -1.0, 1.0)

    flat_idx = int(np.argmax(score_map))
    by, bx = divmod(flat_idx, out_w)
    return float(score_map[by, bx]), (int(bx), int(by))


def _try_import_cv2() -> Any | None:
    try:
        import cv2  # type: ignore[import-not-found]

        return cv2
    except Exception:  # noqa: BLE001
        return None


class DirectHitRecognizer(Recognizer):
    """Unconditionally succeeds, returning the ROI (or full-frame) bounding box."""

    def __init__(self, roi_norm: tuple[int, int, int, int] | None = None) -> None:
        self.roi_norm = roi_norm

    def match(self, image: Image.Image) -> RecognitionHit:
        _, box = _crop_roi_norm(image, self.roi_norm)
        return RecognitionHit(
            ok=True,
            kind="direct",
            box_px=box,
            score=1.0,
            label="direct",
            detail={"roi_norm": self.roi_norm},
        )


class TemplateMatchRecognizer(Recognizer):
    """Multi-scale template matcher with OpenCV fast path and pure-NumPy NCC fallback."""

    def __init__(
        self,
        templates: Sequence[Image.Image | Path],
        *,
        roi_norm: tuple[int, int, int, int] | None = None,
        threshold: float = 0.82,
        scales: Sequence[float] = (1.0,),
        green_mask: bool = False,
        prefer_cv2: bool = True,
    ) -> None:
        self.templates: list[Image.Image] = [_load_rgb_image(t) for t in templates]
        self.roi_norm = roi_norm
        self.threshold = float(threshold)
        self.scales: tuple[float, ...] = tuple(float(s) for s in scales if float(s) > 0.0) or (1.0,)
        self.green_mask = bool(green_mask)
        self.prefer_cv2 = bool(prefer_cv2)

    def _match_single(
        self,
        roi_arr: np.ndarray,
        tmpl_img: Image.Image,
        cv2_mod: Any | None,
    ) -> tuple[float, tuple[int, int], tuple[int, int], str]:
        tmpl_arr = np.asarray(tmpl_img, dtype=np.uint8)
        th, tw = tmpl_arr.shape[:2]
        ih, iw = roi_arr.shape[:2]
        if th > ih or tw > iw or th <= 0 or tw <= 0:
            return -1.0, (0, 0), (tw, th), "skipped"

        if cv2_mod is not None and not self.green_mask:
            res = cv2_mod.matchTemplate(roi_arr, tmpl_arr, cv2_mod.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2_mod.minMaxLoc(res)
            return float(max_val), (int(max_loc[0]), int(max_loc[1])), (tw, th), "cv2"

        score, loc = _numpy_ncc_match(roi_arr, tmpl_arr, green_mask=self.green_mask)
        return score, loc, (tw, th), "numpy"

    def match(self, image: Image.Image) -> RecognitionHit:
        if not self.templates:
            return RecognitionHit(ok=False, kind="template", detail={"reason": "NO_TEMPLATES"})

        roi_img, (ox, oy, _, _) = _crop_roi_norm(image.convert("RGB"), self.roi_norm)
        roi_arr = np.asarray(roi_img, dtype=np.uint8)
        cv2_mod = _try_import_cv2() if self.prefer_cv2 else None

        best_score = -1.0
        best_box: tuple[int, int, int, int] | None = None
        best_meta: dict[str, Any] = {}

        for t_idx, tmpl in enumerate(self.templates):
            base_w, base_h = tmpl.size
            for scale in self.scales:
                if abs(scale - 1.0) < 1e-6:
                    scaled = tmpl
                else:
                    nw = max(1, int(round(base_w * scale)))
                    nh = max(1, int(round(base_h * scale)))
                    scaled = tmpl.resize((nw, nh), Image.Resampling.BILINEAR)
                score, (bx, by), (tw, th), backend = self._match_single(roi_arr, scaled, cv2_mod)
                if score > best_score:
                    best_score = score
                    best_box = (ox + bx, oy + by, ox + bx + tw, oy + by + th)
                    best_meta = {
                        "template_index": t_idx,
                        "scale": scale,
                        "backend": backend,
                        "green_mask": self.green_mask,
                    }

        ok = best_box is not None and best_score >= self.threshold
        return RecognitionHit(
            ok=ok,
            kind="template",
            box_px=best_box if ok else None,
            score=max(0.0, best_score),
            label=f"template:{best_meta.get('template_index', 0)}" if ok else "",
            detail={**best_meta, "threshold": self.threshold},
        )


class FeatureMatchRecognizer(Recognizer):
    """Keypoint feature matcher using OpenCV ORB/AKAZE when available."""

    def __init__(
        self,
        templates: Sequence[Image.Image | Path],
        *,
        roi_norm: tuple[int, int, int, int] | None = None,
        min_matches: int = 8,
        detector: Literal["orb", "akaze"] = "orb",
        ratio_test: float = 0.75,
        _cv2_override: Any | None = None,
        _force_unavailable: bool = False,
    ) -> None:
        self.templates: list[Image.Image] = [_load_rgb_image(t) for t in templates]
        self.roi_norm = roi_norm
        self.min_matches = max(1, int(min_matches))
        self.detector = detector
        self.ratio_test = float(ratio_test)
        self._cv2_override = _cv2_override
        self._force_unavailable = bool(_force_unavailable)

    def match(self, image: Image.Image) -> RecognitionHit:
        if self._force_unavailable:
            return RecognitionHit(ok=False, kind="feature", detail={"reason": "OPENCV_UNAVAILABLE"})
        cv2_mod = self._cv2_override if self._cv2_override is not None else _try_import_cv2()
        if cv2_mod is None:
            return RecognitionHit(ok=False, kind="feature", detail={"reason": "OPENCV_UNAVAILABLE"})
        if not self.templates:
            return RecognitionHit(ok=False, kind="feature", detail={"reason": "NO_TEMPLATES"})

        roi_img, (ox, oy, _, _) = _crop_roi_norm(image.convert("RGB"), self.roi_norm)
        roi_gray = np.asarray(roi_img.convert("L"), dtype=np.uint8)
        det = cv2_mod.AKAZE_create() if self.detector == "akaze" else cv2_mod.ORB_create()
        kp_img, des_img = det.detectAndCompute(roi_gray, None)
        if des_img is None or not kp_img:
            return RecognitionHit(ok=False, kind="feature", detail={"reason": "NO_IMAGE_FEATURES"})

        matcher = cv2_mod.BFMatcher(cv2_mod.NORM_HAMMING, crossCheck=False)
        best_count = 0
        best_box: tuple[int, int, int, int] | None = None

        for tmpl in self.templates:
            t_gray = np.asarray(tmpl.convert("L"), dtype=np.uint8)
            kp_t, des_t = det.detectAndCompute(t_gray, None)
            if des_t is None or not kp_t:
                continue
            raw_matches = matcher.knnMatch(des_t, des_img, k=2)
            good: list[Any] = []
            for pair in raw_matches:
                if len(pair) == 2 and pair[0].distance < self.ratio_test * pair[1].distance:
                    good.append(pair[0])
            if len(good) > best_count:
                best_count = len(good)
                pts = [kp_img[m.trainIdx].pt for m in good]
                xs = [int(round(p[0])) for p in pts]
                ys = [int(round(p[1])) for p in pts]
                best_box = (ox + min(xs), oy + min(ys), ox + max(xs) + 1, oy + max(ys) + 1)

        ok = best_count >= self.min_matches and best_box is not None
        score = min(1.0, best_count / float(max(1, self.min_matches)))
        return RecognitionHit(
            ok=ok,
            kind="feature",
            box_px=best_box if ok else None,
            score=score,
            label=f"feature:{self.detector}" if ok else "",
            detail={"good_matches": best_count, "min_matches": self.min_matches, "detector": self.detector},
        )


class ColorMatchRecognizer(Recognizer):
    """Pure-NumPy RGB color-range pixel-ratio matcher inside an optional ROI."""

    def __init__(
        self,
        lower_rgb: tuple[int, int, int],
        upper_rgb: tuple[int, int, int],
        *,
        roi_norm: tuple[int, int, int, int] | None = None,
        min_ratio: float = 0.05,
    ) -> None:
        self.lower_rgb = (int(lower_rgb[0]), int(lower_rgb[1]), int(lower_rgb[2]))
        self.upper_rgb = (int(upper_rgb[0]), int(upper_rgb[1]), int(upper_rgb[2]))
        self.roi_norm = roi_norm
        self.min_ratio = float(min_ratio)

    def match(self, image: Image.Image) -> RecognitionHit:
        roi_img, (ox, oy, x2, y2) = _crop_roi_norm(image.convert("RGB"), self.roi_norm)
        arr = np.asarray(roi_img, dtype=np.uint8)
        if arr.size == 0:
            return RecognitionHit(ok=False, kind="color", detail={"reason": "EMPTY_ROI"})

        lr, lg, lb = self.lower_rgb
        ur, ug, ub = self.upper_rgb
        mask = (
            (arr[:, :, 0] >= lr)
            & (arr[:, :, 0] <= ur)
            & (arr[:, :, 1] >= lg)
            & (arr[:, :, 1] <= ug)
            & (arr[:, :, 2] >= lb)
            & (arr[:, :, 2] <= ub)
        )
        ratio = float(mask.mean())
        ok = ratio >= self.min_ratio
        box: tuple[int, int, int, int] | None = None
        if ok:
            ys, xs = np.nonzero(mask)
            if xs.size > 0 and ys.size > 0:
                box = (
                    ox + int(xs.min()),
                    oy + int(ys.min()),
                    ox + int(xs.max()) + 1,
                    oy + int(ys.max()) + 1,
                )
            else:
                box = (ox, oy, x2, y2)
        return RecognitionHit(
            ok=ok,
            kind="color",
            box_px=box,
            score=ratio,
            label="color_match" if ok else "",
            detail={
                "ratio": round(ratio, 6),
                "min_ratio": self.min_ratio,
                "lower_rgb": self.lower_rgb,
                "upper_rgb": self.upper_rgb,
            },
        )


@dataclass(slots=True)
class OcrBox:
    """Single OCR detection in pixel coordinates."""

    text: str
    box_px: tuple[int, int, int, int]
    score: float = 1.0


class OcrBackend(Protocol):
    """Protocol for pluggable OCR engines."""

    def detect(self, image: Image.Image) -> list[OcrBox]: ...


class MockOcrBackend:
    """Deterministic offline OCR backend for unit tests and replay fixtures."""

    def __init__(
        self,
        boxes: Sequence[OcrBox] | Callable[[Image.Image], Sequence[OcrBox]] = (),
    ) -> None:
        self._boxes = boxes

    def detect(self, image: Image.Image) -> list[OcrBox]:
        if callable(self._boxes):
            return list(self._boxes(image))
        return list(self._boxes)


class RapidOcrBackend:
    """Lazy wrapper around ``rapidocr_onnxruntime`` (returns ``[]`` if unavailable)."""

    def __init__(self) -> None:
        self._engine: Any | None = None
        self._attempted = False
        self.last_error: str = ""

    def _ensure_engine(self) -> Any | None:
        if self._attempted:
            return self._engine
        self._attempted = True
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

            self._engine = RapidOCR()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._engine = None
        return self._engine

    def is_available(self) -> bool:
        return self._ensure_engine() is not None

    def detect(self, image: Image.Image) -> list[OcrBox]:
        engine = self._ensure_engine()
        if engine is None:
            return []
        arr = np.asarray(image.convert("RGB"), dtype=np.uint8)
        result, _ = engine(arr)
        if not result:
            return []
        out: list[OcrBox] = []
        for item in result:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            poly, text, score = item[0], str(item[1]), float(item[2])
            xs = [int(round(float(p[0]))) for p in poly]
            ys = [int(round(float(p[1]))) for p in poly]
            out.append(OcrBox(text=text, box_px=(min(xs), min(ys), max(xs), max(ys)), score=score))
        return out


class WinRtOcrBackend:
    """Lazy wrapper around Windows WinRT OCR (returns ``[]`` if unavailable)."""

    def __init__(self, language_tag: str = "en-US") -> None:
        self.language_tag = language_tag
        self.last_error: str = ""

    def detect(self, image: Image.Image) -> list[OcrBox]:
        if sys.platform != "win32":
            self.last_error = "WINRT_UNAVAILABLE_NON_WINDOWS"
            return []
        try:
            import asyncio
            import io

            from winrt.windows.graphics.imaging import BitmapDecoder  # type: ignore[import-not-found]
            from winrt.windows.media.ocr import OcrEngine  # type: ignore[import-not-found]
            from winrt.windows.storage.streams import (  # type: ignore[import-not-found]
                DataWriter,
                InMemoryRandomAccessStream,
            )
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

        async def _run() -> list[OcrBox]:
            buf = io.BytesIO()
            image.convert("RGBA").save(buf, format="PNG")
            stream = InMemoryRandomAccessStream()
            writer = DataWriter(stream)
            writer.write_bytes(buf.getvalue())
            await writer.store_async()
            await writer.flush_async()
            stream.seek(0)
            decoder = await BitmapDecoder.create_async(stream)
            bitmap = await decoder.get_software_bitmap_async()
            engine = OcrEngine.try_create_from_user_profile_languages()
            if engine is None:
                return []
            res = await engine.recognize_async(bitmap)
            boxes: list[OcrBox] = []
            for line in res.lines:
                words = list(line.words)
                if not words:
                    continue
                x1 = min(int(w.bounding_rect.x) for w in words)
                y1 = min(int(w.bounding_rect.y) for w in words)
                x2 = max(int(w.bounding_rect.x + w.bounding_rect.width) for w in words)
                y2 = max(int(w.bounding_rect.y + w.bounding_rect.height) for w in words)
                boxes.append(OcrBox(text=str(line.text), box_px=(x1, y1, x2, y2), score=1.0))
            return boxes

        try:
            return asyncio.run(_run())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []


SpatialRelation = Literal["none", "right_of", "below", "above", "left_of"]


def _box_center(box: tuple[int, int, int, int]) -> tuple[float, float]:
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def _matches_text(text: str, pattern: str, *, regex: bool, case_sensitive: bool) -> bool:
    if regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        return re.search(pattern, text, flags=flags) is not None
    if case_sensitive:
        return pattern in text
    return pattern.lower() in text.lower()


def _satisfies_relation(
    cand: tuple[int, int, int, int],
    anchor: tuple[int, int, int, int],
    relation: SpatialRelation,
) -> tuple[bool, float]:
    cx, cy = _box_center(cand)
    ax, ay = _box_center(anchor)
    cw, ch = max(1.0, float(cand[2] - cand[0])), max(1.0, float(cand[3] - cand[1]))
    aw, ah = max(1.0, float(anchor[2] - anchor[0])), max(1.0, float(anchor[3] - anchor[1]))
    dist = ((cx - ax) ** 2 + (cy - ay) ** 2) ** 0.5

    if relation == "right_of":
        vert_ok = abs(cy - ay) <= max(ch, ah) * 1.5
        return (cx > ax and cand[0] >= anchor[0] and vert_ok), dist
    if relation == "left_of":
        vert_ok = abs(cy - ay) <= max(ch, ah) * 1.5
        return (cx < ax and cand[2] <= anchor[2] and vert_ok), dist
    if relation == "below":
        horiz_overlap = min(cand[2], anchor[2]) >= max(cand[0], anchor[0])
        horiz_ok = horiz_overlap or abs(cx - ax) <= max(cw, aw) * 2.0
        return (cy > ay and cand[1] >= anchor[1] and horiz_ok), dist
    if relation == "above":
        horiz_overlap = min(cand[2], anchor[2]) >= max(cand[0], anchor[0])
        horiz_ok = horiz_overlap or abs(cx - ax) <= max(cw, aw) * 2.0
        return (cy < ay and cand[3] <= anchor[3] and horiz_ok), dist
    return True, dist


class OcrRecognizer(Recognizer):
    """OCR text recognizer with optional regex and spatial anchor relations."""

    def __init__(
        self,
        expected: Sequence[str],
        backend: OcrBackend,
        *,
        roi_norm: tuple[int, int, int, int] | None = None,
        regex: bool = False,
        relation: SpatialRelation = "none",
        anchor_text: str | None = None,
        case_sensitive: bool = False,
    ) -> None:
        self.expected = [str(e) for e in expected]
        self.backend = backend
        self.roi_norm = roi_norm
        self.regex = bool(regex)
        self.relation: SpatialRelation = relation
        self.anchor_text = anchor_text
        self.case_sensitive = bool(case_sensitive)

    def match(self, image: Image.Image) -> RecognitionHit:
        roi_img, (ox, oy, _, _) = _crop_roi_norm(image, self.roi_norm)
        raw_boxes = self.backend.detect(roi_img)
        boxes = [
            OcrBox(
                text=b.text,
                box_px=(b.box_px[0] + ox, b.box_px[1] + oy, b.box_px[2] + ox, b.box_px[3] + oy),
                score=b.score,
            )
            for b in raw_boxes
        ]

        candidates = [
            b
            for b in boxes
            if any(
                _matches_text(b.text, pat, regex=self.regex, case_sensitive=self.case_sensitive)
                for pat in self.expected
            )
        ]
        if not candidates:
            return RecognitionHit(
                ok=False,
                kind="ocr",
                detail={"expected": self.expected, "detected_count": len(boxes)},
            )

        if self.relation != "none" and self.anchor_text:
            anchors = [
                b
                for b in boxes
                if _matches_text(
                    b.text,
                    self.anchor_text,
                    regex=self.regex,
                    case_sensitive=self.case_sensitive,
                )
            ]
            if not anchors:
                return RecognitionHit(
                    ok=False,
                    kind="ocr",
                    detail={"reason": "ANCHOR_NOT_FOUND", "anchor_text": self.anchor_text},
                )
            best_pair: tuple[float, float, OcrBox, OcrBox] | None = None
            for cand in candidates:
                for anc in anchors:
                    if cand is anc:
                        continue
                    ok_rel, dist = _satisfies_relation(cand.box_px, anc.box_px, self.relation)
                    if ok_rel:
                        key = (dist, -cand.score)
                        if best_pair is None or key < (best_pair[0], best_pair[1]):
                            best_pair = (dist, -cand.score, cand, anc)
            if best_pair is None:
                return RecognitionHit(
                    ok=False,
                    kind="ocr",
                    detail={
                        "reason": "RELATION_NOT_SATISFIED",
                        "relation": self.relation,
                        "anchor_text": self.anchor_text,
                    },
                )
            chosen = best_pair[2]
            return RecognitionHit(
                ok=True,
                kind="ocr",
                box_px=chosen.box_px,
                score=chosen.score,
                label=chosen.text,
                detail={
                    "relation": self.relation,
                    "anchor_text": best_pair[3].text,
                    "distance_px": round(best_pair[0], 2),
                },
            )

        chosen = max(candidates, key=lambda b: b.score)
        return RecognitionHit(
            ok=True,
            kind="ocr",
            box_px=chosen.box_px,
            score=chosen.score,
            label=chosen.text,
            detail={"matched_count": len(candidates)},
        )


@dataclass(slots=True)
class UiaElement:
    """Semantic accessibility element discovered via UI Automation."""

    name: str
    control_type: str
    box_px: tuple[int, int, int, int]
    automation_id: str = ""


class UiaProvider(Protocol):
    """Protocol for UI Automation element providers."""

    def query(
        self,
        *,
        name: str = "",
        control_type: str = "",
        automation_id: str = "",
    ) -> list[UiaElement]: ...


class MockUiaProvider:
    """Deterministic offline UIA provider for tests."""

    def __init__(
        self,
        elements: Sequence[UiaElement] | Callable[[], Sequence[UiaElement]] = (),
    ) -> None:
        self._elements = elements

    def query(
        self,
        *,
        name: str = "",
        control_type: str = "",
        automation_id: str = "",
    ) -> list[UiaElement]:
        elems = list(self._elements()) if callable(self._elements) else list(self._elements)
        out: list[UiaElement] = []
        n_low = name.lower()
        ct_low = control_type.lower()
        aid_low = automation_id.lower()
        for el in elems:
            if n_low and n_low not in el.name.lower():
                continue
            if ct_low and el.control_type.lower() != ct_low:
                continue
            if aid_low and el.automation_id.lower() != aid_low:
                continue
            out.append(el)
        return out


class PywinautoUiaProvider:
    """Lazy Windows UIA provider backed by ``pywinauto`` (returns ``[]`` if unavailable)."""

    def __init__(self, window_title: str = "") -> None:
        self.window_title = window_title
        self.last_error: str = ""

    def query(
        self,
        *,
        name: str = "",
        control_type: str = "",
        automation_id: str = "",
    ) -> list[UiaElement]:
        if sys.platform != "win32":
            self.last_error = "PYWINAUTO_UNAVAILABLE_NON_WINDOWS"
            return []
        try:
            from pywinauto import Desktop  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

        try:
            desk = Desktop(backend="uia")
            root = desk.window(title_re=self.window_title) if self.window_title else desk
            kwargs: dict[str, Any] = {}
            if name:
                kwargs["title"] = name
            if control_type:
                kwargs["control_type"] = control_type
            if automation_id:
                kwargs["auto_id"] = automation_id
            found = root.descendants(**kwargs)
            results: list[UiaElement] = []
            for ctrl in found:
                rect = ctrl.rectangle()
                info = ctrl.element_info
                results.append(
                    UiaElement(
                        name=str(getattr(info, "name", "") or ""),
                        control_type=str(getattr(info, "control_type", "") or ""),
                        box_px=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                        automation_id=str(getattr(info, "automation_id", "") or ""),
                    )
                )
            return results
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []


class UiaRecognizer(Recognizer):
    """Semantic accessibility recognizer backed by a :class:`UiaProvider`."""

    def __init__(
        self,
        name: str = "",
        control_type: str = "",
        automation_id: str = "",
        provider: UiaProvider | None = None,
    ) -> None:
        self.name = name
        self.control_type = control_type
        self.automation_id = automation_id
        self.provider: UiaProvider = provider if provider is not None else PywinautoUiaProvider()

    def match(self, image: Image.Image) -> RecognitionHit:
        _ = image
        elems = self.provider.query(
            name=self.name,
            control_type=self.control_type,
            automation_id=self.automation_id,
        )
        if not elems:
            return RecognitionHit(
                ok=False,
                kind="uia",
                detail={
                    "name": self.name,
                    "control_type": self.control_type,
                    "automation_id": self.automation_id,
                },
            )
        first = elems[0]
        return RecognitionHit(
            ok=True,
            kind="uia",
            box_px=first.box_px,
            score=1.0,
            label=first.name or first.automation_id or first.control_type,
            detail={
                "control_type": first.control_type,
                "automation_id": first.automation_id,
                "matched_count": len(elems),
            },
        )


class VlmDecisionRecognizer(Recognizer):
    """Recognizer delegating semantic scene judgment to a VLM decision callable."""

    def __init__(
        self,
        decision_fn: Callable[[Image.Image], dict[str, Any]],
        *,
        expected_key: str = "state",
        expected_value: Any = None,
        min_score: float = 0.0,
    ) -> None:
        self.decision_fn = decision_fn
        self.expected_key = expected_key
        self.expected_value = expected_value
        self.min_score = float(min_score)

    def match(self, image: Image.Image) -> RecognitionHit:
        res = dict(self.decision_fn(image))
        raw_score = res.get("score", res.get("confidence", 1.0))
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            score = 0.0

        val = res.get(self.expected_key)
        if self.expected_value is None:
            val_ok = bool(val)
        else:
            val_ok = val == self.expected_value
        ok = val_ok and score >= self.min_score

        box_px: tuple[int, int, int, int] | None = None
        raw_box = res.get("box_px")
        if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
            box_px = (int(raw_box[0]), int(raw_box[1]), int(raw_box[2]), int(raw_box[3]))

        return RecognitionHit(
            ok=ok,
            kind="vlm",
            box_px=box_px if ok else None,
            score=score,
            label=str(val) if val is not None else "",
            detail=res,
        )


class LogicalAndRecognizer(Recognizer):
    """Composite recognizer succeeding only when all child recognizers succeed."""

    def __init__(self, children: Sequence[Recognizer]) -> None:
        self.children = list(children)

    def match(self, image: Image.Image) -> RecognitionHit:
        if not self.children:
            return RecognitionHit(ok=False, kind="and", detail={"reason": "EMPTY_CHILDREN"})
        hits: list[RecognitionHit] = []
        for child in self.children:
            hit = child.match(image)
            hits.append(hit)
            if not hit.ok:
                return RecognitionHit(
                    ok=False,
                    kind="and",
                    score=0.0,
                    detail={"failed_kind": hit.kind, "matched": len(hits) - 1, "total": len(self.children)},
                )
        box = next((h.box_px for h in hits if h.box_px is not None), None)
        return RecognitionHit(
            ok=True,
            kind="and",
            box_px=box,
            score=min(h.score for h in hits),
            label="+".join(h.label for h in hits if h.label),
            detail={"children": [{"kind": h.kind, "score": h.score, "label": h.label} for h in hits]},
        )


class LogicalOrRecognizer(Recognizer):
    """Composite recognizer succeeding as soon as any child recognizer succeeds."""

    def __init__(self, children: Sequence[Recognizer]) -> None:
        self.children = list(children)

    def match(self, image: Image.Image) -> RecognitionHit:
        if not self.children:
            return RecognitionHit(ok=False, kind="or", detail={"reason": "EMPTY_CHILDREN"})
        tried: list[str] = []
        for idx, child in enumerate(self.children):
            hit = child.match(image)
            tried.append(hit.kind)
            if hit.ok:
                return RecognitionHit(
                    ok=True,
                    kind="or",
                    box_px=hit.box_px,
                    score=hit.score,
                    label=hit.label,
                    detail={"matched_index": idx, "matched_kind": hit.kind, "child_detail": hit.detail},
                )
        return RecognitionHit(ok=False, kind="or", detail={"tried": tried})


__all__ = [
    "ColorMatchRecognizer",
    "DirectHitRecognizer",
    "FeatureMatchRecognizer",
    "LogicalAndRecognizer",
    "LogicalOrRecognizer",
    "MockOcrBackend",
    "MockUiaProvider",
    "OcrBackend",
    "OcrBox",
    "OcrRecognizer",
    "PywinautoUiaProvider",
    "RapidOcrBackend",
    "RecognitionHit",
    "Recognizer",
    "SpatialRelation",
    "TemplateMatchRecognizer",
    "UiaElement",
    "UiaProvider",
    "UiaRecognizer",
    "VlmDecisionRecognizer",
    "WinRtOcrBackend",
]
