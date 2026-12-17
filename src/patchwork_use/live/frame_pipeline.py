"""16:9 aspect-preserving frame pipeline, Set-of-Mark overlays, ROI HD crop, and MAD dedup."""

from __future__ import annotations

import io
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from PIL import Image, ImageDraw, ImageFont

from ..core.protocol import FramePacket, SomBox

if TYPE_CHECKING:
    from ..adapters.base import SkillAdapter

CapturedFrame = FramePacket


class FrameSource(Protocol):
    """Protocol for offline replay or live window capture frame sources."""

    def grab(self) -> FramePacket | None: ...


def _load_legible_font(size: int = 36) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp TrueType font or fall back to Pillow's sized default font."""
    for candidate in (
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "consola.ttf",
        "arial.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


class SyntheticFrameSource:
    """Deterministic 16:9 offline frame generator with large legible typography for QA tests."""

    def __init__(self, width: int = 1280, height: int = 720, max_frames: int = 5) -> None:
        self.width = width
        self.height = height
        self.max_frames = max_frames
        self._index = 0
        self._font_lg = _load_legible_font(38)
        self._font_md = _load_legible_font(26)

    def grab(self) -> FramePacket | None:
        if self._index >= self.max_frames:
            return None
        idx = self._index
        self._index += 1
        bg = (24 + (idx * 17) % 100, 32 + (idx * 23) % 100, 48 + (idx * 31) % 100)
        img = Image.new("RGB", (self.width, self.height), bg)
        draw = ImageDraw.Draw(img)
        draw.rectangle([80, 70, 620, 210], fill=(20, 28, 44), outline=(240, 200, 60), width=4)
        som_boxes: list[SomBox] = []
        if idx == self.max_frames - 1:
            draw.rectangle([220, 200, 1060, 520], fill=(168, 22, 22), outline=(255, 255, 255), width=6)
            draw.text((270, 250), "ERROR: SERVER TIMEOUT 500", fill=(255, 255, 255), font=self._font_lg)
            draw.text((270, 325), "Settlement RPC failed (code=500)", fill=(255, 230, 180), font=self._font_md)
            draw.rectangle([500, 410, 780, 485], fill=(245, 200, 40), outline=(255, 255, 255), width=3)
            draw.text((555, 430), "CONFIRM", fill=(15, 15, 15), font=self._font_md)
            som_boxes.append(
                SomBox(
                    box_id="B1",
                    label="CONFIRM",
                    x1=500,
                    y1=410,
                    x2=780,
                    y2=485,
                    score=0.99,
                    source="synthetic",
                )
            )
        else:
            draw.text((110, 115), f"PATCHWORK SIM FRAME #{idx}", fill=(255, 255, 255), font=self._font_lg)
            draw.rectangle([900, 560, 1180, 640], fill=(40, 130, 80), outline=(255, 255, 255), width=3)
            draw.text((955, 585), "START", fill=(255, 255, 255), font=self._font_md)
            som_boxes.append(
                SomBox(
                    box_id="B1",
                    label="START",
                    x1=900,
                    y1=560,
                    x2=1180,
                    y2=640,
                    score=0.98,
                    source="synthetic",
                )
            )
        return FramePacket(
            image=img,
            timestamp_ms=1_700_000_000_000 + idx * 1000,
            source_label="synthetic",
            width=self.width,
            height=self.height,
            som_boxes=som_boxes,
        )


class ReplayFrameSource:
    """Loads sequential PNG/JPEG/WEBP frames from a local directory (strictly offline)."""

    def __init__(self, frames_dir: Path) -> None:
        self.frames_dir = frames_dir
        if frames_dir.is_file():
            self._paths = [frames_dir]
        else:
            self._paths = sorted(
                p
                for p in frames_dir.iterdir()
                if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
            )
        self._idx = 0

    def grab(self) -> FramePacket | None:
        if self._idx >= len(self._paths):
            return None
        path = self._paths[self._idx]
        self._idx += 1
        with Image.open(path) as im:
            rgb = im.convert("RGB")
        w, h = rgb.size
        return FramePacket(
            image=rgb,
            timestamp_ms=1_700_000_000_000 + self._idx * 1000,
            source_label=f"replay:{path.name}",
            width=w,
            height=h,
        )


class MssFrameSource:
    """Live screen capture using ``mss`` (only instantiated on explicit live opt-in)."""

    def __init__(self, monitor_index: int = 1, region: tuple[int, int, int, int] | None = None) -> None:
        import mss  # type: ignore[import-not-found]

        self._sct = mss.mss()
        self._monitor_index = monitor_index
        self._region = region

    def grab(self) -> FramePacket | None:
        import time

        if self._region is not None:
            left, top, width, height = self._region
            mon = {"left": left, "top": top, "width": width, "height": height}
        else:
            mon = self._sct.monitors[self._monitor_index]
        raw = self._sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.rgb)
        w, h = img.size
        return FramePacket(
            image=img,
            timestamp_ms=int(time.time() * 1000),
            source_label="mss",
            width=w,
            height=h,
        )


