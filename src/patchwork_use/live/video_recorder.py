"""Segmented MP4 video recorder with simultaneous JPEG frame fan-out for Patchwork-Use.

Pipes raw RGB24 frames into ``ffmpeg`` (preferring AMD ``h264_amf`` when available,
with automatic fallback to ``libx264 -preset ultrafast -crf 28``) and always finalizes
``-movflags +faststart`` in a ``finally`` block so zero zombie processes remain.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

from PIL import Image

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ENCODER_CACHE: dict[str, set[str]] = {}
_ENCODER_CACHE_LOCK = threading.Lock()


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _sanitize_token(value: str, fallback: str = "seg") -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value.strip()).strip("._-")
    return cleaned[:48] if cleaned else fallback


def find_ffmpeg_binary() -> Path | None:
    """Locate ``ffmpeg`` via ``FFMPEG_PATH`` or system ``PATH``."""
    env_path = os.environ.get("FFMPEG_PATH", "").strip()
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return candidate

    which_path = shutil.which("ffmpeg")
    if which_path:
        candidate = Path(which_path)
        if candidate.is_file():
            return candidate

    return None


@dataclass(slots=True)
class TimeSlicePacket:
    """Self-contained metadata + keyframe + MP4 clip reference for one recorded time slice."""

    segment_id: str
    zone: str
    stage_id: str
    clip_path: Path
    start_ts: float
    end_ts: float
    duration_s: float
    frame_count: int
    fps: float
    width: int
    height: int
    keyframe_jpeg: bytes
    encoder_used: str
    obs_summary: dict[str, Any] = field(default_factory=dict)
    db_changed_tables: list[str] = field(default_factory=list)
    actions_log: list[str] = field(default_factory=list)

    def to_meta_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable metadata dict (omitting raw ``keyframe_jpeg`` bytes)."""
        clip_bytes = self.clip_path.stat().st_size if self.clip_path.is_file() else 0
        return {
            "segment_id": self.segment_id,
            "zone": self.zone,
            "stage_id": self.stage_id,
            "clip_path": str(self.clip_path),
            "clip_bytes": clip_bytes,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "duration_s": round(self.duration_s, 3),
            "frame_count": self.frame_count,
            "fps": self.fps,
            "width": self.width,
            "height": self.height,
            "keyframe_bytes": len(self.keyframe_jpeg),
            "encoder_used": self.encoder_used,
            "obs_summary": dict(self.obs_summary),
            "db_changed_tables": list(self.db_changed_tables),
            "actions_log": list(self.actions_log),
        }


