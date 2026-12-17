"""Gemini multi-capability provider wrapping Decision 2, Embedding 2, Robotics-ER 2, and Live 4."""

from __future__ import annotations

from collections.abc import Callable
import io
from pathlib import Path
import time
from typing import Any, Literal

from PIL import Image

from ..core.config import ApiKeyResolver, KeyTier, default_work_home, resolve_api_key
from ..core.grounding import RoboticsER2Client, RoboticsER2Config
from ..live.decision_engine import GeminiDecision2Engine
from ..live.embedding_memory import GeminiEmbedding2Memory
from ..live.video_recorder import TimeSlicePacket
from .base import (
    ModelCapability,
    ProviderRequest,
    ProviderResponse,
    ProviderTier,
)

GEMINI_CAPABILITIES: frozenset[ModelCapability] = frozenset(
    {
        ModelCapability.FAST_CLASSIFICATION,
        ModelCapability.VIDEO_AUDIT,
        ModelCapability.EMBEDDING,
        ModelCapability.UI_GROUNDING,
        ModelCapability.REALTIME_VIDEO,
        ModelCapability.REALTIME_AUDIO,
    }
)

_DEFAULT_PAID_ESTIMATES: dict[ModelCapability, float] = {
    ModelCapability.FAST_CLASSIFICATION: 0.0002,
    ModelCapability.VIDEO_AUDIT: 0.0010,
    ModelCapability.EMBEDDING: 0.00005,
    ModelCapability.UI_GROUNDING: 0.0005,
    ModelCapability.REALTIME_VIDEO: 0.0020,
    ModelCapability.REALTIME_AUDIO: 0.0015,
}


def _coerce_jpeg_bytes(image: Any) -> bytes:
    """Convert ``bytes``, ``Path``, or ``PIL.Image.Image`` into JPEG bytes."""
    if isinstance(image, bytes):
        return image
    if isinstance(image, Path):
        if image.suffix.lower() in (".jpg", ".jpeg"):
            return image.read_bytes()
        with Image.open(image) as opened:
            buf = io.BytesIO()
            opened.convert("RGB").save(buf, format="JPEG", quality=85)
            return buf.getvalue()
    if isinstance(image, Image.Image):
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="JPEG", quality=85)
        return buf.getvalue()
    raise TypeError(f"Unsupported image input type: {type(image).__name__}")