class AdapterFrameSource:
    """FrameSource wrapping ``SkillAdapter.grab_frame_som()`` with optional fallback."""

    def __init__(
        self,
        adapter: SkillAdapter,
        *,
        fallback_source: FrameSource | None = None,
        max_frames: int | None = None,
    ) -> None:
        self.adapter = adapter
        self.fallback_source = fallback_source
        self.max_frames = max_frames
        self._count = 0

    def grab(self) -> FramePacket | None:
        if self.max_frames is not None and self._count >= self.max_frames:
            return None
        pkt = self.adapter.grab_frame_som()
        if pkt is None and self.fallback_source is not None:
            pkt = self.fallback_source.grab()
        if pkt is not None:
            self._count += 1
        return pkt


def mad_frame_diff(img_a: Image.Image, img_b: Image.Image, thumb_size: tuple[int, int] = (64, 64)) -> float:
    """Compute Mean Absolute Difference (0..255) on grayscale thumbnails."""
    a = img_a.convert("L").resize(thumb_size)
    b = img_b.convert("L").resize(thumb_size)
    pa = a.tobytes()
    pb = b.tobytes()
    if not pa or len(pa) != len(pb):
        return 255.0
    total = sum(abs(x - y) for x, y in zip(pa, pb))
    return total / len(pa)


def should_send_frame(
    current: Image.Image,
    previous: Image.Image | None,
    elapsed_since_last_send_s: float,
    *,
    mad_threshold: float = 1.5,
    heartbeat_interval_s: float = 10.0,
) -> tuple[bool, float]:
    """Decide whether to transmit ``current`` based on MAD delta or heartbeat."""
    if previous is None:
        return True, 255.0
    mad = mad_frame_diff(current, previous)
    if mad >= mad_threshold or elapsed_since_last_send_s >= heartbeat_interval_s:
        return True, mad
    return False, mad


def overlay_norm_grid(image: Image.Image, divisions: int = 10) -> Image.Image:
    """Overlay a lightweight 10x10 normalized (0..1000) coordinate grid."""
    base = image.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = base.size
    line_color = (255, 255, 0, 68)
    label_color = (255, 255, 160, 185)
    for i in range(1, divisions):
        x = int(w * i / divisions)
        y = int(h * i / divisions)
        draw.line([(x, 0), (x, h)], fill=line_color, width=1)
        draw.line([(0, y), (w, y)], fill=line_color, width=1)
        val = int(1000 * i / divisions)
        draw.text((x + 2, 2), str(val), fill=label_color)
        draw.text((2, y + 2), str(val), fill=label_color)
    return Image.alpha_composite(base, overlay).convert("RGB")


def draw_som_overlay(
    image: Image.Image,
    som_boxes: list[SomBox],
    *,
    with_grid: bool = False,
) -> Image.Image:
    """Draw high-contrast Set-of-Mark ``[B1]``, ``[B2]`` bounding tags onto ``image``."""
    work = overlay_norm_grid(image) if with_grid else image.convert("RGB")
    if not som_boxes:
        return work
    out = work.copy()
    draw = ImageDraw.Draw(out)
    font = _load_legible_font(16)
    w, h = out.size

    for box in som_boxes:
        x1 = max(0, min(w - 1, int(box.x1)))
        y1 = max(0, min(h - 1, int(box.y1)))
        x2 = max(x1 + 1, min(w, int(box.x2)))
        y2 = max(y1 + 1, min(h, int(box.y2)))
        draw.rectangle([x1, y1, x2, y2], outline=(0, 255, 220), width=2)

        tag = f"[{box.box_id}]"
        tb = draw.textbbox((0, 0), tag, font=font)
        tw = tb[2] - tb[0] + 8
        th = tb[3] - tb[1] + 4
        tag_y1 = max(0, y1 - th)
        tag_x2 = min(w, x1 + tw)
        draw.rectangle([x1, tag_y1, tag_x2, tag_y1 + th], fill=(10, 10, 10), outline=(255, 230, 0), width=1)
        draw.text((x1 + 4, tag_y1 + 1), tag, fill=(255, 240, 60), font=font)
    return out


