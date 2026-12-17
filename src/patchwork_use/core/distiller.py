"""Skill Distiller & Learned Anchor Cache (64-bit dHash + pure-NumPy FFT NCC + drift invalidation).

Promotes verified VLM clicks into deterministic <5ms visual/UIA/OCR anchors and exports them as
reusable MaaFramework pipeline nodes or Patchwork-Use macro nodes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import time
from typing import Any

import numpy as np
from PIL import Image


def _clamp_1000(val: float | int) -> int:
    return max(0, min(1000, int(round(float(val)))))


def _normalize_target_key(target_desc: str) -> str:
    return " ".join(target_desc.strip().casefold().split())


def compute_image_phash(image: Image.Image) -> str:
    """Compute a 64-bit perceptual difference hash (dHash) as a 16-character lowercase hex string."""
    gray = image.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    arr = np.asarray(gray, dtype=np.int16)
    diff = arr[:, 1:] > arr[:, :-1]
    bits = 0
    for val in diff.ravel():
        bits = (bits << 1) | int(bool(val))
    return f"{bits:016x}"


def hamming_distance(h1: str, h2: str) -> int:
    """Compute Hamming distance between two 64-bit hex perceptual hashes."""
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def match_patch_ncc(
    image: Image.Image,
    patch: Image.Image,
    roi_norm: tuple[int, int, int, int] | None = None,
    threshold: float = 0.82,
) -> tuple[bool, float, int, int]:
    """Pure-NumPy normalized cross-correlation (NCC) of ``patch`` inside ``roi_norm`` of ``image``.

    Returns ``(matched, score, center_x_norm, center_y_norm)``.
    """
    img_gray = image.convert("L")
    w, h = img_gray.size
    if w <= 0 or h <= 0:
        return (False, 0.0, 0, 0)

    if roi_norm is not None:
        rx1 = max(0, min(w - 1, int(round((_clamp_1000(roi_norm[0]) / 1000.0) * w))))
        ry1 = max(0, min(h - 1, int(round((_clamp_1000(roi_norm[1]) / 1000.0) * h))))
        rx2 = max(rx1 + 1, min(w, int(round((_clamp_1000(roi_norm[2]) / 1000.0) * w))))
        ry2 = max(ry1 + 1, min(h, int(round((_clamp_1000(roi_norm[3]) / 1000.0) * h))))
    else:
        rx1, ry1, rx2, ry2 = 0, 0, w, h

    roi_arr = np.asarray(img_gray.crop((rx1, ry1, rx2, ry2)), dtype=np.float32)
    tpl_arr = np.asarray(patch.convert("L"), dtype=np.float32)

    rh, rw = roi_arr.shape
    th, tw = tpl_arr.shape
    if th <= 0 or tw <= 0 or rh < th or rw < tw:
        return (False, 0.0, 0, 0)

    tpl_zero = tpl_arr - float(np.mean(tpl_arr))
    tpl_norm = float(np.sqrt(np.sum(tpl_zero * tpl_zero)))
    out_h = rh - th + 1
    out_w = rw - tw + 1

    if tpl_norm < 1e-5:
        # Constant-color patch fallback: compare local mean against patch mean
        tpl_mean = float(np.mean(tpl_arr))
        pad = np.pad(roi_arr, ((1, 0), (1, 0)), mode="constant")
        csum = np.cumsum(np.cumsum(pad, axis=0), axis=1)
        win_sum = csum[th:, tw:] - csum[:-th, tw:] - csum[th:, :-tw] + csum[:-th, :-tw]
        win_mean = win_sum / float(th * tw)
        diff = np.abs(win_mean - tpl_mean)
        best_idx = int(np.argmin(diff))
        by, bx = divmod(best_idx, out_w)
        score = max(0.0, 1.0 - float(diff[by, bx]) / 255.0)
        cx_px = rx1 + bx + tw / 2.0
        cy_px = ry1 + by + th / 2.0
        return (
            score >= threshold,
            score,
            _clamp_1000((cx_px / float(w)) * 1000.0),
            _clamp_1000((cy_px / float(h)) * 1000.0),
        )

    # 2D FFT cross-correlation: correlate(roi_arr, tpl_zero) = convolve(roi_arr, rot180(tpl_zero))
    fft_h = 1 << (rh + th - 2).bit_length()
    fft_w = 1 << (rw + tw - 2).bit_length()
    f_roi = np.fft.rfft2(roi_arr, s=(fft_h, fft_w))
    f_tpl = np.fft.rfft2(tpl_zero[::-1, ::-1], s=(fft_h, fft_w))
    corr_full = np.fft.irfft2(f_roi * f_tpl, s=(fft_h, fft_w))
    num = corr_full[th - 1 : th - 1 + out_h, tw - 1 : tw - 1 + out_w]

    # Exact local variance via 2D integral images (float64 to prevent catastrophic cancellation)
    roi64 = roi_arr.astype(np.float64)
    pad1 = np.pad(roi64, ((1, 0), (1, 0)), mode="constant")
    pad2 = np.pad(roi64 * roi64, ((1, 0), (1, 0)), mode="constant")
    s1 = np.cumsum(np.cumsum(pad1, axis=0), axis=1)
    s2 = np.cumsum(np.cumsum(pad2, axis=0), axis=1)
    win_s1 = s1[th:, tw:] - s1[:-th, tw:] - s1[th:, :-tw] + s1[:-th, :-tw]
    win_s2 = s2[th:, tw:] - s2[:-th, tw:] - s2[th:, :-tw] + s2[:-th, :-tw]
    var_roi = np.maximum(0.0, win_s2 - (win_s1 * win_s1) / float(th * tw))
    denom = np.sqrt(var_roi) * float(tpl_norm)

    ncc = np.zeros_like(num, dtype=np.float64)
    np.divide(num, denom, out=ncc, where=denom > 1e-6)
    best_flat = int(np.argmax(ncc))
    by, bx = divmod(best_flat, out_w)
    best_score = float(np.clip(ncc[by, bx], -1.0, 1.0))

    cx_px = rx1 + bx + tw / 2.0
    cy_px = ry1 + by + th / 2.0
    return (
        best_score >= threshold,
        best_score,
        _clamp_1000((cx_px / float(w)) * 1000.0),
        _clamp_1000((cy_px / float(h)) * 1000.0),
    )


@dataclass(slots=True)
class DistilledAnchor:
    """Verified UI anchor distilled from a VLM hit for <5ms deterministic replay."""

    target_key: str
    screen_phash: str
    roi_norm: tuple[int, int, int, int]
    x_norm: int
    y_norm: int
    patch_path: str
    uia_name: str = ""
    ocr_text: str = ""
    aspect_ratio: float = 0.0
    hit_count: int = 0
    miss_count: int = 0
    updated_at_ms: int = 0


def _extract_entry_text_and_xy(
    entry: Any,
    *,
    text_keys: tuple[str, ...],
) -> tuple[str, int | None, int | None]:
    if isinstance(entry, dict):
        text = ""
        for k in text_keys:
            val = entry.get(k)
            if isinstance(val, str) and val.strip():
                text = val.strip()
                break
        if "x_norm" in entry and "y_norm" in entry:
            return (text, _clamp_1000(entry["x_norm"]), _clamp_1000(entry["y_norm"]))
        if all(k in entry for k in ("x1", "y1", "x2", "y2")):
            cx = (float(entry["x1"]) + float(entry["x2"])) / 2.0
            cy = (float(entry["y1"]) + float(entry["y2"])) / 2.0
            return (text, _clamp_1000(cx), _clamp_1000(cy))
        return (text, None, None)

    text = ""
    for k in text_keys:
        val = getattr(entry, k, None)
        if isinstance(val, str) and val.strip():
            text = val.strip()
            break
    xn = getattr(entry, "x_norm", None)
    yn = getattr(entry, "y_norm", None)
    if xn is not None and yn is not None:
        return (text, _clamp_1000(xn), _clamp_1000(yn))
    if all(hasattr(entry, k) for k in ("x1", "y1", "x2", "y2")):
        cx = (float(getattr(entry, "x1")) + float(getattr(entry, "x2"))) / 2.0
        cy = (float(getattr(entry, "y1")) + float(getattr(entry, "y2"))) / 2.0
        return (text, _clamp_1000(cx), _clamp_1000(cy))
    return (text, None, None)


class LearnedAnchorCache:
    """Persistent JSON + cropped PNG patch store with automatic drift invalidation."""

    def __init__(
        self,
        store_dir: Path | str,
        *,
        max_consecutive_misses: int = 3,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.patches_dir = self.store_dir / "patches"
        self.index_path = self.store_dir / "anchors.json"
        self.max_consecutive_misses = max(1, int(max_consecutive_misses))
        self._anchors: dict[str, DistilledAnchor] = {}
        self._load()

    def _load(self) -> None:
        if not self.index_path.is_file():
            return
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return
        if not isinstance(raw, dict):
            return
        for key, item in raw.items():
            if not isinstance(item, dict):
                continue
            roi = item.get("roi_norm", [0, 0, 1000, 1000])
            if not isinstance(roi, list) or len(roi) != 4:
                roi = [0, 0, 1000, 1000]
            self._anchors[str(key)] = DistilledAnchor(
                target_key=str(item.get("target_key", key)),
                screen_phash=str(item.get("screen_phash", "0" * 16)),
                roi_norm=(int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])),
                x_norm=int(item.get("x_norm", 0)),
                y_norm=int(item.get("y_norm", 0)),
                patch_path=str(item.get("patch_path", "")),
                uia_name=str(item.get("uia_name", "")),
                ocr_text=str(item.get("ocr_text", "")),
                aspect_ratio=float(item.get("aspect_ratio", 0.0)),
                hit_count=int(item.get("hit_count", 0)),
                miss_count=int(item.get("miss_count", 0)),
                updated_at_ms=int(item.get("updated_at_ms", 0)),
            )

    def _save(self) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {}
        for key, anchor in self._anchors.items():
            d = asdict(anchor)
            d["roi_norm"] = list(anchor.roi_norm)
            payload[key] = d
        self.index_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get(self, target_desc: str) -> DistilledAnchor | None:
        """Fetch raw cached anchor without running visual validation."""
        return self._anchors.get(_normalize_target_key(target_desc))

    def promote(
        self,
        target_desc: str,
        image: Image.Image,
        x_norm: int,
        y_norm: int,
        *,
        patch_size: int = 48,
        roi_pad_norm: int = 120,
        uia_name: str = "",
        ocr_text: str = "",
    ) -> DistilledAnchor:
        """Persist a verified target click as a distilled visual/UIA/OCR anchor."""
        key = _normalize_target_key(target_desc)
        xn = _clamp_1000(x_norm)
        yn = _clamp_1000(y_norm)
        rgb = image.convert("RGB")
        w, h = rgb.size
        phash = compute_image_phash(rgb)

        cx = int(round((xn / 1000.0) * w))
        cy = int(round((yn / 1000.0) * h))
        half = max(4, int(patch_size) // 2)
        px1 = max(0, cx - half)
        py1 = max(0, cy - half)
        px2 = min(w, px1 + max(8, int(patch_size)))
        py2 = min(h, py1 + max(8, int(patch_size)))
        if px2 - px1 < 2:
            px1, px2 = 0, w
        if py2 - py1 < 2:
            py1, py2 = 0, h

        patch_img = rgb.crop((px1, py1, px2, py2))
        self.patches_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        patch_file = self.patches_dir / f"{digest}.png"
        patch_img.save(patch_file, format="PNG")

        pad = max(20, int(roi_pad_norm))
        roi_norm = (
            max(0, xn - pad),
            max(0, yn - pad),
            min(1000, xn + pad),
            min(1000, yn + pad),
        )
        anchor = DistilledAnchor(
            target_key=key,
            screen_phash=phash,
            roi_norm=roi_norm,
            x_norm=xn,
            y_norm=yn,
            patch_path=str(patch_file),
            uia_name=uia_name.strip(),
            ocr_text=ocr_text.strip(),
            aspect_ratio=round(float(w) / max(1.0, float(h)), 4),
            hit_count=0,
            miss_count=0,
            updated_at_ms=int(time.time() * 1000),
        )
        self._anchors[key] = anchor
        self._save()
        return anchor

    def _invalidate(self, key: str) -> None:
        anchor = self._anchors.pop(key, None)
        if anchor is not None and anchor.patch_path:
            p = Path(anchor.patch_path)
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass
        self._save()

    def _record_miss(self, key: str, anchor: DistilledAnchor) -> None:
        anchor.miss_count += 1
        anchor.updated_at_ms = int(time.time() * 1000)
        if anchor.miss_count >= self.max_consecutive_misses:
            self._invalidate(key)
        else:
            self._save()

    def lookup(
        self,
        target_desc: str,
        image: Image.Image,
        uia_elements: Sequence[Any] | None = None,
        ocr_hits: Sequence[Any] | None = None,
        max_phash_dist: int = 12,
        ncc_threshold: float = 0.82,
    ) -> DistilledAnchor | None:
        """Resolve ``target_desc`` from the learned cache; auto-invalidates on repeated misses."""
        key = _normalize_target_key(target_desc)
        anchor = self._anchors.get(key)
        if anchor is None:
            return None

        # 1. Fast UIA name match
        if anchor.uia_name and uia_elements:
            needle = anchor.uia_name.casefold()
            for el in uia_elements:
                txt, ex, ey = _extract_entry_text_and_xy(el, text_keys=("name", "label", "uia_name"))
                if txt and txt.casefold() == needle:
                    if ex is not None and ey is not None:
                        anchor.x_norm = ex
                        anchor.y_norm = ey
                    anchor.hit_count += 1
                    anchor.miss_count = 0
                    anchor.updated_at_ms = int(time.time() * 1000)
                    self._save()
                    return anchor

        # 2. Fast OCR text match
        if anchor.ocr_text and ocr_hits:
            needle = anchor.ocr_text.casefold()
            for hit in ocr_hits:
                txt, ex, ey = _extract_entry_text_and_xy(hit, text_keys=("text", "label", "ocr_text"))
                if txt and needle in txt.casefold():
                    if ex is not None and ey is not None:
                        anchor.x_norm = ex
                        anchor.y_norm = ey
                    anchor.hit_count += 1
                    anchor.miss_count = 0
                    anchor.updated_at_ms = int(time.time() * 1000)
                    self._save()
                    return anchor

        # 3. Screen pHash + localized NCC patch verification
        cur_phash = compute_image_phash(image)
        if hamming_distance(cur_phash, anchor.screen_phash) > int(max_phash_dist):
            self._record_miss(key, anchor)
            return None

        patch_file = Path(anchor.patch_path) if anchor.patch_path else None
        if patch_file is None or not patch_file.is_file():
            self._record_miss(key, anchor)
            return None

        with Image.open(patch_file) as patch_im:
            matched, _score, cx_norm, cy_norm = match_patch_ncc(
                image,
                patch_im,
                roi_norm=anchor.roi_norm,
                threshold=ncc_threshold,
            )

        if matched:
            anchor.x_norm = cx_norm
            anchor.y_norm = cy_norm
            anchor.hit_count += 1
            anchor.miss_count = 0
            anchor.updated_at_ms = int(time.time() * 1000)
            self._save()
            return anchor

        self._record_miss(key, anchor)
        return None

    @staticmethod
    def export_maa_pipeline_node(anchor: DistilledAnchor) -> dict[str, Any]:
        """Export ``anchor`` as a MaaFramework pipeline node dictionary."""
        rx1, ry1, rx2, ry2 = anchor.roi_norm
        node_name = anchor.target_key.replace(" ", "_")
        if anchor.ocr_text:
            return {
                node_name: {
                    "recognition": "OCR",
                    "expected": anchor.ocr_text,
                    "roi": [rx1, ry1, max(1, rx2 - rx1), max(1, ry2 - ry1)],
                    "action": "Click",
                }
            }
        return {
            node_name: {
                "recognition": "TemplateMatch",
                "template": Path(anchor.patch_path).name if anchor.patch_path else "",
                "roi": [rx1, ry1, max(1, rx2 - rx1), max(1, ry2 - ry1)],
                "threshold": 0.82,
                "action": "Click",
            }
        }

    @staticmethod
    def export_patchwork_macro_node(anchor: DistilledAnchor) -> dict[str, Any]:
        """Export ``anchor`` as a Patchwork-Use deterministic macro step dictionary."""
        return {
            "kind": "click_anchor",
            "target_key": anchor.target_key,
            "x_norm": anchor.x_norm,
            "y_norm": anchor.y_norm,
            "roi_norm": list(anchor.roi_norm),
            "screen_phash": anchor.screen_phash,
            "patch_path": anchor.patch_path,
            "uia_name": anchor.uia_name,
            "ocr_text": anchor.ocr_text,
        }


__all__ = [
    "DistilledAnchor",
    "LearnedAnchorCache",
    "compute_image_phash",
    "hamming_distance",
    "match_patch_ncc",
]