class SegmentedVideoRecorder:
    """Pipes RGB24 frames into segmented MP4 clips while returning JPEG bytes per frame."""

    def __init__(
        self,
        output_dir: Path,
        *,
        zone: str = "default",
        width: int = 1280,
        height: int = 720,
        fps: int = 5,
        prefer_amf: bool = True,
        ffmpeg_path: Path | None = None,
    ) -> None:
        if width <= 0 or height <= 0:
            raise ValueError(f"Invalid video dimensions: {width}x{height}")
        if fps <= 0:
            raise ValueError(f"Invalid fps: {fps}")

        self.output_dir = Path(output_dir)
        self.zone = zone
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self.prefer_amf = bool(prefer_amf)
        self._ffmpeg_path = Path(ffmpeg_path) if ffmpeg_path is not None else find_ffmpeg_binary()

        self._proc: subprocess.Popen[bytes] | None = None
        self._segment_id: str = ""
        self._stage_id: str = ""
        self._clip_path: Path | None = None
        self._encoder_used: str = ""
        self._start_ts: float = 0.0
        self._frame_count: int = 0
        self._keyframe_jpeg: bytes = b""
        self._raw_frames_buffer: list[bytes] = []

    @property
    def ffmpeg_path(self) -> Path | None:
        return self._ffmpeg_path

    def _require_ffmpeg(self) -> Path:
        if self._ffmpeg_path is None:
            self._ffmpeg_path = find_ffmpeg_binary()
        if self._ffmpeg_path is None or not self._ffmpeg_path.is_file():
            raise FileNotFoundError(
                "ffmpeg binary not found. Set FFMPEG_PATH or install ffmpeg on PATH."
            )
        return self._ffmpeg_path

    def has_encoder(self, encoder_name: str) -> bool:
        """Check whether the resolved ffmpeg binary lists ``encoder_name`` (cached)."""
        if self._ffmpeg_path is None:
            self._ffmpeg_path = find_ffmpeg_binary()
        if self._ffmpeg_path is None or not self._ffmpeg_path.is_file():
            return False

        cache_key = str(self._ffmpeg_path.resolve())
        with _ENCODER_CACHE_LOCK:
            cached = _ENCODER_CACHE.get(cache_key)
        if cached is not None:
            return encoder_name in cached

        encoders: set[str] = set()
        try:
            res = subprocess.run(
                [str(self._ffmpeg_path), "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=_subprocess_creationflags(),
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in ("V", "A", "S"):
                        encoders.add(parts[1])
        except (OSError, subprocess.SubprocessError):
            encoders = set()

        with _ENCODER_CACHE_LOCK:
            _ENCODER_CACHE[cache_key] = encoders
        return encoder_name in encoders

    def _build_ffmpeg_cmd(self, encoder: str, clip_path: Path) -> list[str]:
        ffmpeg = self._require_ffmpeg()
        cmd = [
            str(ffmpeg),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{self.width}x{self.height}",
            "-r",
            str(self.fps),
            "-i",
            "-",
        ]
        if encoder == "h264_amf":
            cmd.extend(["-c:v", "h264_amf", "-quality", "speed"])
        else:
            cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-crf", "28"])
        cmd.extend(["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(clip_path)])
        return cmd

    def _spawn_ffmpeg(self, encoder: str, clip_path: Path) -> subprocess.Popen[bytes]:
        cmd = self._build_ffmpeg_cmd(encoder, clip_path)
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_subprocess_creationflags(),
        )

    def _terminate_proc(self, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            if proc.stderr is not None and not proc.stderr.closed:
                try:
                    proc.stderr.close()
                except OSError:
                    pass

    def _fallback_to_libx264(self) -> None:
        """Cleanly switch from a failed ``h264_amf`` process to ``libx264`` and replay buffered frames."""
        assert self._clip_path is not None
        self._terminate_proc(self._proc)
        self._encoder_used = "libx264"
        self._proc = self._spawn_ffmpeg("libx264", self._clip_path)
        if self._raw_frames_buffer and self._proc.stdin is not None:
            for raw in self._raw_frames_buffer:
                self._proc.stdin.write(raw)
            self._proc.stdin.flush()

    def start_segment(self, stage_id: str) -> str:
        """Start a new MP4 recording segment and return its unique ``segment_id``."""
        if self._proc is not None:
            raise RuntimeError("A recording segment is already active; call finish_segment() first.")

        self._require_ffmpeg()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        now = time.time()
        zone_tok = _sanitize_token(self.zone, "target")
        stage_tok = _sanitize_token(stage_id, "stage")
        segment_id = f"{zone_tok}_{stage_tok}_{int(now * 1000)}_{uuid.uuid4().hex[:6]}"
        clip_path = self.output_dir / f"{segment_id}.mp4"

        use_amf = self.prefer_amf and self.has_encoder("h264_amf")
        encoder = "h264_amf" if use_amf else "libx264"
        proc = self._spawn_ffmpeg(encoder, clip_path)

        if encoder == "h264_amf":
            time.sleep(0.05)
            if proc.poll() is not None:
                self._terminate_proc(proc)
                encoder = "libx264"
                proc = self._spawn_ffmpeg(encoder, clip_path)

        self._proc = proc
        self._segment_id = segment_id
        self._stage_id = stage_id
        self._clip_path = clip_path
        self._encoder_used = encoder
        self._start_ts = now
        self._frame_count = 0
        self._keyframe_jpeg = b""
        self._raw_frames_buffer = []
        return segment_id

    def push_frame(self, frame: Image.Image | bytes) -> bytes:
        """Encode and pipe one frame to ffmpeg, returning JPEG bytes (quality=75) for fan-out."""
        if self._proc is None or self._clip_path is None:
            raise RuntimeError("No active recording segment; call start_segment() first.")

        if isinstance(frame, (bytes, bytearray, memoryview)):
            with Image.open(io.BytesIO(bytes(frame))) as opened:
                img = opened.convert("RGB")
        else:
            img = frame.convert("RGB")

        if img.size != (self.width, self.height):
            img = img.resize((self.width, self.height), Image.Resampling.BILINEAR)

        raw_rgb = img.tobytes()

        jpeg_buf = io.BytesIO()
        img.save(jpeg_buf, format="JPEG", quality=75)
        jpeg_bytes = jpeg_buf.getvalue()

        try:
            if self._proc.poll() is not None:
                raise BrokenPipeError("ffmpeg process exited prematurely")
            if self._proc.stdin is None:
                raise BrokenPipeError("ffmpeg stdin is unavailable")
            self._proc.stdin.write(raw_rgb)
            self._proc.stdin.flush()
            if self._encoder_used == "h264_amf" and self._frame_count < 3:
                self._raw_frames_buffer.append(raw_rgb)
            elif self._raw_frames_buffer:
                self._raw_frames_buffer.clear()
        except (BrokenPipeError, OSError):
            if self._encoder_used == "h264_amf":
                self._raw_frames_buffer.append(raw_rgb)
                self._fallback_to_libx264()
                self._raw_frames_buffer.clear()
            else:
                raise

        self._frame_count += 1
        self._keyframe_jpeg = jpeg_bytes
        return jpeg_bytes

    def finish_segment(
        self,
        *,
        obs_summary: dict[str, Any] | None = None,
        db_changed_tables: list[str] | None = None,
        actions_log: list[str] | None = None,
    ) -> TimeSlicePacket:
        """Finalize the active MP4 segment (flushing ``moov`` atom) and return ``TimeSlicePacket``."""
        if self._proc is None or self._clip_path is None:
            raise RuntimeError("No active recording segment; call start_segment() first.")

        proc = self._proc
        segment_id = self._segment_id
        stage_id = self._stage_id
        clip_path = self._clip_path
        encoder_used = self._encoder_used
        start_ts = self._start_ts
        frame_count = self._frame_count
        keyframe_jpeg = self._keyframe_jpeg
        buffered_frames = list(self._raw_frames_buffer)

        amf_failed_on_close = False
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                rc = proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                rc = -1
            if (
                rc != 0
                and encoder_used == "h264_amf"
                and buffered_frames
                and (not clip_path.is_file() or clip_path.stat().st_size == 0)
            ):
                amf_failed_on_close = True
        finally:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    pass
            if proc.stderr is not None and not proc.stderr.closed:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            self._proc = None
            self._segment_id = ""
            self._stage_id = ""
            self._clip_path = None
            self._encoder_used = ""
            self._start_ts = 0.0
            self._frame_count = 0
            self._keyframe_jpeg = b""
            self._raw_frames_buffer = []

        if amf_failed_on_close:
            fallback_proc = self._spawn_ffmpeg("libx264", clip_path)
            try:
                if fallback_proc.stdin is not None:
                    for raw in buffered_frames:
                        fallback_proc.stdin.write(raw)
                    fallback_proc.stdin.flush()
                    fallback_proc.stdin.close()
                fallback_proc.wait(timeout=20)
                encoder_used = "libx264"
            finally:
                if fallback_proc.poll() is None:
                    fallback_proc.kill()
                    fallback_proc.wait(timeout=5)
                if fallback_proc.stderr is not None and not fallback_proc.stderr.closed:
                    fallback_proc.stderr.close()

        end_ts = time.time()
        duration_s = max(0.0, end_ts - start_ts)
        return TimeSlicePacket(
            segment_id=segment_id,
            zone=self.zone,
            stage_id=stage_id,
            clip_path=clip_path,
            start_ts=start_ts,
            end_ts=end_ts,
            duration_s=duration_s,
            frame_count=frame_count,
            fps=float(self.fps),
            width=self.width,
            height=self.height,
            keyframe_jpeg=keyframe_jpeg,
            encoder_used=encoder_used,
            obs_summary=dict(obs_summary) if obs_summary is not None else {},
            db_changed_tables=list(db_changed_tables) if db_changed_tables is not None else [],
            actions_log=list(actions_log) if actions_log is not None else [],
        )

    def record_window_for(
        self,
        hwnd: int,
        duration_s: float,
        stage_id: str,
        capture_fn: Callable[[int], Image.Image | None],
        *,
        on_frame: Callable[[bytes, float], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> TimeSlicePacket:
        """Capture frames from ``hwnd`` for ``duration_s`` seconds into a single MP4 segment."""
        self.start_segment(stage_id)
        interval_s = 1.0 / float(self.fps)
        deadline = time.monotonic() + max(0.0, float(duration_s))
        completed = False
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                tick_start = time.monotonic()
                img = capture_fn(hwnd)
                if img is not None:
                    jpeg = self.push_frame(img)
                    if on_frame is not None:
                        on_frame(jpeg, time.time())
                now_mono = time.monotonic()
                if now_mono >= deadline:
                    break
                sleep_s = min(interval_s - (now_mono - tick_start), deadline - now_mono)
                if sleep_s > 0:
                    if stop_event is not None:
                        if stop_event.wait(timeout=sleep_s):
                            break
                    else:
                        time.sleep(sleep_s)
            completed = True
        finally:
            if not completed and self._proc is not None:
                self._terminate_proc(self._proc)
                self._proc = None
                self._clip_path = None
                self._raw_frames_buffer = []

        return self.finish_segment()


__all__ = [
    "SegmentedVideoRecorder",
    "TimeSlicePacket",
    "find_ffmpeg_binary",
]