def _fit_preserving_aspect(image: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    """Resize ``image`` to fit within ``target_size`` while preserving its native aspect ratio."""
    tw, th = max(1, int(target_size[0])), max(1, int(target_size[1]))
    iw, ih = image.size
    if iw <= 0 or ih <= 0:
        return image
    scale = min(tw / iw, th / ih)
    nw = max(1, int(round(iw * scale)))
    nh = max(1, int(round(ih * scale)))
    if (nw, nh) == (iw, ih):
        return image
    return image.resize((nw, nh), Image.Resampling.BILINEAR)


def _scale_som_boxes(
    som_boxes: list[SomBox],
    src_size: tuple[int, int],
    dst_size: tuple[int, int],
) -> list[SomBox]:
    """Scale ``SomBox`` coordinates from ``src_size`` (or 0..1000 norm) to ``dst_size``."""
    sw, sh = max(1, src_size[0]), max(1, src_size[1])
    dw, dh = max(1, dst_size[0]), max(1, dst_size[1])
    sx = dw / float(sw)
    sy = dh / float(sh)
    scaled: list[SomBox] = []
    for box in som_boxes:
        if getattr(box, "coord_space", "pixel") == "norm":
            nx1 = int(round(box.x1 * dw / 1000.0))
            ny1 = int(round(box.y1 * dh / 1000.0))
            nx2 = int(round(box.x2 * dw / 1000.0))
            ny2 = int(round(box.y2 * dh / 1000.0))
        else:
            nx1 = int(round(box.x1 * sx))
            ny1 = int(round(box.y1 * sy))
            nx2 = int(round(box.x2 * sx))
            ny2 = int(round(box.y2 * sy))
        scaled.append(
            SomBox(
                box_id=box.box_id,
                label=box.label,
                x1=nx1,
                y1=ny1,
                x2=nx2,
                y2=ny2,
                score=box.score,
                source=box.source,
                coord_space="pixel",
            )
        )
    return scaled


def prepare_jpeg_frame(
    image: Image.Image,
    *,
    target_size: tuple[int, int] = (1024, 576),
    jpeg_quality: int = 75,
    with_grid: bool = False,
    som_boxes: list[SomBox] | None = None,
    preserve_aspect: bool = True,
) -> bytes:
    """Resize preserving 16:9 aspect ratio FIRST, then draw crisp SoM/grid, and encode to JPEG."""
    rgb = image.convert("RGB")
    orig_size = rgb.size

    if preserve_aspect:
        work = _fit_preserving_aspect(rgb, target_size)
    else:
        work = rgb.resize(target_size, Image.Resampling.BILINEAR)

    if som_boxes:
        scaled = _scale_som_boxes(som_boxes, orig_size, work.size)
        work = draw_som_overlay(work, scaled, with_grid=with_grid)
    elif with_grid:
        work = overlay_norm_grid(work)

    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue()


def crop_roi_hd(
    image: Image.Image,
    x1_norm: int,
    y1_norm: int,
    x2_norm: int,
    y2_norm: int,
    *,
    max_dim: int = 1024,
    jpeg_quality: int = 85,
) -> bytes:
    """Crop a normalized (0..1000) ROI from ``image`` at high resolution and return JPEG bytes."""
    rgb = image.convert("RGB")
    w, h = rgb.size
    nx1 = max(0, min(1000, int(x1_norm)))
    ny1 = max(0, min(1000, int(y1_norm)))
    nx2 = max(0, min(1000, int(x2_norm)))
    ny2 = max(0, min(1000, int(y2_norm)))
    if nx2 <= nx1:
        nx2 = min(1000, nx1 + 50)
    if ny2 <= ny1:
        ny2 = min(1000, ny1 + 50)

    px1 = int(round(w * nx1 / 1000.0))
    py1 = int(round(h * ny1 / 1000.0))
    px2 = max(px1 + 1, int(round(w * nx2 / 1000.0)))
    py2 = max(py1 + 1, int(round(h * ny2 / 1000.0)))

    cropped = rgb.crop((px1, py1, px2, py2))
    cw, ch = cropped.size
    longest = max(cw, ch)
    if longest > max_dim and max_dim > 0:
        scale = max_dim / longest
        cropped = cropped.resize(
            (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
            Image.Resampling.LANCZOS,
        )
    buf = io.BytesIO()
    cropped.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue()


__all__ = [
    "AdapterFrameSource",
    "CapturedFrame",
    "FrameSource",
    "MssFrameSource",
    "ReplayFrameSource",
    "SyntheticFrameSource",
    "crop_roi_hd",
    "draw_som_overlay",
    "mad_frame_diff",
    "overlay_norm_grid",
    "prepare_jpeg_frame",
    "should_send_frame",
]