class GeminiProvider:
    """``ModelProvider`` adapter over Patchwork-Use's four Gemini capability engines."""

    def __init__(
        self,
        *,
        tier: Literal["free", "paid"] = "free",
        name: str | None = None,
        capabilities: frozenset[ModelCapability] | None = None,
        env_file: Path | None = None,
        usage_path: Path | None = None,
        embedding_db_path: Path | None = None,
        default_proxy: str | None = None,
        api_key_resolver: ApiKeyResolver | None = None,
        decision_engine: GeminiDecision2Engine | None = None,
        embedding_memory: GeminiEmbedding2Memory | None = None,
        grounding_client: RoboticsER2Client | None = None,
        live_handler: Callable[[ProviderRequest], ProviderResponse] | None = None,
        decision_model: str = "gemini-decision-2",
        embedding_model: str = "gemini-embedding-2",
        grounding_model: str = "gemini-robotics-er-2-preview",
        live_model: str = "gemini-4-live",
    ) -> None:
        self.tier: ProviderTier = tier
        self._key_tier: KeyTier = tier
        self.name: str = name if name else f"gemini_{tier}"
        self.is_local: bool = False
        self._capabilities: frozenset[ModelCapability] = (
            capabilities if capabilities is not None else GEMINI_CAPABILITIES
        )
        self.env_file = env_file
        self.usage_path = usage_path
        self.embedding_db_path = embedding_db_path
        self.default_proxy = default_proxy
        self._api_key_resolver: ApiKeyResolver = (
            api_key_resolver if api_key_resolver is not None else resolve_api_key
        )
        self._decision_engine = decision_engine
        self._embedding_memory = embedding_memory
        self._grounding_client = grounding_client
        self._live_handler = live_handler
        self.decision_model = decision_model
        self.embedding_model = embedding_model
        self.grounding_model = grounding_model
        self.live_model = live_model

    def supported_capabilities(self) -> frozenset[ModelCapability]:
        return self._capabilities

    def model_for_capability(self, capability: ModelCapability) -> str:
        """Return the concrete Gemini model name backing ``capability``."""
        if capability in (ModelCapability.FAST_CLASSIFICATION, ModelCapability.VIDEO_AUDIT):
            return self.decision_model
        if capability == ModelCapability.EMBEDDING:
            return self.embedding_model
        if capability == ModelCapability.UI_GROUNDING:
            return self.grounding_model
        if capability in (ModelCapability.REALTIME_VIDEO, ModelCapability.REALTIME_AUDIO):
            return self.live_model
        return self.decision_model

    def estimated_cost_usd(self, req: ProviderRequest) -> float:
        if self.tier == "free":
            return 0.0
        return _DEFAULT_PAID_ESTIMATES.get(req.capability, 0.0005)

    def is_available(self) -> bool:
        if (
            self._decision_engine is not None
            or self._embedding_memory is not None
            or self._grounding_client is not None
            or self._live_handler is not None
        ):
            return True
        try:
            self._api_key_resolver(self._key_tier, self.env_file)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _get_decision_engine(self) -> GeminiDecision2Engine:
        if self._decision_engine is None:
            self._decision_engine = GeminiDecision2Engine(
                env_file=self.env_file,
                usage_path=self.usage_path,
                model=self.decision_model,
                api_key_resolver=self._api_key_resolver,
                default_proxy=self.default_proxy,
            )
        return self._decision_engine

    def _get_embedding_memory(self) -> GeminiEmbedding2Memory:
        if self._embedding_memory is None:
            db_path = (
                self.embedding_db_path
                if self.embedding_db_path is not None
                else default_work_home() / "vector_memory.db"
            )
            self._embedding_memory = GeminiEmbedding2Memory(
                db_path=db_path,
                env_file=self.env_file,
                usage_path=self.usage_path,
                model=self.embedding_model,
                api_key_resolver=self._api_key_resolver,
                default_proxy=self.default_proxy,
            )
        return self._embedding_memory

    def _get_grounding_client(self) -> RoboticsER2Client:
        if self._grounding_client is None:
            cfg = RoboticsER2Config(
                model=self.grounding_model,
                tier=self._key_tier,
                fallback_to_paid=False,
                env_file=self.env_file,
                usage_path=self.usage_path,
                default_proxy=self.default_proxy,
            )
            self._grounding_client = RoboticsER2Client(
                config=cfg,
                api_key_resolver=self._api_key_resolver,
            )
        return self._grounding_client

    def _normalize_tier(self, raw_tier: Any) -> ProviderTier:
        if raw_tier == "paid":
            return "paid"
        if raw_tier == "local":
            return "local"
        if raw_tier == "free":
            return "free"
        if raw_tier == "fallback":
            return "fallback"
        return self.tier

    def invoke(self, req: ProviderRequest) -> ProviderResponse:
        if req.capability not in self._capabilities:
            return ProviderResponse(
                ok=False,
                provider=self.name,
                model="",
                tier_used=self.tier,
                error=f"unsupported_capability: {req.capability.value}",
            )

        t0 = time.perf_counter()
        est_cost = self.estimated_cost_usd(req)

        if req.capability == ModelCapability.FAST_CLASSIFICATION:
            if req.image is None:
                return ProviderResponse(
                    ok=False,
                    provider=self.name,
                    model=self.decision_model,
                    tier_used=self.tier,
                    error="missing_image_for_fast_classification",
                )
            jpeg_bytes = _coerce_jpeg_bytes(req.image)
            engine = self._get_decision_engine()
            result = engine.classify_frame(
                jpeg_bytes,
                context=req.prompt,
                extra_questions=req.payload.get("extra_questions"),
                screen_states=req.payload.get("screen_states"),
            )
            ok = bool(result.get("ok", False))
            latency_ms = float(result.get("latency_ms", 0.0) or (time.perf_counter() - t0) * 1000.0)
            tier_used = self._normalize_tier(result.get("tier_used"))
            return ProviderResponse(
                ok=ok,
                provider=self.name,
                model=self.decision_model,
                tier_used=tier_used,
                latency_ms=round(latency_ms, 2),
                cost_usd=est_cost if (ok and tier_used == "paid") else 0.0,
                data=dict(result),
                text=str(result.get("screen_state", "")),
                error=str(result.get("error", "")),
            )

        if req.capability == ModelCapability.VIDEO_AUDIT:
            engine = self._get_decision_engine()
            packet = req.payload.get("packet")
            if not isinstance(packet, TimeSlicePacket):
                if req.video_path is None:
                    return ProviderResponse(
                        ok=False,
                        provider=self.name,
                        model=self.decision_model,
                        tier_used=self.tier,
                        error="missing_video_path_or_packet_for_video_audit",
                    )
                now_ts = time.time()
                packet = TimeSlicePacket(
                    segment_id=str(req.payload.get("segment_id", "seg_0")),
                    zone=str(req.payload.get("zone", "default")),
                    stage_id=str(req.payload.get("stage_id", "stage_0")),
                    clip_path=Path(req.video_path),
                    start_ts=now_ts,
                    end_ts=now_ts,
                    duration_s=float(req.payload.get("duration_s", 0.0)),
                    frame_count=int(req.payload.get("frame_count", 0)),
                    fps=float(req.payload.get("fps", 0.0)),
                    width=int(req.payload.get("width", 0)),
                    height=int(req.payload.get("height", 0)),
                    keyframe_jpeg=b"",
                    encoder_used=str(req.payload.get("encoder_used", "external")),
                )
            report = engine.audit_video_clip(
                packet,
                stage_goal=req.prompt or str(req.payload.get("stage_goal", "")),
                extra_questions=req.payload.get("extra_questions"),
                anomaly_threshold=float(req.payload.get("anomaly_threshold", 0.55)),
                check_red_dot=bool(req.payload.get("check_red_dot", False)),
                activity_states=req.payload.get("activity_states"),
                action_outcomes=req.payload.get("action_outcomes"),
                require_goal_progress=bool(req.payload.get("require_goal_progress", False)),
            )
            ok = not bool(report.error)
            tier_used = self._normalize_tier(report.tier_used)
            latency_ms = float(report.latency_ms or (time.perf_counter() - t0) * 1000.0)
            return ProviderResponse(
                ok=ok,
                provider=self.name,
                model=self.decision_model,
                tier_used=tier_used,
                latency_ms=round(latency_ms, 2),
                cost_usd=est_cost if (ok and tier_used == "paid") else 0.0,
                data=report.to_dict(),
                text="passed" if report.passed else "failed",
                error=report.error,
            )

        if req.capability == ModelCapability.EMBEDDING:
            memory = self._get_embedding_memory()
            dry_run = bool(req.payload.get("dry_run", False))
            if req.video_path is not None:
                vec, meta = memory.embed_video_clip(
                    Path(req.video_path),
                    summary_text=req.prompt,
                    dry_run=dry_run,
                )
            elif req.image is not None:
                jpeg_bytes = _coerce_jpeg_bytes(req.image)
                vec, meta = memory.embed_text_or_image(
                    text=req.prompt,
                    jpeg_bytes=jpeg_bytes,
                    dry_run=dry_run,
                )
            else:
                vec, meta = memory.embed_text(req.prompt, dry_run=dry_run)
            latency_ms = float(meta.get("latency_ms", 0.0) or (time.perf_counter() - t0) * 1000.0)
            tier_used = self._normalize_tier(meta.get("tier_used"))
            return ProviderResponse(
                ok=True,
                provider=self.name,
                model=self.embedding_model,
                tier_used=tier_used,
                latency_ms=round(latency_ms, 2),
                cost_usd=est_cost if tier_used == "paid" else 0.0,
                data={"embedding": vec, "dim": len(vec), "meta": dict(meta)},
                text="",
                error="",
            )

        if req.capability == ModelCapability.UI_GROUNDING:
            if req.image is None:
                return ProviderResponse(
                    ok=False,
                    provider=self.name,
                    model=self.grounding_model,
                    tier_used=self.tier,
                    error="missing_image_for_ui_grounding",
                )
            client = self._get_grounding_client()
            res = client.ground(req.image, req.prompt)
            latency_ms = float(res.latency_ms or (time.perf_counter() - t0) * 1000.0)
            tier_used = self._normalize_tier(client.last_tier_used or self.tier)
            return ProviderResponse(
                ok=res.ok,
                provider=self.name,
                model=self.grounding_model,
                tier_used=tier_used,
                latency_ms=round(latency_ms, 2),
                cost_usd=est_cost if (res.ok and tier_used == "paid") else 0.0,
                data={
                    "x_norm": res.x_norm,
                    "y_norm": res.y_norm,
                    "not_found": res.not_found,
                    "tier": res.tier,
                    "reason": res.reason,
                },
                text=res.raw_output,
                error="" if res.ok else (res.reason or "grounding_failed"),
            )

        # REALTIME_VIDEO / REALTIME_AUDIO
        if self._live_handler is not None:
            return self._live_handler(req)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ProviderResponse(
            ok=True,
            provider=self.name,
            model=self.live_model,
            tier_used=self.tier,
            latency_ms=round(elapsed_ms, 2),
            cost_usd=0.0,
            data={
                "capability": req.capability.value,
                "model": self.live_model,
                "tier": self.tier,
                "api_version": "v1alpha",
                "mode": "realtime_session_descriptor",
            },
            text=f"realtime:{self.live_model}:{req.capability.value}",
            error="",
        )


__all__ = ["GEMINI_CAPABILITIES", "GeminiProvider"]
