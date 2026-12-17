"""Live multimodal streaming, video recording, decision auditing, vector memory, and v2 orchestration."""

from __future__ import annotations

from .decision_engine import (
    DEFAULT_ACTIVITY_STATES,
    DEFAULT_SCREEN_STATES,
    NEGATIVE_AUDIT_QUESTIONS,
    GeminiDecision2Engine,
    VideoAuditReport,
    default_usage_path,
    normalize_proxy_env,
    record_v2_api_usage,
)
from .embedding_memory import GeminiEmbedding2Memory, SimilarMatch, cosine_similarity
from .frame_pipeline import (
    AdapterFrameSource,
    CapturedFrame,
    FrameSource,
    MssFrameSource,
    ReplayFrameSource,
    SyntheticFrameSource,
    crop_roi_hd,
    draw_som_overlay,
    mad_frame_diff,
    overlay_norm_grid,
    prepare_jpeg_frame,
    should_send_frame,
)
from .gemini_driver import GeminiLiveDriver, LiveSessionStats, ToolDispatcher
from .orchestrator_v2 import (
    DEFAULT_V2_SYSTEM_INSTRUCTION,
    DEFAULT_V2_WORKDIR,
    AutoloopV2Session,
    PatchworkV2Session,
    StageV2Report,
    capture_hwnd_image,
    serialize_proactive_event,
)
from .proactive_live import (
    GeminiLiveProactiveSession,
    ProactiveEvent,
    ProactiveEventKind,
    build_v2_tool_declarations,
)
from .prompts import PromptMode, SYSTEM_PROMPT, build_system_prompt, build_tool_declarations
from .video_recorder import SegmentedVideoRecorder, TimeSlicePacket, find_ffmpeg_binary

__all__ = [
    "AdapterFrameSource",
    "AutoloopV2Session",
    "CapturedFrame",
    "DEFAULT_ACTIVITY_STATES",
    "DEFAULT_SCREEN_STATES",
    "DEFAULT_V2_SYSTEM_INSTRUCTION",
    "DEFAULT_V2_WORKDIR",
    "FrameSource",
    "GeminiDecision2Engine",
    "GeminiEmbedding2Memory",
    "GeminiLiveDriver",
    "GeminiLiveProactiveSession",
    "LiveSessionStats",
    "MssFrameSource",
    "NEGATIVE_AUDIT_QUESTIONS",
    "PatchworkV2Session",
    "ProactiveEvent",
    "ProactiveEventKind",
    "PromptMode",
    "ReplayFrameSource",
    "SYSTEM_PROMPT",
    "SegmentedVideoRecorder",
    "SimilarMatch",
    "StageV2Report",
    "SyntheticFrameSource",
    "TimeSlicePacket",
    "ToolDispatcher",
    "VideoAuditReport",
    "build_system_prompt",
    "build_tool_declarations",
    "build_v2_tool_declarations",
    "capture_hwnd_image",
    "cosine_similarity",
    "crop_roi_hd",
    "default_usage_path",
    "draw_som_overlay",
    "find_ffmpeg_binary",
    "mad_frame_diff",
    "normalize_proxy_env",
    "overlay_norm_grid",
    "prepare_jpeg_frame",
    "record_v2_api_usage",
    "serialize_proactive_event",
    "should_send_frame",
]
